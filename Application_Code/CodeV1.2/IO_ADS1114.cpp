/***************************************************************************
  This is a library for the ADS1114 precision ADC

  Designed to work with all kinds of ADS1114 Breakout

  These sensors use I2C to communicate, 2 pins are required
  to interface.

  Written by Adrien Chapelet for IoThings
  Modified to support configurable I2C address
  Modified to use single-shot mode instead of free-running continuous mode --
  continuous mode's internal 128 SPS clock is not synced to when the caller
  actually wants a reading, which produces a beat/aliasing pattern between
  the ADC's own clock and the loop's sample timing. Single-shot mode
  triggers a fresh conversion on demand and blocks until it's ready, so
  every read is deterministic regardless of caller timing.
 ***************************************************************************/

#include <Arduino.h>
#include <Wire.h>
#include "IO_ADS1114.h"

// Config register, MSB: OS=1 (start conversion), MUX=000 (AIN0-AIN1 diff),
// PGA=010 (+/-2.048V), MODE=1 (single-shot)          -> 0b10000011 = 0x83
// Config register, LSB: DR=011 (128 SPS), comparator disabled (default)
//                                                      -> 0x83
static const uint8_t CONFIG_MSB = 0x83;
static const uint8_t CONFIG_LSB = 0x83;

IO_ADS1114::IO_ADS1114(uint8_t i2cAddress) {
  _i2cAddress = i2cAddress;
}

void IO_ADS1114::begin (void) {
  Wire.begin();
  // Just establishes the mode/gain/data-rate bits; the OS bit gets re-written
  // (to actually trigger a conversion) on every readADC_SingleEnded() call.
  Wire.beginTransmission(_i2cAddress);
  Wire.write(0x01);          // Select configuration register
  Wire.write(CONFIG_MSB);
  Wire.write(CONFIG_LSB);
  Wire.endTransmission();
  delay(10);
}

int16_t IO_ADS1114::readADC_SingleEnded (void) {
  // Trigger a fresh single-shot conversion
  Wire.beginTransmission(_i2cAddress);
  Wire.write(0x01);          // Select configuration register
  Wire.write(CONFIG_MSB);    // OS=1 starts the conversion
  Wire.write(CONFIG_LSB);
  Wire.endTransmission();

  // Poll the OS bit: reads back 0 while converting, 1 once the result is ready.
  // At 128 SPS a conversion takes ~7.8ms, so this loop only spins a handful
  // of times -- it's here so we never read a stale/in-progress result.
  uint8_t configMSB = 0;
  do {
    Wire.beginTransmission(_i2cAddress);
    Wire.write(0x01);        // Select configuration register
    Wire.endTransmission();

    Wire.requestFrom(_i2cAddress, (uint8_t)2);
    if (Wire.available() == 2) {
      configMSB = Wire.read();
      Wire.read();           // discard config LSB
    }
  } while (!(configMSB & 0x80));

  // Conversion is ready -- read the actual result from the data register
  Wire.beginTransmission(_i2cAddress);
  Wire.write(0x00);          // Select data register
  Wire.endTransmission();

  Wire.requestFrom(_i2cAddress, (uint8_t)2);
  unsigned int data[2] = {0, 0};
  if (Wire.available() == 2) {
    data[0] = Wire.read();   // raw_adc msb
    data[1] = Wire.read();   // raw_adc lsb
  }

  int16_t raw_adc = (data[0] * 256) + data[1];
  return raw_adc;
}