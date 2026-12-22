#!/bin/bash
# Flashes a new display firmware from the Pi through the bootloader in the
# LDROM (USB or J1). The screen service holds the port, so it is stopped
# for the update and started again afterwards, however the update ends.
#   ./pi/mel007_flash.sh mel007.bin [port]
# Without a port it takes the one in /etc/default/mel007.
set -e
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULTS="${MEL007_TEST_ETC:-/etc}/default/mel007"  # see install_mel007.sh
UNIT=mel007-screen.service
USAGE="usage: mel007_flash.sh <firmware.bin> [port]"

case "$1" in
    -h | --help) echo "$USAGE"; exit 0 ;;
    "" | -*) echo "$USAGE" >&2; exit 2 ;;
esac
case "$2" in
    "" | /dev/?*) ;;
    *) echo "$USAGE" >&2; exit 2 ;;
esac
IMAGE="$1"
[ -f "$IMAGE" ] || { echo "$IMAGE: no such file" >&2; exit 1; }
# Read, not sourced: MEL007_ARGS=--fps 15 is fine for systemd, but a shell
# would run "15". Like systemd it ignores blanks around name and value.
PORT="${2:-$(sed -n 's/^[[:space:]]*MEL007_PORT[[:space:]]*=//p' "$DEFAULTS" 2>/dev/null \
    | tail -n 1 | tr -d "\"'[:space:]")}"
PORT="${PORT:-/dev/mel007}"

# Two updates at once would mix their blocks. The lock is on this script
# itself and ends with it. It waits 2 s because after an update systemd
# holds the lock for a moment, see below.
exec 9<"$SRC/mel007_flash.sh"
flock -w 2 9 || { echo "another mel007_flash.sh is running" >&2; exit 1; }

# "activating": waits for its next automatic restart, which would take the
# port in the middle of the update
case "$(systemctl is-active "$UNIT" || true)" in
    active | activating | deactivating | reloading)
        # systemd gets the order to start the service again before it stops:
        # it waits for the lock, so it does that however this script ends.
        # The script itself could not after its terminal was closed, because
        # sudo has nowhere to ask for the password then.
        sudo systemd-run --quiet --collect --working-directory="$SRC" \
            flock mel007_flash.sh systemctl start "$UNIT"
        sudo systemctl stop "$UNIT"
        ;;
esac

python3 "$SRC/../tools/mel007_host.py" "$PORT" flash "$IMAGE"
# over USB the port vanishes while the display restarts; wait for it
for _ in $(seq 20); do [ -e "$PORT" ] && break; sleep 0.5; done
python3 "$SRC/../tools/mel007_host.py" "$PORT" ping
