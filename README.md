# WearNIRS

Repository for the NIRS device developed in NIRS lab.

WearNIRS is a wearable, two-wavelength, continuous-wave fNIRS system. A sensor board (the segment) shines 730 nm and 850 nm light into tissue and measures what comes back with a photodiode. A controller board (the MCU board, a Seeed XIAO nRF52840) runs the sequence and converts light changes into oxy- and deoxy-hemoglobin concentration changes (HbO / HbR). It streams the results over Bluetooth LE to a small web app on a PC, which plots them live and records them to CSV.

```
 ┌──────────────── Segment board ─────────────────┐        ┌──────── MCU board ─────────┐        ┌──────── PC ────────┐
 │ 730 nm LED ─┐                                  │ 10-pin │ XIAO nRF52840              │  BLE   │ backend.py         │
 │ 850 nm LED ─┴─► tissue ─► photodiode ─► TIA ─► │ header │  · LED timing (D0 / D1)    │ ─────► │  (FastAPI + bleak) │
 │                                   ADS1114 ADC ─┼───────►│  · I²C ADC reads           │        │ static/index.html  │
 │ LED drivers ◄── jumper-selected LED lines ◄────┼────────│  · ΔHbO / ΔHbR math        │        │  (live plots, CSV) │
 └────────────────────────────────────────────────┘        │ USB power, 3.3 V LDO       │        └────────────────────┘
                                                           └────────────────────────────┘
```

---

## Repository layout

| Path | What it is |
|---|---|
| `NIRS Segment V1/` | KiCad project for the sensor (segment) board |
| `NIRS MCU V1/` | KiCad project for the controller board |
| `Application_Code/CodeV1.2/` | Arduino firmware for the XIAO nRF52840 |
| `fnirs_app/` | PC app: Python backend + browser front end |

The KiCad files are in KiCad 10 format. Symbols and footprints are embedded in the schematic and PCB files, so the boards open and can be fabricated without the original custom libraries. Updating parts from a library won't work unless you rebuild those libraries.

---

## 1. Hardware

### 1.1 Segment board (`NIRS Segment V1`)

| Block | Parts | What it does |
|---|---|---|
| Light sources | D2 = 730 nm LED (Würth 150283FS73103), D3 = 850 nm LED (Vishay VSMY3850-GS08) | The two measurement wavelengths |
| LED drivers | Q1, Q2 (BSS138, see note below), R11, R14 (series), R9, R13 (gate pull-downs) | Low-side switches. A HIGH on `LED_WL1` turns on the 730 nm LED; a HIGH on `LED_WL2` turns on the 850 nm LED |
| LED selection | R17–R28 | Jumpers that connect each driver to one of the six MCU LED lines (see §2.2) |
| Detector | D1 / D4 / D5 = Vishay VEMD5060X01 photodiode footprints | Fit one. Its position sets the source–detector distance (see §2.3) |
| TIA | U2 (AD8605), R3 = 1 MΩ, C1 = 22 pF C0G | Turns photocurrent into voltage |
| TIA bias | R1, R2 (10 k / 10 k) | Holds the op-amp + input at VCC/2 ≈ 1.65 V |
| ADC | U3 (ADS1114, 16-bit, I²C), R4, R5 (4.7 k I²C pull-ups), R6 (ALERT pull-up) | Digitizes `VOUT` against GND |
| Address select | R7, R8, R15, R16 | Jumpers that set the ADS1114 I²C address (see §2.2) |
| Connectors | J2, J3 (1×10, 2.54 mm) | Wired identically, so the bus passes straight through and segments can be daisy-chained |
| Test points | TP1 (photodiode node), TP3 (`VOUT`), TP2 (GND) | For bench debugging |

> LED driver MOSFETs: use BSS138. The schematic and the original Digi-Key order list 2N7002 for Q1/Q2, but the boards were built with BSS138. It is a drop-in replacement: same SOT-23 footprint and pinout (1 = gate, 2 = source, 3 = drain), and its lower gate threshold makes it turn on more fully from the XIAO's 3.3 V outputs. No layout changes are needed.

Signal chain. The photodiode is reverse-biased by the 1.65 V on the op-amp input. More light means more photocurrent, which pushes `VOUT` higher:

```
VOUT ≈ 1.65 V + I_photodiode × 1 MΩ
```

The ADS1114 measures `VOUT` against GND on a ±2.048 V range, so there is only about 0.4 V of usable swing above the 1.65 V resting level, which is roughly 400 nA of photocurrent. With no light the ADC reads about 26,400 counts (that's the bias, and it's normal). The firmware's dark reading removes it. A reading pinned at 32,767 means the signal is saturating (see §2.4).

