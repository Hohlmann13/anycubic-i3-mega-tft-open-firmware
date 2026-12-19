#!/bin/bash
# Makes the MEL007 display (own firmware) the KlipperScreen screen of this
# Raspberry Pi:  KlipperScreen -> Xvfb :99 (480x320) -> mel007_screen.py
# -> display, touches back as mouse clicks.
#
# Install KlipperScreen first (KIAUH or its own installer), then:
#   ./pi/install_mel007.sh                 USB (J5), /dev/mel007
#   ./pi/install_mel007.sh /dev/serial0    J1 on the Pi's UART
#   ./pi/install_mel007.sh --rotate 90     portrait (also 270; 0 or 180:
#                                          landscape), keeps the port
#   ./pi/install_mel007.sh --uninstall
# Port and rotation are kept in /etc/default/mel007.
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
PORT=""
ROTATE=""
while [ $# -gt 0 ]; do
    case "$1" in
        --rotate)
            ROTATE="$2"
            shift 2 || { echo "--rotate needs 0, 90, 180 or 270" >&2; exit 1; }
            ;;
        *)
            PORT="$1"
            shift
            ;;
    esac
done
case "$ROTATE" in
    "" | 0 | 180) SIZE=480x320 ;;
    90 | 270) SIZE=320x480 ;;
    *) echo "--rotate needs 0, 90, 180 or 270" >&2; exit 1 ;;
esac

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
    printf '%s\n' \
        '# MEL007 display: serial port, rotation (degrees clockwise; 90 and 270' \
        '# need MEL007_SIZE=320x480) and extra options for mel007_screen.py run' \
        '# (see --help), e.g. MEL007_ARGS="--fps 15". Change the rotation with' \
        '# install_mel007.sh --rotate N, which sets both values.' \
        "MEL007_PORT=${PORT:-/dev/mel007}" 'MEL007_ROTATE=0' 'MEL007_SIZE=480x320' 'MEL007_ARGS=' \
        | sudo tee /etc/default/mel007 >/dev/null
fi
set_default() {     # KEY VALUE: replace or append a line
    if grep -q "^$1=" /etc/default/mel007; then
        sudo sed -i "s|^$1=.*|$1=$2|" /etc/default/mel007
    else
        echo "$1=$2" | sudo tee -a /etc/default/mel007 >/dev/null
    fi
}
[ -n "$PORT" ] && set_default MEL007_PORT "$PORT"
if [ -n "$ROTATE" ]; then
    set_default MEL007_ROTATE "$ROTATE"
    set_default MEL007_SIZE "$SIZE"
fi
grep -q '^MEL007_ROTATE=' /etc/default/mel007 || set_default MEL007_ROTATE 0
grep -q '^MEL007_SIZE=' /etc/default/mel007 || set_default MEL007_SIZE 480x320
PORT="$(sed -n 's/^MEL007_PORT=//p' /etc/default/mel007)"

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

Done. Port: $PORT, rotation: $(sed -n "s/^MEL007_ROTATE=//p" /etc/default/mel007) (see /etc/default/mel007).
  Logs:         journalctl -u mel007-screen -f
  Calibrate:    sudo systemctl stop mel007-screen
                python3 $SRC/mel007_screen.py calibrate --port $PORT
                sudo systemctl start mel007-screen
  Test picture: python3 $SRC/mel007_screen.py pattern --port $PORT
  Firmware:     $SRC/mel007_flash.sh <firmware.bin>
EOF
