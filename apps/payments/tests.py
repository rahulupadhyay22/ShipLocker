from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

from django.test import TestCase

from apps.payments.tax import calculate_gst


def _settings(company_state='Telangana', gst_rate_percent=Decimal('18.00')):
    return SimpleNamespace(company_state=company_state, gst_rate_percent=gst_rate_percent)


def _shipment(shipment_type='domestic', state='Telangana'):
    return SimpleNamespace(shipment_type=shipment_type, state=state)


class CalculateGstTests(TestCase):
    def test_international_is_zero_rated(self):
        result = calculate_gst(_shipment(shipment_type='international'), Decimal('1000.00'), _settings())
        self.assertTrue(result['is_zero_rated'])
        self.assertEqual(result['gst_rate'], Decimal('0.00'))
        self.assertEqual(result['cgst_amount'], Decimal('0.00'))
        self.assertEqual(result['sgst_amount'], Decimal('0.00'))
        self.assertEqual(result['igst_amount'], Decimal('0.00'))
        self.assertEqual(result['total_amount'], Decimal('1000.00'))

    def test_domestic_same_state_splits_cgst_sgst(self):
        result = calculate_gst(
            _shipment(shipment_type='domestic', state='Telangana'),
            Decimal('1000.00'),
            _settings(company_state='Telangana', gst_rate_percent=Decimal('18.00')),
        )
        self.assertFalse(result['is_zero_rated'])
        self.assertEqual(result['cgst_amount'], Decimal('90.00'))
        self.assertEqual(result['sgst_amount'], Decimal('90.00'))
        self.assertEqual(result['igst_amount'], Decimal('0.00'))
        self.assertEqual(result['total_amount'], Decimal('1180.00'))

    def test_domestic_same_state_case_and_whitespace_insensitive(self):
        result = calculate_gst(
            _shipment(shipment_type='domestic', state='  telangana  '),
            Decimal('1000.00'),
            _settings(company_state='TELANGANA', gst_rate_percent=Decimal('18.00')),
        )
        self.assertEqual(result['cgst_amount'], Decimal('90.00'))
        self.assertEqual(result['sgst_amount'], Decimal('90.00'))
        self.assertEqual(result['igst_amount'], Decimal('0.00'))

    def test_domestic_different_state_uses_igst(self):
        result = calculate_gst(
            _shipment(shipment_type='domestic', state='Maharashtra'),
            Decimal('1000.00'),
            _settings(company_state='Telangana', gst_rate_percent=Decimal('18.00')),
        )
        self.assertEqual(result['cgst_amount'], Decimal('0.00'))
        self.assertEqual(result['sgst_amount'], Decimal('0.00'))
        self.assertEqual(result['igst_amount'], Decimal('180.00'))
        self.assertEqual(result['total_amount'], Decimal('1180.00'))


from datetime import datetime

from django.utils import timezone

from apps.payments.services import generate_invoice_number
from apps.payments.models import Invoice
from apps.accounts.models import User
from apps.shipments.models import Shipment


def _make_shipment(user):
    return Shipment.objects.create(
        user=user, shipment_type='domestic', status='declaration_pending',
        recipient_name='Test Recipient', recipient_phone='9999999999',
        address_line1='Addr', city='Hyderabad', state='Telangana',
        postal_code='500001', country='India',
    )


class GenerateInvoiceNumberTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(email='invoice-number-test@example.com', is_active=True)

    def test_sequential_within_same_financial_year(self):
        first_date = timezone.make_aware(datetime(2026, 6, 1))
        second_date = timezone.make_aware(datetime(2026, 9, 1))

        first_number = generate_invoice_number(first_date)
        Invoice.objects.create(
            shipment=_make_shipment(self.user), invoice_number=first_number,
            invoice_date=first_date, customer_name='A', billing_address='addr',
            amount_paid=Decimal('100.00'), taxable_amount=Decimal('100.00'), total_amount=Decimal('100.00'),
        )
        second_number = generate_invoice_number(second_date)

        self.assertEqual(first_number, 'INV/2026-27/0001')
        self.assertEqual(second_number, 'INV/2026-27/0002')

    def test_new_financial_year_resets_prefix(self):
        fy_2026_date = timezone.make_aware(datetime(2026, 6, 1))
        fy_2027_date = timezone.make_aware(datetime(2027, 5, 1))  # FY 2027-28, since FY starts Apr 1

        fy_2026_number = generate_invoice_number(fy_2026_date)
        Invoice.objects.create(
            shipment=_make_shipment(self.user), invoice_number=fy_2026_number,
            invoice_date=fy_2026_date, customer_name='A', billing_address='addr',
            amount_paid=Decimal('100.00'), taxable_amount=Decimal('100.00'), total_amount=Decimal('100.00'),
        )
        fy_2027_number = generate_invoice_number(fy_2027_date)

        self.assertEqual(fy_2026_number, 'INV/2026-27/0001')
        self.assertEqual(fy_2027_number, 'INV/2027-28/0001')

    def test_march_is_still_previous_financial_year(self):
        march_date = timezone.make_aware(datetime(2027, 3, 15))
        number = generate_invoice_number(march_date)
        self.assertEqual(number, 'INV/2026-27/0001')


from unittest.mock import patch

from apps.notifications.models import AppSettings
from apps.payments.models import Payment
from apps.shipments.models import ShipmentDocument
from apps.payments.services import InvoiceService


class InvoiceServiceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(email='invoice-service-test@example.com', is_active=True)
        settings = AppSettings.get_settings()
        settings.company_legal_name = 'CamelTrunk Logistics Pvt Ltd'
        settings.company_gstin = '36AAAAA0000A1Z5'
        settings.company_pan = 'AAAAA0000A'
        settings.company_registered_address = 'Hyderabad, Telangana, India'
        settings.company_state = 'Telangana'
        settings.gst_rate_percent = Decimal('18.00')
        settings.save()

        self.shipment = _make_shipment(self.user)
        self.shipment.shipping_cost = Decimal('1000.00')
        self.shipment.save()

        Payment.objects.create(
            user=self.user, shipment=self.shipment, amount=Decimal('1000.00'),
            payment_method='razorpay', status='captured',
            razorpay_payment_id='pay_test123', paid_at=timezone.now(),
        )

        # Mark paid via update() (not save()) so these tests control
        # InvoiceService invocation directly, independent of the
        # payment_status signal wired up in Task 7.
        Shipment.objects.filter(pk=self.shipment.pk).update(payment_status='paid')
        self.shipment.refresh_from_db()

    def test_generate_for_shipment_creates_invoice_and_document(self):
        invoice = InvoiceService.generate_for_shipment(self.shipment, paid_at=timezone.now())

        self.assertIsNotNone(invoice)
        self.assertEqual(invoice.shipment, self.shipment)
        self.assertTrue(invoice.invoice_number.startswith('INV/'))
        self.assertEqual(invoice.customer_name, 'Test Recipient')
        self.assertEqual(invoice.payment_reference, 'pay_test123')
        self.assertEqual(invoice.shipping_amount, Decimal('1000.00'))
        self.assertEqual(invoice.cgst_amount, Decimal('90.00'))
        self.assertEqual(invoice.sgst_amount, Decimal('90.00'))
        self.assertTrue(invoice.pdf_document_url)

        doc = ShipmentDocument.objects.get(shipment=self.shipment, document_type='invoice')
        self.assertEqual(doc.document_url, invoice.pdf_document_url)

    def test_generate_for_shipment_is_idempotent(self):
        first = InvoiceService.generate_for_shipment(self.shipment, paid_at=timezone.now())
        second = InvoiceService.generate_for_shipment(self.shipment, paid_at=timezone.now())

        self.assertEqual(first.pk, second.pk)
        self.assertEqual(Invoice.objects.filter(shipment=self.shipment).count(), 1)
        self.assertEqual(ShipmentDocument.objects.filter(shipment=self.shipment, document_type='invoice').count(), 1)

    def test_upload_failure_leaves_no_partial_record(self):
        with patch('apps.payments.services.InvoiceService.upload_pdf', side_effect=Exception('Supabase timeout')):
            with self.assertRaises(Exception):
                InvoiceService.generate_for_shipment(self.shipment, paid_at=timezone.now())

        self.assertEqual(Invoice.objects.filter(shipment=self.shipment).count(), 0)
        self.assertEqual(ShipmentDocument.objects.filter(shipment=self.shipment, document_type='invoice').count(), 0)


class ShipmentPaidSignalTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(email='signal-test@example.com', is_active=True)
        settings = AppSettings.get_settings()
        settings.company_state = 'Telangana'
        settings.gst_rate_percent = Decimal('18.00')
        settings.save()

        self.shipment = _make_shipment(self.user)
        self.shipment.shipping_cost = Decimal('500.00')
        self.shipment.save()

    def test_marking_shipment_paid_generates_invoice(self):
        self.assertEqual(Invoice.objects.filter(shipment=self.shipment).count(), 0)

        self.shipment.payment_status = 'paid'
        self.shipment.paid_at = timezone.now()
        self.shipment.save()

        self.assertEqual(Invoice.objects.filter(shipment=self.shipment).count(), 1)

    def test_saving_an_already_paid_shipment_again_does_not_duplicate(self):
        self.shipment.payment_status = 'paid'
        self.shipment.paid_at = timezone.now()
        self.shipment.save()
        self.assertEqual(Invoice.objects.filter(shipment=self.shipment).count(), 1)

        # Unrelated field change while already paid — must not regenerate
        self.shipment.admin_notes = 'unrelated edit'
        self.shipment.save()
        self.assertEqual(Invoice.objects.filter(shipment=self.shipment).count(), 1)

    def test_invoice_generation_failure_does_not_raise_out_of_save(self):
        with patch('apps.payments.services.InvoiceService.upload_pdf', side_effect=Exception('Supabase down')):
            self.shipment.payment_status = 'paid'
            self.shipment.paid_at = timezone.now()
            self.shipment.save()  # must not raise

        self.assertEqual(Invoice.objects.filter(shipment=self.shipment).count(), 0)


from apps.accounts.models import Locker
from apps.payments.models import PersonalShopInvoice
from apps.payments.services import PersonalShopInvoiceService, generate_personal_shop_invoice_number
from apps.personal_shop.models import PersonalShopRequest, PersonalShopQuotation


def _make_personal_shop_request(user):
    locker = Locker.objects.create(user=user)
    return PersonalShopRequest.objects.create(
        locker=locker, request_type='custom_request', status='searching',
    )


def _make_personal_shop_quotation(req, **extra):
    return PersonalShopQuotation.objects.create(
        request=req, subtotal=Decimal('1000.00'), service_fee_amount=Decimal('100.00'),
        total_amount=Decimal('1100.00'), valid_until=timezone.now() + timedelta(hours=48),
        **extra,
    )


class PersonalShopInvoiceServiceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(email='ps-invoice-test@example.com', is_active=True)
        self.request = _make_personal_shop_request(self.user)
        self.quotation = _make_personal_shop_quotation(self.request)
        self.request.active_quotation = self.quotation
        self.request.save()

        Payment.objects.create(
            user=self.user, personal_shop_request=self.request, amount=Decimal('1100.00'),
            payment_method='razorpay', status='captured',
            razorpay_payment_id='pay_ps_test123', paid_at=timezone.now(),
        )

    def test_generate_for_request_creates_invoice(self):
        invoice = PersonalShopInvoiceService.generate_for_request(self.request)

        self.assertIsNotNone(invoice)
        self.assertEqual(invoice.quotation, self.quotation)
        self.assertTrue(invoice.invoice_number.startswith('TA-INV/'))
        self.assertEqual(invoice.total_amount, Decimal('1100.00'))
        self.assertEqual(invoice.payment_reference, 'pay_ps_test123')
        self.assertTrue(invoice.pdf_document_url)

    def test_generate_for_request_is_idempotent(self):
        first = PersonalShopInvoiceService.generate_for_request(self.request)
        second = PersonalShopInvoiceService.generate_for_request(self.request)

        self.assertEqual(first.pk, second.pk)
        self.assertEqual(PersonalShopInvoice.objects.filter(quotation=self.quotation).count(), 1)

    def test_upload_failure_leaves_no_partial_record(self):
        with patch('apps.payments.services.PersonalShopInvoiceService.upload_pdf', side_effect=Exception('Supabase timeout')):
            with self.assertRaises(Exception):
                PersonalShopInvoiceService.generate_for_request(self.request)

        self.assertEqual(PersonalShopInvoice.objects.filter(quotation=self.quotation).count(), 0)


class PersonalShopRequestPaidSignalTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(email='ps-signal-test@example.com', is_active=True)
        self.request = _make_personal_shop_request(self.user)
        self.quotation = _make_personal_shop_quotation(self.request)
        self.request.active_quotation = self.quotation
        self.request.save()

    def test_marking_request_paid_generates_invoice(self):
        self.assertEqual(PersonalShopInvoice.objects.filter(quotation=self.quotation).count(), 0)

        self.request.status = 'paid'
        self.request.save()

        self.assertEqual(PersonalShopInvoice.objects.filter(quotation=self.quotation).count(), 1)

    def test_saving_an_already_paid_request_again_does_not_duplicate(self):
        self.request.status = 'paid'
        self.request.save()
        self.assertEqual(PersonalShopInvoice.objects.filter(quotation=self.quotation).count(), 1)

        self.request.refund_required = False
        self.request.save()
        self.assertEqual(PersonalShopInvoice.objects.filter(quotation=self.quotation).count(), 1)

    def test_invoice_generation_failure_does_not_raise_out_of_save(self):
        with patch(
            'apps.payments.services.PersonalShopInvoiceService.upload_pdf',
            side_effect=Exception('Supabase down'),
        ):
            self.request.status = 'paid'
            self.request.save()  # must not raise

        self.assertEqual(PersonalShopInvoice.objects.filter(quotation=self.quotation).count(), 0)


from django.urls import reverse as django_reverse


class CreatePaymentOrderConsolidationFeeTests(TestCase):
    """Regression test for the consolidation_fee billing gap: total_due
    must include consolidation_fee, not just shipping + pending storage."""

    def setUp(self):
        self.user = User.objects.create(email='consolidation-bug@example.com', is_active=True)
        self.locker = Locker.objects.create(user=self.user, plan_type='free')
        self.shipment = Shipment.objects.create(
            user=self.user,
            shipment_type='international',
            status='pending_payment',
            recipient_name='Jane Doe',
            address_line1='1 Test Street',
            city='Testville',
            state='Test State',
            postal_code='12345',
            country='United States',
            shipping_cost=Decimal('800.00'),
            consolidation_fee=Decimal('300.00'),
            currency='INR',
        )
        self.client.force_login(self.user)
        self.url = django_reverse('payments:create_order', kwargs={'shipment_pk': self.shipment.pk})

    def test_total_due_includes_consolidation_fee(self):
        p1, p2, p3 = _enable_razorpay('order_consolidation_1')
        with p1, p2, p3:
            response = self.client.post(self.url)

        self.assertEqual(response.status_code, 200)
        data = response.json()
        # 800 shipping + 300 consolidation = 1100.00 -> 110000 paise
        self.assertEqual(data['amount'], 110000)

        payment = Payment.objects.get(shipment=self.shipment)
        self.assertEqual(payment.amount, Decimal('1100.00'))


from datetime import date

from apps.locker.models import Batch, Parcel
from apps.payments.models import BatchCharge


def _make_batch_charge(locker, amount, amount_standard, charge_date=None):
    batch = Batch.objects.create(
        locker=locker, plan_type_at_creation=locker.plan_type, quota_year=2026,
        batch_status='active_chargeable', first_parcel_received_date=date(2026, 1, 1),
        free_storage_end_date=None, current_parcel_count=1,
    )
    return BatchCharge.objects.create(
        batch=batch, charge_date=charge_date or date(2026, 1, 1),
        parcel_count_snapshot=1, amount=amount, amount_standard=amount_standard,
    )


class BatchChargeDiscountAmountTests(TestCase):
    """BatchCharge.discount_amount: 0 for pre-existing rows (amount_standard
    is NULL), computed correctly when both fields are set, never negative."""

    def setUp(self):
        self.user = User.objects.create(email='batchcharge-discount@example.com', is_active=True)
        self.locker = Locker.objects.create(user=self.user, plan_type='paid')

    def test_amount_standard_none_returns_zero(self):
        charge = _make_batch_charge(self.locker, amount=Decimal('100.00'), amount_standard=None)
        self.assertEqual(charge.discount_amount, Decimal('0.00'))

    def test_computes_discount_when_both_set(self):
        charge = _make_batch_charge(self.locker, amount=Decimal('80.00'), amount_standard=Decimal('100.00'))
        self.assertEqual(charge.discount_amount, Decimal('20.00'))

    def test_never_negative(self):
        # amount > amount_standard should never happen in practice, but the
        # property must not return a negative value if it somehow does.
        charge = _make_batch_charge(self.locker, amount=Decimal('120.00'), amount_standard=Decimal('100.00'))
        self.assertEqual(charge.discount_amount, Decimal('0.00'))


# ---------------------------------------------------------------------------
# Task 5: Premium subscription checkout & renewal lifecycle
# ---------------------------------------------------------------------------

import hmac
import hashlib
import json
from unittest.mock import PropertyMock

from django.urls import reverse

from apps.payments.services import RazorpayService
from apps.payments.views import _activate_premium_subscription
from apps.locker.services import batch_billing


def _enable_razorpay(order_id='order_premium_test'):
    """Returns the three patch objects needed to make RazorpayService
    behave as configured+enabled, with create_order returning a fixed
    order id. Caller enters them as a context manager / decorator."""
    return (
        patch('apps.payments.services.RazorpayService.is_enabled', new_callable=PropertyMock, return_value=True),
        patch('apps.payments.services.RazorpayService.key_id', new_callable=PropertyMock, return_value='rzp_test_key'),
        patch('apps.payments.services.RazorpayService.create_order', return_value={'id': order_id}),
    )


class CreatePremiumSubscriptionOrderViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(email='premium-checkout@example.com', is_active=True)
        self.locker = Locker.objects.create(user=self.user)
        self.client.force_login(self.user)
        settings = AppSettings.get_settings()
        settings.premium_annual_price = Decimal('2999.00')
        settings.save()
        self.url = reverse('payments:premium_create_order')

    def test_creates_order_and_pending_payment(self):
        p1, p2, p3 = _enable_razorpay('order_premium_1')
        with p1, p2, p3:
            response = self.client.post(self.url)

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['order_id'], 'order_premium_1')
        self.assertEqual(data['amount'], 299900)

        payment = Payment.objects.get(user=self.user, payment_type='premium_subscription')
        self.assertEqual(payment.status, 'pending')
        self.assertEqual(payment.amount, Decimal('2999.00'))
        self.assertEqual(payment.razorpay_order_id, 'order_premium_1')

    def test_duplicate_post_within_window_returns_same_order(self):
        p1, p2, p3 = _enable_razorpay('order_premium_2')
        with p1, p2, p3:
            first = self.client.post(self.url)
            second = self.client.post(self.url)

        self.assertEqual(first.json()['order_id'], second.json()['order_id'])
        self.assertEqual(
            Payment.objects.filter(user=self.user, payment_type='premium_subscription').count(), 1
        )


class ActivatePremiumSubscriptionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(email='premium-activate@example.com', is_active=True)
        self.locker = Locker.objects.create(user=self.user)

    def _payment(self):
        return Payment.objects.create(
            user=self.user, amount=Decimal('2999.00'), payment_type='premium_subscription',
            payment_method='razorpay', status='captured', paid_at=timezone.now(),
        )

    def test_first_time_purchase_sets_plan_and_expiry(self):
        today = timezone.localdate()
        _activate_premium_subscription(self._payment())

        self.locker.refresh_from_db()
        self.assertEqual(self.locker.plan_type, 'paid')
        self.assertEqual(self.locker.premium_expires_at, today + timedelta(days=365))

    def test_early_renewal_extends_from_current_expiry_not_today(self):
        today = timezone.localdate()
        self.locker.plan_type = 'paid'
        self.locker.premium_expires_at = today + timedelta(days=100)
        self.locker.save()

        _activate_premium_subscription(self._payment())

        self.locker.refresh_from_db()
        self.assertEqual(self.locker.premium_expires_at, today + timedelta(days=100 + 365))

    def test_renewal_during_grace_period_resolves_grace_and_pending_batch(self):
        today = timezone.localdate()
        self.locker.plan_type = 'paid'
        self.locker.premium_expires_at = today - timedelta(days=2)
        self.locker.save()
        batch_billing.enter_grace_period(self.locker, today)
        self.locker.refresh_from_db()
        self.assertIsNotNone(self.locker.payment_grace_until)

        batch = Batch.objects.create(
            locker=self.locker, plan_type_at_creation='paid', quota_year=today.year,
            batch_status='pending', first_parcel_received_date=today,
            free_storage_end_date=today + timedelta(days=30), current_parcel_count=1,
        )

        _activate_premium_subscription(self._payment())

        self.locker.refresh_from_db()
        batch.refresh_from_db()
        self.assertIsNone(self.locker.payment_grace_until)
        self.assertEqual(self.locker.plan_type, 'paid')
        self.assertEqual(self.locker.premium_expires_at, today + timedelta(days=365))
        self.assertEqual(batch.batch_status, 'active_free')


class VerifyPaymentViewPremiumIdempotencyTests(TestCase):
    """The most important test in this task: VerifyPaymentView.post must
    not double-extend premium_expires_at if called twice for the same
    already-captured payment (retried/double-fired verify request)."""

    def setUp(self):
        self.user = User.objects.create(email='premium-verify@example.com', is_active=True)
        self.locker = Locker.objects.create(user=self.user)
        self.client.force_login(self.user)
        self.payment = Payment.objects.create(
            user=self.user, amount=Decimal('2999.00'), payment_type='premium_subscription',
            payment_method='razorpay', status='pending', razorpay_order_id='order_verify_1',
        )
        self.url = reverse('payments:verify')
        self.body = {
            'razorpay_order_id': 'order_verify_1',
            'razorpay_payment_id': 'pay_verify_1',
            'razorpay_signature': 'sig_verify_1',
        }

    def test_double_verify_extends_expiry_exactly_once(self):
        today = timezone.localdate()
        with patch('apps.payments.services.RazorpayService.verify_payment_signature', return_value=True):
            first = self.client.post(self.url, data=json.dumps(self.body), content_type='application/json')
            second = self.client.post(self.url, data=json.dumps(self.body), content_type='application/json')

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json()['status'], 'success')
        self.assertEqual(second.json()['status'], 'success')

        self.locker.refresh_from_db()
        self.assertEqual(self.locker.plan_type, 'paid')
        self.assertEqual(self.locker.premium_expires_at, today + timedelta(days=365))

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'captured')


class RazorpayWebhookPremiumDoubleDeliveryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(email='premium-webhook@example.com', is_active=True)
        self.locker = Locker.objects.create(user=self.user)
        self.payment = Payment.objects.create(
            user=self.user, amount=Decimal('2999.00'), payment_type='premium_subscription',
            payment_method='razorpay', status='pending', razorpay_order_id='order_webhook_1',
        )
        settings = AppSettings.get_settings()
        settings.razorpay_webhook_secret = 'test_webhook_secret'
        settings.save()

        self.url = reverse('payments:razorpay_webhook')
        self.payload = json.dumps({
            'event': 'payment.captured',
            'payload': {'payment': {'entity': {'order_id': 'order_webhook_1', 'id': 'pay_webhook_1'}}},
        }).encode('utf-8')
        self.signature = hmac.new(
            b'test_webhook_secret', self.payload, hashlib.sha256
        ).hexdigest()

    def test_same_webhook_delivered_twice_extends_expiry_once(self):
        today = timezone.localdate()
        first = self.client.post(
            self.url, data=self.payload, content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=self.signature,
        )
        second = self.client.post(
            self.url, data=self.payload, content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=self.signature,
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)

        self.locker.refresh_from_db()
        self.assertEqual(self.locker.plan_type, 'paid')
        self.assertEqual(self.locker.premium_expires_at, today + timedelta(days=365))


import threading

from django.test import Client, TransactionTestCase, skipUnlessDBFeature


