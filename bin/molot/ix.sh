{% extends '//die/go/build.sh' %}

{% block go_tool %}
bin/go/lang/25
{% endblock %}

{% block go_url %}
https://github.com/pg83/molot/archive/refs/tags/45.tar.gz
{% endblock %}

{% block go_sha %}
32e94c60fc88fd85392fa210e08cef68b914183004425c7547949ccca85e7421
{% endblock %}

{% block go_bins %}
molot
{% endblock %}
