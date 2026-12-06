"""PowerTiger firmware.

Samples up to 16 SCT-013 current transformers through ADS1115 ADCs that sit
behind a PCA9546A I2C switch, and serves the readings as Prometheus metrics.

Sampling runs continuously; the HTTP handler only formats the latest values,
so scrapes are fast and short-lived loads between scrapes still land in the
energy counter.

Hardware facts below come from Hardware/PowerTiger/PowerTiger.kicad_sch.
"""

import json
import os
import time
import traceback
from math import sqrt

import board
import busio
import microcontroller
import socketpool
import wifi
from watchdog import WatchDogMode

import adafruit_ads1x15.ads1115 as ADS
from adafruit_ads1x15.ads1x15 import Mode
from adafruit_ads1x15.analog_in import AnalogIn
from adafruit_httpserver import Server, Request, Response

try:
    import mdns
except ImportError:
    mdns = None


def _parse_address(value):
    if isinstance(value, int):
        return value
    text = str(value).lower()
    if text.startswith("0x"):
        text = text[2:]
    return int(text, 16)


# --- Settings (override in settings.toml) -----------------------------------
HOSTNAME = os.getenv("POWERTIGER_HOSTNAME", "powertiger")
PORT = os.getenv("POWERTIGER_PORT", 5000)
MAINS_VOLTAGE = os.getenv("POWERTIGER_MAINS_VOLTAGE", 240)
MAINS_HZ = os.getenv("POWERTIGER_MAINS_HZ", 50)
NOISE_FLOOR_AMPS = os.getenv("POWERTIGER_NOISE_FLOOR_MA", 50) / 1000
# The board has 10k I2C pull-ups and reaches the Pico over a 4-pin header (J2),
# which is too weak for reliable 400 kHz. Raise only after fitting ~2.2k pull-ups.
I2C_FREQUENCY = os.getenv("POWERTIGER_I2C_FREQUENCY", 100_000)
# Set by solder jumpers A0-A2 (all open = 0x70).
MUX_ADDRESS = _parse_address(os.getenv("POWERTIGER_MUX_ADDRESS", "0x70"))

# --- Hardware ---------------------------------------------------------------
DEVICES_FILE = "devices.json"
PAIRS = {"P0-P1": (ADS.P0, ADS.P1), "P2-P3": (ADS.P2, ADS.P3)}
# Jack -> (PCA9546A channel, ADS1115 address, input pair). Jack pin 4 is the +
# input and pin 3 the - input. U2/U4/U8/U10 have ADDR tied to GND (0x48),
# U3/U5/U9/U11 to 3.3V (0x49).
JACKS = {
    "CN1": (3, 0x48, "P2-P3"),   # U2
    "CN2": (3, 0x48, "P0-P1"),   # U2
    "CN3": (3, 0x49, "P2-P3"),   # U3
    "CN4": (3, 0x49, "P0-P1"),   # U3
    "CN5": (2, 0x48, "P2-P3"),   # U4
    "CN6": (2, 0x48, "P0-P1"),   # U4
    "CN7": (2, 0x49, "P2-P3"),   # U5
    "CN8": (2, 0x49, "P0-P1"),   # U5
    "CN9": (1, 0x48, "P2-P3"),   # U8
    "CN10": (1, 0x48, "P0-P1"),  # U8
    "CN11": (1, 0x49, "P2-P3"),  # U9
    "CN12": (1, 0x49, "P0-P1"),  # U9
    "CN13": (0, 0x48, "P2-P3"),  # U10
    "CN14": (0, 0x48, "P0-P1"),  # U10
    "CN15": (0, 0x49, "P2-P3"),  # U11
    "CN16": (0, 0x49, "P0-P1"),  # U11
}
# Each CT connects straight across an ADC input pair (no divider on the board),
# so the ADC sees 1 V RMS / 1.414 V peak at rated current. Gain 2 (+/-2.048 V)
# fits; gain 4 (+/-1.024 V) clips above ~72% of rated current.
# The CTs float (neither side is tied to GND or a bias), so the inputs' DC level
# is undefined; the differential read plus variance-based RMS make it irrelevant.
ADC_GAIN = 2
ADC_FULL_SCALE_VOLTS = 2.048
ADC_MAX_COUNT = 32767
VOLTS_PER_COUNT = ADC_FULL_SCALE_VOLTS / ADC_MAX_COUNT
ADC_RATE = 860
# Each pass samples one differential pair on every ADC for a whole number of
# mains cycles, so the RMS isn't biased by a partial cycle.
SAMPLE_CYCLES = 20
WATCHDOG_TIMEOUT = 8  # seconds; the RP2040 maximum is ~8.3 s
WIFI_CONNECT_ATTEMPTS = 5
# Passes in a row that may fail on I2C errors before the board resets.
MAX_I2C_FAILURES = 10