@skipUnlessDBFeature('has_select_for_update')
class RazorpayWebhookConcurrentCaptureTests(TransactionTestCase):
    """Genuine concurrency test for the RazorpayWebhookView.post fix (lock ->
    check -> mutate, mirroring VerifyPaymentView), NOT just sequential
    double-delivery (RazorpayWebhookPremiumDoubleDeliveryTests above already
    covers that and is not what's broken here).

    This repo's test database is a real hosted Postgres (Supabase, reached
    via DATABASE_POOLER_URL / PgBouncer transaction pooling) — confirmed
    empirically by running `manage.py test --keepdb`, which connects
    successfully and runs migrations against it. Row-level locks taken with
    select_for_update() are therefore real locks enforced by Postgres, not a
    SQLite no-op. This test relies on that: it uses two real threads (each
    gets its own DB connection, as Django connections are thread-local) and
    TransactionTestCase (so writes actually commit and are visible across
    connections, unlike plain TestCase's per-test rollback).

    Mechanism: _mark_batch_charges_paid is patched so the first caller to
    reach it (i.e. the first thread to win the SELECT ... FOR UPDATE lock and
    enter the atomic block) blocks there on an Event, holding its transaction
    -- and therefore the row lock -- open. Only once that thread is confirmed
    to be holding the lock is the second thread started; its own
    select_for_update() then must genuinely block at the database level until
    the first thread's transaction commits. This is what would fail (both
    threads reading status='pending' and both calling
    _activate_premium_subscription, double-extending premium_expires_at) on
    the unfixed code -- the unfixed code did the status check with a plain
    unlocked .get() before ever entering transaction.atomic(), so there was no
    lock to block thread two.

    Environment caveat: being a TransactionTestCase, this class flushes every
    table on teardown instead of rolling back (Django orders TransactionTestCase
    classes after plain TestCase classes within one run, so this is harmless
    within a single `manage.py test` invocation). But this repo's Postgres
    test database can only be created with `--keepdb` (creating it fresh fails
    on a template1 collation mismatch unrelated to this feature), so the flush
    from this class persists into the *next* invocation's test database and
    wipes data-migration-seeded rows other tests depend on (notably
    apps/content/migrations/0010_seed_service_charge_codes.py's ServiceCharge
    rows, which apps.personal_shop's SuggestedServiceFeePricingTests reads).
    If a fresh `--keepdb` run shows unrelated pricing-lookup tests returning
    None, re-apply that migration's seed_charges(apps, None) against the kept
    test_postgres database before re-running."""

    @classmethod
    def tearDownClass(cls):
        # TransactionTestCase truncates every table (not just the ones this
        # class writes to) once its last test method finishes — including
        # apps.content.ServiceCharge rows seeded by data migration
        # apps/content/migrations/0010_seed_service_charge_codes.py, which
        # apps.personal_shop's pricing tests depend on. Restore that seed
        # data here (same codes/amounts, get_or_create so this is a no-op
        # if the rows already exist) so this class doesn't leave the
        # suite's shared fixtures broken for whatever test runs next.
        super().tearDownClass()
        from apps.content.models import ServiceCharge

        for code, amount, charge_type, rate in [
            ('trunkassist_product_link', '199.00', 'percentage', '5.00'),
            ('trunkassist_image_search', '299.00', 'percentage', '6.00'),
            ('trunkassist_cart_screenshot', '299.00', 'percentage', '6.00'),
            ('trunkassist_boutique_purchase', '399.00', 'percentage', '7.00'),
            ('trunkassist_local_shop_purchase', '499.00', 'flat', None),
            ('trunkassist_custom_request', '499.00', 'flat', None),
        ]:
            ServiceCharge.objects.get_or_create(
                code=code,
                defaults={
                    'name': code, 'charge_type': charge_type, 'percentage_rate': rate,
                    'amount': amount, 'currency': 'INR', 'is_active': True,
                },
            )

    def setUp(self):
        self.user = User.objects.create(email='premium-webhook-race@example.com', is_active=True)
        self.locker = Locker.objects.create(user=self.user)
        self.payment = Payment.objects.create(
            user=self.user, amount=Decimal('2999.00'), payment_type='premium_subscription',
            payment_method='razorpay', status='pending', razorpay_order_id='order_webhook_race',
        )
        settings = AppSettings.get_settings()
        settings.razorpay_webhook_secret = 'test_webhook_secret_race'
        settings.save()

        self.url = reverse('payments:razorpay_webhook')
        self.payload = json.dumps({
            'event': 'payment.captured',
            'payload': {'payment': {'entity': {'order_id': 'order_webhook_race', 'id': 'pay_webhook_race'}}},
        }).encode('utf-8')
        self.signature = hmac.new(
            b'test_webhook_secret_race', self.payload, hashlib.sha256
        ).hexdigest()

    def test_concurrent_webhook_deliveries_extend_expiry_only_once(self):
        from apps.payments.views import _mark_batch_charges_paid as real_mark_batch_charges_paid

        today = timezone.localdate()
        locked_event = threading.Event()
        release_event = threading.Event()

        def paced_mark_batch_charges_paid(payment):
            # Signal that we're inside the atomic block holding the row lock,
            # then wait so the second thread's select_for_update() has time
            # to hit the database and genuinely block on that lock.
            locked_event.set()
            release_event.wait(timeout=5)
            return real_mark_batch_charges_paid(payment)

        results = {}

        def deliver(name):
            client = Client()
            response = client.post(
                self.url, data=self.payload, content_type='application/json',
                HTTP_X_RAZORPAY_SIGNATURE=self.signature,
            )
            results[name] = response.status_code

        with patch('apps.payments.views._mark_batch_charges_paid', side_effect=paced_mark_batch_charges_paid) as mock_mark:
            t1 = threading.Thread(target=deliver, args=('t1',))
            t1.start()

            # Wait until t1 is inside the locked transaction before starting t2.
            self.assertTrue(locked_event.wait(timeout=5), "t1 never reached the locked section")
            t2 = threading.Thread(target=deliver, args=('t2',))
            t2.start()

            # Give t2 a moment to actually issue its SELECT ... FOR UPDATE and
            # block on it at the database level, then let t1 finish + commit.
            import time
            time.sleep(0.5)
            release_event.set()

            t1.join(timeout=10)
            t2.join(timeout=10)

        self.assertEqual(results.get('t1'), 200)
        self.assertEqual(results.get('t2'), 200)
        # Only the winner of the lock should have run the capture/dispatch path.
        self.assertEqual(mock_mark.call_count, 1)

        self.locker.refresh_from_db()
        self.assertEqual(self.locker.plan_type, 'paid')
        self.assertEqual(self.locker.premium_expires_at, today + timedelta(days=365))

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'captured')


class ComputeAddonAmountTests(TestCase):
    def setUp(self):
        # addon_* ServiceCharge rows are seeded by
        # apps/content/migrations/0013_seed_addon_service_charges.py.
        self.user = User.objects.create(email='addon-pricing@example.com', is_active=True)
        self.locker = Locker.objects.create(user=self.user)
        self.parcel_a = Parcel.objects.create(
            locker=self.locker, item_name='Watch', status='approved', item_price=Decimal('4000.00'),
        )
        self.parcel_b = Parcel.objects.create(
            locker=self.locker, item_name='Bag', status='approved', item_price=Decimal('1000.00'),
        )

    def tearDown(self):
        # Clear addon service charge cache since some tests modify it
        # and TestCase doesn't automatically clear cache between methods
        from apps.content.services import invalidate_service_charge_cache
        from apps.payments.services import ADDON_SERVICE_CHARGE_CODES
        for addon_code in ADDON_SERVICE_CHARGE_CODES.values():
            invalidate_service_charge_cache(addon_code)
        super().tearDown()

    def test_insurance_percentage_above_floor(self):
        from apps.payments.services import _compute_addon_amount
        # sum = 5000, 2% = 100.00, above the 99.00 floor
        amount = _compute_addon_amount('insurance', [self.parcel_a, self.parcel_b])
        self.assertEqual(amount, Decimal('100.00'))

    def test_insurance_percentage_below_floor_uses_floor(self):
        from apps.payments.services import _compute_addon_amount
        cheap_parcel = Parcel.objects.create(
            locker=self.locker, item_name='Pen', status='approved', item_price=Decimal('500.00'),
        )
        # 500 * 2% = 10.00, below the 99.00 floor
        amount = _compute_addon_amount('insurance', [cheap_parcel])
        self.assertEqual(amount, Decimal('99.00'))

    def test_insurance_with_no_parcels_uses_floor(self):
        from apps.payments.services import _compute_addon_amount
        amount = _compute_addon_amount('insurance', [])
        self.assertEqual(amount, Decimal('99.00'))

    def test_flat_addon_returns_configured_amount(self):
        from apps.payments.services import _compute_addon_amount
        self.assertEqual(_compute_addon_amount('gift_wrapping'), Decimal('99.00'))
        self.assertEqual(_compute_addon_amount('extra_photos'), Decimal('149.00'))
        self.assertEqual(_compute_addon_amount('priority_packing'), Decimal('299.00'))

    def test_unconfigured_addon_returns_none(self):
        from apps.content.models import ServiceCharge
        from apps.payments.services import _compute_addon_amount
        ServiceCharge.objects.filter(code='addon_gift_wrapping').update(is_active=False)
        from apps.content.services import invalidate_service_charge_cache
        invalidate_service_charge_cache('addon_gift_wrapping')  # .update() bypasses the save signal
        self.assertIsNone(_compute_addon_amount('gift_wrapping'))


class GetAddonOptionsTests(TestCase):
    def tearDown(self):
        # Clear addon service charge cache since some tests modify it
        # and TestCase doesn't automatically clear cache between methods
        from apps.content.services import invalidate_service_charge_cache
        from apps.payments.services import ADDON_SERVICE_CHARGE_CODES
        for addon_code in ADDON_SERVICE_CHARGE_CODES.values():
            invalidate_service_charge_cache(addon_code)
        super().tearDown()

    def test_returns_all_four_configured_addons(self):
        from apps.payments.services import get_addon_options
        options = get_addon_options()
        codes = {opt['code'] for opt in options}
        self.assertEqual(codes, {'insurance', 'extra_photos', 'priority_packing', 'gift_wrapping'})

    def test_excludes_addon_with_no_active_service_charge(self):
        from apps.content.models import ServiceCharge
        from apps.content.services import invalidate_service_charge_cache
        from apps.payments.services import get_addon_options

        ServiceCharge.objects.filter(code='addon_priority_packing').update(is_active=False)
        invalidate_service_charge_cache('addon_priority_packing')

        options = get_addon_options()
        codes = {opt['code'] for opt in options}
        self.assertNotIn('priority_packing', codes)
        self.assertEqual(len(options), 3)

    def test_insurance_option_carries_rate_and_floor(self):
        from apps.payments.services import get_addon_options
        options = {opt['code']: opt for opt in get_addon_options()}
        insurance = options['insurance']
        self.assertEqual(insurance['charge_type'], 'percentage')
        self.assertEqual(insurance['rate'], 2.0)
        self.assertEqual(insurance['floor_or_amount'], 99.0)

    def test_flat_option_has_no_rate(self):
        from apps.payments.services import get_addon_options
        options = {opt['code']: opt for opt in get_addon_options()}
        self.assertIsNone(options['gift_wrapping']['rate'])
        self.assertEqual(options['gift_wrapping']['floor_or_amount'], 99.0)


