#!/bin/bash
# Makes the MEL007 display (own firmware) the KlipperScreen screen of this
# Raspberry Pi:  KlipperScreen -> Xvfb :99 (480x320) -> mel007_screen.py
# -> display, touches back as mouse clicks.
#
# Install KlipperScreen first (KIAUH or its own installer), then run this
# as the same user; the options are in usage() below. Running it again, for
# example after a git pull, renews everything it installs and keeps port,
# rotation and options, which are in /etc/default/mel007.
set -eo pipefail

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
PACKAGES=(xvfb python3-numpy python3-serial python3-xlib xdotool)

uninstall() {
    # Whatever is missing already must not keep the rest from going, so
    # nothing here relies on the units still being there.
    sudo systemctl stop mel007-screen.service mel007-xvfb.service 2>/dev/null || true
    for unit in mel007-screen.service mel007-xvfb.service; do
        sudo rm -f "$UNITS/$unit" "$UNITS/multi-user.target.wants/$unit"
    done
    sudo rm -f "$DROPIN" "$RULE"
    # the folder may hold drop-ins of others
    sudo rmdir "$(dirname "$DROPIN")" 2>/dev/null || true
    sudo systemctl daemon-reload
    sudo systemctl reset-failed mel007-screen.service mel007-xvfb.service 2>/dev/null || true
    # takes /dev/mel007 away; if it fails, unplugging the display does it
    sudo udevadm control --reload-rules || true
    sudo udevadm trigger --subsystem-match=tty || true
    if sudo systemctl restart KlipperScreen.service; then
        echo "Removed. KlipperScreen runs on its own X server again."
    else
        echo "Removed, but KlipperScreen.service did not start."
    fi
    cat <<EOF

Still there, because other programs may need it or you may come back:
  Settings:     sudo rm /etc/default/mel007
  Calibration:  rm -r ~/.config/mel007
  Packages:     sudo apt-get remove ${PACKAGES[*]}
                (look at what apt would remove with them)
  Group:        sudo gpasswd -d $ME dialout
                (not if Klipper runs as $ME: it needs the printer's port)
  Moonraker:    if you added them, the section [update_manager mel007-screen]
                in moonraker.conf and the line mel007-screen in moonraker.asvc
  Klipper:      if you added it, the line [include mel007_macros.cfg] in
                printer.cfg, then rm ~/printer_data/config/mel007_macros.cfg
                (in this order, and before you delete this folder: Klipper
                does not start if the file is missing)
EOF
}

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
# set -e ends the script at the first error; say what that leaves behind
LEFT=""
trap '[ $? = 0 ] || [ -z "$LEFT" ] || printf "\n%s\n" "Not finished. $LEFT" >&2' EXIT
if [ $UNINSTALL = 1 ]; then
    sudo true       # ask for the password before the first step
    LEFT="KlipperScreen may be stopped. Run this again."
    uninstall
    exit 0
fi

if [ ! -f "$KS_DIR/screen.py" ] || [ ! -x "$KS_ENV/bin/python" ]; then
    fail "KlipperScreen not found ($KS_DIR, $KS_ENV)." \
        "Install it first (KIAUH: Install -> KlipperScreen), then run this again."
fi
case "$(systemctl show -p LoadState --value KlipperScreen.service)" in
    "" | not-found | masked)
        fail "There is no KlipperScreen.service that could be started." \
            "Install KlipperScreen as a service, then run this again."
        ;;
