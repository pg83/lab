{% extends '//die/hub.sh' %}

{% block run_deps %}
bin/python
bin/etcd/server
bin/etcd/ephemeral/scripts
{% endblock %}
