# Display HAT Mini — modern DRM bring-up + Slint UI

Drive a **Pimoroni Display HAT Mini** (ST7789V2, 320×240 IPS) on a Raspberry Pi using
the **mainline `panel-mipi-dbi` DRM driver** — the clean, modern replacement for the old
out-of-tree `fbtft` stack — and render a modern app UI on it with **Slint (Python)**.

Verified end-to-end on a **Raspberry Pi Zero 2 W**, Debian 13 (trixie), kernel 6.18.29.

- **No `fbtft`, no staging drivers.** The panel is described in `config.txt`; its
  init sequence lives in a firmware blob (`/lib/firmware/panel.bin`) the kernel loads at boot.
- **No GPU 2D path.** The Pi's VideoCore GPU drives HDMI (`card0`); this SPI panel is `card1`,
  rendered purely on the CPU and shifted out over SPI. That single fact dictates the whole
  software stack below (it rules out OpenGL-only UI toolkits).

---

## Contents

1. [How it works](#how-it-works)
2. [Quick start](#quick-start)
3. [Repository layout — every file explained](#repository-layout--every-file-explained)
4. [The panel init sequence (`panel.txt`)](#the-panel-init-sequence-paneltxt)
5. [Hardware reference](#hardware-reference)
6. [Credits & licenses](#credits--licenses)

---

## How it works

```
config.txt overlay  ─┐
                     ├─►  kernel binds  panel-mipi-dbi  to SPI0/CE1
/lib/firmware/       ─┘        │
  panel.bin (init seq)        ▼
                       /dev/dri/card1  +  /dev/fb0   (320×240, RGB565)
                              ▲
              Slint app (software renderer, DRM master)
              run.py + app.slint  ──reads──►  HAT buttons (GPIO, libgpiod)
```

Two independent layers, each usable on its own:

| Layer | What it does | Files |
|---|---|---|
| **Panel bring-up** | Makes the display appear as a Linux framebuffer / DRM device | `panel.txt` → `panel.bin`, `config.txt.snippet`, `install-on-pi.sh`, `mipi-dbi-cmd` |
| **UI** | A modern, button-driven app drawn on the panel | `slint-demo/` |

### Three gotchas worth knowing up front

- **`write-only` is mandatory.** The HAT wires the panel's Data/Command line to **BCM9**, which
  is physically the SPI0 *MISO* pin. There is no read-back path, so the driver must never read —
  hence `dtparam=write-only`.
- **`INVON` (command `0x21`) is required.** This is a normally-black IPS panel; without display
  inversion every colour comes out as its complement.
- **The firmware filename is `panel.bin` by default.** With no custom DT `compatible=`, the driver
  requests exactly `/lib/firmware/panel.bin`. Wrong name ⇒ `dmesg` shows
  `Direct firmware load for panel.bin failed` and the driver never binds.

---

## Quick start

### A. Get the panel working

```bash
# On the Pi (builds + installs panel.bin, then prints a bring-up checklist):
bash install-on-pi.sh

# Add the overlay block to /boot/firmware/config.txt, then reboot:
cat config.txt.snippet >> /boot/firmware/config.txt
sudo reboot
```

After reboot, confirm it bound:

```bash
sudo dmesg | grep -iE 'panel|mipi|drm'      # expect: fb0: panel-mipi-dbi frame buffer device
ls /dev/fb0                                  # expect: present, 320×240×16
# the backlight stays OFF until something is drawn — force it on to test:
echo 0   | sudo tee /sys/class/backlight/*/bl_power
echo 255 | sudo tee /sys/class/backlight/*/brightness
sudo sh -c 'cat /dev/urandom > /dev/fb0'     # static fills the screen = success
```

### B. Run the Slint UI

The 13 MB Slint wheel is **not** committed (see `.gitignore`). Fetch it on any
internet-connected machine, copy it to the Pi, and install offline:

```bash
# 1) On a machine with internet — download the aarch64 wheel + the Inter fonts:
pip download slint --pre --only-binary=:all: \
  --platform manylinux_2_31_aarch64 --implementation cp --python-version 3.13 --abi abi3 \
  -d slint-demo/wheels
#   (fonts are already committed under slint-demo/fonts/)

# 2) Copy slint-demo/ to the Pi (e.g. ~/slint-demo), then on the Pi:
cd ~/slint-demo
python3 -m venv --system-site-packages .venv   # --system-site-packages → inherit system gpiod
.venv/bin/pip install --no-index --find-links wheels slint

# 3) Run it (renders to the panel; press buttons A/B):
SLINT_BACKEND=linuxkms-software .venv/bin/python run.py
```

To start it automatically at boot and have it own the panel:

```bash
sudo install -m644 slint-demo/slint-demo.service /etc/systemd/system/
sudo systemctl enable --now slint-demo.service
```

> **Why `linuxkms-software`?** This panel has no GPU acceleration, so we force Slint's
> pure-CPU software renderer. The default (FemtoVG/GL) has nothing to bind to on `card1`.

---

## Repository layout — every file explained

```
.
├── README.md                 ← this file
├── LICENSE                   ← MIT (your code)
├── .gitignore
│
├── panel.txt                 init-sequence SOURCE (human-editable)
├── panel.bin                 init sequence COMPILED to firmware (53 bytes)
├── mipi-dbi-cmd              the compiler that turns panel.txt → panel.bin
├── config.txt.snippet        the dtoverlay block for /boot/firmware/config.txt
├── install-on-pi.sh          one-shot: build + install panel.bin on the Pi
│
└── slint-demo/               the modern UI (Slint + Python)
    ├── app.slint             the UI itself (declarative; embeds Inter fonts)
    ├── run.py                Python entry point: loads app.slint, polls GPIO buttons
    ├── slint-demo.service    systemd unit to autostart the UI at boot
    ├── app-min.slint         minimal "hello panel" UI (pipeline smoke-test)
    ├── run-min.py            minimal runner for app-min.slint
    ├── fonts/
    │   ├── Inter-Regular.ttf  ┐
    │   ├── Inter-SemiBold.ttf ├ embedded UI font (imported by app.slint)
    │   ├── Inter-Bold.ttf     ┘
    │   └── OFL.txt            Inter's SIL Open Font License
    └── wheels/               (git-ignored) offline Slint wheel lives here
```

### Panel bring-up files

- **`panel.txt`** — the ST7789V2 initialisation sequence in `mipi-dbi-cmd`'s plain-text grammar
  (`command 0xXX [params…]` and `delay <ms>`). This is the *source of truth* for how the panel is
  configured; edit this, recompile, reinstall. Its full content is reproduced
  [below](#the-panel-init-sequence-paneltxt). Sourced from the
  [notro/panel-mipi-dbi wiki](https://github.com/notro/panel-mipi-dbi/wiki/Displays), which
  documents this exact board.

- **`panel.bin`** — `panel.txt` compiled to the binary firmware format the kernel loads
  (16-byte `MIPI DBI` magic header + `cmd, nparams, params…` triples). Goes to
  `/lib/firmware/panel.bin`. Rebuildable any time — it's committed only for convenience.

- **`mipi-dbi-cmd`** — Noralf Trønnes's dependency-free Python compiler/decompiler.
  `./mipi-dbi-cmd panel.bin panel.txt` builds; `./mipi-dbi-cmd panel.bin` decompiles (round-trip
  check). The output is architecture-independent data, so you can build it on any machine.

- **`config.txt.snippet`** — the `dtoverlay=mipi-dbi-spi,…` block plus all `dtparam`s
  (geometry, `dc-gpio=9`, `backlight-pwm` on GPIO13/PWM1, `write-only,cpha,cpol`, `speed=60000000`).
  Append to `/boot/firmware/config.txt`. Inline comments explain each line, the PWM-vs-on/off
  backlight choice, and the orientation knob.

- **`install-on-pi.sh`** — run *on the Pi*: prints the kernel version (regression check),
  downloads `mipi-dbi-cmd`, writes the init sequence, compiles + round-trip-verifies it, installs
  `/lib/firmware/panel.bin`, and prints the post-reboot bring-up checklist. Idempotent.

### UI files (`slint-demo/`)

- **`app.slint`** — the interface, written in Slint's declarative language: a header, a "live"
  pill, a big animated press-counter card, a cyclic meter bar, and two button keycaps. Embeds the
  Inter fonts with `import "Inter-*.ttf"` so it renders text **without** a system fontconfig.
  Animations fire only on a button press (never continuously) — important on an SPI panel, where
  every repainted frame is bytes on the wire.

- **`run.py`** — the Python host: loads `app.slint`, requests the HAT buttons via **libgpiod v2**
  (active-low + pull-up), and polls them from a Slint `Timer` on the event-loop thread (25 ms),
  updating the UI on each press. **A** increments, **B** resets.

- **`slint-demo.service`** — systemd unit that runs `run.py` as your user at boot with
  `SLINT_BACKEND=linuxkms-software`. Because it becomes DRM master on `card1`, it also keeps the
  Linux text console off the panel during normal operation. `Restart=on-failure` with a
  3-in-60 s crash-loop guard so the console reappears for debugging if it keeps failing.

- **`app-min.slint` / `run-min.py`** — the smallest possible UI (one rectangle + one label). Used
  during bring-up to prove the Slint → `linuxkms-software` → panel pipeline works *before* layering
  on fonts, animation, and GPIO. Handy if you ever need to bisect a display problem.

- **`fonts/Inter-*.ttf`** — three weights of [Inter](https://rsms.me/inter/), embedded by
  `app.slint`. **`fonts/OFL.txt`** is their license (must travel with the fonts).

- **`slint-demo/wheels/`** — *git-ignored*. The offline `slint-…-manylinux_2_31_aarch64.whl`
  goes here; see [Quick start B](#b-run-the-slint-ui) for the `pip download` command that fetches it.

---

## The panel init sequence (`panel.txt`)

This is the current content of `panel.txt` — the source that compiles to `panel.bin`. Each
`command` is a raw ST7789V2 register write; each `delay` is in milliseconds (max 255 per line,
since a delay is encoded as a single byte).

```text
# Pimoroni Display HAT Mini -- ST7789V2, 320x240 IPS
# Init sequence for the panel-mipi-dbi DRM driver.
# Source: notro/panel-mipi-dbi wiki (Displays page), proven-working entry.
# Compile with:  ./mipi-dbi-cmd panel.bin panel.txt
# Install as:    /lib/firmware/panel.bin   (default name when no custom DT compatible)

command 0x11            # SLPOUT  - exit sleep mode
delay 120               # datasheet: >120ms after sleep-out before further commands

command 0x26 0x04       # GAMSET  - select gamma curve 3
command 0x3A 0x05       # COLMOD  - pixel format = 16bpp / RGB565
delay 20

command 0x36 0xA0       # MADCTL  - memory access ctrl: MY|MV (landscape). <-- ORIENTATION KNOB
delay 10

command 0xBA 0x04       # enable gamma
command 0x21            # INVON   - display inversion ON (required for this normally-black IPS panel)
command 0x13            # NORON   - normal display mode on (partial off)
delay 10

command 0xB1 0x06 0x01 0x01   # FRMCTR1 - frame rate control (~100 Hz)
command 0x29            # DISPON  - display on
```

### Changing orientation (the `0x36` / MADCTL line)

| Value | Result |
|---|---|
| `0xA0` | landscape (MY + MV) — the shipped default |
| `0x60` | landscape, rotated 180° (MX + MV) |
| `+0x08` | add if red/blue are swapped (BGR order) — e.g. `0xA8` |

Bits: `MY=0x80` (flip rows), `MX=0x40` (flip cols), `MV=0x20` (row/col swap → keep set for 320×240).
After editing, rebuild and reinstall: `./mipi-dbi-cmd panel.bin panel.txt && sudo cp panel.bin /lib/firmware/ && sudo reboot`.

---

## Hardware reference

Pimoroni Display HAT Mini — BCM (GPIO) pin assignments:

| Function | BCM pin | Notes |
|---|---|---|
| LCD chip-select | CE1 (BCM7) | `spi0-1` in the overlay |
| LCD clock / data | SCLK 11, MOSI 10 | fixed by SPI0 |
| LCD Data/Command | **9** | normally MISO — why `write-only` is required |
| Backlight | **13** | PWM dimming via hardware PWM ch.1 (`backlight-pwm`); or on/off (`backlight-gpio`) |
| LCD reset | — | tied to board reset; no GPIO (correct to omit) |
| Buttons A / B / X / Y | 5 / 6 / 16 / 24 | active-low; enable pull-ups |
| RGB LED R / G / B | 17 / 27 / 22 | active-low |

Driver facts (as verified): panel is `/dev/fb0` (it's `card1`; HDMI/vc4 is `card0` and unused),
RGB565, backlight at `/sys/class/backlight/backlight_pwm/` (`max_brightness=15`, PWM-dimmable;
it's `backlight_gpio` with `max_brightness=1` if you use the on/off `backlight-gpio` param instead).
The overlay cleanly takes CE1 away from `spidev` (`/dev/spidev0.1` disappears; `spidev0.0` on CE0 remains).

---

## Credits & licenses

- **Your code** in this repo (the `.slint`, `.py`, scripts, configs) — **MIT**, see `LICENSE`.
- **`mipi-dbi-cmd`** — © Noralf Trønnes, **CC0** (public domain). From
  [notro/panel-mipi-dbi](https://github.com/notro/panel-mipi-dbi). The ST7789V2 init sequence is
  derived from that project's wiki.
- **Inter fonts** (`slint-demo/fonts/`) — © The Inter Project Authors, **SIL OFL 1.1**, see
  `slint-demo/fonts/OFL.txt`. <https://rsms.me/inter/>
- **Slint** (fetched at install time, not vendored) — see <https://slint.dev> for its licensing
  (GPLv3 / royalty-free / commercial options).
