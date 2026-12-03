#include "Prahl.h"
#include <bluefruit.h>
#include <Adafruit_TinyUSB.h>
#include <Wire.h>
#include "IO_ADS1114.h"

// Global variables
float DPF = 6.5;
float R = 3.5;
float DPFR = DPF * R;

int wl1 = 730;
int wl2 = 850;

float e_HbO_1 = getHbO2(wl1);
float e_HbR_1 = getHb(wl1);
float e_HbO_2 = getHbO2(wl2);
float e_HbR_2 = getHb(wl2);

// LED pins, per your wiring: D0 = wavelength 1, D1 = wavelength 2
const int LED_WL1 = D0;
const int LED_WL2 = D1;

// ADC on 0x48 (ADDR tied to GND)
IO_ADS1114 adc(0x48);

// Timing constants -- tune these against your actual LED/detector response
const int LED_ON_MS = 40;        // minimum time an LED stays on per flash
const int LED_PRE_DELAY_MS = 10; // optical/electrical settle time before the read
const int BASELINE_SAMPLES = 100;
const int SAMPLE_DELAY_MS = 0;

// How many single-shot ADC reads to average WITHIN one flash. Averaging N
// uncorrelated reads cuts noise by sqrt(N), so 8 -> ~2.8x cleaner. This is
// nearly free time-wise as long as N reads fit inside the flash window (see
// the note in readWavelength about ADC data rate).
const int SAMPLES_PER_FLASH = 8;

// Floor applied to a dark-corrected intensity before it hits -log(). After
// subtracting the dark reading, a very weak or noisy channel could land at or
// below zero, which would blow up the log. 1 count keeps the math finite.
const float DARK_FLOOR = 1.0;

// baselines captured once in setup(), used every loop() iteration.
// These are now DARK-CORRECTED incident intensities.
float g_I0_1 = 0;
float g_I0_2 = 0;

// Wall-clock estimate of one baseline "sample" -- now three phases per sample
// (dark + wl1 + wl2) instead of two. This is only used to convert a requested
// recal DURATION into a sample COUNT, and it's approximate: the true period
// also depends on the ADC data rate and SAMPLES_PER_FLASH, since a flash holds
// the LED on until its reads finish. If you need the recal duration to be
// exact, measure elapsed millis() in runBaselineRecalibration instead of
// precomputing a count.
const uint32_t BASELINE_SAMPLE_PERIOD_MS = 3 * LED_ON_MS;

// Recalibration request state, set from the BLE write callback and consumed
// in loop(). Kept volatile since it's written from a callback context.
volatile bool  recalRequested   = false;
volatile float recalDurationSec = (BASELINE_SAMPLES * BASELINE_SAMPLE_PERIOD_MS) / 1000.0;
const float RECAL_DURATION_MIN_SEC = 1.0;
const float RECAL_DURATION_MAX_SEC = 120.0;

// BLE Service and Characteristics
BLEService dataService("19B10000-E8F2-537E-4F6C-D104768A1214");
BLECharacteristic dataChar("19B10001-E8F2-537E-4F6C-D104768A1214");
BLECharacteristic controlChar("19B10002-E8F2-537E-4F6C-D104768A1214");

bool solve2x2(float a1, float b1, float c1,
              float a2, float b2, float c2,
              float &x, float &y) {
    float det = a1*b2 - a2*b1;
    if (fabs(det) < 1e-6) return false;
    x = (c1*b2 - c2*b1) / det;
    y = (a1*c2 - a2*c1) / det;
    return true;
}

void connect_callback(uint16_t conn_handle) {
    Serial.println("Connected");
}

void disconnect_callback(uint16_t conn_handle, uint8_t reason) {
    Serial.println("Disconnected");
    Bluefruit.Advertising.start(0);
}

// Averages SAMPLES_PER_FLASH single-shot reads. Assumes the LEDs are already in
// the desired state (on for a wavelength, off for dark) and that settling has
// already happened -- this just burns through the reads and means them.
float readAveraged() {
    float sum = 0;
    for (int i = 0; i < SAMPLES_PER_FLASH; i++) {
        sum += adc.readADC_SingleEnded();
    }
    return sum / SAMPLES_PER_FLASH;
}

