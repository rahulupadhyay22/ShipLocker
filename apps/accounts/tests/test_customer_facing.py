"""Low customer-facing fixes: robots.txt, environment badge, users without
a locker, locker-ID clash at signup, deactivated logins, expired
announcements."""
import os
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Locker, User, ensure_locker


class RobotsTxtTests(TestCase):
    def test_one_rule_per_line_and_admin_path_not_advertised(self):
        cache.clear()
        body = self.client.get('/robots.txt').content.decode()
        self.assertIn('\nDisallow: /accounts/\n', body)   # real newlines, not "\n"
        self.assertNotIn(chr(92), body)  # no literal backslash-n
        self.assertNotIn('manage-rb-panel', body)


class EnvironmentBadgeTests(TestCase):
    def test_follows_the_debug_setting_not_a_true_default(self):
        from indiabox.environment import environment_callback
        env = {k: v for k, v in os.environ.items() if k != 'DEBUG'}
        with patch.dict(os.environ, env, clear=True), override_settings(DEBUG=False):
            self.assertEqual(environment_callback(RequestFactory().get('/'))[0], 'Production')
        with override_settings(DEBUG=True):
            self.assertEqual(environment_callback(RequestFactory().get('/'))[0], 'Development')


class UserWithoutLockerTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(email='nolocker@example.com', full_name='No Locker', is_active=True)
        self.client.force_login(self.user)

    def test_profile_works_and_gets_a_locker(self):
        response = self.client.get(reverse('accounts:profile'))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Locker.objects.filter(user=self.user).exists())

    def test_admin_pages_do_not_create_one(self):
        self.client.get('/manage-rb-panel/')
        self.assertFalse(Locker.objects.filter(user=self.user).exists())


class EnsureLockerTests(TestCase):
    def test_retries_when_the_generated_id_was_just_taken(self):
        other = Locker.objects.create(user=User.objects.create(email='first@example.com'))
        user = User.objects.create(email='second@example.com')
        ids = iter([other.locker_id, 'CT-TST-000002'])  # first pick collides
        field = Locker._meta.get_field('locker_id')
        with patch.object(field, '_get_default', lambda: next(ids)):
            locker = ensure_locker(user)
        self.assertEqual(locker.locker_id, 'CT-TST-000002')

    def test_returns_the_existing_locker(self):
        user = User.objects.create(email='has@example.com')
        existing = Locker.objects.create(user=user)
        self.assertEqual(ensure_locker(User.objects.get(pk=user.pk)), existing)


class DeactivatedLoginTests(TestCase):
    def setUp(self):
        cache.clear()

    @patch('apps.accounts.views.SupabaseAuth.verify_otp')
    def test_deactivated_account_is_not_welcomed_or_logged_in(self, mock_verify):
        user = User.objects.create(email='off@example.com', supabase_id='sb-off', is_active=False)
        Locker.objects.create(user=user)
        with patch('apps.accounts.views.SupabaseAuth.sign_in_with_otp'):
            self.client.post(reverse('accounts:login'), {'email': 'off@example.com', 'privacy_consent': 'on'})
        token = self.client.session['otp_session_token']
        result = MagicMock(); result.user.id = 'sb-off'
        mock_verify.return_value = result

        response = self.client.post(reverse('accounts:verify_otp'),
                                    {'otp': '123456', 'otp_session_token': token}, follow=True)
        texts = [str(m) for m in response.context['messages']]
        self.assertNotIn('Welcome back!', texts)
        self.assertTrue(any('deactivated' in t for t in texts))
        self.assertNotIn('_auth_user_id', self.client.session)


class AnnouncementExpiryTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_expired_announcements_are_hidden_even_from_the_cache(self):
        from apps.content.models import Announcement
        from apps.content.services import get_active_announcements
        Announcement.objects.create(title='old', content='x', expires_at=timezone.now() - timedelta(hours=1))
        live = Announcement.objects.create(title='live', content='x', expires_at=timezone.now() + timedelta(hours=1))
        Announcement.objects.create(title='forever', content='x')
        self.assertEqual({a.title for a in get_active_announcements()}, {'live', 'forever'})
        # 'live' expires while the list is cached
        with patch('django.utils.timezone.now', return_value=timezone.now() + timedelta(hours=2)):
            self.assertEqual({a.title for a in get_active_announcements()}, {'forever'})
