#!/usr/bin/env python3
"""Display HAT Mini — live weather widget (Open-Meteo, no API key).

Location: Bilohorodka, Kyiv Oblast, Ukraine.

Run on the Pi (software renderer -> the SPI panel via DRM/KMS):
    cd ~/slint-demo
    SLINT_BACKEND=linuxkms-software .venv/bin/python run.py

Architecture (why it's shaped this way):
  * A background daemon thread fetches the forecast every REFRESH_S seconds over
    plain stdlib urllib (no extra deps on the constrained Pi). On success it swaps
    a fresh dict into a shared slot and writes a disk cache; on failure it keeps
    the last good data and records the error.
  * A Slint Timer on the EVENT-LOOP thread polls a dirty flag and is the ONLY
    place that touches `win.*` — Slint is single-threaded, so all UI writes stay
    on the UI thread (the network thread never touches the window).
  * The disk cache means the panel shows real weather instantly on boot, before
    the first network round-trip completes, and survives WiFi carrier blips.

Buttons (Display HAT Mini, active-low + internal pull-ups):
    A (BCM5) -> refresh now     B (BCM6) -> toggle °C / °F
"""
import datetime
import glob
import json
import os
import threading
import time
import urllib.parse
import urllib.request

import slint
from slint import Timer, TimerMode, ListModel
import gpiod
from gpiod.line import Direction, Bias, Value

# ----------------------------- configuration -----------------------------
LAT, LON, TZ = 50.38969, 30.22532, "Europe/Kyiv"
PLACE, REGION = "Bilohorodka", "Kyiv Oblast"
REFRESH_S = 15 * 60                      # how often to pull a fresh forecast
HTTP_TIMEOUT = 10                        # WiFi blips must not wedge the fetch thread
HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "weather-cache.json")

API = (
    "https://api.open-meteo.com/v1/forecast"
    "?latitude={lat}&longitude={lon}"
    "&current=temperature_2m,relative_humidity_2m,apparent_temperature,"
    "is_day,weather_code,wind_speed_10m,wind_direction_10m"
    "&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"
    "&timezone={tz}&forecast_days=6&wind_speed_unit=ms"
)

# WMO weather code -> (day glyph, night glyph, short label).
# Glyphs are Weather Icons (OFL) Private-Use-Area chars; verified to render.
def _c(cp):
    return chr(int(cp, 16))

WMO = {
    0:  (_c("f00d"), _c("f02e"), "Clear"),
    1:  (_c("f00c"), _c("f081"), "Mostly clear"),
    2:  (_c("f002"), _c("f086"), "Partly cloudy"),
    3:  (_c("f013"), _c("f013"), "Overcast"),
    45: (_c("f014"), _c("f014"), "Fog"),
    48: (_c("f014"), _c("f014"), "Rime fog"),
    51: (_c("f01c"), _c("f01c"), "Drizzle"),
    53: (_c("f01c"), _c("f01c"), "Drizzle"),
    55: (_c("f01c"), _c("f01c"), "Heavy drizzle"),
    56: (_c("f0b5"), _c("f0b5"), "Icy drizzle"),
    57: (_c("f0b5"), _c("f0b5"), "Icy drizzle"),
    61: (_c("f019"), _c("f028"), "Light rain"),
    63: (_c("f019"), _c("f028"), "Rain"),
    65: (_c("f019"), _c("f028"), "Heavy rain"),
    66: (_c("f0b5"), _c("f0b5"), "Icy rain"),
    67: (_c("f0b5"), _c("f0b5"), "Icy rain"),
    71: (_c("f01b"), _c("f02a"), "Light snow"),
    73: (_c("f01b"), _c("f02a"), "Snow"),
    75: (_c("f01b"), _c("f02a"), "Heavy snow"),
    77: (_c("f076"), _c("f076"), "Snow grains"),
    80: (_c("f01a"), _c("f029"), "Showers"),
    81: (_c("f01a"), _c("f029"), "Showers"),
    82: (_c("f01a"), _c("f029"), "Heavy showers"),
    85: (_c("f01b"), _c("f02a"), "Snow showers"),
    86: (_c("f01b"), _c("f02a"), "Snow showers"),
    95: (_c("f01e"), _c("f02d"), "Thunderstorm"),
    96: (_c("f01e"), _c("f02d"), "Storm, hail"),
    99: (_c("f01e"), _c("f02d"), "Storm, hail"),
}
UNKNOWN = (_c("f07b"), _c("f07b"), "—")     # wi-na
COMPASS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]


