"""Context processors for app-wide template context."""

from apps.notifications.models import AppSettings


def app_settings(request):
    """Template-wide values derived from AppSettings. The AppSettings object
    itself is deliberately NOT exposed: it holds decrypted secrets (Razorpay,
    Supabase service-role key) and no template needs it -- add a specific
    field here instead if one ever does."""
    try:
        settings = AppSettings.get_settings()
    except Exception:
        settings = None

    # Build a clean WhatsApp link number (strip +, spaces, dashes)
    whatsapp_number = ''
    if settings and settings.support_phone:
        whatsapp_number = settings.support_phone.replace('+', '').replace(' ', '').replace('-', '')

    return {
        'whatsapp_link': whatsapp_number,
        'base_template': 'base.html' if request.user.is_authenticated else 'public_base.html',
    }


def nav_counts(request):
    """Incoming-parcel count for the sidebar/bottom-nav badge, shown on every authenticated page."""
    incoming_parcels_count = 0
    if request.user.is_authenticated:
        from django.core.cache import cache
        from apps.locker.models import Parcel

        cache_key = f'nav_incoming:{request.user.id}'
        incoming_parcels_count = cache.get(cache_key)
        if incoming_parcels_count is None:
            incoming_parcels_count = Parcel.objects.filter(
                locker__user=request.user, status='action_required'
            ).count()
            # ponytail: 30s staleness window instead of signal-based invalidation, tighten if users report stale badge
            cache.set(cache_key, incoming_parcels_count, 30)

    return {'incoming_parcels_count': incoming_parcels_count}


def csp_nonce(request):
    """Per-request nonce for inline <script nonce="{{ csp_nonce }}"> blocks
    (set by SecurityHeadersMiddleware). Empty where no request object is
    available (e.g. the 500 page), so those pages must not rely on inline JS."""
    return {'csp_nonce': getattr(request, 'csp_nonce', '')}
