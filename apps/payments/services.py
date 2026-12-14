"""Razorpay payment verification and order creation service."""

import hmac
import hashlib
import logging
import zlib
from decimal import Decimal
from django.db import connection, transaction
from django.db.models.functions import Length
from .tax import calculate_gst
from indiabox.circuit_breaker import CircuitBreaker, CircuitOpenError

# How long a pending Payment is considered reusable/alive before
# expire_stale_payments treats it as abandoned (apps/payments/views.py's
# own double-click-guard window matches this too). Razorpay's own
# expire_by isn't set here -- see git history: it 400'd order creation
# in production and was reverted; re-add only after confirming the exact
# payload Razorpay expects.
ORDER_EXPIRY_SECONDS = 30 * 60

logger = logging.getLogger('security')

# Checkout critical path: every gunicorn thread blocked on a slow Razorpay
# call is a thread unavailable to unrelated pages, so fail fast once it's
# clearly degraded rather than let requests queue up behind it.
_breaker = CircuitBreaker('razorpay', fail_threshold=5, reset_timeout=60, max_concurrency=4)


class RazorpayService:
    """Service for Razorpay payment operations with signature verification."""

    def __init__(self):
        self._settings = None

    @property
    def settings(self):
        if self._settings is None:
            from apps.notifications.models import AppSettings
            self._settings = AppSettings.load()
        return self._settings

    @property
    def key_id(self):
        return self.settings.razorpay_key_id if self.settings else ''

    @property
    def key_secret(self):
        return self.settings.razorpay_key_secret if self.settings else ''

    @property
    def is_enabled(self):
        return (
            self.settings.razorpay_enabled if self.settings else False
        ) and self.key_id and self.key_secret

    def verify_payment_signature(self, order_id: str, payment_id: str, signature: str) -> bool:
        """
        Verify Razorpay payment signature to prevent spoofing.

        The signature is an HMAC-SHA256 hash of 'order_id|payment_id'
        using the Razorpay key_secret.

        Args:
            order_id: Razorpay order ID (order_xxxxx)
            payment_id: Razorpay payment ID (pay_xxxxx)
            signature: Razorpay signature from checkout response

        Returns:
            True if signature is valid, False otherwise
        """
        if not self.key_secret:
            logger.error("Razorpay key_secret not configured — cannot verify signature")
            return False

        message = f"{order_id}|{payment_id}"
        expected_signature = hmac.new(
            self.key_secret.encode('utf-8'),
            message.encode('utf-8'),
            hashlib.sha256
        ).hexdigest()

        is_valid = hmac.compare_digest(expected_signature, signature)

        if not is_valid:
            logger.warning(
                f"Razorpay signature mismatch: order={order_id}, payment={payment_id}"
            )
        else:
            logger.info(
                f"Razorpay payment verified: order={order_id}, payment={payment_id}"
            )

        return is_valid

    def create_order(self, amount_paise: int, currency: str = 'INR', receipt: str = '', notes: dict = None):
        """
        Create a Razorpay order via API.

        Args:
            amount_paise: Amount in paise (e.g., 50000 = ₹500)
            currency: Currency code (default INR)
            receipt: Internal receipt/reference ID
            notes: Optional metadata dict

        Returns:
            Razorpay order dict or None on error
        """
        import requests

        if not self.is_enabled:
            logger.warning("Razorpay not enabled or credentials missing")
            return None

        url = 'https://api.razorpay.com/v1/orders'
        payload = {
            'amount': amount_paise,
            'currency': currency,
            'receipt': receipt,
        }
        if notes:
            payload['notes'] = notes

        try:
            with _breaker.call():
                response = requests.post(
                    url,
                    json=payload,
                    auth=(self.key_id, self.key_secret),
                    timeout=8,
                )
                response.raise_for_status()
                order = response.json()
            logger.info(f"Razorpay order created: {order.get('id')}")
            return order
        except CircuitOpenError as e:
            logger.error(f"Razorpay order creation skipped: {e}")
            return None
        except requests.exceptions.HTTPError as e:
            # raise_for_status()'s own message omits the response body, which
            # is where Razorpay actually explains a 400 (e.g. bad field) --
            # log it explicitly so a bad payload change is diagnosable from
            # this log line alone instead of blind guess-and-redeploy.
            body = e.response.text if e.response is not None else ''
            logger.exception(f"Razorpay order creation failed | response body: {body}")
            return None
        except requests.exceptions.RequestException:
            logger.exception("Razorpay order creation failed")
            return None

    def verify_webhook_signature(self, body: bytes, signature: str, webhook_secret: str) -> bool:
        """
        Verify Razorpay webhook signature.

        Args:
            body: Raw request body bytes
            signature: X-Razorpay-Signature header value
            webhook_secret: Your webhook secret from Razorpay dashboard

        Returns:
            True if valid
        """
        expected = hmac.new(
            webhook_secret.encode('utf-8'),
            body,
            hashlib.sha256
        ).hexdigest()

        is_valid = hmac.compare_digest(expected, signature)
        if not is_valid:
            logger.warning("Razorpay webhook signature mismatch")
        return is_valid