def icon_and_label(code, is_day):
    day, night, label = WMO.get(code, UNKNOWN)
    return (day if is_day else night), label


def compass(deg):
    return COMPASS[int((deg % 360) / 45 + 0.5) % 8]


def freshness_status(age_seconds, had_error):
    """Map "how old is our last good fetch" -> the dot/label shown in the header.

    This is the resilience policy for a device on flaky WiFi: how long do we keep
    calling stale data "live" before we admit it's stale, and when do we say we're
    offline? Tunable trade-off — tighter thresholds surface problems sooner but
    flicker on every brief carrier blip; looser ones stay calm but can mask a real
    outage. Defaults: trust a fetch as "live" for two refresh cycles.
    """
    if age_seconds > REFRESH_S * 4 or (had_error and age_seconds > REFRESH_S * 2):
        return "offline"
    if age_seconds > REFRESH_S * 2:
        return "stale"
    return "live"


# --------------------------- shared state ---------------------------------
# The fetch thread writes here; the UI thread reads here. We only ever SWAP the
# whole `data` reference (never mutate it in place), so the UI thread can't read
# a half-built dict. The lock keeps the (data, ok_ts, err, dirty) tuple coherent.
_state = {"data": None, "ok_ts": 0.0, "err": None, "dirty": False}
_lock = threading.Lock()
_refresh_now = threading.Event()
_blink_now = threading.Event()      # set after each successful server fetch -> LED blink


def _publish(data, ok_ts=None, err=None):
    with _lock:
        if data is not None:
            _state["data"] = data
        if ok_ts is not None:
            _state["ok_ts"] = ok_ts
        _state["err"] = err
        _state["dirty"] = True


