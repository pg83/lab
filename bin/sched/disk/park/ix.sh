{% extends '//die/hub.sh' %}

{% block run_deps %}
bin/sched(delay={{delay}})
bin/sched/disk/park/scripts(delay={{delay}})
bin/add/prefix
bin/smart/mon/tools
{% endblock %}