### 1.2 MCU board (`NIRS MCU V1`)

| Block | Parts | Notes |
|---|---|---|
| Microcontroller | U1: Seeed XIAO nRF52840 (Sense), surface-mounted | BLE radio, I²C master, LED timing |
| Segment connector | J2 (1×10, 2.54 mm) | Same pinout as the segment connectors |
| Segment supply | U2: AP7366EA 3.3 V LDO, C1/C2 (1 µF), R1 (10 k enable pull-up) | Supplies the segment's `VCC` (header pin 2). This is separate from the XIAO's own 3.3 V pin; the two aren't connected |
| USB power link | R4 (0 Ω) | Connects the XIAO's 5 V pin to the `BAT` net, so USB power feeds the LDO |
| Battery circuit | J3 (JST PH), S1 (slide switch), Q1 (2N7002), R2, R3 | Not implemented; leave unpopulated (see below) |
| Programming / debug | J1 (Tag-Connect TC2030-NL), TP1–TP5 | Optional SWD access. Normal programming uses the XIAO's USB-C port |

Power: the device runs from USB. The battery circuit on this board was never brought up. As built, power flows:

```
USB-C → XIAO 5V pin → R4 (0 Ω) → AP7366 LDO → 3.3 V on header pin 2 → segment VCC
```

| Fit | Leave off |
|---|---|
| U1 (XIAO), U2, C1, C2, R1, R4, J2 | Q1, R2, R3, S1, J3 |

R1 holds the LDO's enable pin high. Q1 must be left off. If it is fitted, the USB 5 V turns it on, which pulls the enable pin low and switches off the segment's supply.

> **Don't connect a battery with R4 fitted.** R4 puts the USB 5 V directly on the `BAT` net, so a LiPo plugged into J3 would see 5 V. Battery operation needs a reworked power design.

### 1.3 10-pin connector pinout (all headers)

| Pin | Signal | XIAO pin |
|---|---|---|
| 1 | GND | — |
| 2 | VCC (3.3 V from the LDO) | — |
| 3 | SCL | D5 |
| 4 | SDA | D4 |
| 5 | LED1 | D0 |
| 6 | LED2 | D1 |
| 7 | LED3 | D2 |
| 8 | LED4 | D3 |
| 9 | LED5 | D6 |
| 10 | LED6 | D7 |

---

## 2. Building a set

### 2.1 Bill of materials

Quantities are per board. Part numbers come from the lab's Digi-Key order. Passives came from the lab's resistor and capacitor books, so they're listed by value and size; any part of that value and package will do. The one exception is C1, which must be C0G/NP0.

Segment board (`NIRS Segment V1`)

| Ref | Qty | Part | Manufacturer / MPN | Digi-Key PN | Notes |
|---|---|---|---|---|---|
| D2 | 1 | LED, 730 nm, 3528 | Würth 150283FS73103 | 732-150283FS73103CT-ND | WL1 |
| D3 | 1 | IR emitter, 850 nm | Vishay VSMY3850-GS08 | VSMY3850-GS08CT-ND | WL2 |
| D1 / D4 / D5 | 1 | Photodiode, 820 nm peak | Vishay VEMD5060X01 | VEMD5060X01CT-ND | Fit one position only (§2.3) |
| U2 | 1 | Op amp, SOT-23-5 | Analog Devices AD8605ARTZ-REEL7 | 505-AD8605ARTZ-REEL7CT-ND | TIA |
| U3 | 1 | 16-bit I²C ADC, VSSOP-10 | TI ADS1114IDGSR | 296-48473-1-ND | |
| Q1, Q2 | 2 | N-MOSFET, SOT-23 | BSS138 | | Schematic says 2N7002; built with BSS138 (§1.1) |
| R3 | 1 | 1 MΩ, 0603 | | | TIA feedback |
| C1 | 1 | 22 pF C0G/NP0, 0603 | | | TIA feedback. 27–56 pF also works (see below) |
| R1, R2 | 2 | 10 kΩ, 0603 | | | TIA bias divider |
| R9, R13 | 2 | 10 kΩ, 0603 | | | MOSFET gate pull-downs |
| R11, R14 | 2 | 10 kΩ, 0805 | | | LED current (§2.4) |
| R4, R5 | 2 | 4.7 kΩ, 0603 | | | I²C pull-ups |
| R6 | 1 | 4.7 kΩ, 0603 | | | ALERT pull-up |
| C2, C3 | 2 | 0.1 µF X7R, 0603 | | | Supply bypass |
| R22, R27 | 2 | 100 Ω, 0603 | | | LED select jumpers, default (§2.2) |
| R7 | 1 | 0 Ω, 0603 | | | Address jumper, default 0x48 (§2.2) |
| J2, J3 | 2 | 1×10 header, 2.54 mm | | | |
| R8, R15–R21, R23–R26, R28 | 0 | | | | Not fitted (alternative jumper positions) |