def fetch_once():
    url = API.format(lat=LAT, lon=LON, tz=urllib.parse.quote(TZ))
    req = urllib.request.Request(url, headers={"User-Agent": "displayhat-weather/1.0"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return json.load(resp)


def save_cache(data):
    try:
        tmp = CACHE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, CACHE)          # atomic — never leave a torn cache file
    except OSError:
        pass


def load_cache():
    try:
        with open(CACHE) as f:
            data = json.load(f)
        _publish(data, ok_ts=os.path.getmtime(CACHE))
    except (OSError, ValueError):
        pass                            # no/garbled cache -> placeholders until first fetch


def fetch_loop():
    while True:
        try:
            data = fetch_once()
            _publish(data, ok_ts=time.time(), err=None)
            save_cache(data)
            _blink_now.set()            # acknowledge a fresh server update on the RGB LED
        except Exception as e:          # network/parse/TLS — keep last good data
            with _lock:
                _state["err"] = str(e)
                _state["dirty"] = True  # so the header can flip to stale/offline
        _refresh_now.wait(timeout=REFRESH_S)
        _refresh_now.clear()


# ------------------------------- UI wiring --------------------------------
components = slint.load_file(os.path.join(HERE, "app.slint"))
win = components.MainWindow()
win.place = PLACE
win.region = REGION

_units = {"fahrenheit": False}


def _temp_str(celsius):
    if celsius is None:
        return "—"
    val = celsius * 9 / 5 + 32 if _units["fahrenheit"] else celsius
    return f"{round(val)}°"


def apply():
    """Push the latest weather into the window. Runs ONLY on the UI thread."""
    with _lock:
        data = _state["data"]
        ok_ts = _state["ok_ts"]
        err = _state["err"]
        _state["dirty"] = False

    win.unit = "°F" if _units["fahrenheit"] else "°C"

    if not data:
        win.status = "offline" if err else "…"
        return

    cur = data.get("current", {})
    daily = data.get("daily", {})
    is_day = bool(cur.get("is_day", 1))

    icon, label = icon_and_label(cur.get("weather_code", -1), is_day)
    win.current_icon = icon
    win.condition = label
    win.temp = _temp_str(cur.get("temperature_2m"))
    win.feels = _temp_str(cur.get("apparent_temperature"))
    rh = cur.get("relative_humidity_2m")
    win.humidity = f"{rh}%" if rh is not None else "—"
    ws = cur.get("wind_speed_10m")
    wd = cur.get("wind_direction_10m", 0)
    win.wind = f"{round(ws)} m/s {compass(wd)}" if ws is not None else "—"

    # Next 5 days = daily index 1..5 (index 0 is today, covered by the card above).
    times = daily.get("time", [])
    codes = daily.get("weather_code", [])
    hi = daily.get("temperature_2m_max", [])
    lo = daily.get("temperature_2m_min", [])
    rows = []
    for i in range(1, min(6, len(times))):
        dow = datetime.date.fromisoformat(times[i]).strftime("%a")
        glyph, _ = icon_and_label(codes[i] if i < len(codes) else -1, True)
        rows.append({
            "dow": dow,
            "icon": glyph,
            "hi": _temp_str(hi[i] if i < len(hi) else None),
            "lo": _temp_str(lo[i] if i < len(lo) else None),
        })
    win.forecast = ListModel(rows)

    age = time.time() - ok_ts if ok_ts else float("inf")
    win.status = freshness_status(age, err is not None)
    win.updated = (
        datetime.datetime.fromtimestamp(ok_ts).strftime("%H:%M") if ok_ts else "—"
    )


# --------------------------- backlight + RGB LED --------------------------
# Backlight is a /sys/class/backlight device (pwm-backlight = levels 0..15 once the
# overlay is switched to PWM; gpio-backlight = 0/1). Resolve it by glob so the same
# code works across either overlay config. `brightness` is group-writable (video).
def _backlight_dir():
    dirs = sorted(glob.glob("/sys/class/backlight/*"))
    return dirs[0] if dirs else None


_BL_DIR = _backlight_dir()


def _backlight_max():
    if not _BL_DIR:
        return 1
    try:
        with open(_BL_DIR + "/max_brightness") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return 1


def set_brightness(level):
    if not _BL_DIR:
        return
    try:
        with open(_BL_DIR + "/brightness", "w") as f:
            f.write(str(int(level)))
    except OSError:
        pass


# Brightness is stepped by X (up) / Y (down). The pwm-backlight ladder is the
# overlay's 16-step perceptual table, so a small index step feels evenly spaced.
# ~max/7 gives ~8 notches end-to-end; degrades to on/off when max == 1 (gpio).
_BL_MAX = _backlight_max()
BL_STEP = max(1, _BL_MAX // 7)


# Display HAT Mini RGB LED — common-anode (pin LOW = lit), so ON=INACTIVE, OFF=ACTIVE.
# Pins 17/27/22 are NOT hardware-PWM-capable, so amber (#FFBF00 = green ~75%) is made
# with a brief software-PWM burst on green while red stays full-on and blue stays off.
LED_R, LED_G, LED_B = 17, 27, 22
LED_ON, LED_OFF = Value.INACTIVE, Value.ACTIVE


def _amber_blink(req_led, duration=0.45, hz=200, green=0.75):
    period = 1.0 / hz
    g_on = period * green
    try:
        req_led.set_value(LED_R, LED_ON)        # red: full on
        req_led.set_value(LED_B, LED_OFF)       # blue: off
        end = time.monotonic() + duration
        while time.monotonic() < end:           # green: ~75% duty via software PWM
            req_led.set_value(LED_G, LED_ON)
            time.sleep(g_on)
            req_led.set_value(LED_G, LED_OFF)
            time.sleep(period - g_on)
    finally:
        for pin in (LED_R, LED_G, LED_B):
            req_led.set_value(pin, LED_OFF)     # everything off when the blink ends


def led_blink_loop(req_led):
    while True:
        _blink_now.wait()
        _blink_now.clear()
        try:
            _amber_blink(req_led)
        except Exception:
            pass


# ------------------------------- buttons + loop ---------------------------
CHIP = "/dev/gpiochip0"
BTN_A, BTN_B, BTN_X, BTN_Y = 5, 6, 16, 24


def main():
    req = gpiod.request_lines(
        CHIP,
        consumer="slint-weather",
        config={
            BTN_A: gpiod.LineSettings(direction=Direction.INPUT, bias=Bias.PULL_UP),
            BTN_B: gpiod.LineSettings(direction=Direction.INPUT, bias=Bias.PULL_UP),
            BTN_X: gpiod.LineSettings(direction=Direction.INPUT, bias=Bias.PULL_UP),
            BTN_Y: gpiod.LineSettings(direction=Direction.INPUT, bias=Bias.PULL_UP),
        },
    )
    req_led = gpiod.request_lines(
        CHIP,
        consumer="slint-weather-led",
        config={
            LED_R: gpiod.LineSettings(direction=Direction.OUTPUT, output_value=LED_OFF),
            LED_G: gpiod.LineSettings(direction=Direction.OUTPUT, output_value=LED_OFF),
            LED_B: gpiod.LineSettings(direction=Direction.OUTPUT, output_value=LED_OFF),
        },
    )
    was = {BTN_A: False, BTN_B: False, BTN_X: False, BTN_Y: False}
    # Boot lit at full brightness (the kernel briefly blanks the backlight during
    # the DRM handoff on (re)start, so force a known level rather than trusting it).
    bl = {"v": _BL_MAX}
    set_brightness(_BL_MAX)

    def pressed(pin):
        return req.get_value(pin) == Value.INACTIVE   # pull-up: pressed shorts to GND

    def tick():
        # Edge-detect the buttons.
        for pin in (BTN_A, BTN_B, BTN_X, BTN_Y):
            now = pressed(pin)
            if now and not was[pin]:
                if pin == BTN_A:
                    _refresh_now.set()                # wake the fetch thread now
                elif pin == BTN_B:
                    _units["fahrenheit"] = not _units["fahrenheit"]
                    with _lock:
                        _state["dirty"] = True        # re-render with new unit
                elif pin == BTN_X:                    # brighter
                    bl["v"] = min(_BL_MAX, bl["v"] + BL_STEP)
                    set_brightness(bl["v"])
                else:                                 # BTN_Y -> dimmer
                    bl["v"] = max(0, bl["v"] - BL_STEP)
                    set_brightness(bl["v"])
            was[pin] = now
        # Repaint only when something actually changed.
        with _lock:
            dirty = _state["dirty"]
        if dirty:
            apply()

    load_cache()                                       # instant paint from disk if present
    threading.Thread(target=fetch_loop, daemon=True).start()
    threading.Thread(target=led_blink_loop, args=(req_led,), daemon=True).start()
    apply()                                            # first frame (cache or placeholders)

    timer = Timer()
    timer.start(TimerMode.Repeated, datetime.timedelta(milliseconds=50), tick)

    try:
        win.run()
    finally:
        for pin in (LED_R, LED_G, LED_B):
            try:
                req_led.set_value(pin, LED_OFF)
            except Exception:
                pass
        req_led.release()
        req.release()


if __name__ == "__main__":
    main()
