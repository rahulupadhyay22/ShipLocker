"""Customer (and admin) text must never be interpreted as reportlab markup.
Before: a recipient name like <img src="http://..."> made the server fetch
that URL while building the PDF (SSRF), and the build then raised, so the
invoice / customs declaration was silently never created."""
from datetime import date
from decimal import Decimal
from unittest import mock

from django.test import SimpleTestCase
from django.utils import timezone

from apps.payments.services import InvoiceService, PersonalShopInvoiceService
from apps.shipments.models import Shipment
from apps.shipments.services.declaration_service import DeclarationService
from indiabox.pdf_text import pdf_text

PROBE = 'http://169.254.169.254/latest/meta-data'
ATTACK = f'Ann <img src="{PROBE}" width="1" height="1"/>'
ODD = 'Flat 3 & 4 <rear> "B" wing'


class PdfTextHelperTests(SimpleTestCase):
    def test_escapes_markup_and_keeps_line_breaks(self):
        self.assertEqual(pdf_text('a <b> & c'), 'a &lt;b&gt; &amp; c')
        self.assertEqual(pdf_text('l1\r\nl2', multiline=True), 'l1<br/>l2')
        self.assertEqual(pdf_text('l1\n<b>', multiline=True), 'l1<br/>&lt;b&gt;')
        self.assertEqual(pdf_text(None), '')


class PdfBuildsWithoutFetchingTests(SimpleTestCase):
    def setUp(self):
        patcher = mock.patch('reportlab.lib.utils.urlopen', side_effect=OSError('blocked in test'))
        self.urlopen = patcher.start()
        self.addCleanup(patcher.stop)

    def _assert_pdf_without_fetch(self, build):
        for text in (ATTACK, ODD):
            with self.subTest(text=text):
                pdf = build(text)
                self.assertTrue(pdf.startswith(b'%PDF'))
        self.urlopen.assert_not_called()

    def _company(self, text):
        return {
            'company_legal_name': text, 'company_registered_address': f'{text}\nline 2',
            'company_gstin': text, 'company_pan': text, 'invoice_number': 'CT/2026-27/0001',
            'invoice_date': date(2026, 12, 14), 'customer_name': text,
            'payment_reference': text, 'payment_method': text, 'total_amount': Decimal('100.00'),
        }

    def test_shipment_invoice(self):
        def build(text):
            ctx = self._company(text)
            ctx.update({
                'billing_address': f'{text}\n{text}', 'customer_gstin': text,
                'shipping_amount': Decimal('100.00'), 'storage_fee_amount': Decimal('0'),
                'consolidation_fee_amount': Decimal('0'), 'addons_amount': Decimal('0'),
                'taxable_amount': Decimal('100.00'), 'is_zero_rated': True, 'gst_rate': Decimal('18'),
                'cgst_amount': Decimal('0'), 'sgst_amount': Decimal('0'), 'igst_amount': Decimal('0'),
            })
            return InvoiceService.generate_pdf(ctx)
        self._assert_pdf_without_fetch(build)

    def test_trunkassist_invoice(self):
        def build(text):
            ctx = self._company(text)
            ctx.update({
                'request_display_id': text, 'customer_email': text,
                'line_items': [{'name': text, 'variant_details': text, 'qty': 2, 'line_total': Decimal('100.00')}],
                'domestic_shipping_amount': Decimal('0'), 'service_fee_amount': Decimal('0'),
                'research_fee_amount': Decimal('0'), 'travel_expense_amount': Decimal('0'),
                'payment_gateway_charge': Decimal('0'),
            })
            return PersonalShopInvoiceService.generate_pdf(ctx)
        self._assert_pdf_without_fetch(build)

    def test_customs_declaration(self):
        def build(text):
            shipment = Shipment(
                display_id='CT-HYD-000001-S001', recipient_name=text, address_line1=text,
                address_line2=text, city=text, state=text, postal_code='1', country=text,
                declaration_purpose='gift', declaration_signed_name=text,
                declaration_signed_at=timezone.now(), declaration_version='v1',
            )
            parcel = mock.Mock(item_currency='INR', item_price=Decimal('10'), item_name=text,
                               tracking_number='T1', category='', customs_description=text, weight_kg=1)
            return DeclarationService.generate_pdf(shipment, [parcel])
        self._assert_pdf_without_fetch(build)
