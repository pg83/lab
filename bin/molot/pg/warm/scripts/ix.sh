{% extends '//die/gen.sh' %}

{% block install %}
mkdir -p ${out}/bin
base64 -d << EOF > ${out}/bin/molot_pg_warm
{% include 'molot_pg_warm.py/base64' %}
EOF
chmod +x ${out}/bin/molot_pg_warm
{% endblock %}