class CreatePaymentOrderAddonsTests(TestCase):
    def setUp(self):
        from apps.shipments.models import ShipmentAddon
        self.user = User.objects.create(email='addons-checkout@example.com', is_active=True)
        Locker.objects.create(user=self.user, plan_type='free')
        self.shipment = Shipment.objects.create(
            user=self.user, shipment_type='international', status='pending_payment',
            recipient_name='Jane Doe', address_line1='1 Test Street', city='Testville',
            state='Test State', postal_code='12345', country='United States',
            shipping_cost=Decimal('800.00'), consolidation_fee=Decimal('300.00'), currency='INR',
        )
        ShipmentAddon.objects.create(shipment=self.shipment, code='gift_wrapping', amount=Decimal('99.00'))
        self.client.force_login(self.user)
        self.url = reverse('payments:create_order', kwargs={'shipment_pk': self.shipment.pk})

    def test_total_due_includes_addons(self):
        p1, p2, p3 = _enable_razorpay('order_addons_1')
        with p1, p2, p3:
            response = self.client.post(self.url)
        self.assertEqual(response.status_code, 200)
        # 800 + 300 + 99 = 1199.00 -> 119900 paise
        self.assertEqual(response.json()['amount'], 119900)

    def test_displayed_total_equals_charged_total_with_every_fee_present(self):
        """Regression guard for the consolidation_fee billing gap: proves
        the two independent calculations (display math vs. charge math)
        agree, not just that each one's own formula looks right in
        isolation -- that's what let them drift apart the first time."""
        from django.utils import timezone
        from apps.shipments.views import _payment_summary
        from apps.locker.models import Batch
        from apps.payments.models import BatchCharge

        # Batch lives in apps.locker.models (the storage-billing unit), not
        # apps.payments.models -- BatchCharge (the per-day line item) is the
        # one that lives in payments. Required fields per apps/locker/models.py:
        # plan_type_at_creation, quota_year, first_parcel_received_date.
        batch = Batch.objects.create(
            locker=self.shipment.user.locker,
            plan_type_at_creation='free',
            quota_year=timezone.now().year,
            first_parcel_received_date=timezone.now().date(),
        )
        BatchCharge.objects.create(
            batch=batch, charge_date=timezone.now().date(),
            parcel_count_snapshot=1, amount=Decimal('50.00'), status='pending',
        )

        displayed = _payment_summary(self.shipment)['shipment_amount_due']

        p1, p2, p3 = _enable_razorpay('order_addons_2')
        with p1, p2, p3:
            response = self.client.post(self.url)
        charged = Decimal(str(response.json()['amount'])) / 100

        self.assertEqual(displayed, charged)


class CreatePaymentOrderWaivedConsolidationAddonLabelTests(TestCase):
    """Regression test: a Premium shipment with consolidation_fee waived to
    0 but a purchased add-on must not have its charge mislabeled as
    'consolidation', and notes['consolidation_due'] must not report the
    add-on amount under the consolidation key."""

    def setUp(self):
        from apps.shipments.models import ShipmentAddon
        self.user = User.objects.create(email='waived-consolidation@example.com', is_active=True)
        Locker.objects.create(user=self.user, plan_type='premium')
        # Not yet paid, shipping due, and consolidation_fee waived to 0
        # (Premium plan) -- the purchased add-on is the only fee that
        # should be labeled 'add-ons' rather than folded into 'consolidation'.
        # (Add-ons are only ever created at shipment-creation time, before
        # the first payment -- there's no flow that adds one to an already-
        # 'paid' shipment, so this scenario is deliberately unpaid; see
        # CreatePaymentOrderAddonsAlreadyPaidTests below for the paid case.)
        self.shipment = Shipment.objects.create(
            user=self.user, shipment_type='international', status='pending_payment',
            payment_status='unpaid',
            recipient_name='Jane Doe', address_line1='1 Test Street', city='Testville',
            state='Test State', postal_code='12345', country='United States',
            shipping_cost=Decimal('800.00'), consolidation_fee=Decimal('0.00'), currency='INR',
        )
        ShipmentAddon.objects.create(shipment=self.shipment, code='gift_wrapping', amount=Decimal('99.00'))
        self.client.force_login(self.user)
        self.url = reverse('payments:create_order', kwargs={'shipment_pk': self.shipment.pk})

    def test_description_and_notes_attribute_charge_to_addons_not_consolidation(self):
        p1, p2, p3 = _enable_razorpay('order_waived_consolidation_1')
        with p1, p2, p3:
            response = self.client.post(self.url)

        self.assertEqual(response.status_code, 200)
        # Shipping (800) + the add-on (99), consolidation waived to 0: 89900 paise
        self.assertEqual(response.json()['amount'], 89900)

        payment = Payment.objects.get(shipment=self.shipment)
        self.assertEqual(payment.amount, Decimal('899.00'))
        self.assertNotIn('consolidation', payment.description.lower())
        self.assertIn('add-ons', payment.description.lower())

        notes = json.loads(payment.notes)
        self.assertEqual(notes['consolidation_due'], '0.00')
        self.assertEqual(Decimal(notes['addons_due']), Decimal('99.00'))


class CreatePaymentOrderAddonsAlreadyPaidTests(TestCase):
    """Regression test: once a shipment is paid, its add-ons must not be
    re-charged if CreatePaymentOrderView is hit again (e.g. a new pending
    storage charge on the locker triggers another order) -- mirrors the
    existing shipping_due/consolidation_fee_due behavior, and matches
    _payment_summary()'s displayed shipment_amount_due, which already zeros
    unpaid_charges (including addons_amount) once payment_status == 'paid'."""

    def setUp(self):
        from apps.shipments.models import ShipmentAddon
        from apps.payments.models import BatchCharge
        from apps.locker.models import Batch

        self.user = User.objects.create(email='addons-already-paid@example.com', is_active=True)
        self.locker = Locker.objects.create(user=self.user, plan_type='free')
        self.shipment = Shipment.objects.create(
            user=self.user, shipment_type='international', status='packing',
            payment_status='paid',
            recipient_name='Jane Doe', address_line1='1 Test Street', city='Testville',
            state='Test State', postal_code='12345', country='United States',
            shipping_cost=Decimal('800.00'), consolidation_fee=Decimal('300.00'), currency='INR',
        )
        ShipmentAddon.objects.create(shipment=self.shipment, code='gift_wrapping', amount=Decimal('99.00'))

        batch = Batch.objects.create(
            locker=self.locker, plan_type_at_creation='free',
            quota_year=timezone.now().year, first_parcel_received_date=timezone.now().date(),
        )
        BatchCharge.objects.create(
            batch=batch, charge_date=timezone.now().date(),
            parcel_count_snapshot=1, amount=Decimal('50.00'), status='pending',
        )

        self.client.force_login(self.user)
        self.url = reverse('payments:create_order', kwargs={'shipment_pk': self.shipment.pk})

    def test_only_new_pending_storage_is_charged_not_the_already_paid_addon(self):
        p1, p2, p3 = _enable_razorpay('order_already_paid_1')
        with p1, p2, p3:
            response = self.client.post(self.url)

        self.assertEqual(response.status_code, 200)
        # Only the new pending storage charge (50.00) -- shipping,
        # consolidation, and the add-on were all already paid: 5000 paise
        self.assertEqual(response.json()['amount'], 5000)
        payment = Payment.objects.get(shipment=self.shipment)
        self.assertEqual(payment.amount, Decimal('50.00'))


class PaymentReplayProtectionTests(TestCase):
    """C1: a captured/refunded payment must never re-run capture side effects,
    whether via a bad-signature verify flipping it to 'failed' first, a
    re-verify on a refunded payment, or a late payment.failed webhook."""

    def setUp(self):
        # Rate-limit counters live in the cache; don't let this class's
        # webhook calls bleed into (or be blocked by) other test classes.
        from django.core.cache import cache
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.create(email='replay@example.com', is_active=True)
        self.locker = Locker.objects.create(user=self.user)
        self.client.force_login(self.user)
        self.payment = Payment.objects.create(
            user=self.user, amount=Decimal('2999.00'), payment_type='premium_subscription',
            payment_method='razorpay', status='pending', razorpay_order_id='order_replay_1',
        )
        self.url = reverse('payments:verify')
        self.body = json.dumps({
            'razorpay_order_id': 'order_replay_1',
            'razorpay_payment_id': 'pay_replay_1',
            'razorpay_signature': 'sig_replay_1',
        })
        settings = AppSettings.get_settings()
        settings.razorpay_webhook_secret = 'test_webhook_secret'
        settings.save()

    def _verify(self, valid):
        with patch('apps.payments.services.RazorpayService.verify_payment_signature', return_value=valid):
            return self.client.post(self.url, data=self.body, content_type='application/json')

    def _webhook(self, event):
        payload = json.dumps({
            'event': event,
            'payload': {'payment': {'entity': {'order_id': 'order_replay_1', 'id': 'pay_replay_1'}}},
        }).encode('utf-8')
        sig = hmac.new(b'test_webhook_secret', payload, hashlib.sha256).hexdigest()
        resp = self.client.post(
            reverse('payments:razorpay_webhook'), data=payload,
            content_type='application/json', HTTP_X_RAZORPAY_SIGNATURE=sig,
        )
        self.assertEqual(resp.status_code, 200)
        return resp

    def test_bad_then_good_signature_loop_extends_once(self):
        today = timezone.localdate()
        self.assertEqual(self._verify(True).status_code, 200)
        for _ in range(3):
            self.assertEqual(self._verify(False).status_code, 400)
            self.payment.refresh_from_db()
            self.assertEqual(self.payment.status, 'captured')
            self._verify(True)

        self.locker.refresh_from_db()
        self.assertEqual(self.locker.premium_expires_at, today + timedelta(days=365))

    def test_refunded_payment_cannot_be_recaptured(self):
        self.payment.status = 'refunded'
        self.payment.save()
        self._verify(True)
        self._webhook('payment.captured')

        self.payment.refresh_from_db()
        self.locker.refresh_from_db()
        self.assertEqual(self.payment.status, 'refunded')
        self.assertNotEqual(self.locker.plan_type, 'paid')

    def test_late_failed_webhook_does_not_overwrite_capture(self):
        today = timezone.localdate()
        self._verify(True)
        self._webhook('payment.failed')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'captured')

        self._webhook('payment.captured')
        self.locker.refresh_from_db()
        self.assertEqual(self.locker.premium_expires_at, today + timedelta(days=365))

    def test_failed_attempt_then_successful_retry_still_captures(self):
        self._webhook('payment.failed')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'failed')

        self.assertEqual(self._verify(True).status_code, 200)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'captured')


