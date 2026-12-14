from django.core.cache import cache
from django.db import connection
from django.test import TestCase, TransactionTestCase

from apps.notifications.models import AppSettings


class EncryptedServiceRoleKeyTests(TestCase):
    """supabase_service_role_key must never sit in the DB as plaintext."""

    def test_stored_value_is_encrypted_but_reads_back_as_plaintext(self):
        # get_or_create (not get_settings()) — get_settings() caches the
        # instance process-wide, which can outlive this test's transaction.
        settings_obj, _ = AppSettings.objects.get_or_create(pk=1)
        settings_obj.supabase_service_role_key = 'a-fake-service-role-key'
        settings_obj.save(update_fields=['supabase_service_role_key'])

        with connection.cursor() as cur:
            cur.execute(
                'SELECT supabase_service_role_key FROM notifications_appsettings WHERE id = %s',
                [settings_obj.id],
            )
            raw_value = cur.fetchone()[0]

        self.assertNotEqual(raw_value, 'a-fake-service-role-key')
        self.assertTrue(raw_value.startswith('gAAAAA'))  # Fernet token prefix

        reloaded = AppSettings.objects.get(pk=settings_obj.pk)
        self.assertEqual(reloaded.supabase_service_role_key, 'a-fake-service-role-key')

    def test_blank_value_is_not_encrypted(self):
        settings_obj, _ = AppSettings.objects.get_or_create(pk=1)
        settings_obj.supabase_service_role_key = ''
        settings_obj.save(update_fields=['supabase_service_role_key'])

        reloaded = AppSettings.objects.get(pk=settings_obj.pk)
        self.assertEqual(reloaded.supabase_service_role_key, '')


class GetSettingsCacheTests(TestCase):
    """get_settings() must return the real key, but never cache it in plaintext."""

    def tearDown(self):
        cache.delete('app_settings')

    def test_cached_copy_stores_ciphertext_not_plaintext(self):
        settings_obj, _ = AppSettings.objects.get_or_create(pk=1)
        settings_obj.supabase_service_role_key = 'a-fake-service-role-key'
        settings_obj.save(update_fields=['supabase_service_role_key'])
        cache.delete('app_settings')  # save() already does this; be explicit

        fetched = AppSettings.get_settings()
        self.assertEqual(fetched.supabase_service_role_key, 'a-fake-service-role-key')

        cached = cache.get('app_settings')
        self.assertNotEqual(cached.supabase_service_role_key, 'a-fake-service-role-key')
        self.assertTrue(cached.supabase_service_role_key.startswith('gAAAAA'))

    def test_cache_hit_still_returns_decrypted_key(self):
        settings_obj, _ = AppSettings.objects.get_or_create(pk=1)
        settings_obj.supabase_service_role_key = 'a-fake-service-role-key'
        settings_obj.save(update_fields=['supabase_service_role_key'])

        AppSettings.get_settings()  # populates the cache
        fetched_again = AppSettings.get_settings()  # now a cache hit

        self.assertEqual(fetched_again.supabase_service_role_key, 'a-fake-service-role-key')


class AdminSecretsAreWriteOnlyTests(TestCase):
    """App Settings secrets must never reach the browser (they used to be
    rendered in plain text: Unfold's text widget ignored type=password).
    Blank keeps the saved secret, a new value replaces it."""

    def setUp(self):
        from django.contrib.admin.sites import site
        from django.test import RequestFactory
        from apps.accounts.models import User
        from apps.notifications.admin import AppSettingsAdmin
        # Listed here, not imported, so the test also catches a secret
        # being dropped from the admin's list.
        self.secret_fields = (
            'whatsapp_api_token', 'dhl_api_secret', 'fedex_secret_key', 'aramex_password',
            'bluedart_api_token', 'bluedart_license_key', 'razorpay_key_secret',
            'razorpay_webhook_secret', 'supabase_service_role_key',
        )
        self.obj, _ = AppSettings.objects.get_or_create(pk=1)
        self.obj.warehouse_address = 'Test warehouse'
        self.secrets = {name: f'SECRET-{i}-do-not-leak' for i, name in enumerate(self.secret_fields)}
        for name, value in self.secrets.items():
            setattr(self.obj, name, value)
        self.obj.save()
        self.admin_user = User.objects.create(email='ops-secrets@example.com', is_active=True,
                                              is_staff=True, is_superuser=True)
        self.model_admin = AppSettingsAdmin(AppSettings, site)
        self.request = RequestFactory().post('/')
        self.request.user = self.admin_user

    def test_change_page_html_contains_no_secret(self):
        from django_otp.plugins.otp_totp.models import TOTPDevice
        device = TOTPDevice.objects.create(user=self.admin_user, name='t', confirmed=True)
        self.client.force_login(self.admin_user)
        session = self.client.session
        session['otp_device_id'] = device.persistent_id
        session.save()
        response = self.client.get(f'/manage-rb-panel/notifications/appsettings/{self.obj.pk}/change/')
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('name="razorpay_key_secret"', html)  # the field is on the page...
        for name, value in self.secrets.items():
            with self.subTest(field=name):
                self.assertNotIn(value, html)  # ...but its value never is
        self.assertIn('Saved (hidden)', html)

    def _submit(self, overrides):
        from django.forms.models import model_to_dict
        Form = self.model_admin.get_form(self.request, self.obj)
        data = {k: v for k, v in model_to_dict(self.obj).items() if v is not None}
        data.update({name: '' for name in self.secret_fields})  # browser sends blanks
        data.update(overrides)
        form = Form(data, instance=AppSettings.objects.get(pk=self.obj.pk))
        self.assertTrue(form.is_valid(), form.errors)
        obj = form.save(commit=False)
        self.model_admin.save_model(self.request, obj, form, change=True)
        return form

    def test_blank_keeps_every_saved_secret(self):
        form = self._submit({})
        fresh = AppSettings.objects.get(pk=self.obj.pk)
        for name, value in self.secrets.items():
            with self.subTest(field=name):
                self.assertEqual(getattr(fresh, name), value)
                self.assertNotIn(name, form.changed_data)

    def test_new_value_replaces_only_that_secret(self):
        form = self._submit({'razorpay_key_secret': 'new-secret'})
        fresh = AppSettings.objects.get(pk=self.obj.pk)
        self.assertEqual(fresh.razorpay_key_secret, 'new-secret')
        self.assertEqual(fresh.whatsapp_api_token, self.secrets['whatsapp_api_token'])
        self.assertIn('razorpay_key_secret', form.changed_data)


