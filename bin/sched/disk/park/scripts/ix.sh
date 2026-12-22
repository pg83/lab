{% extends '//die/gen.sh' %}

{% block install %}
mkdir -p ${out}/etc/sched/{{delay}}

base64 -d << EOF > ${out}/etc/sched/{{delay}}/diskpark.sh
{% include 'park.sh/base64' %}
EOF

chmod +x ${out}/etc/sched/{{delay}}/diskpark.sh
{% endblock %}
