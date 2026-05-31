#!/usr/bin/env python3
"""Rung-3 minimal runner: load the smallest possible UI and show it.
Run wrapped in `timeout` so it self-terminates for an SSH-friendly test:
    timeout 6 env SLINT_BACKEND=linuxkms-software .venv/bin/python run-min.py
"""
import slint

print("slint version:", getattr(slint, "__version__", "?"), flush=True)
components = slint.load_file("app-min.slint")
win = components.MainWindow()
win.show()
win.run()
