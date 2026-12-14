"""Option B for "anyone can lock a customer out of login": per-IP hard
limits stay, but nothing keyed on an email can lock its owner out. Sends are
soft-limited (the user is still sent to the code page), and 5 wrong guesses
cancel the code rather than the account; a new code works straight away."""
from unittest import mock

from django.core.cache import cache
from django.test import TestCase
from supabase_auth.errors import AuthApiError

from apps.accounts import otp_throttle
from apps.accounts.models import User

VICTIM = 'victim@example.com'
GOOD = '123456'


def _verify(email, otp):
    if otp != GOOD:
        raise AuthApiError('Token has expired or is invalid', 403, 'otp_expired')
    return mock.Mock(user=mock.Mock(id='sb-victim'))


class OtpThrottleTests(TestCase):
    def setUp(self):
        cache.clear()
        patches = [
            mock.patch('apps.accounts.services.SupabaseAuth.__init__', return_value=None),
            mock.patch('apps.accounts.services.SupabaseAuth.sign_in_with_otp', return_value=None),
            mock.patch('apps.accounts.services.SupabaseAuth.verify_otp', side_effect=_verify),
        ]
        mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        self.send, self.verify = mocks[1], mocks[2]

    def _request_code(self, client, ip, email=VICTIM):
        return client.post('/accounts/login/', {'email': email, 'privacy_consent': 'on'},
                           REMOTE_ADDR=ip, follow=True)

    def _enter_code(self, client, ip, otp):
        token = client.session.get('otp_session_token', '')
        return client.post('/accounts/verify-otp/', {'otp': otp, 'otp_session_token': token},
                           REMOTE_ADDR=ip, follow=True)

    def _end_cooldown(self, email=VICTIM):
        cache.delete(otp_throttle._key('cooldown', email))

    def _messages(self, response):
        return ' '.join(str(m) for m in response.context['messages'])

    def test_attacker_spamming_victims_email_cannot_stop_victim_logging_in(self):
        attacker = self.client_class()
        for _ in range(8):  # attacker's own IP ends up blocked, victim's email doesn't
            self._request_code(attacker, '6.6.6.6')
        victim = self.client_class()
        response = self._request_code(victim, '10.0.0.1')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.redirect_chain[-1][0], '/accounts/verify-otp/')
        response = self._enter_code(victim, '10.0.0.1', GOOD)  # code from the inbox
        self.assertTrue(response.context['user'].is_authenticated)

    def test_cancelled_code_then_new_code_logs_victim_in_right_away(self):
        attacker = self.client_class()
        self._request_code(attacker, '6.6.6.6')
        for i in range(5):  # burn the code from rotating IPs
            self._enter_code(attacker, f'7.7.7.{i}', f'00000{i}')
        self.assertTrue(otp_throttle.code_cancelled(VICTIM))

        victim = self.client_class()
        self._request_code(victim, '10.0.0.1')  # still in cooldown: no new code yet
        response = self._enter_code(victim, '10.0.0.1', GOOD)
        self.assertIn('cancelled', self._messages(response))
        self.assertFalse(response.context['user'].is_authenticated)
        self.assertEqual(self.verify.call_count, 5)  # cancelled code never checked again

        self._end_cooldown()
        self._request_code(victim, '10.0.0.1')  # "Resend code"
        response = self._enter_code(victim, '10.0.0.1', GOOD)
        self.assertTrue(response.context['user'].is_authenticated)

    def test_cooldown_skips_sending_but_still_goes_to_code_page(self):
        self._request_code(self.client, '10.0.0.1')
        response = self._request_code(self.client, '10.0.0.1')
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(response.redirect_chain[-1][0], '/accounts/verify-otp/')
        self.assertIn('less than a minute ago', self._messages(response))

    def test_hourly_cap_stops_sending(self):
        for i in range(otp_throttle.SEND_MAX_PER_WINDOW):
            self._end_cooldown()
            self._request_code(self.client_class(), f'10.0.{i}.1')
        self._end_cooldown()
        response = self._request_code(self.client_class(), '10.9.9.9')
        self.assertEqual(self.send.call_count, otp_throttle.SEND_MAX_PER_WINDOW)
        self.assertIn('several codes', self._messages(response))

    def test_wrong_code_shows_attempts_left(self):
        self._request_code(self.client, '10.0.0.1')
        response = self._enter_code(self.client, '10.0.0.1', '000000')
        self.assertIn('4 attempts left', self._messages(response))

    def test_supabase_outage_does_not_use_up_attempts(self):
        self._request_code(self.client, '10.0.0.1')
        self.verify.side_effect = ConnectionError('supabase down')
        for _ in range(6):
            self._enter_code(self.client, '10.0.0.1', '000000')
        self.assertFalse(otp_throttle.code_cancelled(VICTIM))
        self.verify.side_effect = _verify
        response = self._enter_code(self.client, '10.0.0.1', GOOD)
        self.assertTrue(response.context['user'].is_authenticated)

    def test_successful_login_resets_wrong_attempts(self):
        self._request_code(self.client, '10.0.0.1')
        for _ in range(3):
            self._enter_code(self.client, '10.0.0.1', '000000')
        self._enter_code(self.client, '10.0.0.1', GOOD)
        self.assertEqual(cache.get(otp_throttle._key('wrong', VICTIM), 0), 0)
        self.assertTrue(User.objects.filter(email=VICTIM).exists())