class EncryptCarrierCredentialsMigrationTests(TransactionTestCase):
    """0015 must encrypt the existing plaintext carrier credentials in place
    (not just new writes), keep them readable, and reverse cleanly."""

    FIELDS = ('dhl_api_secret', 'fedex_secret_key', 'aramex_password',
              'bluedart_api_token', 'bluedart_license_key')
    BEFORE = [('notifications', '0014_alter_appsettings_razorpay_key_secret_and_more')]
    AFTER = [('notifications', '0015_encrypt_carrier_credentials')]

    def _raw(self):
        cols = ', '.join(self.FIELDS)
        with connection.cursor() as cur:
            cur.execute(f'SELECT {cols} FROM notifications_appsettings WHERE id = 1')
            return dict(zip(self.FIELDS, cur.fetchone()))

    def test_existing_plaintext_is_encrypted_and_reverse_restores_it(self):
        from django.db.migrations.executor import MigrationExecutor
        executor = MigrationExecutor(connection)
        executor.migrate(self.BEFORE)
        old = executor.loader.project_state(self.BEFORE).apps.get_model('notifications', 'AppSettings')
        plain = {name: f'plain-{name}' for name in self.FIELDS}
        old.objects.update_or_create(pk=1, defaults=dict(plain, warehouse_address='W'))

        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(self.AFTER)
        raw = self._raw()
        for name in self.FIELDS:
            with self.subTest(field=name):
                self.assertNotEqual(raw[name], plain[name])   # ciphertext on disk
                self.assertTrue(raw[name].startswith('gAAAA'))  # Fernet token
        fresh = AppSettings.objects.get(pk=1)
        for name in self.FIELDS:
            self.assertEqual(getattr(fresh, name), plain[name])  # app still reads it

        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(self.BEFORE)
        self.assertEqual(self._raw(), plain)

        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes('notifications'))


class WhatsAppWaitsForCommitTests(TestCase):
    """Signals fire mid-transaction; the WhatsApp HTTP call must wait for the
    commit (no row locks held during it) and never fire for a rollback."""

    def setUp(self):
        from unittest.mock import MagicMock, patch
        from apps.accounts.models import Locker, User
        self.user = User.objects.create(email='wa@example.com', full_name='Wa User',
                                        whatsapp_number='+919999999999')
        self.locker = Locker.objects.create(user=self.user)
        self.service = MagicMock(api_token='token')
        self.service.send_template_message.return_value = True
        patcher = patch('apps.notifications.signals.get_whatsapp_service', return_value=self.service)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _new_parcel(self):
        from apps.locker.models import Parcel
        return Parcel.objects.create(locker=self.locker, item_name='Kurta')

    def test_sent_only_after_commit(self):
        with self.captureOnCommitCallbacks(execute=True):
            self._new_parcel()
            self.service.send_template_message.assert_not_called()  # still inside the transaction
        self.service.send_template_message.assert_called_once()
        self.assertEqual(self.service.send_template_message.call_args.kwargs['template_name'], 'parcel_added')

    def test_not_sent_when_the_transaction_rolls_back(self):
        from django.db import transaction
        with self.captureOnCommitCallbacks(execute=True):
            try:
                with transaction.atomic():
                    self._new_parcel()
                    raise RuntimeError('later step failed')
            except RuntimeError:
                pass
        self.service.send_template_message.assert_not_called()

    def test_send_failure_does_not_break_the_commit(self):
        self.service.send_template_message.side_effect = ConnectionError('WhatsApp down')
        with self.captureOnCommitCallbacks(execute=True):
            parcel = self._new_parcel()
        parcel.refresh_from_db()  # saved fine; error only logged