// Flashes one wavelength and returns its AVERAGED raw intensity. Holds the LED
// on for at least LED_ON_MS. Note: if SAMPLES_PER_FLASH reads take longer than
// LED_ON_MS (depends on the ADC data rate set in IO_ADS1114), the LED simply
// stays on for the read duration -- the timing degrades gracefully, it just
// lowers your effective sample rate. If reads are slow, either drop
// SAMPLES_PER_FLASH or raise the ADS1114 data rate.
float readWavelength(int ledPin) {
    unsigned long ledOnStart = millis();
    digitalWrite(ledPin, HIGH);
    delay(LED_PRE_DELAY_MS);

    float raw = readAveraged();

    unsigned long elapsed = millis() - ledOnStart;
    if (elapsed < LED_ON_MS) {
        delay(LED_ON_MS - elapsed);
    }
    digitalWrite(ledPin, LOW);
    return raw;
}

// Reads the detector with BOTH LEDs off. This captures ambient room light plus
// the photodiode's dark current -- the offset that otherwise rides through
// every measurement and biases dA. Same settle + averaging as a lit read so the
// analog front end is in a comparable state.
float readDark() {
    digitalWrite(LED_WL1, LOW);
    digitalWrite(LED_WL2, LOW);
    delay(LED_PRE_DELAY_MS);
    return readAveraged();
}

// One full sensing cycle: dark, then wl1, then wl2, with the dark reading
// subtracted from each lit reading. Returns dark-corrected intensities. Used by
// BOTH the baseline and the live loop so I0 and the live samples are corrected
// identically (otherwise the v/I0 ratio would be inconsistent).
void readCorrectedPair(float &v1, float &v2) {
    float d  = readDark();               // ambient + dark current
    float i1 = readWavelength(LED_WL1);  // wl1 + ambient
    float i2 = readWavelength(LED_WL2);  // wl2 + ambient

    v1 = i1 - d;
    v2 = i2 - d;

    // Keep intensities positive so the downstream -log() stays finite
    if (v1 < DARK_FLOOR) v1 = DARK_FLOOR;
    if (v2 < DARK_FLOOR) v2 = DARK_FLOOR;
}

// Fired when the computer writes to controlChar.
// Packet format, 5 bytes total, little-endian:
//   byte 0     : command  (0x01 = trigger baseline recalibration)
//   bytes 1..4 : float32  = requested baseline duration, in seconds
//
// Runs in the BLE stack's callback context, so it only sets flags -- the
// actual re-flashing/averaging work happens back in loop().
void control_write_callback(uint16_t conn_handle, BLECharacteristic* chr, uint8_t* data, uint16_t len) {
    if (len < 5) {
        Serial.println("Control packet too short, ignoring");
        return;
    }

    uint8_t cmd = data[0];
    float durationSec;
    memcpy(&durationSec, &data[1], 4);

    if (cmd == 0x01) {
        // clamp so a bad value from the computer can't hang the device
        if (durationSec < RECAL_DURATION_MIN_SEC) durationSec = RECAL_DURATION_MIN_SEC;
        if (durationSec > RECAL_DURATION_MAX_SEC) durationSec = RECAL_DURATION_MAX_SEC;

        recalDurationSec = durationSec;
        recalRequested = true;

        Serial.print("Recalibration requested, duration = ");
        Serial.print(recalDurationSec, 2);
        Serial.println(" s");
    }
}

// Re-flashes numSamples full cycles (dark + both wavelengths, each averaged) and
// means the dark-corrected result into fresh g_I0_1 / g_I0_2 baselines. Shared
// so the initial calibration and computer-triggered ones use identical math.
void runBaselineRecalibration(int numSamples) {
    Serial.print("Recalibrating baseline over ");
    Serial.print(numSamples);
    Serial.println(" sample(s)...");

    float sum1 = 0, sum2 = 0;
    for (int i = 0; i < numSamples; i++) {
        float v1, v2;
        readCorrectedPair(v1, v2);
        sum1 += v1;
        sum2 += v2;
    }

    g_I0_1 = sum1 / numSamples;
    g_I0_2 = sum2 / numSamples;

    Serial.print("New baseline (dark-corrected): I0_1=");
    Serial.print(g_I0_1, 4);
    Serial.print(" I0_2=");
    Serial.println(g_I0_2, 4);
}

