"""Self-check for RateLimitMiddleware tiering + backoff, and strict input validators.
Run: python manage.py test indiabox.tests"""
import time
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, RequestFactory, override_settings

from indiabox.middleware import RateLimitMiddleware
from indiabox.validators import (
    validate_text_input, validate_address, validate_file_upload,
    validate_otp, validate_decimal_amount,
)
from indiabox.circuit_breaker import CircuitBreaker, CircuitOpenError


@override_settings(RATE_LIMIT_SETTINGS={
    'auth': {'max_attempts': 2, 'window': 300, 'backoff_base': 10, 'backoff_max': 100},
    'otp_verify': {'max_attempts': 4, 'window': 300, 'backoff_base': 10, 'backoff_max': 100},
    'public': {'max_attempts': 2, 'window': 300},
    'authenticated': {'max_attempts': 2, 'window': 300},
})
class RateLimitMiddlewareTests(TestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()
        self.mw = RateLimitMiddleware(lambda r: object())

    def _post(self, path, email=None):
        req = self.factory.post(path, {'email': email} if email else {})
        req.session = {}
        return req

    def test_auth_blocks_after_max_attempts_per_ip(self):
        for _ in range(2):
            self.assertTrue(self.mw._check(self._post('/accounts/login/', 'a@x.com'), '/accounts/login/', 'auth'))
        self.assertFalse(self.mw._check(self._post('/accounts/login/', 'a@x.com'), '/accounts/login/', 'auth'))

    def test_email_alone_never_blocks_a_different_ip(self):
        # An attacker exhausting their own IP must not lock the victim's
        # email out (per-email limits are soft: apps/accounts/otp_throttle.py).
        req = self._post('/accounts/login/', 'shared@x.com')
        req.META['REMOTE_ADDR'] = '1.1.1.1'
        for _ in range(3):
            self.mw._check(req, '/accounts/login/', 'auth')
        self.assertFalse(self.mw._check(req, '/accounts/login/', 'auth'))
        req2 = self._post('/accounts/login/', 'shared@x.com')
        req2.META['REMOTE_ADDR'] = '2.2.2.2'
        self.assertTrue(self.mw._check(req2, '/accounts/login/', 'auth'))

    def test_otp_verify_has_its_own_higher_ip_limit_with_lockout(self):
        req = self._post('/accounts/verify-otp/')
        for _ in range(4):
            self.assertTrue(self.mw._check(req, '/accounts/verify-otp/', 'otp_verify'))
        self.assertFalse(self.mw._check(req, '/accounts/verify-otp/', 'otp_verify'))
        self.assertTrue(cache.get('rl:otp_verify:/accounts/verify-otp/:ip:127.0.0.1:lockout'))

    def test_auth_lockout_backs_off_exponentially(self):
        req = self._post('/accounts/login/', 'b@x.com')
        for _ in range(2):
            self.mw._check(req, '/accounts/login/', 'auth')
        self.mw._check(req, '/accounts/login/', 'auth')  # 1st violation -> lockout 10s
        lockout1 = cache.get('rl:auth:/accounts/login/:ip:127.0.0.1:lockout')
        self.assertTrue(lockout1)
        cache.delete('rl:auth:/accounts/login/:ip:127.0.0.1:lockout')
        self.mw._check(req, '/accounts/login/', 'auth')  # 2nd violation -> lockout 20s
        self.assertEqual(cache.get('rl:auth:/accounts/login/:ip:127.0.0.1:violations'), 2)

    def test_public_and_authenticated_have_no_lockout_key(self):
        req = self._post('/shipping-calculator/')
        for _ in range(3):
            self.mw._check(req, '/shipping-calculator/', 'public')
        self.assertIsNone(cache.get('rl:public:/shipping-calculator/:ip:127.0.0.1:lockout'))


class StrictInputValidationTests(TestCase):
    def test_rejects_script_tag_instead_of_stripping(self):
        with self.assertRaises(ValidationError):
            validate_text_input('<script>alert(1)</script>', field_name='Name')

    def test_rejects_overlong_input_instead_of_truncating(self):
        with self.assertRaises(ValidationError):
            validate_text_input('a' * 501, field_name='Name', max_length=500)

    def test_rejects_non_string_type(self):
        with self.assertRaises(ValidationError):
            validate_text_input(12345, field_name='Name')

    def test_accepts_clean_input_unmodified(self):
        self.assertEqual(validate_text_input('Rahul Kumar', field_name='Name'), 'Rahul Kumar')

    def test_address_rejects_missing_required_field(self):
        with self.assertRaises(ValidationError):
            validate_address({
                'recipient_name': 'Rahul', 'address_line1': 'Street 1',
                'city': '', 'country': 'India', 'postal_code': '110001',
            })

    def test_address_rejects_bad_postal_code(self):
        with self.assertRaises(ValidationError):
            validate_address({
                'recipient_name': 'Rahul', 'address_line1': 'Street 1',
                'city': 'Delhi', 'country': 'India', 'postal_code': '<img src=x>',
            })


class OtpAndDecimalValidationTests(TestCase):
    def test_otp_rejects_non_digits(self):
        with self.assertRaises(ValidationError):
            validate_otp('12a456')

    def test_otp_rejects_too_short_or_too_long(self):
        with self.assertRaises(ValidationError):
            validate_otp('123')
        with self.assertRaises(ValidationError):
            validate_otp('12345678901')

    def test_otp_accepts_plausible_digit_lengths(self):
        self.assertTrue(validate_otp('123456'))

    def test_decimal_amount_rejects_nan_and_infinity(self):
        with self.assertRaises(ValidationError):
            validate_decimal_amount('NaN', field_name='Item price')
        with self.assertRaises(ValidationError):
            validate_decimal_amount('Infinity', field_name='Item price')

    def test_decimal_amount_rejects_out_of_range(self):
        with self.assertRaises(ValidationError):
            validate_decimal_amount('999999999999', field_name='Item price')
        with self.assertRaises(ValidationError):
            validate_decimal_amount('-5', field_name='Item price')

    def test_decimal_amount_accepts_value_within_column_range(self):
        from decimal import Decimal
        self.assertEqual(validate_decimal_amount('1234.56', field_name='Item price'), Decimal('1234.56'))

    def test_decimal_amount_rejects_too_many_decimal_places(self):
        with self.assertRaises(ValidationError):
            validate_decimal_amount('10.999', field_name='Item price', decimal_places=2)


class FileUploadContentValidationTests(TestCase):
    def test_accepts_real_jpeg_bytes(self):
        content = b'\xff\xd8\xff\xe0' + b'\x00' * 20
        f = SimpleUploadedFile('photo.jpg', content, content_type='image/jpeg')
        self.assertTrue(validate_file_upload(f))

    def test_rejects_script_disguised_with_image_extension_and_content_type(self):
        # attacker renames a script to .jpg and spoofs the Content-Type header
        content = b'<script>alert(document.cookie)</script>'
        f = SimpleUploadedFile('photo.jpg', content, content_type='image/jpeg')
        with self.assertRaises(ValidationError):
            validate_file_upload(f)

    def test_rejects_html_disguised_as_pdf(self):
        content = b'<html><body>not a pdf</body></html>'
        f = SimpleUploadedFile('doc.pdf', content, content_type='application/pdf')
        with self.assertRaises(ValidationError):
            validate_file_upload(f)

    def test_rejects_real_png_bytes_declared_as_pdf(self):
        content = b'\x89PNG\r\n\x1a\n' + b'\x00' * 20
        f = SimpleUploadedFile('photo.png.pdf', content, content_type='application/pdf')
        with self.assertRaises(ValidationError):
            validate_file_upload(f)

    def test_sniff_does_not_consume_file_for_downstream_read(self):
        content = b'%PDF-1.4' + b'\x00' * 20
        f = SimpleUploadedFile('doc.pdf', content, content_type='application/pdf')
        validate_file_upload(f)
        self.assertEqual(f.read(), content)


class CircuitBreakerTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_trips_after_threshold_and_fast_fails_without_running_body(self):
        breaker = CircuitBreaker('test-svc', fail_threshold=3, reset_timeout=60, max_concurrency=2)
        calls = []

        def failing_call():
            with breaker.call():
                calls.append(1)  # only reached if the circuit let the call through
                raise ConnectionError('dependency down')

        for _ in range(3):
            with self.assertRaises(ConnectionError):
                failing_call()
        self.assertEqual(len(calls), 3)

        # Circuit now open: body must not execute (fast-fail, no network attempt)
        with self.assertRaises(CircuitOpenError):
            failing_call()
        self.assertEqual(len(calls), 3, 'wrapped call ran even though circuit was open')

    def test_success_resets_failure_count(self):
        breaker = CircuitBreaker('test-svc-2', fail_threshold=3, reset_timeout=60, max_concurrency=2)

        for _ in range(2):
            with self.assertRaises(ConnectionError):
                with breaker.call():
                    raise ConnectionError('slow')

        with breaker.call():
            pass  # success clears the failure streak

        for _ in range(2):
            with self.assertRaises(ConnectionError):
                with breaker.call():
                    raise ConnectionError('slow')

        # Only 2 consecutive failures since the reset -- still below threshold=3
        with breaker.call():
            pass

    def test_recovers_after_cooldown(self):
        breaker = CircuitBreaker('test-svc-3', fail_threshold=1, reset_timeout=60, max_concurrency=2)

        with self.assertRaises(ConnectionError):
            with breaker.call():
                raise ConnectionError('down')

        with self.assertRaises(CircuitOpenError):
            with breaker.call():
                self.fail('body must not run while circuit is open')

        # Simulate cooldown elapsing by clearing the cached open-until marker
        cache.delete(breaker._open_key)

        with breaker.call():
            pass  # half-open trial succeeds, circuit closes

        with self.assertRaises(ConnectionError):
            with breaker.call():
                raise ConnectionError('down again')  # proves circuit was closed, not still-open

    def test_concurrency_cap_rejects_beyond_limit_without_tripping_failures(self):
        breaker = CircuitBreaker('test-svc-4', fail_threshold=5, reset_timeout=60, max_concurrency=1)

        with breaker.call():
            # A second concurrent caller must be rejected immediately --
            # this is what stops one slow dependency from queuing every thread.
            with self.assertRaises(CircuitOpenError):
                with breaker.call():
                    pass

        # Slot freed after the first call exited; unrelated calls are unaffected.
        with breaker.call():
            pass

    def test_unrelated_dependency_breaker_is_independent(self):
        broken = CircuitBreaker('broken-dep', fail_threshold=1, reset_timeout=60, max_concurrency=2)
        healthy = CircuitBreaker('healthy-dep', fail_threshold=1, reset_timeout=60, max_concurrency=2)

        with self.assertRaises(ConnectionError):
            with broken.call():
                raise ConnectionError('down')

        with self.assertRaises(CircuitOpenError):
            with broken.call():
                pass

        # A tripped breaker for one dependency must not affect another's breaker
        with healthy.call():
            pass

    def test_logs_when_it_opens_and_again_when_it_recovers(self):
        breaker = CircuitBreaker('test-svc-5', fail_threshold=1, reset_timeout=60, max_concurrency=2)

        with self.assertLogs('security', level='WARNING') as trip_logs:
            with self.assertRaises(ConnectionError):
                with breaker.call():
                    raise ConnectionError('down')
        self.assertTrue(any('OPEN' in m for m in trip_logs.output), 'opening the circuit must be logged')

        cache.set(breaker._open_key, time.time() - 1, timeout=600)  # cooldown elapsed, marker still present

        with self.assertLogs('security', level='WARNING') as recover_logs:
            with breaker.call():
                pass
        self.assertTrue(any('RECOVERED' in m for m in recover_logs.output), 'recovery must also be logged, not just the trip')


class AuthBreakerIgnoresUserErrorsTests(TestCase):
    """H5: a wrong/expired OTP is a 4xx from Supabase -- the service is fine.
    It must not count toward opening the shared auth circuit breaker, or a
    handful of wrong codes locks every user out of login."""

    def setUp(self):
        cache.clear()

    def test_wrong_otps_do_not_open_breaker(self):
        from supabase_auth.errors import AuthApiError
        from apps.accounts.services import _auth_breaker
        for _ in range(10):
            with self.assertRaises(AuthApiError):
                with _auth_breaker.call():
                    raise AuthApiError('Token has expired or is invalid', 403, 'otp_expired')
        with _auth_breaker.call():
            pass  # still closed: other users can log in

    def test_real_outage_still_opens_breaker(self):
        from supabase_auth.errors import AuthRetryableError
        from apps.accounts.services import _auth_breaker
        for _ in range(5):
            with self.assertRaises(AuthRetryableError):
                with _auth_breaker.call():
                    raise AuthRetryableError('upstream down', 503)
        with self.assertRaises(CircuitOpenError):
            with _auth_breaker.call():
                pass


class ClientIpTests(TestCase):
    """H6: the client controls the left part of X-Forwarded-For; only the
    entry added by our own proxy (rightmost, TRUSTED_PROXY_COUNT=1) counts."""

    def _req(self, xff=None, remote='10.0.0.1'):
        req = RequestFactory().get('/')
        req.META['REMOTE_ADDR'] = remote
        if xff is not None:
            req.META['HTTP_X_FORWARDED_FOR'] = xff
        return req

    def test_uses_proxy_appended_entry_not_spoofed_one(self):
        from indiabox.client_ip import get_client_ip
        self.assertEqual(get_client_ip(self._req('6.6.6.6, 203.0.113.5')), '203.0.113.5')

    def test_no_header_uses_remote_addr(self):
        from indiabox.client_ip import get_client_ip
        self.assertEqual(get_client_ip(self._req()), '10.0.0.1')

    def test_garbage_falls_back_to_remote_addr(self):
        from indiabox.client_ip import get_client_ip
        self.assertEqual(get_client_ip(self._req('not-an-ip')), '10.0.0.1')


@override_settings(RATE_LIMIT_SETTINGS={
    'auth': {'max_attempts': 5, 'window': 300, 'backoff_base': 60, 'backoff_max': 3600},
    'otp_verify': {'max_attempts': 10, 'window': 300, 'backoff_base': 60, 'backoff_max': 3600},
    'public': {'max_attempts': 30, 'window': 3600},
    'authenticated': {'max_attempts': 50, 'window': 3600},
})
class OtpBruteForceTests(TestCase):
    """H6 end to end through the real middleware + views."""

    def setUp(self):
        cache.clear()

    def _start_otp_session(self):
        session = self.client.session
        session['pending_email'] = 'victim@example.com'
        session['otp_session_token'] = 'tok'
        session.save()

    def test_five_wrong_guesses_cancel_the_code_even_from_many_ips(self):
        # Rotating real IPs and adding a random 'email' field must not buy
        # more guesses: the per-code limit is keyed on the session's email.
        from unittest.mock import patch
        from supabase_auth.errors import AuthApiError
        self._start_otp_session()
        with patch('apps.accounts.services.SupabaseAuth.__init__', return_value=None), \
                patch('apps.accounts.services.SupabaseAuth.verify_otp',
                      side_effect=AuthApiError('invalid', 403, 'otp_expired')) as verify:
            for i in range(8):
                self.client.post('/accounts/verify-otp/', {
                    'otp': f'{100000 + i}', 'otp_session_token': 'tok',
                    'email': f'random{i}@example.com',
                }, HTTP_X_FORWARDED_FOR=f'6.6.6.{i}, 203.0.113.{i}')
        self.assertEqual(verify.call_count, 5)

    def test_rotating_spoofed_xff_does_not_reset_ip_counter(self):
        from unittest.mock import patch
        codes = []
        with patch('apps.accounts.services.SupabaseAuth.__init__', return_value=None), \
                patch('apps.accounts.services.SupabaseAuth.sign_in_with_otp', return_value=None):
            for i in range(7):
                resp = self.client.post('/accounts/login/', {'email': f'user{i}@example.com'},
                                        HTTP_X_FORWARDED_FOR=f'6.6.6.{i}, 203.0.113.9')
                codes.append(resp.status_code)
        self.assertNotIn(403, codes[:5])
        self.assertEqual(codes[5:], [403, 403])


class ProductionRequiresRedisTests(SimpleTestCase):
    """With DEBUG=False the app must refuse to start without REDIS_URL:
    the per-process LocMemCache fallback splits every rate-limit counter
    across gunicorn workers. Run in a subprocess because settings are read
    once at import."""

    def _load_settings(self, **env):
        import os
        import subprocess
        import sys
        from django.conf import settings
        base = dict(os.environ, DEBUG='False', SECRET_KEY='test-secret', REDIS_URL='',
                    DATABASE_URL='', DATABASE_POOLER_URL='', SUPABASE_POOLER_URL='', ALLOW_NO_REDIS='')
        base.update(env)
        return subprocess.run(
            [sys.executable, '-c', 'import django; django.setup(); from django.conf import settings; '
                                   'print(settings.CACHES["default"]["BACKEND"])'],
            env=dict(base, DJANGO_SETTINGS_MODULE='indiabox.settings'),
            cwd=str(settings.BASE_DIR), capture_output=True, text=True, timeout=120,
        )

    def test_production_without_redis_refuses_to_start(self):
        result = self._load_settings()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('REDIS_URL environment variable must be set', result.stderr)

    def test_explicit_override_allows_locmem(self):
        result = self._load_settings(ALLOW_NO_REDIS='true')
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        self.assertIn('LocMemCache', result.stdout)

    def test_debug_still_allows_locmem(self):
        result = self._load_settings(DEBUG='True')
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        self.assertIn('LocMemCache', result.stdout)

    def test_production_with_redis_url_uses_redis(self):
        result = self._load_settings(REDIS_URL='redis://localhost:6379/0')
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        self.assertIn('RedisCache', result.stdout)


class SecurityHeadersCspTests(TestCase):
    """Cheap CSP hardening: no plugins, no <base> hijack, on every page."""

    def test_object_src_and_base_uri_locked_down(self):
        from indiabox.middleware import SecurityHeadersMiddleware
        from django.http import HttpResponse
        mw = SecurityHeadersMiddleware(lambda r: HttpResponse('ok'))
        for path in ('/', '/manage-rb-panel/'):
            with self.subTest(path=path):
                csp = mw(RequestFactory().get(path))['Content-Security-Policy']
                self.assertIn("object-src 'none'", csp)
                self.assertIn("base-uri 'self'", csp)
                self.assertNotIn('form-action', csp)  # would block the Google login redirect
                self.assertTrue(csp.rstrip().endswith(';'))
