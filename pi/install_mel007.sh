#!/bin/bash
# Makes the MEL007 display (own firmware) the KlipperScreen screen of this
# Raspberry Pi:  KlipperScreen -> Xvfb :99 (480x320) -> mel007_screen.py
# -> display, touches back as mouse clicks.
#
# Install KlipperScreen first (KIAUH or its own installer), then run this
# as the same user; the options are in usage() below. Running it again, for
# example after a git pull, renews everything it installs and keeps port,
# rotation and options, which are in /etc/default/mel007.
set -e

usage() {
    cat <<'EOF'
usage: install_mel007.sh [port] [--rotate 0|90|180|270]
       install_mel007.sh --uninstall

  port         serial port of the display: /dev/mel007 for USB (J5), which is
               the default, or /dev/serial0 for J1 on the Pi's UART
  --rotate N   turn the picture clockwise; 90 and 270 are portrait
  --uninstall  give KlipperScreen its own X server back
  -h, --help   show this text

Port and rotation stay as they are in /etc/default/mel007 if not given.
KlipperScreen is expected in ~/KlipperScreen and ~/.KlipperScreen-env. If it
is somewhere else, set KLIPPERSCREEN_DIR and KLIPPERSCREEN_VENV, and do so
every time: the script does not store them.
EOF
}

fail() {    # LINE...
    printf '%s\n' "$@" >&2
    exit 1
}

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ME="$(id -un)"
KS_DIR="${KLIPPERSCREEN_DIR:-$HOME/KlipperScreen}"
KS_ENV="${KLIPPERSCREEN_VENV:-$HOME/.KlipperScreen-env}"
ETC="${MEL007_TEST_ETC:-/etc}"      # only tests/test_install.py sets it
UNITS="$ETC/systemd/system"
DROPIN="$UNITS/KlipperScreen.service.d/mel007.conf"
RULE="$ETC/udev/rules.d/99-mel007.rules"
DEFAULTS="$ETC/default/mel007"

PORT=""
ROTATE=""
UNINSTALL=0
while [ $# -gt 0 ]; do
    case "$1" in
        -h | --help)
            usage
            exit 0
            ;;
        --uninstall) UNINSTALL=1 ;;
        --rotate)
            case "$2" in
                0 | 90 | 180 | 270) ROTATE="$2" ;;
                *) fail "--rotate needs 0, 90, 180 or 270" ;;
            esac
            shift
            ;;
        -*) fail "unknown option: $1 (see --help)" ;;
        /dev/*[[:space:]\"\'\\]*) fail "cannot use this port name: $1" ;;
        /dev/?*) PORT="$1" ;;
        *) fail "not a serial port: $1 (it has to start with /dev/, see --help)" ;;
    esac
    shift
done
case "$ROTATE" in
    90 | 270) SIZE=320x480 ;;
    *) SIZE=480x320 ;;
esac

[ "$(id -u)" != 0 ] || fail "Run this as the user of KlipperScreen, not as root;" \
    "it calls sudo where it needs it."
if [ $UNINSTALL = 1 ]; then
    sudo systemctl disable --now mel007-screen.service mel007-xvfb.service || true
    sudo rm -f "$UNITS/mel007-screen.service" "$UNITS/mel007-xvfb.service" "$DROPIN" "$RULE"
    sudo systemctl daemon-reload
    sudo udevadm control --reload-rules
    sudo systemctl restart KlipperScreen.service || true
    echo "Removed. KlipperScreen runs on its own X server again."
    exit 0
fi

if [ ! -f "$KS_DIR/screen.py" ] || [ ! -x "$KS_ENV/bin/python" ]; then
    fail "KlipperScreen not found ($KS_DIR, $KS_ENV)." \
        "Install it first (KIAUH: Install -> KlipperScreen), then run this again."
fi

echo "== packages"
sudo apt-get update
sudo apt-get install -y xvfb python3-numpy python3-serial python3-xlib xdotool

echo "== systemd units"
fill() {    # TEMPLATE TARGET
    sed -e "s|@USER@|$ME|g" -e "s|@SRC@|$SRC|g" \
        -e "s|@KS_DIR@|$KS_DIR|g" -e "s|@KS_ENV@|$KS_ENV|g" \
        "$SRC/systemd/$1" | sudo tee "$2" >/dev/null
}
fill mel007-xvfb.service "$UNITS/mel007-xvfb.service"
fill mel007-screen.service "$UNITS/mel007-screen.service"
sudo mkdir -p "$(dirname "$DROPIN")"
fill klipperscreen-mel007.conf "$DROPIN"
if [ ! -f "$DEFAULTS" ]; then
    printf '%s\n' \
        '# MEL007 display: serial port, rotation (degrees clockwise; 90 and 270' \
        '# need MEL007_SIZE=320x480) and extra options for mel007_screen.py run' \
        '# (see --help), e.g. MEL007_ARGS="--fps 15". Change the rotation with' \
        '# install_mel007.sh --rotate N, which sets both values.' \
        'MEL007_PORT=/dev/mel007' 'MEL007_ROTATE=0' 'MEL007_SIZE=480x320' 'MEL007_ARGS=' \
        | sudo tee "$DEFAULTS" >/dev/null
fi
set_default() {     # KEY VALUE: replace or append a line
    if grep -q "^$1=" "$DEFAULTS"; then
        sudo sed -i "s|^$1=.*|$1=$2|" "$DEFAULTS"
    else
        echo "$1=$2" | sudo tee -a "$DEFAULTS" >/dev/null
    fi
}
[ -n "$PORT" ] && set_default MEL007_PORT "$PORT"
if [ -n "$ROTATE" ]; then
    set_default MEL007_ROTATE "$ROTATE"
    set_default MEL007_SIZE "$SIZE"
fi
grep -q '^MEL007_ROTATE=' "$DEFAULTS" || set_default MEL007_ROTATE 0
grep -q '^MEL007_SIZE=' "$DEFAULTS" || set_default MEL007_SIZE 480x320
PORT="$(sed -n 's/^MEL007_PORT=//p' "$DEFAULTS")"

echo "== udev (USB: /dev/mel007) and serial port access"
sudo install -m 644 "$SRC/99-mel007.rules" "$RULE"
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=tty
if ! id -nG "$ME" | grep -qw dialout; then
    sudo usermod -a -G dialout "$ME"
    echo "Added $ME to group dialout: reboot once before testing."
fi

echo "== start"
sudo systemctl daemon-reload
sudo systemctl enable mel007-xvfb.service mel007-screen.service
sudo systemctl restart mel007-xvfb.service
sudo systemctl restart KlipperScreen.service mel007-screen.service

cat <<EOF

Done. Port: $PORT, rotation: $(sed -n "s/^MEL007_ROTATE=//p" "$DEFAULTS") (see /etc/default/mel007).
  Logs:         journalctl -u mel007-screen -f
  Calibrate:    sudo systemctl stop mel007-screen
                python3 $SRC/mel007_screen.py calibrate --port $PORT
                sudo systemctl start mel007-screen
  Test picture: python3 $SRC/mel007_screen.py pattern --port $PORT
  Firmware:     $SRC/mel007_flash.sh <firmware.bin>
EOF
