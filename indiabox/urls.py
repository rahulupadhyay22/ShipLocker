import logging

from django.contrib import admin
from django.db import connection
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from django.http import JsonResponse, HttpResponse
from django.views.decorators.cache import cache_page
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from two_factor.views import QRGeneratorView

logger = logging.getLogger(__name__)

import indiabox.admin_site  # noqa: F401 — applies the OTP-required admin.site patch
from indiabox.admin_site import (
    UnfoldBackupTokensView, UnfoldDisableView, UnfoldLoginView,
    UnfoldProfileView, UnfoldSetupCompleteView, UnfoldSetupView,
)

# two_factor's own views don't route through admin.site, so they miss the
# Unfold theme context (colors, branding) their templates rely on — see
# UnfoldContextMixin and templates/two_factor/_base.html.
tf_urls = (
    [
        path('account/login/', UnfoldLoginView.as_view(), name='login'),
        path('account/two_factor/setup/', UnfoldSetupView.as_view(), name='setup'),
        path('account/two_factor/qrcode/', QRGeneratorView.as_view(), name='qr'),
        path('account/two_factor/setup/complete/', UnfoldSetupCompleteView.as_view(), name='setup_complete'),
        path('account/two_factor/backup/tokens/', UnfoldBackupTokensView.as_view(), name='backup_tokens'),
        path('account/two_factor/', UnfoldProfileView.as_view(), name='profile'),
        path('account/two_factor/disable/', UnfoldDisableView.as_view(), name='disable'),
    ],
    'two_factor',
)


@csrf_exempt
@require_POST
def csp_report(request):
    """Browsers POST CSP violation reports here (report-uri). Logged to the
    'security' logger: read these on staging before setting CSP_ENFORCE."""
    import json
    import logging
    try:
        body = json.loads(request.body[:20000] or b'{}')
        report = body.get('csp-report', body) if isinstance(body, dict) else {}
    except ValueError:
        report = {}
    if isinstance(report, dict) and report:
        logging.getLogger('security').warning(
            'CSP violation: directive=%s blocked=%s page=%s source=%s line=%s',
            str(report.get('violated-directive') or report.get('effective-directive'))[:100],
            str(report.get('blocked-uri'))[:200], str(report.get('document-uri'))[:200],
            str(report.get('source-file'))[:200], report.get('line-number'),
        )
    return HttpResponse(status=204)


def health_check(request):
    """Health check endpoint for load balancer / uptime monitoring."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
    except Exception:
        # Public, unauthenticated endpoint (load balancer probe) -- log the
        # real error server-side, but never return raw exception details
        # (connection strings, hostnames, etc.) to an anonymous caller.
        logger.exception("Health check database probe failed")
        return JsonResponse({"status": "error", "database": "unavailable"}, status=503)
    return JsonResponse({"status": "ok"})


@cache_page(86400)  # Cache for 24 hours
def robots_txt(request):
    """Serve robots.txt from static files."""
    lines = [
        "User-agent: *",
        "Allow: /",
        "Disallow: /accounts/",
        "Disallow: /locker/",
        "Disallow: /shipments/",
        "Disallow: /kyc/",
        "Disallow: /payments/",
        "Disallow: /personal-shop/",
        # Not the admin path: robots.txt is public, listing it advertises it.
        "",
    ]
    return HttpResponse("\n".join(lines), content_type="text/plain")


urlpatterns = [
    path('health/', health_check, name='health_check'),
    path('csp-report/', csp_report, name='csp_report'),
    path('robots.txt', robots_txt, name='robots_txt'),
    path('manage-rb-panel/', include(tf_urls)),  # 2FA setup/login for admin staff
    path('manage-rb-panel/', admin.site.urls),  # Obscured admin URL (H2)
    path('accounts/', include('apps.accounts.urls')),
    path('locker/', include('apps.locker.urls')),
    path('shipments/', include('apps.shipments.urls')),
    path('kyc/', include('apps.kyc.urls')),
    path('payments/', include('apps.payments.urls')),
    path('personal-shop/', include('apps.personal_shop.urls')),
    path('', include('apps.content.urls')),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