esac
# systemd wants absolute paths
KS_DIR="$(cd "$KS_DIR" && pwd)"
KS_ENV="$(cd "$KS_ENV" && pwd)"
case "$KS_ENV" in
    *[\"\'\\\$]*)
        fail "systemd cannot start KlipperScreen's Python from a path with quotes," \
            "backslashes or dollar signs: $KS_ENV"
        ;;
esac

sudo true
LEFT="At most packages were installed, KlipperScreen runs as before. Run this again."

echo "== packages"
MISSING=()
for p in "${PACKAGES[@]}"; do
    [ "$(dpkg-query -W -f '${db:Status-Status}' "$p" 2>/dev/null)" = installed ] || MISSING+=("$p")
done
if [ ${#MISSING[@]} -gt 0 ]; then
    # update also fails for one broken source among many: install decides
    sudo apt-get update || true
    sudo apt-get install -y "${MISSING[@]}"
fi

LEFT="Run this again when the cause is fixed, or undo everything with --uninstall."
echo "== systemd units"
# The paths are in double quotes in the units: systemd undoes \\ and \" in
# there, takes a single % for a specifier and ${...} for a variable.
# \ & | are special to sed.
quote() {
    printf '%s' "$1" | sed -e 's/[\\"]/\\&/g' -e 's/%/%%/g' -e 's/\$/$$/g' -e 's/[\\&|]/\\&/g'
}
fill() {    # TEMPLATE TARGET
    sed -e "s|@USER@|$ME|g" -e "s|@SRC@|$(quote "$SRC")|g" \
        -e "s|@KS_DIR@|$(quote "$KS_DIR")|g" -e "s|@KS_ENV@|$(quote "$KS_ENV")|g" \
        "$SRC/systemd/$1" | sudo tee "$2" >/dev/null
    sudo chmod 644 "$2"     # for everybody to read, whatever the umask is
}
fill mel007-xvfb.service "$UNITS/mel007-xvfb.service"
fill mel007-screen.service "$UNITS/mel007-screen.service"
if [ ! -f "$DEFAULTS" ]; then
    printf '%s\n' \
        '# MEL007 display: serial port, rotation (degrees clockwise; 90 and 270' \
        '# need MEL007_SIZE=320x480) and extra options for mel007_screen.py run' \
        '# (see --help), e.g. MEL007_ARGS="--fps 15". Change the rotation with' \
        '# install_mel007.sh --rotate N, which sets both values.' \
        'MEL007_PORT=/dev/mel007' 'MEL007_ROTATE=0' 'MEL007_SIZE=480x320' 'MEL007_ARGS=' \
        | sudo tee "$DEFAULTS" >/dev/null
fi
sudo chmod a+r "$DEFAULTS"
key() {     # KEY: pattern for its lines; systemd ignores blanks around it
    printf '^[[:space:]]*%s[[:space:]]*=' "$1"
}
set_default() {     # KEY VALUE: replace or append a line
    if grep -q "$(key "$1")" "$DEFAULTS"; then
        sudo sed -i "s|$(key "$1").*|$1=$(printf '%s' "$2" | sed 's/[&|]/\\&/g')|" "$DEFAULTS"
    else
        # the empty line: the last one may lack its line end
        printf '\n%s\n' "$1=$2" | sudo tee -a "$DEFAULTS" >/dev/null
    fi
}
[ -n "$PORT" ] && set_default MEL007_PORT "$PORT"
if [ -n "$ROTATE" ]; then
    set_default MEL007_ROTATE "$ROTATE"
    set_default MEL007_SIZE "$SIZE"
fi
grep -q "$(key MEL007_PORT)" "$DEFAULTS" || set_default MEL007_PORT /dev/mel007
grep -q "$(key MEL007_ROTATE)" "$DEFAULTS" || set_default MEL007_ROTATE 0
grep -q "$(key MEL007_SIZE)" "$DEFAULTS" || set_default MEL007_SIZE 480x320
get_default() {     # KEY; the last one counts, as for systemd
    sed -n "s/$(key "$1")//p" "$DEFAULTS" | tail -n 1 | tr -d "\"'[:space:]"
}

echo "== udev (USB: /dev/mel007) and serial port access"
sudo install -m 644 "$SRC/99-mel007.rules" "$RULE"
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=tty
id -nG "$ME" | grep -qw dialout || sudo usermod -a -G dialout "$ME"

echo "== start"
# The drop-in comes last: up to here KlipperScreen is as it was.
sudo mkdir -p -m 755 "$(dirname "$DROPIN")"
fill klipperscreen-mel007.conf "$DROPIN"
sudo systemctl daemon-reload
sudo systemctl enable mel007-xvfb.service mel007-screen.service
sudo systemctl restart mel007-xvfb.service KlipperScreen.service mel007-screen.service

PORT="$(get_default MEL007_PORT)"
HERE="$(printf '%q' "$SRC")"
cat <<EOF

Done. Port: $PORT, rotation: $(get_default MEL007_ROTATE) (see /etc/default/mel007).
  Logs:         journalctl -u mel007-screen -f
  Firmware:     $HERE/mel007_flash.sh <firmware.bin>
  These need the port for themselves, so stop the service around them:
                sudo systemctl stop mel007-screen
  Calibrate:    python3 $HERE/mel007_screen.py calibrate --port $PORT
  Test picture: python3 $HERE/mel007_screen.py pattern --port $PORT
                sudo systemctl start mel007-screen
EOF
# without a name id shows the groups of this login, not those of the user
if ! id -nG | grep -qw dialout; then
    cat <<EOF

$ME is new in the group dialout. The service can use the port already; the
commands above get "permission denied" until you reboot (or log out
everywhere and in again).
EOF
fi