class ConfigError(Exception):
    """A problem in devices.json or settings.toml that a reboot won't fix."""


def load_devices(path):
    try:
        with open(path) as fh:
            entries = json.load(fh)
    except (OSError, ValueError) as err:
        raise ConfigError("cannot read {}: {}".format(path, err))

    if not isinstance(entries, list) or not entries:
        raise ConfigError("{} must be a non-empty list".format(path))

    used_jacks = {}
    for number, entry in enumerate(entries, 1):
        where = "{} entry {}".format(path, number)
        if not isinstance(entry, dict):
            raise ConfigError(where + ": must be an object")
        for key in ("jack", "room", "device", "maxamps"):
            if key not in entry:
                raise ConfigError("{}: missing '{}'".format(where, key))

        jack = str(entry["jack"]).upper()
        if jack not in JACKS:
            raise ConfigError("{}: jack must be CN1-CN16, got {!r}".format(where, entry["jack"]))
        if jack in used_jacks:
            raise ConfigError("{}: {} already used by entry {}".format(where, jack, used_jacks[jack]))
        used_jacks[jack] = number
        entry["jack"] = jack

        if entry["maxamps"] <= 0 or entry.get("cal", 1.0) <= 0:
            raise ConfigError("{}: maxamps and cal must be positive".format(where))
    return entries


def _label_value(text):
    return str(text).replace("\\", "\\\\").replace('"', '\\"')


class Sensor:
    def __init__(self, entry, analog_in):
        self.mux_channel, _, self.pair = JACKS[entry["jack"]]
        self.analog_in = analog_in
        self.amps_per_volt = entry["maxamps"] * entry.get("cal", 1.0)
        self.labels = 'room="{}",device="{}",jack="{}"'.format(
            _label_value(entry["room"]), _label_value(entry["device"]), entry["jack"]
        )
        self.amps = 0.0
        self.peak_ratio = 0.0
        self.energy_mj = 0  # integer millijoules: floats lose precision over time
        self._last_ns = None

    def update(self, total, total_sq, peak, count, now_ns):
        if count == 0:
            return
        # Variance rather than mean square, so any DC offset drops out.
        # Integer maths keeps this exact until the final sqrt.
        spread = count * total_sq - total * total
        rms_volts = sqrt(max(spread, 0)) / count * VOLTS_PER_COUNT
        amps = rms_volts * self.amps_per_volt
        self.amps = amps if amps >= NOISE_FLOOR_AMPS else 0.0
        self.peak_ratio = peak / ADC_MAX_COUNT

        # Hold this reading for the time since the previous update.
        if self._last_ns is None:
            self._last_ns = now_ns
            return
        elapsed_ms = (now_ns - self._last_ns) // 1_000_000
        self._last_ns += elapsed_ms * 1_000_000  # carry sub-ms remainder forward
        self.energy_mj += int(self.amps * MAINS_VOLTAGE * elapsed_ms)


class Mux:
    """PCA9546A I2C switch that only writes when the channel actually changes.

    The ADCs sit on the main bus object, so their reads don't go through
    adafruit_tca9548a, which writes to the switch twice on every read. Two
    ADCs share each channel, so a sweep needs 4 switch writes instead of 16.
    """

    def __init__(self, i2c, address):
        self._i2c = i2c
        self._address = address
        self._buffer = bytearray(1)
        self._channel = None
        try:
            self._write(0)  # all channels off; also checks the switch answers
        except OSError as err:
            raise RuntimeError("no PCA9546A at 0x{:02x}: {}".format(address, err))

    def _write(self, value):
        self._buffer[0] = value
        while not self._i2c.try_lock():
            pass
        try:
            self._i2c.writeto(self._address, self._buffer)
        finally:
            self._i2c.unlock()

    def select(self, channel):
        if channel != self._channel:
            self._channel = None  # unknown until the write succeeds
            self._write(1 << channel)
            self._channel = channel

    def forget(self):
        """Force the next select() to write, e.g. after a bus error."""
        self._channel = None


