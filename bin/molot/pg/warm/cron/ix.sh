{% extends '//die/gen.sh' %}

{% block install %}
mkdir -p ${out}/etc/cron

cat << 'EOF' > ${out}/etc/cron/900-molot-pg-warm.json
{
    "cmd": [
        "etcd_lock", "/lock/molot/pg-warm/schedule", "--",
        "dedup", "/molot/pg-warm/task/v1", "--",
        "gorn", "ignite",
        "--root", "molot_pg_warm",
        "--descr", "Warm both set/pg profiles from ix main",
        "--env", "GORN_API=$GORN_API",
        "--env", "S3_ENDPOINT=$S3_ENDPOINT",
        "--env", "S3_BUCKET=molot",
        "--env", "AWS_ACCESS_KEY_ID=$AWS_ACCESS_KEY_ID_MOLOT",
        "--env", "AWS_SECRET_ACCESS_KEY=$AWS_SECRET_ACCESS_KEY_MOLOT",
        "--env", "ETCDCTL_ENDPOINTS=$ETCDCTL_ENDPOINTS",
        "--env", "MOLOT_QUIET=1",
        "--",
        "/bin/env", "PATH=/bin",
        "etcd_lock", "/lock/molot/pg-warm/work", "--",
        "molot_pg_warm"
    ]
}
EOF
{% endblock %}
