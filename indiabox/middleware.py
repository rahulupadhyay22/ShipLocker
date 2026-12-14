"""Security middleware for IndiaBox."""

import logging
from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponseForbidden
from django.utils import timezone

security_logger = logging.getLogger('security')


class RateLimitMiddleware:
    """Rate limiting middleware, tiered by endpoint sensitivity.

    Thresholds come from settings.RATE_LIMIT_SETTINGS (env-configurable).
    'auth'/'otp_verify' routes get exponential-backoff lockouts on repeat
    abuse; 'public'/'authenticated' routes use a plain fixed window. All
    limits here are per IP only: a per-email hard lockout let anyone lock a
    victim out by typing their email. Per-email OTP limits live in
    apps/accounts/otp_throttle.py and never lock the owner out.
    """

    # path prefix -> category key in settings.RATE_LIMIT_SETTINGS
    PATH_CATEGORIES = {
        '/accounts/login/': 'auth',
        '/accounts/verify-otp/': 'otp_verify',
        '/accounts/login/google/': 'auth',
        '/shipping-calculator/': 'public',
        '/csp-report/': 'public',
        '/kyc/upload/': 'authenticated',
        '/shipments/create/': 'authenticated',
        '/locker/parcel/': 'authenticated',
        '/personal-shop/new/': 'authenticated',
        '/personal-shop/requests/': 'authenticated',
        '/payments/create-order/': 'authenticated',
        '/payments/premium/create-order/': 'authenticated',
        '/payments/verify/': 'authenticated',
        # Razorpay webhook deliberately NOT rate-limited: every delivery comes
        # from a few Razorpay IPs (one shared counter), and HMAC verification
        # already rejects forged calls. Limiting it drops real captures.
    }

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method == 'POST':
            for path, category in self.PATH_CATEGORIES.items():
                if request.path.startswith(path):
                    if not self._check(request, path, category):
                        security_logger.warning(
                            f"Rate limit exceeded: {self._get_client_ip(request)} on {path} ({category})"
                        )
                        return HttpResponseForbidden(
                            '<h1>Too Many Requests</h1>'
                            '<p>Please wait a few minutes before trying again.</p>'
                        )
                    break

        return self.get_response(request)

    def _get_client_ip(self, request):
        """Get client IP address."""
        from indiabox.client_ip import get_client_ip
        return get_client_ip(request)

    def _check(self, request, path, category):
        limits = settings.RATE_LIMIT_SETTINGS[category]
        ip = self._get_client_ip(request)

        return self._check_one(f"rl:{category}:{path}:ip:{ip}", limits)

    def _check_one(self, key, limits):
        """Fixed-window counter; categories with backoff settings add an
        exponential-backoff lockout."""
        has_lockout = 'backoff_base' in limits
        lockout_key = f"{key}:lockout"
        if has_lockout and cache.get(lockout_key):
            return False

        attempts = cache.get(key, 0) + 1
        cache.set(key, attempts, limits['window'])
        if attempts <= limits['max_attempts']:
            return True

        if has_lockout:
            violations_key = f"{key}:violations"
            violations = cache.get(violations_key, 0) + 1
            backoff_max = limits['backoff_max']
            cache.set(violations_key, violations, backoff_max)
            lockout = min(limits['backoff_base'] * (2 ** (violations - 1)), backoff_max)
            cache.set(lockout_key, True, lockout)
        return False


