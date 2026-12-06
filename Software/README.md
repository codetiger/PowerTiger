# PowerTiger firmware

CircuitPython firmware for the Raspberry Pi Pico W. It samples the CT sensors
continuously and serves Prometheus metrics at `http://<device>:5000/metrics`.

## Install

1. Flash CircuitPython 9.x for the Pico W.
2. Copy `code.py`, `devices.json` and `lib/` to the `CIRCUITPY` drive. To refresh
   the libraries instead: `circup install -r requirements.txt`.
3. Create `settings.toml` on the drive (it is git-ignored):

```toml
CIRCUITPY_WIFI_SSID = "your-network"
CIRCUITPY_WIFI_PASSWORD = "your-password"

# Optional; defaults shown
POWERTIGER_HOSTNAME = "powertiger"     # also advertised over mDNS as powertiger.local
POWERTIGER_PORT = 5000
POWERTIGER_MAINS_VOLTAGE = 240         # used for watts and energy
POWERTIGER_MAINS_HZ = 50
POWERTIGER_NOISE_FLOOR_MA = 50         # readings below this report 0
POWERTIGER_I2C_FREQUENCY = 100000      # see "Hardware notes" before raising
POWERTIGER_MUX_ADDRESS = "0x70"        # change if solder jumpers A0-A2 are bridged
```

## devices.json

One entry per CT sensor:

| Field     | Meaning |
|-----------|---------|
| `jack`    | Jack the CT is plugged into, as printed on the PCB: `"CN1"`–`"CN16"` |
| `room`, `device` | Labels on the metrics |
| `maxamps` | CT rating: the current at which it outputs 1 V RMS (e.g. 30 for SCT-013-030) |
| `cal`     | Optional calibration multiplier (default 1.0). Set it to `real amps / reported amps` measured with a clamp meter |

The file is checked at boot. Errors (missing fields, unknown jack, the same jack
used twice) are printed on the serial console and the firmware stops, rather than
rebooting in a loop. Unused inputs can simply be left out.

## Metrics

| Metric | Type | Notes |
|--------|------|-------|
| `powertiger_current_amps` | gauge | RMS current from the latest sampling pass |
| `powertiger_power_watts` | gauge | Apparent power: current × `POWERTIGER_MAINS_VOLTAGE` |
| `powertiger_energy_joules_total` | counter | Integrated continuously on the device; resets at reboot (use `increase()`) |
| `powertiger_adc_peak_ratio` | gauge | Peak sample as a fraction of ADC full scale. 1.0 means the input is clipping |
| `powertiger_i2c_errors_total` | counter | Sampling passes discarded after an I2C error |
| `powertiger_cpu_temperature_celsius` | gauge | RP2040 die temperature |

All per-circuit metrics carry `room`, `device` and `jack` labels.

## How sampling works

Each ADS1115 has two differential inputs. A pass reads the same input on every
ADC, round-robin, for 20 mains cycles (400 ms at 50 Hz). It then feeds the
watchdog and answers any pending HTTP request. The next pass reads the other
input. RMS is computed from the variance of the samples, so DC offset doesn't
add to the reading.

## Hardware notes

The firmware is built around the board as drawn in
`Hardware/PowerTiger/PowerTiger.kicad_sch`. (`Hardware/schematic.png` shows an
older revision.)

- **Jack wiring.** `JACKS` in `code.py` maps each jack to its I2C switch channel,
  ADS1115 address and input pair:

  | Jacks | ADS1115 | Switch channel | Address |
  |-------|---------|----------------|---------|
  | CN1, CN2 | U2 | 3 | 0x48 |
  | CN3, CN4 | U3 | 3 | 0x49 |
  | CN5, CN6 | U4 | 2 | 0x48 |
  | CN7, CN8 | U5 | 2 | 0x49 |
  | CN9, CN10 | U8 | 1 | 0x48 |
  | CN11, CN12 | U9 | 1 | 0x49 |
  | CN13, CN14 | U10 | 0 | 0x48 |
  | CN15, CN16 | U11 | 0 | 0x49 |

  Odd jacks use inputs AIN2/AIN3, even jacks AIN0/AIN1.
- **ADC gain.** Each CT connects straight across an ADC input pair with no
  divider, so the ADC sees 1.414 V peak at rated current. The gain is set to
  ±2.048 V to fit that.
- **Floating CTs.** Neither side of a CT is tied to ground or a bias voltage.
  The firmware measures the difference between the two pins and removes any
  offset, so the DC level doesn't affect readings.
- **I2C speed.** The board has 10k pull-ups and connects to the Pico through
  header J2, so the bus runs at 100 kHz. 400 kHz needs stronger pull-ups
  (about 2.2k on R1/R2).
- **I2C switch.** `code.py` talks to the PCA9546A directly and only changes
  channel when needed: 4 switch writes per round of 8 reads. Going through
  `adafruit_tca9548a` would cost 16, because it writes on every read.
- **No ALERT/RDY lines.** The ADCs' ready signals aren't wired to the Pico, so
  the firmware polls the ADCs, which run in continuous-conversion mode.

## Recovery

- A hardware watchdog (8 s) resets the board if the sampling loop hangs.
- An I2C error discards that sampling pass and sampling carries on; 10 failed
  passes in a row reset the board. `powertiger_i2c_errors_total` counts them.
- Any unexpected error, including losing Wi-Fi, prints a traceback and resets
  the board after 5 s.
- Pressing Ctrl-C at the serial console turns off the watchdog so the REPL stays usable.
