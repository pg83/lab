{% extends '//die/hub.sh' %}

{% block run_deps %}
bin/gorn
bin/dedup
bin/python
bin/etcd/lock
bin/ix/timeout
bin/minio/patched/client
bin/job/scheduler/scripts
bin/molot/complete
bin/molot/pg/warm

bin/molot/complete/cron
bin/molot/pg/warm/cron
bin/molot/stats/cron
bin/etcd/backup/cron
bin/etcd/defrag/cron
bin/ogorod/mirror/cron
bin/repology
bin/repology/cron
bin/updater/cron
bin/updater/fixer/cron
bin/updater/merger/cron

bin/mc/gc/cron(root=/gorn/cli,hours=24)
bin/mc/gc/cron(root=/gorn/mc_gc,hours=1)
bin/mc/gc/cron(root=/gorn/backup,hours=24)
bin/mc/gc/cron(root=/gorn/hf_sync,hours=2)
bin/mc/gc/cron(root=/gorn/samogon,hours=1)
bin/mc/gc/cron(root=/gorn/ghcr_sync,hours=2)
bin/mc/gc/cron(root=/gorn/quay_sync,hours=2)
bin/mc/gc/cron(root=/gorn/modelscope_sync,hours=2)
bin/mc/gc/cron(root=/gorn/molot,hours=1)
bin/mc/gc/cron(root=/gorn/molot_complete,hours=1)
bin/mc/gc/cron(root=/gorn/molot_pg_warm,hours=24)
bin/mc/gc/cron(root=/gorn/molot_stats,hours=24)
bin/mc/gc/cron(root=/gorn/etcd_defrag,hours=24)
bin/mc/gc/cron(root=/gorn/mirror_fetch,hours=1)
bin/mc/gc/cron(root=/gorn/ogorod_mirror,hours=1)
bin/mc/gc/cron(root=/gorn/repology,hours=24)
bin/mc/gc/cron(root=/gorn/updater,hours=24)
bin/mc/gc/cron(root=/gorn/updater_fixer,hours=24)
bin/mc/gc/cron(root=/gorn/updater_merger,hours=168)
{% endblock %}