MCU board (`NIRS MCU V1`)

| Ref | Qty | Part | Manufacturer / MPN | Digi-Key PN | Notes |
|---|---|---|---|---|---|
| U1 | 1 | XIAO nRF52840 Sense | Seeed 102010469 | 1597-102010469-ND | |
| U2 | 1 | 3.3 V LDO, SOT-23-5 | Diodes AP7366 (3.3 V output) | | Segment supply |
| C1, C2 | 2 | 1 µF, 0603 | | | LDO input/output |
| R1 | 1 | 10 kΩ, 0603 | | | LDO enable pull-up |
| R4 | 1 | 0 Ω, 0603 | | | USB 5 V → LDO |
| J2 | 1 | 1×10 header, 2.54 mm | | | To segment |
| J1 | 0–1 | Tag-Connect TC2030-NL | | | Optional SWD, footprint only |
| Q1, R2, R3, S1, J3 | 0 | | | | Not fitted (unused battery circuit, §1.2) |

The TIA feedback capacitor C1 can be anything from 22 to 56 pF C0G. 22 pF is the default. A larger value filters more noise from the TIA (56 pF gives about a 2.8 kHz corner, versus about 7 kHz with 22 pF). Either way the corner is far above the ~4 Hz sample rate, so it won't affect the hemodynamic signal.

### 2.2 Jumper settings (segment board)

Every segment has three jumper groups. In each group, fit exactly one resistor and leave the rest empty. Fitting more than one in a group shorts MCU pins or I²C lines together.

Group A: 730 nm LED (WL1) drive line. These are 100 Ω and also act as the gate resistor for Q1.

| Fit | Connects WL1 to | XIAO pin |
|---|---|---|
| R22 | LED1 | D0 ← firmware default |
| R21 | LED2 | D1 |
| R20 | LED3 | D2 |
| R19 | LED4 | D3 |
| R18 | LED5 | D6 |
| R17 | LED6 | D7 |

Group B: 850 nm LED (WL2) drive line. These are 100 Ω and also act as the gate resistor for Q2.

| Fit | Connects WL2 to | XIAO pin |
|---|---|---|
| R28 | LED1 | D0 |
| R27 | LED2 | D1 ← firmware default |
| R26 | LED3 | D2 |
| R25 | LED4 | D3 |
| R24 | LED5 | D6 |
| R23 | LED6 | D7 |

WL1 and WL2 must be on different LED lines.

Group C: ADS1114 I²C address. These are 0 Ω.

| Fit | ADDR tied to | I²C address |
|---|---|---|
| R7 | GND | 0x48 ← firmware default |
| R16 | VCC | 0x49 |
| R15 | SDA | 0x4A |
| R8 | SCL | 0x4B |

**For the firmware as shipped, fit R22, R27 and R7.** Always fit R9 and R13 (the gate pull-downs). They are not jumpers.

If you choose different jumpers, change the firmware to match (`CodeV1.2.ino`):

```cpp
const int LED_WL1 = D0;   // XIAO pin for your Group A choice
const int LED_WL2 = D1;   // XIAO pin for your Group B choice
IO_ADS1114 adc(0x48);     // address for your Group C choice
```

Multiple segments. Because J2 and J3 pass the bus through, segments can be chained off one MCU board. Each segment needs its own pair of LED lines and its own address. Six LED lines and four addresses allow up to three two-wavelength segments. The current firmware only drives one segment, so a chain needs firmware changes.

### 2.3 Source–detector distance

The segment has three photodiode footprints in a line at different distances from the LEDs. Fit one photodiode, at the distance you want:

| Footprint | Distance from LEDs |
|---|---|
| D1 | 25 mm |
| D4 | 30 mm |
| D5 | 35 mm |

Then set the same distance, in centimetres, in the firmware:

```cpp
float R = 3.5;     // source–detector distance in cm (D5 = 3.5, D4 = 3.0, D1 = 2.5)
float DPF = 6.5;   // differential pathlength factor
```

