{% extends '//die/go/build.sh' %}

{% block go_tool %}
bin/go/lang/25
{% endblock %}

{% block go_url %}
https://github.com/pg83/gorn/archive/refs/tags/40.tar.gz
{% endblock %}

{% block go_sha %}
b63d03ab556bbc0c6067691e315e8960f7b8872334e55cecfc03fc86a6bbc6b2
{% endblock %}

{% block go_bins %}
gorn
{% endblock %}