class StaleShipmentOrderTests(TestCase):
    """H2: paying an old Razorpay order whose amount no longer matches the
    shipment (e.g. created on Economy, then switched to Express) must not
    mark the shipment paid. The money is recorded as captured and flagged
    for refund."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.create(email='stale-order@example.com', is_active=True)
        self.locker = Locker.objects.create(user=self.user, plan_type='free')
        self.shipment = Shipment.objects.create(
            user=self.user, shipment_type='international', status='pending_payment',
            recipient_name='Jane Doe', address_line1='1 Test Street', city='Testville',
            state='Test State', postal_code='12345', country='United States',
            shipping_cost=Decimal('500.00'), currency='INR',
        )
        self.client.force_login(self.user)
        self.create_url = django_reverse('payments:create_order', kwargs={'shipment_pk': self.shipment.pk})

    def _create_order(self, order_id):
        p1, p2, p3 = _enable_razorpay(order_id)
        with p1, p2, p3:
            resp = self.client.post(self.create_url)
        self.assertEqual(resp.status_code, 200)
        return Payment.objects.get(razorpay_order_id=order_id)

    def _verify(self, order_id):
        body = json.dumps({
            'razorpay_order_id': order_id,
            'razorpay_payment_id': f'pay_{order_id}',
            'razorpay_signature': 'sig',
        })
        with patch('apps.payments.services.RazorpayService.verify_payment_signature', return_value=True):
            return self.client.post(reverse('payments:verify'), data=body, content_type='application/json')

    def test_paying_superseded_cheaper_order_does_not_mark_shipment_paid(self):
        old = self._create_order('order_economy')
        self.shipment.shipping_cost = Decimal('900.00')  # switched to express
        self.shipment.save()
        self._create_order('order_express')  # supersedes the economy order

        resp = self._verify('order_economy')
        self.assertNotEqual(resp.status_code, 200)

        self.shipment.refresh_from_db()
        old.refresh_from_db()
        self.assertNotEqual(self.shipment.payment_status, 'paid')
        self.assertEqual(old.status, 'captured')  # money really was taken
        self.assertIn('REFUND REQUIRED', old.failure_reason)

        # Re-verifying the flagged order must not report success either.
        self.assertNotEqual(self._verify('order_economy').status_code, 200)

        # The correct, current order still works.
        self.assertEqual(self._verify('order_express').status_code, 200)
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.payment_status, 'paid')

    def test_storage_charge_accruing_after_order_does_not_block_payment(self):
        self._create_order('order_with_storage_later')
        _make_batch_charge(self.locker, amount=Decimal('50.00'), amount_standard=Decimal('50.00'))

        self.assertEqual(self._verify('order_with_storage_later').status_code, 200)
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.payment_status, 'paid')

    def test_second_payment_for_already_paid_shipment_is_flagged(self):
        notes = json.dumps({'shipping_due': '500.00', 'consolidation_due': '0.00',
                            'addons_due': '0.00', 'storage_due': '0.00', 'batch_charge_ids': []})
        for oid in ('order_dup_1', 'order_dup_2'):
            Payment.objects.create(
                user=self.user, shipment=self.shipment, amount=Decimal('500.00'),
                payment_method='razorpay', status='pending', razorpay_order_id=oid, notes=notes,
            )
        self.assertEqual(self._verify('order_dup_1').status_code, 200)
        self.assertNotEqual(self._verify('order_dup_2').status_code, 200)
        dup = Payment.objects.get(razorpay_order_id='order_dup_2')
        self.assertEqual(dup.status, 'captured')
        self.assertIn('REFUND REQUIRED', dup.failure_reason)


class RazorpayWebhookNotRateLimitedTests(TestCase):
    """Razorpay delivers every webhook from a small set of IPs; the public
    per-IP rate limit (30/hour) must not apply, or captures get dropped."""

    def test_many_webhooks_from_one_ip_all_accepted(self):
        from django.core.cache import cache
        cache.clear()
        self.addCleanup(cache.clear)
        settings = AppSettings.get_settings()
        settings.razorpay_webhook_secret = 'test_webhook_secret'
        settings.save()
        payload = json.dumps({'event': 'order.paid', 'payload': {}}).encode('utf-8')
        sig = hmac.new(b'test_webhook_secret', payload, hashlib.sha256).hexdigest()
        for _ in range(40):
            resp = self.client.post(
                reverse('payments:razorpay_webhook'), data=payload,
                content_type='application/json', HTTP_X_RAZORPAY_SIGNATURE=sig,
            )
            self.assertEqual(resp.status_code, 200)


def _ts_quotation(req, total):
    return PersonalShopQuotation.objects.create(
        request=req, subtotal=total, total_amount=total,
        valid_until=timezone.now() + timedelta(hours=48),
    )


class StaleTrunkAssistOrderTests(TestCase):
    """H3: a TrunkAssist payment may only approve the quotation it was
    created for, at the amount it was created for. Otherwise: captured,
    flagged REFUND REQUIRED, request not marked paid."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.create(email='stale-ts@example.com', is_active=True)
        self.req = _make_personal_shop_request(self.user)
        self.q1 = _ts_quotation(self.req, Decimal('100.00'))
        self.req.active_quotation = self.q1
        self.req.status = 'quotation_ready'
        self.req.save()
        self.client.force_login(self.user)

    def _create_order(self, order_id):
        p1, p2, p3 = _enable_razorpay(order_id)
        with p1, p2, p3:
            resp = self.client.post(django_reverse('personal_shop:quotation_pay', kwargs={'pk': self.req.pk}))
        self.assertEqual(resp.status_code, 200)
        return Payment.objects.get(razorpay_order_id=order_id)

    def _verify(self, order_id):
        body = json.dumps({'razorpay_order_id': order_id, 'razorpay_payment_id': f'pay_{order_id}',
                           'razorpay_signature': 'sig'})
        with patch('apps.payments.services.RazorpayService.verify_payment_signature', return_value=True):
            return self.client.post(reverse('payments:verify'), data=body, content_type='application/json')

    def _assert_flagged(self, payment, resp):
        self.assertEqual(resp.status_code, 409)
        payment.refresh_from_db()
        self.req.refresh_from_db()
        self.assertEqual(payment.status, 'captured')
        self.assertIn('REFUND REQUIRED', payment.failure_reason)
        self.assertNotEqual(self.req.status, 'paid')

    def test_old_order_cannot_approve_newer_quotation(self):
        old = self._create_order('order_q1')
        self.q1.status = 'expired'  # only one pending quotation per request
        self.q1.save()
        q2 = _ts_quotation(self.req, Decimal('50000.00'))
        self.req.active_quotation = q2
        self.req.save()

        self._assert_flagged(old, self._verify('order_q1'))
        q2.refresh_from_db()
        self.assertEqual(q2.status, 'pending')

    def test_quotation_total_raised_after_order_is_flagged(self):
        old = self._create_order('order_q1_raised')
        self.q1.total_amount = Decimal('500.00')
        self.q1.save()
        self._assert_flagged(old, self._verify('order_q1_raised'))

    def test_payment_after_cancellation_is_flagged(self):
        old = self._create_order('order_q1_cancel')
        PersonalShopRequest.objects.filter(pk=self.req.pk).update(status='cancelled')
        resp = self._verify('order_q1_cancel')
        self.assertEqual(resp.status_code, 409)
        old.refresh_from_db()
        self.assertIn('REFUND REQUIRED', old.failure_reason)

    def test_matching_order_marks_paid(self):
        self._create_order('order_q1_ok')
        self.assertEqual(self._verify('order_q1_ok').status_code, 200)
        self.req.refresh_from_db()
        self.q1.refresh_from_db()
        self.assertEqual(self.req.status, 'paid')
        self.assertEqual(self.q1.status, 'approved')


class RefundRequiredAdminFilterTests(TestCase):
    def test_filter_lists_only_flagged_payments(self):
        from django.contrib.admin.sites import site
        from django.test import RequestFactory
        from apps.payments.admin import PaymentAdmin, RefundRequiredFilter

        user = User.objects.create(email='filter@example.com', is_active=True)
        flagged = Payment.objects.create(user=user, amount=Decimal('10.00'), status='captured',
                                         failure_reason='REFUND REQUIRED: order out of date')
        Payment.objects.create(user=user, amount=Decimal('10.00'), status='captured')
        Payment.objects.create(user=user, amount=Decimal('10.00'), status='failed',
                               failure_reason='Signature verification failed')

        request = RequestFactory().get('/', {'refund_required': 'yes'})
        f = RefundRequiredFilter(request, {'refund_required': ['yes']}, Payment, PaymentAdmin(Payment, site))
        self.assertEqual(list(f.queryset(request, Payment.objects.all())), [flagged])


