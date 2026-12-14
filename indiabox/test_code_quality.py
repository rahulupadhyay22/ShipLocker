"""Low code-quality fixes: honest lockout log, real errors not hidden as
404s, admin-set TrunkAssist template names used, no deprecated format_html."""
import warnings
from unittest.mock import patch

from django.db import OperationalError
from django.test import RequestFactory, TestCase
from django.urls import reverse

from apps.accounts.models import Locker, SavedAddress, User


class LockoutLogTests(TestCase):
    def test_log_does_not_claim_a_lockout(self):
        from indiabox.middleware import LoginAttemptMiddleware
        mw = LoginAttemptMiddleware(lambda r: None)
        with self.assertLogs('security', 'CRITICAL') as logs:
            for _ in range(mw.MAX_FAILED_ATTEMPTS):
                mw._record_failed_attempt('1.2.3.4', 'x@example.com')
        self.assertNotIn('lockout triggered', logs.output[-1].lower())
        self.assertIn('not locked out', logs.output[-1])


class OwnershipMixinErrorTests(TestCase):
    def test_database_error_is_not_disguised_as_404(self):
        user = User.objects.create(email='own@example.com', is_active=True)
        Locker.objects.create(user=user)
        self.client.force_login(user)
        url = reverse('accounts:address_delete', kwargs={'pk': '00000000-0000-0000-0000-000000000001'})
        self.assertEqual(self.client.post(url).status_code, 404)  # missing: still 404
        with patch('django.views.generic.detail.SingleObjectMixin.get_object',
                   side_effect=OperationalError('db down')):
            self.client.raise_request_exception = True
            with self.assertRaises(OperationalError):
                self.client.post(url)


class TrunkAssistTemplateNameTests(TestCase):
    def test_admin_set_template_name_is_used(self):
        from apps.notifications.models import AppSettings
        from apps.notifications.services import WhatsAppService
        s = AppSettings.get_settings()
        s.template_personal_shop_needs_info = 'ps_needs_info_v2'
        s.save()
        svc = WhatsAppService()
        self.assertEqual(svc.get_template_name('personal_shop_needs_info'), 'ps_needs_info_v2')
        self.assertEqual(svc.get_template_name('unmapped_event'), 'unmapped_event')


class FormatHtmlDeprecationTests(TestCase):
    def test_admin_columns_render_without_deprecated_calls(self):
        from django.contrib import admin
        from apps.accounts.admin import UserAdmin
        from apps.notifications.admin import AppSettingsAdmin
        from apps.notifications.models import AppSettings
        user = User.objects.create(email='nolocker@example.com')
        with warnings.catch_warnings():
            warnings.simplefilter('error', DeprecationWarning)
            self.assertIn('No locker', UserAdmin(User, admin.site).locker_id_display(user))
            html = AppSettingsAdmin(AppSettings, admin.site).integration_dashboard(AppSettings.get_settings())
        self.assertIn('integration-chip', html)
