#!/bin/sh
# Run with the two static IX binaries as arguments on a Linux build host.
set -eu
root=$(mktemp -d)
trap 'rm -rf "$root"' EXIT
mkdir -p "$root/bin" "$root/dev" "$root/proc" "$root/etc/services/restart" "$root/etc/services/server"
touch "$root/dev/null"
cp "$1" "$root/pid1"
cp "$2" "$root/bin/subreaper"
cp -L /bin/busybox "$root/bin/sh"
ln -s sh "$root/bin/sleep"

# Each exit triggers a log write. The service must still be restarted.
cat > "$root/etc/services/restart/run" <<'EOF'
#!/bin/sh
echo started >> /starts
EOF

# Simulate a long-running server whose short-lived Git child detaches work.
cat > "$root/etc/services/server/run" <<'EOF'
#!/bin/sh
exec /bin/subreaper /bin/sh /server
EOF
cat > "$root/server" <<'EOF'
/bin/sh -c '(/bin/sleep 2 && echo completed > /result) &'
exec /bin/sleep 30
EOF
chmod +x "$root"/etc/services/*/run

# A private procfs is essential. pid1 inspects and signals its own children.
status=0
timeout -s KILL 5 unshare -rmpf sh -ec '
    mount --make-rprivate /
    mount -t proc proc "$1/proc"
    mount --bind /dev/null "$1/dev/null"
    exec chroot "$1" /pid1 >/dev/full 2>&1
' sh "$root" || status=$?
case "$status" in
    124|137) ;;
    *) echo "pid1 exited early ($status)" >&2; exit 1 ;;
esac
test "$(wc -l < "$root/starts")" -ge 2
test "$(cat "$root/result")" = completed