class StorageChargeDoublePaymentTests(TestCase):
    """Money #1: the same BatchCharge bundled into two orders and both paid
    must be detected at capture -- the second payment is flagged for a
    partial refund of exactly the duplicated storage amount."""

    def setUp(self):
        self.user = User.objects.create(email='storage-dup@example.com', is_active=True)
        self.locker = Locker.objects.create(user=self.user, plan_type='free')
        self.charge = _make_batch_charge(self.locker, amount=Decimal('500.00'), amount_standard=Decimal('500.00'))

    def _payment(self, order_id):
        return Payment.objects.create(
            user=self.user, amount=Decimal('500.00'), payment_type='storage_batch',
            payment_method='razorpay', status='captured', razorpay_order_id=order_id,
            notes=json.dumps({'batch_charge_ids': [str(self.charge.pk)]}),
        )

    def test_second_payment_for_same_storage_is_flagged_with_amount(self):
        from apps.payments.views import apply_payment_captured_side_effects
        first, second = self._payment('order_st_1'), self._payment('order_st_2')

        apply_payment_captured_side_effects(first)
        apply_payment_captured_side_effects(second)

        self.charge.refresh_from_db()
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(self.charge.status, 'paid')
        self.assertEqual(self.charge.payment_id, first.pk)      # first payer keeps it
        self.assertEqual(first.failure_reason, '')
        self.assertIn('REFUND REQUIRED', second.failure_reason)
        self.assertIn('500.00', second.failure_reason)          # exact amount to refund

    def test_paying_a_waived_charge_is_flagged(self):
        from apps.payments.views import apply_payment_captured_side_effects
        BatchCharge.objects.filter(pk=self.charge.pk).update(status='waived')
        payment = self._payment('order_st_waived')
        apply_payment_captured_side_effects(payment)
        payment.refresh_from_db()
        self.assertIn('REFUND REQUIRED', payment.failure_reason)

    def test_shipment_part_still_applied_when_only_storage_is_duplicate(self):
        from apps.payments.views import apply_payment_captured_side_effects
        BatchCharge.objects.filter(pk=self.charge.pk).update(status='paid')
        shipment = Shipment.objects.create(
            user=self.user, shipment_type='international', status='pending_payment',
            recipient_name='Jane', address_line1='1 St', city='X', state='Y',
            postal_code='1', country='United States', shipping_cost=Decimal('800.00'),
        )
        payment = Payment.objects.create(
            user=self.user, shipment=shipment, amount=Decimal('1300.00'),
            payment_method='razorpay', status='captured', razorpay_order_id='order_st_ship',
            notes=json.dumps({'shipping_due': '800.00', 'consolidation_due': '0.00', 'addons_due': '0.00',
                              'storage_due': '500.00', 'batch_charge_ids': [str(self.charge.pk)]}),
        )
        apply_payment_captured_side_effects(payment)
        shipment.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(shipment.payment_status, 'paid')       # shipping was genuinely paid
        self.assertIn('REFUND REQUIRED', payment.failure_reason)
        self.assertIn('500.00', payment.failure_reason)


class StorageOnlyPaymentOnPaidShipmentTests(TestCase):
    """Money #2: a later storage-only payment on an already-paid shipment must
    not re-record the shipment's shipping/consolidation premium savings, nor
    overwrite its paid_at."""

    def test_savings_and_paid_at_recorded_once(self):
        from apps.payments.views import apply_payment_captured_side_effects
        user = User.objects.create(email='savings-dup@example.com', is_active=True)
        locker = Locker.objects.create(user=user, plan_type='paid')
        shipment = Shipment.objects.create(
            user=user, shipment_type='international', status='pending_payment',
            recipient_name='Jane', address_line1='1 St', city='X', state='Y',
            postal_code='1', country='United States', shipping_cost=Decimal('800.00'),
            shipping_cost_standard=Decimal('1000.00'), consolidation_fee_standard=Decimal('200.00'),
        )
        first = Payment.objects.create(
            user=user, shipment=shipment, amount=Decimal('800.00'), payment_method='razorpay',
            status='captured', razorpay_order_id='order_sv_1',
            notes=json.dumps({'shipping_due': '800.00', 'consolidation_due': '0.00',
                              'addons_due': '0.00', 'storage_due': '0.00', 'batch_charge_ids': []}),
        )
        apply_payment_captured_side_effects(first)
        locker.refresh_from_db()
        shipment.refresh_from_db()
        savings_after_first = locker.premium_savings_amount
        paid_at_after_first = shipment.paid_at
        self.assertGreater(savings_after_first, 0)

        # Later: storage-only order on the same, already-paid shipment.
        charge = _make_batch_charge(locker, amount=Decimal('50.00'), amount_standard=None)
        second = Payment.objects.create(
            user=user, shipment=shipment, amount=Decimal('50.00'), payment_method='razorpay',
            status='captured', razorpay_order_id='order_sv_2',
            notes=json.dumps({'shipping_due': '0.00', 'consolidation_due': '0.00', 'addons_due': '0.00',
                              'storage_due': '50.00', 'batch_charge_ids': [str(charge.pk)]}),
        )
        self.assertTrue(apply_payment_captured_side_effects(second))

        locker.refresh_from_db()
        shipment.refresh_from_db()
        charge.refresh_from_db()
        self.assertEqual(charge.status, 'paid')                     # storage still settled
        self.assertEqual(locker.premium_savings_amount, savings_after_first)
        self.assertEqual(shipment.paid_at, paid_at_after_first)


class PaymentAdminAuditTests(TestCase):
    """Money #3: money fields locked after creation, every money action
    audited in AdminLog, financial rows not deletable, refunds closable."""

    def setUp(self):
        from django.contrib.admin.sites import site
        from django.test import RequestFactory
        from apps.payments.admin import PaymentAdmin, BatchChargeAdmin
        self.admin_user = User.objects.create(email='ops@example.com', is_active=True, is_staff=True, is_superuser=True)
        self.customer = User.objects.create(email='cust-audit@example.com', is_active=True)
        self.locker = Locker.objects.create(user=self.customer)
        self.pa = PaymentAdmin(Payment, site)
        self.ba = BatchChargeAdmin(BatchCharge, site)
        self.pa.message_user = lambda *a, **k: None
        self.ba.message_user = lambda *a, **k: None
        self.request = RequestFactory().post('/', REMOTE_ADDR='10.1.2.3')
        self.request.user = self.admin_user

    def _logs(self):
        from apps.content.models import AdminLog
        return AdminLog.objects.filter(user=self.admin_user)

    def test_money_fields_read_only_on_existing_payment_but_not_on_add(self):
        p = Payment.objects.create(user=self.customer, amount=Decimal('100.00'), status='pending')
        locked = set(self.pa.get_readonly_fields(self.request, p))
        for field in ('amount', 'currency', 'status', 'razorpay_order_id', 'razorpay_payment_id', 'paid_at'):
            self.assertIn(field, locked)
        self.assertNotIn('amount', self.pa.get_readonly_fields(self.request, None))

    def test_mark_captured_and_failed_are_audited(self):
        p1 = Payment.objects.create(user=self.customer, amount=Decimal('100.00'), status='pending',
                                    payment_type='storage_batch')
        p2 = Payment.objects.create(user=self.customer, amount=Decimal('50.00'), status='pending')
        self.pa.mark_captured(self.request, Payment.objects.filter(pk=p1.pk))
        self.pa.mark_failed(self.request, Payment.objects.filter(pk=p2.pk))
        p2.refresh_from_db()
        self.assertEqual(p2.status, 'failed')
        details = ' '.join(self._logs().values_list('details', flat=True))
        self.assertEqual(self._logs().count(), 2)
        self.assertIn(p1.display_id, details)
        self.assertIn(p2.display_id, details)
        self.assertTrue(all(l.ip_address == '10.1.2.3' for l in self._logs()))

    def test_waive_is_audited_and_financial_rows_cannot_be_deleted(self):
        charge = _make_batch_charge(self.locker, amount=Decimal('40.00'), amount_standard=None)
        self.ba.waive_charges(self.request, BatchCharge.objects.filter(pk=charge.pk))
        charge.refresh_from_db()
        self.assertEqual(charge.status, 'waived')
        self.assertEqual(self._logs().count(), 1)
        self.assertFalse(self.ba.has_delete_permission(self.request, charge))
        self.assertFalse(self.pa.has_delete_permission(self.request))
        self.assertNotIn('remove_charges', self.ba.get_actions(self.request))

    def test_mark_refunded_closes_out_flagged_payment(self):
        from apps.payments.admin import RefundRequiredFilter
        full = Payment.objects.create(user=self.customer, amount=Decimal('100.00'), status='captured',
                                      failure_reason='REFUND REQUIRED: x', refund_id='rfnd_1',
                                      refund_amount=Decimal('100.00'))
        part = Payment.objects.create(user=self.customer, amount=Decimal('100.00'), status='captured',
                                      failure_reason='REFUND REQUIRED: storage', refund_id='rfnd_2',
                                      refund_amount=Decimal('30.00'))
        no_id = Payment.objects.create(user=self.customer, amount=Decimal('100.00'), status='captured',
                                       failure_reason='REFUND REQUIRED: y')
        self.pa.mark_refunded(self.request, Payment.objects.filter(pk__in=[full.pk, part.pk, no_id.pk]))
        for p in (full, part, no_id):
            p.refresh_from_db()
        self.assertEqual(full.status, 'refunded')
        self.assertEqual(part.status, 'partially_refunded')
        self.assertEqual(no_id.status, 'captured')          # refund id required
        self.assertEqual(self._logs().count(), 2)

        f = RefundRequiredFilter(self.request, {'refund_required': ['yes']}, Payment, self.pa)
        self.assertEqual(list(f.queryset(self.request, Payment.objects.all())), [no_id])