void setup() {
    Serial.begin(9600);
    Serial.print("Flash Successful. Version 1.3");

    pinMode(LED_RED, OUTPUT);
    pinMode(LED_BLUE, OUTPUT);
    pinMode(LED_GREEN, OUTPUT);
    digitalWrite(LED_RED, LOW);
    digitalWrite(LED_BLUE, HIGH);

    pinMode(LED_WL1, OUTPUT);
    pinMode(LED_WL2, OUTPUT);
    digitalWrite(LED_WL1, LOW);
    digitalWrite(LED_WL2, LOW);

    Wire.begin();
    adc.begin();

    Bluefruit.begin();
    Bluefruit.autoConnLed(false);
    Bluefruit.setName("XIAO_DATA");
    Bluefruit.Periph.setConnectCallback(connect_callback);
    Bluefruit.Periph.setDisconnectCallback(disconnect_callback);

    dataService.begin();

    dataChar.setProperties(CHR_PROPS_READ | CHR_PROPS_NOTIFY);
    dataChar.setPermission(SECMODE_OPEN, SECMODE_NO_ACCESS);
    dataChar.setFixedLen(20);  // 5 floats x 4 bytes
    dataChar.begin();

    // Control characteristic: computer writes 5 bytes here to trigger a
    // baseline recalibration and set its duration (see control_write_callback)
    controlChar.setProperties(CHR_PROPS_WRITE);
    controlChar.setPermission(SECMODE_OPEN, SECMODE_OPEN);
    controlChar.setFixedLen(5);  // 1 command byte + 1 float32
    controlChar.setWriteCallback(control_write_callback);
    controlChar.begin();

    Bluefruit.Advertising.addFlags(BLE_GAP_ADV_FLAGS_LE_ONLY_GENERAL_DISC_MODE);
    Bluefruit.Advertising.addTxPower();
    Bluefruit.Advertising.addService(dataService);
    Bluefruit.ScanResponse.addName();
    Bluefruit.Advertising.restartOnDisconnect(true);
    Bluefruit.Advertising.start(0);
    Serial.println("Advertising...");

    // Baseline -- average real dark-corrected flashed readings, via the same
    // helper a computer-triggered recalibration uses
    runBaselineRecalibration(BASELINE_SAMPLES);

    Serial.println("Waiting for connection...");
    while (!Bluefruit.connected()) delay(10);

    Serial.println("Streaming...");
}

void loop() {
    if (!Bluefruit.connected()) {
        delay(10);
        return;
    }

    // Service any recalibration request that came in from the computer.
    // The write callback only sets flags -- the actual re-flashing/averaging
    // happens here so it doesn't block the BLE stack.
    if (recalRequested) {
        recalRequested = false;
        int numSamples = (int)round((recalDurationSec * 1000.0) / BASELINE_SAMPLE_PERIOD_MS);
        if (numSamples < 1) numSamples = 1;
        runBaselineRecalibration(numSamples);
    }

    // One dark-corrected, per-flash-averaged sample for each wavelength
    float v1, v2;
    readCorrectedPair(v1, v2);  // dark-corrected raw intensities

    float dA1 = -log(v1 / g_I0_1);
    float dA2 = -log(v2 / g_I0_2);

    float x = 0, y = 0;
    if (solve2x2(DPFR*e_HbO_1, DPFR*e_HbR_1, dA1,
                 DPFR*e_HbO_2, DPFR*e_HbR_2, dA2, x, y)) {
        x = x * 1000000;
        y = y * 1000000;
    } else {
        Serial.println("No unique solution");
    }

    float timeSec = millis() / 1000.0;

    // Serial print
    Serial.print(timeSec, 2); Serial.print(", ");
    Serial.print(x, 2);      Serial.print(", ");
    Serial.print(y, 2);      Serial.print(", ");
    Serial.print(v1, 4);     Serial.print(", ");
    Serial.println(v2, 4);

    // BLE send -- 5 floats = 20 bytes
    float bleData[5] = {timeSec, x, y, v1, v2};
    uint8_t buf[20];
    memcpy(buf,      &bleData[0], 4);
    memcpy(buf + 4,  &bleData[1], 4);
    memcpy(buf + 8,  &bleData[2], 4);
    memcpy(buf + 12, &bleData[3], 4);
    memcpy(buf + 16, &bleData[4], 4);
    dataChar.notify(buf, 20);

    delay(SAMPLE_DELAY_MS);
}
