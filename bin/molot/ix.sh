{% extends '//die/go/build.sh' %}

{% block go_tool %}
bin/go/lang/25
{% endblock %}

{% block go_url %}
https://github.com/pg83/molot/archive/refs/tags/46.tar.gz
{% endblock %}

{% block go_sha %}
0d665be00a9bea29428cffcb4b93d51dde3c158db409dacedeb74b403a16ec12
{% endblock %}

{% block go_bins %}
molot
{% endblock %}