def _lookup_consolidation_fee_standard() -> Decimal:
    """Resolve the standard (undiscounted) consolidation fee from active
    service charges. Looks up the active ServiceCharge with
    code='consolidation_fee' (a stable key, not a name-text match — renaming
    the row in admin no longer breaks this lookup). Not configured -> 0 (fee
    simply isn't shown/charged)."""
    from apps.content.services import get_service_charge

    charge = get_service_charge('consolidation_fee')
    return Decimal(str(charge.compute())) if charge else Decimal('0.00')


def _get_consolidation_fee_amount(locker) -> Decimal:
    """Required `locker` param — a forgotten call site fails loudly (TypeError)
    rather than silently overcharging a Premium user. Pass a possibly-None
    locker via getattr(user, 'locker', None); free/premium is FREE, not %-off."""
    standard = _lookup_consolidation_fee_standard()
    if locker is not None and locker.premium_free_service():
        return Decimal('0.00')
    return standard


ADDON_SERVICE_CHARGE_CODES = {
    'insurance': 'addon_insurance',
    'extra_photos': 'addon_extra_photos',
    'priority_packing': 'addon_priority_packing',
    'gift_wrapping': 'addon_gift_wrapping',
}

def _compute_addon_amount(addon_code, parcels=None) -> Decimal | None:
    """Resolve the price for a shipment add-on from its ServiceCharge row.
    Returns None if the ServiceCharge is missing/inactive -- unlike
    consolidation_fee's "missing means free" convention, an unpriced add-on
    should not be offered at all (these are optional upsells, not
    mandatory fees). parcels is only used for 'insurance' (percentage of
    declared value); ignored for the three flat add-ons."""
    from apps.content.services import get_service_charge

    charge_code = ADDON_SERVICE_CHARGE_CODES.get(addon_code)
    if not charge_code:
        return None
    charge = get_service_charge(charge_code)
    if not charge:
        return None
    if addon_code == 'insurance':
        declared_value = sum((p.item_price or Decimal('0')) for p in (parcels or []))
        return Decimal(str(charge.compute(declared_value))).quantize(Decimal('0.01'))
    return Decimal(str(charge.compute())).quantize(Decimal('0.01'))


def get_addon_options():
    """List of {code, label, description, charge_type, rate, floor_or_amount}
    for every add-on with an active ServiceCharge configured -- single
    source of truth for both the step-3 checkbox list (CreateShipmentView.get)
    and add-on creation validation (CreateShipmentView.post), so the two
    can't drift out of sync with each other. rate is None for flat charges.

    label/description come straight from the ServiceCharge row's own
    name/description fields -- ServiceCharge is documented (apps/content/
    models.py) as "the single admin-editable source of truth... an admin
    edit here takes effect everywhere without a deploy"; hardcoding a
    parallel copy of the same text here would silently break that promise
    for these four rows specifically."""
    from apps.content.services import get_service_charge

    options = []
    for code, charge_code in ADDON_SERVICE_CHARGE_CODES.items():
        charge = get_service_charge(charge_code)
        if not charge:
            continue
        options.append({
            'code': code,
            'label': charge.name,
            'description': charge.description,
            'charge_type': charge.charge_type,
            'rate': float(charge.percentage_rate) if charge.charge_type == 'percentage' else None,
            'floor_or_amount': float(charge.amount),
        })
    return options


def _financial_year_label(invoice_date):
    """FY runs Apr 1 - Mar 31. E.g. any date in Apr 2026-Mar 2027 -> '2026-27'."""
    year = invoice_date.year
    if invoice_date.month >= 4:
        return f"{year}-{str(year + 1)[-2:]}"
    return f"{year - 1}-{str(year)[-2:]}"