Longer distances probe deeper (more cortex, less scalp) but return less light. If you change the distance you may also need to adjust LED drive (§2.4). DPF depends on the tissue, the subject's age and the wavelength; 6.5 is a typical adult-head value.

### 2.4 LED brightness

The LED current is set by R11 (730 nm) and R14 (850 nm):

```
I_LED ≈ (3.3 V − V_forward) / R
```

With the default 10 kΩ, that is roughly 0.1–0.2 mA. Use the raw channels (`v1`, `v2`) in the app to tune it:

- Signal too weak/noisy: lower R11/R14 to get more light.
- Raw reading near the top of the range (lit reading ≈ 32,767 counts, or dark-corrected values around 6,000+): the TIA/ADC is saturating. Raise R11/R14.

Recalibrate the baseline after any change.

---

## 3. Firmware (`Application_Code/CodeV1.2`)

### 3.1 Build and flash

1. Install the Arduino IDE (2.x).
2. In File → Preferences → Additional boards manager URLs, add
   `https://files.seeedstudio.com/arduino/package_seeeduino_boards_index.json`
3. In Boards Manager, install Seeed nRF52 Boards (*not* the "mbed-enabled" package). This package provides `bluefruit.h` and `Adafruit_TinyUSB.h`.
4. Select Tools → Board → Seeed nRF52 Boards → Seeed XIAO nRF52840 Sense.
5. Open `CodeV1.2.ino` (keep `IO_ADS1114.*` and `Prahl.*` in the same folder), select the XIAO's COM port and upload. If the port doesn't appear, double-tap the XIAO's reset button to enter the bootloader.
6. Open the Serial Monitor at 9600 baud to see status messages and a live `time, HbO, HbR, v1, v2` printout.

### 3.2 What it does

On power-up:
1. The XIAO's blue LED turns on and the device starts advertising over BLE as `XIAO_DATA`.
2. It takes a baseline: 100 full measurement cycles (about 20–25 s), averaged. Have the probe already on the subject, with the subject at rest, before switching on. You can also re-baseline later from the app.
3. It waits for a BLE connection, then streams continuously.

Each measurement cycle:
1. Dark: both LEDs off, settle 10 ms, average 8 ADC reads. This captures room light and photodiode dark current.
2. 730 nm: LED on, settle 10 ms, average 8 reads, hold the LED on for at least 40 ms.
3. 850 nm: same as step 2.
4. Subtract the dark reading from each lit reading, clamp to ≥ 1 count, and compute the change in optical density against the baseline. Then solve for ΔHbO and ΔHbR (§5).
5. Send one 20-byte BLE notification and print the same values to Serial.

With the defaults this gives about 4 samples/s. The ADC runs single-shot at 128 SPS. The main timing knobs are at the top of the `.ino`:

| Constant | Default | Effect |
|---|---|---|
| `LED_ON_MS` | 40 | Minimum LED on-time per flash |
| `LED_PRE_DELAY_MS` | 10 | Settle time before reading |
| `SAMPLES_PER_FLASH` | 8 | ADC reads averaged per flash. More reads mean less noise but a lower sample rate |
| `BASELINE_SAMPLES` | 100 | Cycles averaged for the power-up baseline |
| `wl1`, `wl2` | 730, 850 | Wavelengths (nm) used to look up extinction coefficients. Change these if you use different LEDs |

### 3.3 BLE interface

| | UUID |
|---|---|
| Service | `19B10000-E8F2-537E-4F6C-D104768A1214` |
| Data (read/notify) | `19B10001-E8F2-537E-4F6C-D104768A1214` |
| Control (write) | `19B10002-E8F2-537E-4F6C-D104768A1214` |

- Data packet: 20 bytes, five little-endian `float32` values: `time_s, HbO_uM, HbR_uM, v1, v2`. `v1` and `v2` are the dark-corrected raw ADC counts at 730 nm and 850 nm.
- Control packet: 5 bytes. Byte 0 = `0x01` (recalibrate); bytes 1–4 = `float32` duration in seconds, clamped to 1–120 s.

---

## 4. PC app (`fnirs_app`)

### 4.1 Setup

You need Python 3.10 or newer (developed on 3.14), a PC with Bluetooth LE, and an internet connection (the page loads Plotly from a CDN).

```
cd fnirs_app
pip install -r requirements.txt
```

### 4.2 Run

- Windows: double-click `start.bat`. It starts the server and opens the browser.
- Any OS: from inside `fnirs_app`, run `python -m uvicorn backend:app`, then open http://localhost:8000.

