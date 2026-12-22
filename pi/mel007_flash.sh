#!/bin/bash
# Flashes a new display firmware from the Pi through the bootloader in the
# LDROM (USB or J1). The screen service holds the port, so it is stopped
# for the update and started again afterwards, even if the update fails.
#   ./pi/mel007_flash.sh firmware/build/mel007.bin [port]
set -e
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE="${1:?usage: mel007_flash.sh <firmware.bin> [port]}"
# shellcheck source=/dev/null  # written by install_mel007.sh, only there on the Pi
[ -f /etc/default/mel007 ] && . /etc/default/mel007
PORT="${2:-${MEL007_PORT:-/dev/mel007}}"

RUNNING=0
if systemctl is-active --quiet mel007-screen.service; then
    RUNNING=1
    sudo systemctl stop mel007-screen.service
fi
trap '[ $RUNNING = 1 ] && sudo systemctl start mel007-screen.service' EXIT

python3 "$SRC/../tools/mel007_host.py" "$PORT" flash "$IMAGE"
# over USB the port vanishes while the display restarts; wait for it
for _ in $(seq 20); do [ -e "$PORT" ] && break; sleep 0.5; done
python3 "$SRC/../tools/mel007_host.py" "$PORT" ping