def setup_sensors(entries):
    i2c = busio.I2C(scl=board.GP1, sda=board.GP0, frequency=I2C_FREQUENCY)
    mux = Mux(i2c, MUX_ADDRESS)
    adcs = {}
    sensors = []
    for entry in entries:
        channel, address, pair = JACKS[entry["jack"]]
        key = (channel, address)
        if key not in adcs:
            mux.select(channel)
            try:
                ads = ADS.ADS1115(i2c, address=address, gain=ADC_GAIN)
            except ValueError as err:
                raise RuntimeError(
                    "no ADS1115 for {} (switch channel {}, address 0x{:02x}): {}".format(
                        entry["jack"], channel, address, err
                    )
                )
            ads.data_rate = ADC_RATE
            ads.mode = Mode.CONTINUOUS
            adcs[key] = ads
        positive, negative = PAIRS[pair]
        sensors.append(Sensor(entry, AnalogIn(adcs[key], positive, negative)))
    return mux, list(adcs.values()), sensors


def sample_pass(mux, sensors, window_ns):
    """Sample every sensor round-robin for window_ns and update their readings.

    All sensors in one pass must use the same pair, so no ADC switches its
    input mux mid-pass (in continuous mode a switch costs two conversions).
    Sensors should be sorted by switch channel to keep switch writes minimal.
    """
    inputs = [sensor.analog_in for sensor in sensors]
    channels = [sensor.mux_channel for sensor in sensors]
    n = len(inputs)
    totals = [0] * n
    squares = [0] * n
    peaks = [0] * n

    for i in range(n):  # absorb the settle delay before timing starts
        mux.select(channels[i])
        _ = inputs[i].value

    count = 0
    deadline = time.monotonic_ns() + window_ns
    while time.monotonic_ns() < deadline:
        for i in range(n):
            mux.select(channels[i])
            value = inputs[i].value
            totals[i] += value
            squares[i] += value * value
            if value < 0:
                value = -value
            if value > peaks[i]:
                peaks[i] = value
        count += 1

    now_ns = time.monotonic_ns()
    for i, sensor in enumerate(sensors):
        sensor.update(totals[i], squares[i], peaks[i], count, now_ns)


