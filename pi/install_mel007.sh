#!/bin/bash
# Makes the MEL007 display (own firmware) the KlipperScreen screen of this
# Raspberry Pi:  KlipperScreen -> Xvfb :99 (480x320) -> mel007_screen.py
# -> display, touches back as mouse clicks.
#
# Install KlipperScreen first (KIAUH or its own installer), then:
#   ./pi/install_mel007.sh                 USB (J5), /dev/mel007
#   ./pi/install_mel007.sh /dev/serial0    J1 on the Pi's UART
#   ./pi/install_mel007.sh --uninstall
set -e

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KS_DIR="${KLIPPERSCREEN_DIR:-$HOME/KlipperScreen}"
KS_ENV="${KLIPPERSCREEN_VENV:-$HOME/.KlipperScreen-env}"
UNITS=/etc/systemd/system
DROPIN="$UNITS/KlipperScreen.service.d/mel007.conf"

if [ "$1" = "--uninstall" ]; then
    sudo systemctl disable --now mel007-screen.service mel007-xvfb.service || true
    sudo rm -f "$UNITS/mel007-screen.service" "$UNITS/mel007-xvfb.service" \
        "$DROPIN" /etc/udev/rules.d/99-mel007.rules
    sudo systemctl daemon-reload
    sudo udevadm control --reload-rules
    sudo systemctl restart KlipperScreen.service || true
    echo "Removed. KlipperScreen runs on its own X server again."
    exit 0
fi
PORT="${1:-/dev/mel007}"

if [ ! -f "$KS_DIR/screen.py" ] || [ ! -x "$KS_ENV/bin/python" ]; then
    echo "KlipperScreen not found ($KS_DIR, $KS_ENV)." >&2
    echo "Install it first (KIAUH: Install -> KlipperScreen), then run this again." >&2
    exit 1
fi

echo "== packages"
sudo apt-get update
sudo apt-get install -y xvfb python3-numpy python3-serial python3-xlib xdotool

echo "== systemd units"
fill() {
    sed -e "s|@USER@|$USER|g" -e "s|@SRC@|$SRC|g" \
        -e "s|@KS_DIR@|$KS_DIR|g" -e "s|@KS_ENV@|$KS_ENV|g" "$1"
}
fill "$SRC/systemd/mel007-xvfb.service" | sudo tee "$UNITS/mel007-xvfb.service" >/dev/null
fill "$SRC/systemd/mel007-screen.service" | sudo tee "$UNITS/mel007-screen.service" >/dev/null
sudo mkdir -p "$(dirname "$DROPIN")"
fill "$SRC/systemd/klipperscreen-mel007.conf" | sudo tee "$DROPIN" >/dev/null
if [ ! -f /etc/default/mel007 ]; then
    printf '# Serial port of the MEL007 display and extra options for\n# mel007_screen.py run (see --help), e.g. MEL007_ARGS="--fps 15"\nMEL007_PORT=%s\nMEL007_ARGS=\n' \
        "$PORT" | sudo tee /etc/default/mel007 >/dev/null
else
    sudo sed -i "s|^MEL007_PORT=.*|MEL007_PORT=$PORT|" /etc/default/mel007
fi

echo "== udev (USB: /dev/mel007) and serial port access"
sudo install -m 644 "$SRC/99-mel007.rules" /etc/udev/rules.d/99-mel007.rules
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=tty
if ! id -nG "$USER" | grep -qw dialout; then
    sudo usermod -a -G dialout "$USER"
    echo "Added $USER to group dialout: reboot once before testing."
fi

echo "== start"
sudo systemctl daemon-reload
sudo systemctl enable mel007-xvfb.service mel007-screen.service
sudo systemctl restart mel007-xvfb.service
sudo systemctl restart KlipperScreen.service mel007-screen.service

cat <<EOF

Done. Port: $PORT (change in /etc/default/mel007).
  Logs:         journalctl -u mel007-screen -f
  Calibrate:    sudo systemctl stop mel007-screen
                python3 $SRC/mel007_screen.py calibrate --port $PORT
                sudo systemctl start mel007-screen
  Test picture: python3 $SRC/mel007_screen.py pattern --port $PORT
  Firmware:     $SRC/mel007_flash.sh <firmware.bin>
EOF