The backend scans for a device named `XIAO_DATA` and connects automatically, retrying if the device isn't found. Only one device with that name should be powered on nearby; if you run several, give each a unique name in `Bluefruit.setName(...)` and `DEVICE_NAME` in `backend.py`.

### 4.3 Using it

- Live plots: HbO and HbR, the raw 730/850 nm channels, and a heart-rate readout once the cardiac tracker locks.
- Start / Stop Recording: enter a session label (e.g. `P01_baseline`) and press Start. The file is saved to `fnirs_app/sessions/YYYYMMDD_HHMMSS_<label>.csv`.
- Recalibrate Baseline: asks the device to take a new baseline over the chosen number of seconds. Do this after placing or adjusting the probe, with the subject at rest. The plot clears afterward because the old points are on a different baseline.
- Clear Plot: clears the display only.

### 4.4 Display filtering vs. recorded data

The CSV always gets the raw, unfiltered values from the device. Filtering only affects the live display:
- 0.2 Hz low-pass (2nd order)
- Hampel spike rejection
- An adaptive heart-rate notch, which tracks the pulse on the 850 nm channel and cancels the cardiac frequency and its 2nd harmonic

Settings are at the top of `backend.py`. `GET /cardiac` shows the tracker's state, and `POST /cardiac` with `{"enabled": false}` or `{"mu": 0.1}` changes it live.

### 4.5 CSV format

```
time_s, HbO_uM, HbR_uM, V_760, V_850
```

`time_s` is the device's time since power-up. `V_760` holds the 730 nm channel; the column name is out of date.

---

## 5. How the measurement works

The firmware uses the modified Beer–Lambert law. For each wavelength λ, the change in optical density relative to the baseline is

```
ΔOD(λ) = −ln( I(λ) / I₀(λ) )
```

where `I` and `I₀` are dark-corrected intensities. Light is attenuated by both hemoglobin species along a path about `DPF × R` long:

```
ΔOD(λ) = DPF · R · ( ε_HbO(λ) · ΔHbO + ε_HbR(λ) · ΔHbR )
```

Two wavelengths give two equations in two unknowns, which the firmware solves directly (`solve2x2`) and scales to µM. 730 nm and 850 nm sit on either side of the isosbestic point near 800 nm, so HbR dominates at 730 nm and HbO dominates at 850 nm. That keeps the system well-conditioned.

The extinction coefficients `ε` come from Scott Prahl's tabulated hemoglobin spectra (`Prahl.cpp`, 250–1000 nm in 2 nm steps, interpolated linearly).

Dark subtraction matters because the TIA output rests at 1.65 V and room light adds its own offset. Without it, both would pass straight into the ratio `I/I₀` and bias every result.

> Note on absolute units. Prahl's coefficients are base-10 (decadic) values in cm⁻¹/M, but the firmware uses the natural log (`log()`). As a result, the reported ΔHbO/ΔHbR are about 2.3× larger than true µM. Relative changes, timing and HbO/HbR ratios are unaffected, and results are consistent with other units running the same firmware. For true µM, divide by ln(10) ≈ 2.303, or change `-log(...)` to `-log10(...)` in the firmware.

---

## 6. Troubleshooting

| Symptom | Check |
|---|---|
| App stuck on "scanning" | Is the device on (blue LED)? Is PC Bluetooth on? Is another program connected to the device? Power-cycle it. It only waits for a connection after the ~20 s baseline finishes, but it advertises during that time |
| Serial shows nothing after "Flash Successful" | ADS1114 isn't answering. Check the address jumper matches `adc(0x48)`, that the 4.7 k pull-ups are fitted, and that VCC (header pin 2) is at 3.3 V. If VCC is 0 V, check that R4 and R1 are fitted and Q1 is not |
| One wavelength flat at ~1 | That LED isn't lighting. Check its Group A/B jumper matches `LED_WL1`/`LED_WL2`, check the LED orientation, and check that Q1/Q2 are fitted |
| Raw values huge and flat, or HbO/HbR stuck | Saturation. Raise R11/R14 or shield the probe from room light |
| Very noisy traces | Light leaking around the probe (shield it), poor skin contact, or too little LED current |
| HbO/HbR drift away from zero | Recalibrate after the probe settles on the skin; give the subject a minute at rest first |
| "No unique solution" on Serial | `wl1` and `wl2` are equal or too close together |

---

## Contact

Designed and built by Hazel Chen. For questions about the hardware, firmware or app, email znp3rx@virginia.edu. I expect to be reachable at this address until I graduate in 2028.
