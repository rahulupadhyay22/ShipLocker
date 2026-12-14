"""Phone numbers are saved in normalized form (separators stripped), so a
separator-padded input that passes the 7-15 digit check can never exceed the
20-char phone columns. Before, the raw value was saved: on Postgres
"1-2-3-4-5-6-7-8-9-0-1-2-3-4-5" (29 chars) crashed the save with a 500.
SQLite doesn't enforce max_length, so these tests assert the stored value."""
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.forms import SavedAddressForm
from apps.accounts.models import Locker, User
from apps.shipments.forms import ShipmentCreateForm
from indiabox.validators import validate_phone

PADDED = '1-2-3-4-5-6-7-8-9-0-1-2-3-4-5'  # 15 digits, 29 chars


class ValidatePhoneReturnsNormalizedTests(SimpleTestCase):
    def test_returns_value_without_separators(self):
        self.assertEqual(validate_phone('+91 (987) 654-3210'), '+919876543210')
        self.assertEqual(validate_phone(PADDED), '123456789012345')

    def test_still_rejects_bad_numbers(self):
        for bad in ('12345', '1' * 16, 'abc1234567', '++919876543210'):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                validate_phone(bad)


class ProfilePhoneSavedNormalizedTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(email='phone@example.com', full_name='P', is_active=True)
        Locker.objects.create(user=self.user)
        self.client.force_login(self.user)

    def test_padded_phone_and_whatsapp_are_saved_normalized(self):
        self.client.post(reverse('accounts:profile'),
                         {'full_name': 'Phone Test', 'phone': PADDED, 'whatsapp_number': '+91 98765-43210'})
        self.user.refresh_from_db()
        self.assertEqual(self.user.phone, '123456789012345')
        self.assertEqual(self.user.whatsapp_number, '+919876543210')
        self.assertLessEqual(len(self.user.phone), 20)


class OtherFormsReturnNormalizedPhoneTests(SimpleTestCase):
    def _clean(self, form_cls, field, value, **init):
        form = form_cls(**init)
        form.cleaned_data = {field: value}
        return getattr(form, f'clean_{field}')()

    def test_shipment_recipient_phone(self):
        self.assertEqual(self._clean(ShipmentCreateForm, 'recipient_phone', PADDED), '123456789012345')

    def test_saved_address_recipient_phone(self):
        self.assertEqual(self._clean(SavedAddressForm, 'recipient_phone', PADDED), '123456789012345')

