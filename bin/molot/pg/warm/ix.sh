{% extends '//die/hub.sh' %}

{% block run_deps %}
bin/python
bin/git/unwrap
bin/etcd/ctl
bin/etcd/lock
bin/gorn
bin/molot
bin/molot/pg/warm/scripts
{% endblock %}