def _lock_sequence(name):
    """Serialize allocation of one number sequence until the CURRENT
    transaction ends (Postgres advisory xact lock -- works even when no row
    exists yet, e.g. the first invoice of a financial year). Callers must
    create the numbered row inside that same transaction. No-op on SQLite,
    which already serializes writers."""
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(%s)', [zlib.crc32(name.encode()) & 0x7FFFFFFF])


def _generate_sequential_invoice_number(model, prefix):
    """Sequential number within a financial year, e.g. INV/2026-27/0001.
    Race-safe via select_for_update, same pattern as generate_shipment_id
    in apps/shipments/models.py. Shared by generate_invoice_number and
    generate_personal_shop_invoice_number — same logic, different model/prefix."""
    with transaction.atomic():
        _lock_sequence(prefix)
        # Order by length first: as plain strings '.../10000' < '.../9999'.
        last = (
            model.objects
            .filter(invoice_number__startswith=prefix)
            .order_by(Length('invoice_number').desc(), '-invoice_number')
            .first()
        )
        if last:
            try:
                num = int(last.invoice_number.rsplit('/', 1)[1]) + 1
            except (ValueError, IndexError):
                num = model.objects.filter(invoice_number__startswith=prefix).count() + 1
        else:
            num = 1

    return f"{prefix}{num:04d}"


def generate_invoice_number(invoice_date):
    """Sequential invoice number within a financial year: INV/2026-27/0001."""
    from .models import Invoice
    return _generate_sequential_invoice_number(Invoice, f"INV/{_financial_year_label(invoice_date)}/")


def build_charge_snapshot(shipment):
    """{'shipping_amount', 'storage_fee_amount', 'consolidation_fee_amount'}
    for the GST invoice — a historical record of what this payment actually
    settled. Uses storage_fee_paid (not _payment_summary's storage_fee_total,
    which is deliberately pending+paid for the live "what you owe" page) —
    otherwise the invoice's taxable/total amount would include the locker's
    other batches' still-pending storage charges that this payment never
    collected."""
    from apps.shipments.views import _payment_summary

    summary = _payment_summary(shipment)
    return {
        'shipping_amount': summary['shipping_amount'],
        'storage_fee_amount': summary['storage_fee_paid'],
        'consolidation_fee_amount': summary['consolidation_fee'],
        'addons_amount': summary['addons_amount'],
    }


def build_customer_snapshot(shipment):
    address_lines = [shipment.address_line1]
    if shipment.address_line2:
        address_lines.append(shipment.address_line2)
    address_lines.append(f"{shipment.city}, {shipment.state} {shipment.postal_code}")
    address_lines.append(shipment.country)
    return {
        'customer_name': shipment.recipient_name,
        'customer_email': shipment.recipient_email,
        'billing_address': '\n'.join(address_lines),
    }