METRIC_FAMILIES = (
    (
        "powertiger_current_amps",
        "gauge",
        "RMS current per circuit.",
        lambda s: "{:.3f}".format(s.amps),
    ),
    (
        "powertiger_power_watts",
        "gauge",
        "Apparent power per circuit (current x configured mains voltage).",
        lambda s: "{:.1f}".format(s.amps * MAINS_VOLTAGE),
    ),
    (
        "powertiger_energy_joules_total",
        "counter",
        "Apparent energy per circuit since boot.",
        lambda s: str(s.energy_mj // 1000),
    ),
    (
        "powertiger_adc_peak_ratio",
        "gauge",
        "Largest sample in the last pass as a fraction of ADC full scale; 1.0 means clipping.",
        lambda s: "{:.3f}".format(s.peak_ratio),
    ),
)


def render_metrics(sensors, stats):
    lines = [
        "# HELP powertiger_cpu_temperature_celsius RP2040 die temperature.",
        "# TYPE powertiger_cpu_temperature_celsius gauge",
        "powertiger_cpu_temperature_celsius {:.1f}".format(
            microcontroller.cpu.temperature
        ),
        "# HELP powertiger_i2c_errors_total Sampling passes discarded after an I2C error.",
        "# TYPE powertiger_i2c_errors_total counter",
        "powertiger_i2c_errors_total {}".format(stats["i2c_errors"]),
    ]
    for name, kind, help_text, value_of in METRIC_FAMILIES:
        lines.append("# HELP {} {}".format(name, help_text))
        lines.append("# TYPE {} {}".format(name, kind))
        for sensor in sensors:
            lines.append("{}{{{}}} {}".format(name, sensor.labels, value_of(sensor)))
    lines.append("")
    return "\n".join(lines)


def connect_wifi():
    try:
        wifi.radio.hostname = HOSTNAME
    except Exception as err:  # some ports refuse while already connected
        print("Could not set hostname:", err)

    if wifi.radio.connected and wifi.radio.ipv4_address:
        return  # already up via the CIRCUITPY_WIFI_* auto-connect

    ssid = os.getenv("CIRCUITPY_WIFI_SSID")
    password = os.getenv("CIRCUITPY_WIFI_PASSWORD")
    if not ssid:
        raise ConfigError("CIRCUITPY_WIFI_SSID is not set in settings.toml")

    for attempt in range(1, WIFI_CONNECT_ATTEMPTS + 1):
        try:
            wifi.radio.connect(ssid, password)
            if wifi.radio.ipv4_address:
                return
        except ConnectionError as err:
            print("Wi-Fi attempt {} failed: {}".format(attempt, err))
        time.sleep(2 * attempt)
    raise RuntimeError("could not connect to Wi-Fi")


def start_mdns():
    if mdns is None:
        return None
    try:
        server = mdns.Server(wifi.radio)
        server.hostname = HOSTNAME
        server.advertise_service(service_type="_http", protocol="_tcp", port=PORT)
        return server
    except Exception as err:  # e.g. web workflow already owns mDNS
        print("mDNS unavailable:", err)
        return None


def main():
    try:  # a soft reload can leave the previous run's watchdog armed
        microcontroller.watchdog.deinit()
    except Exception:
        pass

    entries = load_devices(DEVICES_FILE)
    mux, adcs, sensors = setup_sensors(entries)
    groups = []
    for pair in sorted(PAIRS):
        group = [s for s in sensors if s.pair == pair]
        if group:
            group.sort(key=lambda s: s.mux_channel)
            groups.append(group)
    stats = {"i2c_errors": 0}
    window_ns = SAMPLE_CYCLES * 1_000_000_000 // MAINS_HZ

    connect_wifi()
    mdns_server = start_mdns()  # keep a reference so it isn't collected

    pool = socketpool.SocketPool(wifi.radio)
    server = Server(pool, debug=False)

    @server.route("/metrics", append_slash=True)
    def metrics_handler(request: Request):
        return Response(
            request,
            body=render_metrics(sensors, stats),
            content_type="text/plain; version=0.0.4",
        )

    address = str(wifi.radio.ipv4_address)
    server.start(address, PORT)
    print("Serving http://{}:{}/metrics ({}.local)".format(address, PORT, HOSTNAME))

    watchdog = microcontroller.watchdog
    watchdog.timeout = WATCHDOG_TIMEOUT
    watchdog.mode = WatchDogMode.RESET

    failures = 0
    while True:
        for group in groups:
            try:
                sample_pass(mux, group, window_ns)
                failures = 0
            except OSError as err:
                # The Pico reaches the board over a header and wires, so allow
                # the odd glitch; only a bus that keeps failing forces a reset.
                stats["i2c_errors"] += 1
                failures += 1
                print("I2C error ({} in a row): {}".format(failures, err))
                if failures >= MAX_I2C_FAILURES:
                    raise RuntimeError("I2C bus keeps failing")
                mux.forget()
                for ads in adcs:
                    # The ADS1115 driver records the input before writing the
                    # config; if that write failed, make it rewrite next time.
                    ads._last_pin_read = None
            watchdog.feed()
            try:
                server.poll()
            except OSError as err:  # one bad client shouldn't stop sampling
                print("HTTP error:", err)
        if not wifi.radio.connected:
            raise RuntimeError("Wi-Fi connection lost")


try:
    main()
except ConfigError:
    raise  # a reboot won't help; leave the message on the serial console
except KeyboardInterrupt:
    try:
        microcontroller.watchdog.deinit()  # don't reset while at the REPL
    except Exception:
        pass
    raise
except Exception as err:
    traceback.print_exception(err, err, err.__traceback__)
    print("Restarting in 5 seconds")
    time.sleep(5)
    microcontroller.reset()