class SequenceNumberSafetyTests(TestCase):
    """Money #4: invoice / payment numbers must never collide."""

    def setUp(self):
        self.user = User.objects.create(email='seq@example.com', is_active=True)
        self.date = timezone.make_aware(datetime(2026, 6, 1))

    def _invoice(self, number):
        return Invoice.objects.create(
            shipment=_make_shipment(self.user), invoice_number=number, invoice_date=self.date,
            customer_name='A', billing_address='addr', amount_paid=Decimal('1.00'),
            taxable_amount=Decimal('1.00'), total_amount=Decimal('1.00'),
        )

    def test_numbering_continues_past_9999(self):
        # String sort puts '.../10000' before '.../9999', so the old code
        # re-issued 10000 forever after the 10,000th invoice of a year.
        self._invoice('INV/2026-27/9999')
        self.assertEqual(generate_invoice_number(self.date), 'INV/2026-27/10000')
        self._invoice('INV/2026-27/10000')
        self.assertEqual(generate_invoice_number(self.date), 'INV/2026-27/10001')

    def test_invoice_number_generation_takes_the_sequence_lock(self):
        with patch('apps.payments.services._lock_sequence') as lock:
            generate_invoice_number(self.date)
            generate_personal_shop_invoice_number(self.date)
        locked = [c.args[0] for c in lock.call_args_list]
        self.assertIn('INV/2026-27/', locked)
        self.assertIn('TA-INV/2026-27/', locked)

    def test_payment_display_id_takes_a_per_user_lock(self):
        with patch('apps.payments.services._lock_sequence') as lock:
            Payment.objects.create(user=self.user, amount=Decimal('1.00'))
        self.assertTrue(any(str(self.user.pk) in c.args[0] for c in lock.call_args_list))


class RefundUpdatesShipmentTests(TestCase):
    """Fully refunding the payment that actually paid a shipment must mark
    the shipment's payment_status 'refunded'. Refunding a REFUND REQUIRED
    payment (it never paid the shipment) or a partial refund must not."""

    def setUp(self):
        from django.contrib.admin.sites import site
        from django.test import RequestFactory
        from apps.payments.admin import PaymentAdmin
        self.messages = []
        self.pa = PaymentAdmin(Payment, site)
        self.pa.message_user = lambda request, msg, *a, **k: self.messages.append(msg)
        admin_user = User.objects.create(email='ops-refund@example.com', is_active=True, is_staff=True, is_superuser=True)
        self.request = RequestFactory().post('/')
        self.request.user = admin_user
        self.user = User.objects.create(email='refund-ship@example.com', is_active=True)
        Locker.objects.create(user=self.user)
        self.shipment = Shipment.objects.create(
            user=self.user, shipment_type='international', status='packing', payment_status='paid',
            recipient_name='Jane', address_line1='1 St', city='X', state='Y',
            postal_code='1', country='United States', shipping_cost=Decimal('1500.00'),
        )

    def _payment(self, **extra):
        fields = dict(user=self.user, shipment=self.shipment, amount=Decimal('1500.00'), status='captured',
                      refund_id='rfnd_x', refund_amount=Decimal('1500.00'))
        fields.update(extra)
        return Payment.objects.create(**fields)

    def _refund(self, payment):
        self.pa.mark_refunded(self.request, Payment.objects.filter(pk=payment.pk))
        self.shipment.refresh_from_db()

    def test_full_refund_of_paying_payment_marks_shipment_refunded(self):
        self._refund(self._payment())
        self.assertEqual(self.shipment.payment_status, 'refunded')
        self.assertTrue(any(self.shipment.display_id in m and 'cancel' in m for m in self.messages))

    def test_refunding_a_flagged_payment_leaves_shipment_paid(self):
        self._refund(self._payment(failure_reason='REFUND REQUIRED: shipment already paid'))
        self.assertEqual(self.shipment.payment_status, 'paid')

    def test_partial_refund_leaves_shipment_paid(self):
        self._refund(self._payment(refund_amount=Decimal('200.00')))
        self.assertEqual(self.shipment.payment_status, 'paid')


class LowMoneyFixesTests(TestCase):
    """Low-group money fixes: exact Decimal shipping price, stale premium
    order not reused, no paying for a cancelled shipment, rate slab checks."""

    def setUp(self):
        self.user = User.objects.create(email='low-money@example.com', is_active=True)
        self.locker = Locker.objects.create(user=self.user)
        self.client.force_login(self.user)

    # 1 -- float maths
    def test_per_kg_price_is_exact_decimal(self):
        from apps.content.models import ShippingRate, ShippingZone
        zone = ShippingZone.objects.create(name='Z', countries='US')
        rate = ShippingRate(zone=zone, min_weight=Decimal('0'), max_weight=Decimal('5'),
                            rate_type='per_kg', price=Decimal('1111.10'))
        # float: 0.45 * 1111.1 = 499.994999... -> 499.99
        self.assertEqual(rate.calculate_price(Decimal('0.45')), Decimal('500.00'))
        rate.price = Decimal('105.30')
        self.assertEqual(rate.calculate_price(Decimal('1.15')), Decimal('121.10'))  # float: 121.09

    # 2 -- premium price changed while an order was pending
    def test_stale_premium_order_is_not_reused(self):
        settings = AppSettings.get_settings()
        settings.premium_annual_price = Decimal('2999.00')
        settings.save()
        url = reverse('payments:premium_create_order')
        p1, p2, p3 = _enable_razorpay('order_old_price')
        with p1, p2, p3:
            self.client.post(url)
        settings = AppSettings.get_settings()
        settings.premium_annual_price = Decimal('3499.00')
        settings.save()
        p1, p2, p3 = _enable_razorpay('order_new_price')
        with p1, p2, p3:
            data = self.client.post(url).json()
        self.assertEqual((data['order_id'], data['amount']), ('order_new_price', 349900))
        old = Payment.objects.get(razorpay_order_id='order_old_price')
        self.assertEqual(old.status, 'failed')

    # 3 -- cancelled shipment
    def _shipment(self, status):
        return Shipment.objects.create(
            user=self.user, shipment_type='international', status=status, recipient_name='J',
            address_line1='1', city='X', state='Y', postal_code='1', country='United States',
            shipping_cost=Decimal('800.00'), currency='INR')

    def test_cannot_create_an_order_for_a_cancelled_shipment(self):
        shipment = self._shipment('cancelled')
        p1, p2, p3 = _enable_razorpay('order_cancelled')
        with p1, p2, p3:
            response = self.client.post(django_reverse('payments:create_order',
                                                       kwargs={'shipment_pk': shipment.pk}))
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Payment.objects.filter(shipment=shipment).exists())

    def test_capture_after_cancellation_is_flagged_not_applied(self):
        from apps.payments.views import _shipment_payment_problem
        shipment = self._shipment('cancelled')
        payment = Payment(user=self.user, shipment=shipment, amount=Decimal('800.00'),
                          notes='{"shipping_due": "800.00"}')
        self.assertEqual(_shipment_payment_problem(payment, shipment), 'shipment cancelled')

    # 4 -- rate slabs
    def test_inverted_and_overlapping_slabs_are_rejected(self):
        from django.core.exceptions import ValidationError
        from apps.content.models import ShippingRate, ShippingZone
        zone = ShippingZone.objects.create(name='Z2', countries='US')
        ShippingRate.objects.create(zone=zone, min_weight=Decimal('0'), max_weight=Decimal('2'),
                                    price=Decimal('500'))
        inverted = ShippingRate(zone=zone, min_weight=Decimal('5'), max_weight=Decimal('3'), price=Decimal('1'))
        overlapping = ShippingRate(zone=zone, min_weight=Decimal('1'), max_weight=Decimal('4'), price=Decimal('1'))
        adjacent = ShippingRate(zone=zone, min_weight=Decimal('2'), max_weight=Decimal('4'), price=Decimal('1'))
        other_service = ShippingRate(zone=zone, service_type='express', min_weight=Decimal('1'),
                                     max_weight=Decimal('4'), price=Decimal('1'))
        for bad in (inverted, overlapping):
            with self.assertRaises(ValidationError):
                bad.full_clean()
        adjacent.full_clean()        # 2 kg starts where the last slab ends (max is exclusive)
        other_service.full_clean()   # a different service may overlap