class InvoiceService:
    """Single entry point for GST invoice generation. All the real work
    (snapshot, tax calc, PDF, upload, DB write) is coordinated from here —
    the calling signal/admin-action stays a one-line call into this class."""

    @staticmethod
    def generate_pdf(context):
        import io
        from reportlab.lib.pagesizes import A4
        from reportlab.lib import colors
        from reportlab.lib.units import mm
        from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
        from reportlab.lib.styles import getSampleStyleSheet
        from indiabox.pdf_text import pdf_text

        buffer = io.BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=A4, topMargin=20 * mm, bottomMargin=20 * mm)
        styles = getSampleStyleSheet()
        story = []

        story.append(Paragraph(pdf_text(context['company_legal_name'] or 'CamelTrunk'), styles['Title']))
        story.append(Paragraph(pdf_text(context['company_registered_address'], multiline=True), styles['Normal']))
        story.append(Paragraph(
            f"GSTIN: {pdf_text(context['company_gstin'] or '-')} | PAN: {pdf_text(context['company_pan'] or '-')}",
            styles['Normal'],
        ))
        story.append(Spacer(1, 10 * mm))

        story.append(Paragraph(f"Invoice Number: {pdf_text(context['invoice_number'])}", styles['Heading2']))
        story.append(Paragraph(f"Invoice Date: {context['invoice_date'].strftime('%d %b %Y')}", styles['Normal']))
        story.append(Spacer(1, 5 * mm))

        story.append(Paragraph('Bill To:', styles['Heading3']))
        story.append(Paragraph(pdf_text(context['customer_name']), styles['Normal']))
        story.append(Paragraph(pdf_text(context['billing_address'], multiline=True), styles['Normal']))
        if context.get('customer_gstin'):
            story.append(Paragraph(f"GSTIN: {pdf_text(context['customer_gstin'])}", styles['Normal']))
        story.append(Spacer(1, 8 * mm))

        rows = [['Description', 'Amount (INR)']]
        rows.append(['Shipping Charges', f"{context['shipping_amount']:.2f}"])
        if context['storage_fee_amount'] > 0:
            rows.append(['Storage Fee', f"{context['storage_fee_amount']:.2f}"])
        if context['consolidation_fee_amount'] > 0:
            rows.append(['Consolidation Fee', f"{context['consolidation_fee_amount']:.2f}"])
        if context['addons_amount'] > 0:
            rows.append(['Add-ons', f"{context['addons_amount']:.2f}"])
        rows.append(['Taxable Amount', f"{context['taxable_amount']:.2f}"])

        if context['is_zero_rated']:
            rows.append(['GST', 'Export of Service — Zero Rated (0%)'])
        else:
            if context['cgst_amount'] > 0:
                half_rate = context['gst_rate'] / 2
                rows.append([f"CGST @ {half_rate}%", f"{context['cgst_amount']:.2f}"])
                rows.append([f"SGST @ {half_rate}%", f"{context['sgst_amount']:.2f}"])
            if context['igst_amount'] > 0:
                rows.append([f"IGST @ {context['gst_rate']}%", f"{context['igst_amount']:.2f}"])

        rows.append(['Total Amount', f"{context['total_amount']:.2f}"])

        table = Table(rows, colWidths=[120 * mm, 50 * mm])
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#2b2c41')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
            ('ALIGN', (1, 0), (1, -1), 'RIGHT'),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
            ('LINEABOVE', (0, -1), (-1, -1), 1, colors.black),
        ]))
        story.append(table)
        story.append(Spacer(1, 8 * mm))

        if context.get('payment_reference'):
            story.append(Paragraph(
                f"Paid via {pdf_text(context.get('payment_method') or 'online payment')} — "
                f"Reference: {pdf_text(context['payment_reference'])}",
                styles['Normal'],
            ))

        doc.build(story)
        return buffer.getvalue()

    @staticmethod
    def upload_pdf(pdf_bytes, shipment):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from apps.locker.utils import upload_shipment_document, get_user_locker_id

        locker_id = get_user_locker_id(shipment.user)
        filename = f"invoice_{shipment.display_id}.pdf"
        uploaded_file = SimpleUploadedFile(filename, pdf_bytes, content_type='application/pdf')
        return upload_shipment_document(uploaded_file, locker_id, shipment.display_id, 'invoice')

    @staticmethod
    @transaction.atomic  # number lock held until the invoice row is saved; a failure rolls back only this
    def generate_for_shipment(shipment, paid_at=None):
        from django.utils import timezone
        from .models import Invoice, Payment
        from apps.shipments.models import ShipmentDocument
        from apps.notifications.models import AppSettings

        existing = Invoice.objects.filter(shipment=shipment).first()
        if existing:
            logger.info(f"Invoice already exists for shipment {shipment.pk} ({existing.invoice_number}), skipping")
            return existing

        invoice_date = paid_at or timezone.now()
        settings = AppSettings.get_settings()

        charges = build_charge_snapshot(shipment)
        taxable_amount = (
            charges['shipping_amount'] + charges['storage_fee_amount']
            + charges['consolidation_fee_amount'] + charges['addons_amount']
        )
        gst = calculate_gst(shipment, taxable_amount, settings)
        customer = build_customer_snapshot(shipment)

        payment = Payment.objects.filter(
            shipment=shipment, status='captured'
        ).order_by('-paid_at').first()

        invoice_number = generate_invoice_number(invoice_date)

        pdf_context = {
            'company_legal_name': settings.company_legal_name,
            'company_registered_address': settings.company_registered_address,
            'company_gstin': settings.company_gstin,
            'company_pan': settings.company_pan,
            'invoice_number': invoice_number,
            'invoice_date': invoice_date,
            'customer_gstin': '',
            **customer,
            **charges,
            'taxable_amount': taxable_amount,
            **gst,
            'payment_reference': payment.razorpay_payment_id if payment else '',
            'payment_method': payment.get_payment_method_display() if payment else '',
        }

        pdf_bytes = InvoiceService.generate_pdf(pdf_context)
        pdf_path = InvoiceService.upload_pdf(pdf_bytes, shipment)

        with transaction.atomic():
            invoice = Invoice.objects.create(
                shipment=shipment,
                invoice_number=invoice_number,
                invoice_date=invoice_date,
                customer_name=customer['customer_name'],
                customer_email=customer['customer_email'],
                billing_address=customer['billing_address'],
                customer_gstin='',
                payment_reference=payment.razorpay_payment_id if payment else '',
                payment_method=payment.get_payment_method_display() if payment else '',
                amount_paid=payment.amount if payment else gst['total_amount'],
                shipping_amount=charges['shipping_amount'],
                storage_fee_amount=charges['storage_fee_amount'],
                consolidation_fee_amount=charges['consolidation_fee_amount'],
                addons_amount=charges['addons_amount'],
                taxable_amount=taxable_amount,
                is_zero_rated=gst['is_zero_rated'],
                gst_rate=gst['gst_rate'],
                cgst_amount=gst['cgst_amount'],
                sgst_amount=gst['sgst_amount'],
                igst_amount=gst['igst_amount'],
                total_amount=gst['total_amount'],
                pdf_document_url=pdf_path,
            )
            ShipmentDocument.objects.create(
                shipment=shipment,
                document_type='invoice',
                document_url=pdf_path,
            )

        logger.info(f"Invoice {invoice_number} generated for shipment {shipment.pk}")
        return invoice


