"""
Environment callback for Unfold Admin.
Shows development/production badge in admin.
"""
from django.conf import settings


def environment_callback(request):
    """Return environment info for admin header. Uses the parsed setting:
    reading the env var with a 'True' default showed "Development" in
    production whenever DEBUG was simply unset."""
    if settings.DEBUG:
        return ["Development", "warning"]
    return ["Production", "success"]
