#!/usr/bin/env bash
# Build + install panel.bin for the Pimoroni Display HAT Mini, then run a
# bring-up checklist. Run this ON the Pi (not the Mac). Re-runnable & idempotent.
#   scp install-on-pi.sh pi@<pi-ip>:  &&  ssh pi@<pi-ip> 'bash install-on-pi.sh'
set -euo pipefail

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
cd "$WORK"

echo "== 1. Kernel version (regression check) =="
uname -r
echo "   ^ mipi-dbi-spi had a known regression around 6.12.21; if you're on a"
echo "     6.12.x kernel and the panel won't probe, 'sudo apt full-upgrade' or"
echo "     'sudo rpi-update' to a fixed build before suspecting the firmware."
echo

echo "== 2. Fetch the official mipi-dbi-cmd compiler =="
curl -fsSL -o mipi-dbi-cmd \
  https://raw.githubusercontent.com/notro/panel-mipi-dbi/main/mipi-dbi-cmd
chmod +x mipi-dbi-cmd

echo "== 3. Write the ST7789V2 init sequence (Display HAT Mini, proven) =="
cat > panel.txt <<'EOF'
command 0x11            # SLPOUT  - exit sleep mode
delay 120
command 0x26 0x04       # GAMSET  - gamma curve 3
command 0x3A 0x05       # COLMOD  - 16bpp / RGB565
delay 20
command 0x36 0xA0       # MADCTL  - MY|MV landscape  <-- orientation knob (see notes)
delay 10
command 0xBA 0x04       # enable gamma
command 0x21            # INVON   - inversion ON (required for this IPS panel)
command 0x13            # NORON   - normal display mode
delay 10
command 0xB1 0x06 0x01 0x01   # FRMCTR1 ~100 Hz
command 0x29            # DISPON  - display on
EOF

echo "== 4. Compile -> panel.bin and verify round-trip =="
./mipi-dbi-cmd panel.bin panel.txt
echo "   built $(wc -c < panel.bin) bytes; decompiles to:"
./mipi-dbi-cmd panel.bin | sed 's/^/     /'

echo "== 5. Install to /lib/firmware/panel.bin =="
sudo install -m 0644 panel.bin /lib/firmware/panel.bin
ls -l /lib/firmware/panel.bin
echo
echo ">> panel.bin installed. Add the lines from config.txt.snippet to"
echo ">> /boot/firmware/config.txt, then reboot. After reboot, run the checks below."
echo
echo "== Post-reboot bring-up checklist (run these AFTER rebooting) =="
cat <<'EOF'
  # a) Did the driver probe and find the firmware? (ground truth)
  sudo dmesg | grep -iE 'panel|mipi|drm|firmware|spi' | tail -30
  #    GOOD: a registered DRM panel / fb.  BAD: "Direct firmware load for
  #    panel.bin failed" -> wrong filename or wrong path.

  # b) Which framebuffer is the 320x240 SPI panel?
  for fb in /dev/fb*; do echo -n "$fb  "; fbset -fb "$fb" 2>/dev/null | sed -n 's/.*geometry/geometry/p'; done

  # c) The backlight stays OFF until pixels are drawn -- force it on to test:
  echo 0   | sudo tee /sys/class/backlight/*/bl_power   >/dev/null
  echo 255 | sudo tee /sys/class/backlight/*/brightness >/dev/null

  # d) Splash noise to PROVE rendering (replace fbN with the 320x240 one from b):
  sudo sh -c 'cat /dev/urandom > /dev/fbN'   # screen fills with static = success
EOF
