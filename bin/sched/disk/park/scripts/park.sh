#!/bin/sh
# ST4000LM024 is a laptop disk: at the APM level it wakes up with, 128, it
# parks the heads whenever the s3 cell leaves it alone for a moment, once a
# minute around the clock. Level 254 keeps them out. Asked on every tick and
# not once at boot: a disk plugged in on the go is back at 128.
exec timeout -s KILL 120s /bin/sh -c '
for disk in /dev/sd?; do
    info=$(timeout 15 smartctl -i -g apm $disk)

    case "$info" in
        *ST4000LM024*"APM level is:     254 "*) ;;
        *ST4000LM024*) echo "$disk"; timeout 15 smartctl -s apm,254 $disk | grep APM ;;
    esac
done
' | add_prefix 'diskpark '
