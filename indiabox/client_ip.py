"""One place to read the client IP.

X-Forwarded-For is "client-supplied, ..., added-by-proxy". Anything left of
the entries our own proxies appended is attacker-controlled, so take the
entry TRUSTED_PROXY_COUNT from the right (1 = Railway/Render edge proxy;
set 2 if a CDN such as Cloudflare sits in front). Falls back to REMOTE_ADDR.
"""
import ipaddress

from django.conf import settings


def get_client_ip(request):
    remote = request.META.get('REMOTE_ADDR', '') or 'unknown'
    xff = request.META.get('HTTP_X_FORWARDED_FOR', '')
    hops = [h.strip() for h in xff.split(',') if h.strip()]
    count = getattr(settings, 'TRUSTED_PROXY_COUNT', 1)
    if not hops or count < 1:
        return remote
    candidate = hops[-count] if len(hops) >= count else hops[0]
    try:
        ipaddress.ip_address(candidate)
    except ValueError:
        return remote
    return candidate
