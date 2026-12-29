{% extends '//die/gen.sh' %}

{% block install %}
mkdir -p ${out}/etc/sched/{{delay}}

cat << 'EOF' > ${out}/etc/sched/{{delay}}/{{etcd_name}}-snapshot.sh
#!/bin/sh
# The member of {{etcd_name}} on this host, zstd'ed, as one file on its own
# partition {{etcd_part}} next to the data. The partition is mounted in a
# namespace of its own, as {{etcd_name}} mounts it in its.
set -eu

for disk in /dev/sd?; do
    n=$(sgdisk -p ${disk} 2>/dev/null | awk '$NF == "{{etcd_part}}" {print $1}')

    if [ -n "${n}" ]; then
        dev=${disk}${n}
    fi
done

exec timeout -s KILL 600s unshare -m sh -eu -s -- "$dev" <<'SAVE'
umask 077
dst=/var/mnt/{{etcd_name}}
work=/var/mnt/{{etcd_name}}-snapshot
mkdir -p "$dst" "$work"
mount -t xfs "$1" "$dst"

# Keep both files off the WAL disk. The private mount disappears even on SIGKILL.
mount -t tmpfs -o mode=0700 tmpfs "$work"
cd "$work"
ETCDCTL_ENDPOINTS=http://127.0.0.1:{{etcd_port}} nice -n 19 etcdctl snapshot save snapshot.db > /dev/null
nice -n 19 zstd -q -T0 --rm snapshot.db -o snapshot.db.zst

# Publish on XFS with one rename. Only sync the archive and its directory.
cd "$dst"
tmp=$(mktemp ./snapshot.db.zst.tmp.XXXXXX)
trap 'rm -f "$tmp"' EXIT
cp "$work/snapshot.db.zst" "$tmp"
sync "$tmp"
mv -f "$tmp" snapshot.db.zst
sync .
SAVE
EOF

chmod +x ${out}/etc/sched/{{delay}}/{{etcd_name}}-snapshot.sh
{% endblock %}
