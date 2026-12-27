{% extends '//ext/ix/pkgs/bin/ix/init/pid1/ix.sh' %}

{# Materialize the pinned inline source before the patch step. #}
{% block sources %}{% endblock %}

{% block unpack %}
{{super()}}
base64 -d > m.cpp << EOF
{% include '//ext/ix/pkgs/bin/ix/init/pid1/m.cpp/base64' %}
EOF
{% endblock %}

{% block patch %}
(base64 -d | patch -p1) << EOF
{% include 'logging.patch/base64' %}
EOF
{% endblock %}