class LockerCacheMiddleware:
    """Primes request.user.locker in one query right after auth resolves.

    request.user.locker is read in most authenticated views (ownership
    mixins, dashboards, parcel/shipment/personal-shop views) — Django caches
    the reverse OneToOne after the first touch, but that first touch still
    means every one of those requests pays for the user fetch *and* a
    separate locker fetch. Priming it here keeps it at one extra query
    (same as today) instead of leaving it to whichever accessor happens to
    run first, and means the view code never needs to think about it.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = request.user
        if user.is_authenticated:
            from apps.accounts.models import Locker, ensure_locker
            try:
                user.locker = Locker.objects.select_related('user').get(user=user)
            except Locker.DoesNotExist:
                # e.g. a user created in the admin: customer pages would 500
                # on request.user.locker. The admin itself doesn't need one.
                if not request.path.startswith(ADMIN_PATH_PREFIX):
                    user.locker = ensure_locker(user)
        return self.get_response(request)


ADMIN_PATH_PREFIX = '/manage-rb-panel/'
CSP_REPORT_PATH = '/csp-report/'

# Script hosts the customer site loads from (Razorpay checkout only).
_SCRIPT_HOSTS = 'https://checkout.razorpay.com https://cdn.razorpay.com'


def build_csp(script_src, report=False):
    directives = [
        "default-src 'self'",
        f"script-src {script_src}",
        # Inline style= attributes are used throughout the templates; style
        # injection is far lower risk than script injection, so styles keep
        # 'unsafe-inline' (deliberately, not an oversight).
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdnjs.cloudflare.com",
        "font-src 'self' https://fonts.gstatic.com https://cdnjs.cloudflare.com",
        "img-src 'self' data: https: blob:",
        "connect-src 'self' https://*.supabase.co https://api.razorpay.com https://lumberjack.razorpay.com",
        "frame-src 'self' https://api.razorpay.com https://checkout.razorpay.com",
        "frame-ancestors 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        # No form-action: Google login POSTs here and then redirects to
        # Supabase/Google, and browsers apply form-action to that redirect.
    ]
    if report:
        directives.append(f'report-uri {CSP_REPORT_PATH}')
    return '; '.join(directives) + ';'


class SecurityHeadersMiddleware:
    """CSP + Permissions-Policy.

    Customer pages: script-src allows only same-origin files, Razorpay, and
    inline <script> blocks carrying this request's nonce
    (nonce="{{ csp_nonce }}"). Inline on*= handlers are never allowed
    (templates use data-* hooks, see static/js/csp-actions.js). While
    settings.CSP_ENFORCE is False the strict policy is sent report-only
    alongside the old enforcing one, so violations are logged
    (CSPReportView) without breaking anything; flip it once staging is clean.

    Admin (/manage-rb-panel/, incl. the 2FA pages): Unfold, Django admin and
    django-two-factor ship their own inline scripts and Alpine.js needs
    eval, so the admin keeps 'unsafe-inline' 'unsafe-eval' and gets no nonce
    (a nonce would make browsers ignore 'unsafe-inline').
    """

    LEGACY_SCRIPT_SRC = (
        "'self' 'unsafe-inline' https://checkout.razorpay.com https://cdn.razorpay.com "
        "https://fonts.googleapis.com https://cdnjs.cloudflare.com"
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        import secrets
        request.csp_nonce = secrets.token_urlsafe(16)
        response = self.get_response(request)

        if request.path.startswith(ADMIN_PATH_PREFIX):
            response['Content-Security-Policy'] = build_csp(f"{self.LEGACY_SCRIPT_SRC} 'unsafe-eval'")
        else:
            strict = build_csp(f"'self' 'nonce-{request.csp_nonce}' {_SCRIPT_HOSTS}", report=True)
            if getattr(settings, 'CSP_ENFORCE', False):
                response['Content-Security-Policy'] = strict
            else:
                response['Content-Security-Policy'] = build_csp(self.LEGACY_SCRIPT_SRC)
                response['Content-Security-Policy-Report-Only'] = strict

        # Permissions Policy
        response['Permissions-Policy'] = (
            "geolocation=(), microphone=(), camera=()"
        )
        
        return response


class LoginAttemptMiddleware:
    """Track and log login attempts."""
    
    MAX_FAILED_ATTEMPTS = 5
    LOCKOUT_DURATION = 900  # 15 minutes
    
    def __init__(self, get_response):
        self.get_response = get_response
    
    def __call__(self, request):
        response = self.get_response(request)
        
        # Log login attempts
        if request.path == '/accounts/login/' and request.method == 'POST':
            ip = self._get_client_ip(request)
            email = request.POST.get('email', 'unknown')
            
            if response.status_code == 302:  # Redirect = success (to OTP page)
                security_logger.info(f"Login attempt: {email} from {ip} - OTP sent")
                self._clear_failed_attempts(ip, email)
            else:
                security_logger.warning(f"Failed login: {email} from {ip}")
                self._record_failed_attempt(ip, email)
        
        # Log OTP verification
        if request.path == '/accounts/verify-otp/' and request.method == 'POST':
            ip = self._get_client_ip(request)
            
            if response.status_code == 302 and 'dashboard' in response.url:
                security_logger.info(f"Successful OTP verification from {ip}")
            else:
                security_logger.warning(f"Failed OTP verification from {ip}")
        
        return response
    
    def _get_client_ip(self, request):
        from indiabox.client_ip import get_client_ip
        return get_client_ip(request)
    
    def _record_failed_attempt(self, ip, email):
        cache_key = f"failed_login:{ip}:{email}"
        attempts = cache.get(cache_key, 0)
        cache.set(cache_key, attempts + 1, self.LOCKOUT_DURATION)
        
        if attempts + 1 >= self.MAX_FAILED_ATTEMPTS:
            security_logger.critical(
                f"Account lockout triggered: {email} from {ip} - {attempts + 1} failed attempts"
            )
    
    def _clear_failed_attempts(self, ip, email):
        cache_key = f"failed_login:{ip}:{email}"
        cache.delete(cache_key)
