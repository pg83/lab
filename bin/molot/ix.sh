{% extends '//die/go/build.sh' %}

{% block go_tool %}
bin/go/lang/25
{% endblock %}

{% block go_url %}
https://github.com/pg83/molot/archive/refs/tags/45.tar.gz
{% endblock %}

{% block go_sha %}
d89c767a48234b2d2c28905d8d5fed8f2a346b06476a1e464928bc53344c9a17
{% endblock %}

{% block go_bins %}
molot
{% endblock %}
