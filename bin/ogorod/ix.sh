{% extends '//ext/ix/pkgs/bin/ogorod/ix.sh' %}

{% block patch %}
{{super()}}
(base64 -d | patch -p1) << EOF
{% include 'receive.patch/base64' %}
EOF
base64 -d > receive_test.go << EOF
{% include 'receive_test.go/base64' %}
EOF
{% endblock %}

{% block test %}
go test -mod=vendor .
{% endblock %}
