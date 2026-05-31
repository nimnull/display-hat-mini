#!/usr/bin/env python3
"""Display HAT Mini — Slint UI driven by the HAT's physical buttons.

Run on the Pi (renders to the panel via DRM/KMS, software renderer):
    cd ~/slint-demo
    SLINT_BACKEND=linuxkms-software .venv/bin/python run.py

Buttons (Display HAT Mini, active-low with internal pull-ups):
    A (BCM5)  -> increment     B (BCM6) -> reset
We poll the GPIO lines from a Slint Timer on the event-loop thread (single
threaded — no cross-thread property writes), debouncing via simple edge detect.
"""
import datetime
import slint
from slint import Timer, TimerMode
import gpiod
from gpiod.line import Direction, Bias, Value

CHIP = "/dev/gpiochip0"
BTN_A, BTN_B = 5, 6          # Display HAT Mini button A / B

components = slint.load_file("app.slint")
win = components.MainWindow()

# Request both buttons as inputs with pull-ups (they short to GND when pressed).
req = gpiod.request_lines(
    CHIP,
    consumer="slint-demo",
    config={
        BTN_A: gpiod.LineSettings(direction=Direction.INPUT, bias=Bias.PULL_UP),
        BTN_B: gpiod.LineSettings(direction=Direction.INPUT, bias=Bias.PULL_UP),
    },
)

# "was pressed last tick" state for falling-edge detection.
was = {BTN_A: False, BTN_B: False}
count = {"n": 0}

def is_pressed(pin):
    # pull-up: idle = high (ACTIVE); pressed-to-GND = low (INACTIVE)
    return req.get_value(pin) == Value.INACTIVE

def poll():
    for pin in (BTN_A, BTN_B):
        now = is_pressed(pin)
        if now and not was[pin]:          # falling edge = a new press
            if pin == BTN_A:
                count["n"] += 1
            else:
                count["n"] = 0
            win.presses = count["n"]
        was[pin] = now

timer = Timer()
timer.start(TimerMode.Repeated, datetime.timedelta(milliseconds=25), poll)

try:
    win.run()
finally:
    req.release()