def generate_personal_shop_invoice_number(invoice_date):
    """Sequential invoice number within a financial year: TA-INV/2026-27/0001.
    Own sequence, separate from generate_invoice_number's shipment INV/ series."""
    from .models import PersonalShopInvoice
    return _generate_sequential_invoice_number(PersonalShopInvoice, f"TA-INV/{_financial_year_label(invoice_date)}/")


class PersonalShopInvoiceService:
    """Single entry point for TrunkAssist quotation invoice generation.
    Same shape as InvoiceService, minus the GST table — TrunkAssist quotations
    carry no tax breakdown (see PersonalShopInvoice's docstring)."""

    @staticmethod
    def generate_pdf(context):
        import io
        from reportlab.lib.pagesizes import A4
        from reportlab.lib import colors
        from reportlab.lib.units import mm
        from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
        from reportlab.lib.styles import getSampleStyleSheet
        from indiabox.pdf_text import pdf_text

        buffer = io.BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=A4, topMargin=20 * mm, bottomMargin=20 * mm)
        styles = getSampleStyleSheet()
        story = []

        story.append(Paragraph(pdf_text(context['company_legal_name'] or 'CamelTrunk'), styles['Title']))
        story.append(Paragraph(pdf_text(context['company_registered_address'], multiline=True), styles['Normal']))
        story.append(Paragraph(f"GSTIN: {pdf_text(context['company_gstin'] or '-')}", styles['Normal']))
        story.append(Spacer(1, 10 * mm))

        story.append(Paragraph(f"Invoice Number: {pdf_text(context['invoice_number'])}", styles['Heading2']))
        story.append(Paragraph(f"Invoice Date: {context['invoice_date'].strftime('%d %b %Y')}", styles['Normal']))
        story.append(Paragraph(f"Request: {pdf_text(context['request_display_id'])}", styles['Normal']))
        story.append(Spacer(1, 5 * mm))

        story.append(Paragraph('Bill To:', styles['Heading3']))
        story.append(Paragraph(pdf_text(context['customer_name']), styles['Normal']))
        if context.get('customer_email'):
            story.append(Paragraph(pdf_text(context['customer_email']), styles['Normal']))
        story.append(Spacer(1, 8 * mm))

        rows = [['Description', 'Amount (INR)']]
        for item in context['line_items']:
            label = item['name']
            if item.get('variant_details'):
                label += f" ({item['variant_details']})"
            if item['qty'] != 1:
                label += f" x{item['qty']}"
            rows.append([label, f"{item['line_total']:.2f}"])

        if context['domestic_shipping_amount'] > 0:
            rows.append(['Domestic Shipping', f"{context['domestic_shipping_amount']:.2f}"])
        if context['service_fee_amount'] > 0:
            rows.append(['TrunkAssist Service Fee', f"{context['service_fee_amount']:.2f}"])
        if context['research_fee_amount'] > 0:
            rows.append(['Research Fee', f"{context['research_fee_amount']:.2f}"])
        if context['travel_expense_amount'] > 0:
            rows.append(['Travel / Local Expense', f"{context['travel_expense_amount']:.2f}"])
        if context['payment_gateway_charge'] > 0:
            rows.append(['Payment Gateway Charges', f"{context['payment_gateway_charge']:.2f}"])

        rows.append(['Total Amount', f"{context['total_amount']:.2f}"])

        table = Table(rows, colWidths=[120 * mm, 50 * mm])
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#2b2c41')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
            ('ALIGN', (1, 0), (1, -1), 'RIGHT'),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
            ('LINEABOVE', (0, -1), (-1, -1), 1, colors.black),
        ]))
        story.append(table)
        story.append(Spacer(1, 8 * mm))

        if context.get('payment_reference'):
            story.append(Paragraph(
                f"Paid via {pdf_text(context.get('payment_method') or 'online payment')} — "
                f"Reference: {pdf_text(context['payment_reference'])}",
                styles['Normal'],
            ))

        doc.build(story)
        return buffer.getvalue()

    @staticmethod
    def upload_pdf(pdf_bytes, request):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from apps.locker.utils import upload_personal_shop_invoice, get_user_locker_id

        locker_id = get_user_locker_id(request.locker.user)
        filename = f"invoice_{request.display_id}.pdf"
        uploaded_file = SimpleUploadedFile(filename, pdf_bytes, content_type='application/pdf')
        return upload_personal_shop_invoice(uploaded_file, locker_id, request.display_id)

    @staticmethod
    @transaction.atomic  # number lock held until the invoice row is saved; a failure rolls back only this
    def generate_for_request(request, quotation=None):
        from django.utils import timezone
        from .models import PersonalShopInvoice, Payment
        from apps.notifications.models import AppSettings

        quotation = quotation or request.active_quotation
        if quotation is None:
            logger.warning(f"No quotation to invoice for TrunkAssist request {request.pk}")
            return None

        existing = PersonalShopInvoice.objects.filter(quotation=quotation).first()
        if existing:
            logger.info(
                f"Invoice already exists for quotation {quotation.pk} ({existing.invoice_number}), skipping"
            )
            return existing

        invoice_date = timezone.now()
        settings = AppSettings.get_settings()

        customer = request.locker.user
        payment = Payment.objects.filter(
            personal_shop_request=request, status='captured'
        ).order_by('-paid_at').first()

        invoice_number = generate_personal_shop_invoice_number(invoice_date)

        pdf_context = {
            'company_legal_name': settings.company_legal_name,
            'company_registered_address': settings.company_registered_address,
            'company_gstin': settings.company_gstin,
            'invoice_number': invoice_number,
            'invoice_date': invoice_date,
            'request_display_id': request.display_id,
            'customer_name': customer.get_full_name() or customer.email,
            'customer_email': customer.email,
            'line_items': [
                {
                    'name': item.name, 'variant_details': item.variant_details,
                    'qty': item.qty, 'line_total': item.line_total,
                }
                for item in quotation.line_items.all()
            ],
            'domestic_shipping_amount': quotation.domestic_shipping_amount,
            'service_fee_amount': quotation.service_fee_amount,
            'research_fee_amount': quotation.research_fee_amount,
            'travel_expense_amount': quotation.travel_expense_amount,
            'payment_gateway_charge': quotation.payment_gateway_charge,
            'total_amount': quotation.total_amount,
            'payment_reference': payment.razorpay_payment_id if payment else '',
            'payment_method': payment.get_payment_method_display() if payment else '',
        }

        pdf_bytes = PersonalShopInvoiceService.generate_pdf(pdf_context)
        pdf_path = PersonalShopInvoiceService.upload_pdf(pdf_bytes, request)

        invoice = PersonalShopInvoice.objects.create(
            quotation=quotation,
            invoice_number=invoice_number,
            invoice_date=invoice_date,
            customer_name=pdf_context['customer_name'],
            customer_email=pdf_context['customer_email'],
            payment_reference=pdf_context['payment_reference'],
            payment_method=pdf_context['payment_method'],
            domestic_shipping_amount=quotation.domestic_shipping_amount,
            service_fee_amount=quotation.service_fee_amount,
            research_fee_amount=quotation.research_fee_amount,
            travel_expense_amount=quotation.travel_expense_amount,
            payment_gateway_charge=quotation.payment_gateway_charge,
            subtotal=quotation.subtotal,
            total_amount=quotation.total_amount,
            pdf_document_url=pdf_path,
        )

        logger.info(f"TrunkAssist invoice {invoice_number} generated for request {request.pk}")
        return invoice
