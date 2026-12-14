"""Payment views with Razorpay integration and signature verification."""

import json
import logging
from datetime import timedelta
from decimal import Decimal
from django.http import JsonResponse, HttpResponseBadRequest, Http404
from django.shortcuts import get_object_or_404
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator
from django.contrib.auth.mixins import LoginRequiredMixin
from django.utils import timezone
from django.db import transaction
from django.db.models import Sum

from .models import Payment, BatchCharge
from .services import RazorpayService
from apps.shipments.models import Shipment

logger = logging.getLogger('security')

# Money already settled: never flip these back to failed, never re-run capture
# side effects on them (otherwise a bad-signature -> good-signature replay
# re-grants premium years, re-records savings, re-finalizes returns).
SETTLED_STATUSES = ('captured', 'refunded', 'partially_refunded')
OPEN_STATUSES = ('pending', 'authorized')
REFUND_FLAG = 'REFUND REQUIRED'


def _is_refund_flagged(payment):
    return (payment.failure_reason or '').startswith(REFUND_FLAG)


def _shipment_payment_problem(payment, shipment):
    """Why this payment must NOT mark the shipment paid, or None if it may.

    Compares what *this* payment covered (its notes breakdown, fixed at order
    time) with the shipment's current stored charges -- not a fresh total_due,
    which also moves for honest payers (storage accruing daily). Storage is
    pinned separately by batch_charge_ids. Catches a superseded cheaper order
    (Economy order paid after switching to Express) and a second payment for
    an already-paid shipment, and a shipment cancelled after the order."""
    if shipment.status == 'cancelled':
        return 'shipment cancelled'
    try:
        notes = json.loads(payment.notes or '{}')
    except (TypeError, json.JSONDecodeError):
        notes = {}
    if not isinstance(notes, dict) or 'shipping_due' not in notes:
        return None  # manual/legacy payment with no breakdown to check
    paid_for = sum(
        Decimal(str(notes.get(k) or '0')) for k in ('shipping_due', 'consolidation_due', 'addons_due')
    )
    if shipment.payment_status == 'paid':
        return 'shipment already paid' if paid_for > 0 else None
    addons = shipment.addons.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    now_due = ((shipment.shipping_cost or Decimal('0.00'))
               + (shipment.consolidation_fee or Decimal('0.00')) + addons).quantize(Decimal('0.01'))
    if paid_for < now_due:
        return f'order out of date: covered {paid_for}, shipment now due {now_due}'
    return None


def _trunkassist_payment_problem(payment, ps_request):
    """Same idea for TrunkAssist: a payment may only approve the quotation it
    was created for (notes['quotation_id']), at no less than its current total,
    and never a cancelled request or an already-approved quotation."""
    if ps_request.status == 'cancelled':
        return 'request cancelled before payment completed'
    quotation = ps_request.active_quotation
    if quotation is None or quotation.status != 'pending':
        return 'no pending quotation (already paid, expired or replaced)'
    try:
        notes = json.loads(payment.notes or '{}')
    except (TypeError, json.JSONDecodeError):
        notes = {}
    quotation_id = notes.get('quotation_id') if isinstance(notes, dict) else None
    if quotation_id and quotation_id != str(quotation.pk):
        return 'order was for a different quotation'
    if payment.amount < quotation.total_amount:
        return f'order out of date: paid {payment.amount}, quotation now {quotation.total_amount}'
    return None


def _flag_for_refund(payment, problem):
    payment.failure_reason = f'{REFUND_FLAG}: {problem}'[:255]
    Payment.objects.filter(pk=payment.pk).update(failure_reason=payment.failure_reason)
    logger.error(
        f"Payment captured but NOT applied ({problem}): payment={payment.pk} "
        f"order={payment.razorpay_order_id} amount={payment.amount} -- refund required"
    )


def _get_pending_batch_charges_for_locker(locker):
    """All pending BatchCharge rows for this locker's batches. Unlike the old
    per-parcel StorageFee (scoped to a shipment via its parcels), a
    BatchCharge belongs to a Batch (a Trunk ID) — so this pulls in every
    outstanding charge across all of the locker's batches, not just ones
    tied to the parcels in the shipment being paid for. Used by
    CreatePaymentOrderView to bundle the locker's storage balance into a
    shipment's Razorpay order, same as the old StorageFee flow did."""
    return BatchCharge.objects.filter(batch__locker=locker, status='pending')


def _get_batch_charge_ids_from_notes(payment):
    """Reads payment.notes['batch_charge_ids'], tolerating missing/malformed notes."""
    if not payment.notes:
        return []
    try:
        return json.loads(payment.notes).get('batch_charge_ids', []) or []
    except (TypeError, json.JSONDecodeError):
        return []


def _mark_batch_charges_paid(payment):
    """Marks the BatchCharge rows referenced in payment.notes['batch_charge_ids']
    as paid. Works for any payment_type — a future storage_batch payment
    flow populates this list the same way shipment payments once populated
    storage_fee_ids."""
    charge_ids = _get_batch_charge_ids_from_notes(payment)

    if not charge_ids:
        return

    # Snapshot amount_standard per locker *before* the bulk .update() below —
    # a queryset .update() bypasses save() (and any per-row loop here would
    # be exactly the per-row cost this denormalization is meant to avoid),
    # so this is the one place premium_savings_amount is grouped and
    # incremented in bulk rather than per-charge.
    from apps.accounts.models import Locker

    # Lock the charges so two concurrent captures can't both settle them, then
    # catch the ones this payment covered but that are no longer pending:
    # already paid by another order (the same storage can sit in two payable
    # orders -- Razorpay orders never expire) or waived. The customer paid for
    # those twice -> flag a partial refund of exactly that amount. The rest of
    # the payment (e.g. shipping) is still applied normally.
    locked = list(BatchCharge.objects.select_for_update().filter(id__in=charge_ids))
    duplicate_total = sum(
        (c.amount for c in locked if c.status != 'pending' and c.payment_id != payment.pk),
        Decimal('0.00'),
    )
    if duplicate_total > 0:
        reason = f'{REFUND_FLAG}: storage {duplicate_total} already paid/waived (partial refund)'
        payment.failure_reason = reason[:255]
        Payment.objects.filter(pk=payment.pk).update(failure_reason=payment.failure_reason)
        logger.error(
            f"Storage charges paid twice: payment={payment.pk} order={payment.razorpay_order_id} "
            f"duplicate={duplicate_total} -- partial refund required"
        )

    charges = list(
        BatchCharge.objects.filter(status='pending', id__in=charge_ids)
        .values_list('batch__locker_id', 'amount_standard')
    )

    BatchCharge.objects.filter(status='pending', id__in=charge_ids).update(
        status='paid',
        payment=payment,
        paid_at=timezone.now(),
    )

    standard_by_locker = {}
    for locker_id, amount_standard in charges:
        standard_by_locker[locker_id] = standard_by_locker.get(locker_id, Decimal('0.00')) + (amount_standard or Decimal('0.00'))
    for locker_id, standard_total in standard_by_locker.items():
        Locker(pk=locker_id).record_premium_savings(standard_total, Locker.PREMIUM_STORAGE_DISCOUNT_RATE)


def _record_shipment_premium_savings(shipment):
    """Called right after a shipment's payment_status flips to 'paid' — the
    exact finalize point for its shipping_cost, same as
    _mark_batch_charges_paid does for BatchCharge and
    PersonalShopRequest.mark_paid() does for its active_quotation.

    Also records consolidation savings here, not as a separate call site —
    a shipment's shipping and consolidation charges finalize as paid at the
    exact same moment (this same shipment.save()), so there's no reason to
    split them. Consolidation is 100% off for Premium (waived entirely by
    apps.payments.services._get_consolidation_fee_amount), not a percentage
    rate, hence Decimal('1.00') rather than one of the PREMIUM_*_DISCOUNT_RATE
    constants — matches calculate_premium_savings_breakdown()'s treatment of
    consolidation as "the one category that isn't a percentage discount"."""
    from decimal import Decimal
    from apps.accounts.models import Locker
    locker = getattr(shipment.user, 'locker', None)
    if locker is not None:
        locker.record_premium_savings(shipment.shipping_cost_standard, Locker.PREMIUM_SHIPPING_DISCOUNT_RATE)
        locker.record_premium_savings(shipment.consolidation_fee_standard, Decimal('1.00'))


def _activate_premium_subscription(payment):
    """Called once a premium_subscription Payment is captured, from both
    VerifyPaymentView and RazorpayWebhookView — kept in one place, same
    reason _mark_batch_charges_paid above is shared between the two."""
    from apps.locker.services.batch_billing import apply_upgrade, resolve_grace_period, get_open_batch

    locker = payment.user.locker
    today = timezone.localdate()
    was_free = locker.plan_type != 'paid'
    in_grace = locker.payment_grace_until is not None
    base_date = locker.premium_expires_at if (locker.premium_expires_at and locker.premium_expires_at > today) else today
    locker.plan_type = 'paid'
    locker.premium_expires_at = base_date + timedelta(days=365)
    locker.save(update_fields=['plan_type', 'premium_expires_at'])
    if in_grace:
        resolve_grace_period(locker, today, payment_succeeded=True)
    elif was_free:
        apply_upgrade(locker, today, active_batch=get_open_batch(locker))
    logger.info(f"Premium subscription activated/renewed: locker={locker.locker_id} expires={locker.premium_expires_at}")


def apply_payment_captured_side_effects(payment):
    """Runs everything a captured payment must trigger, by payment_type —
    settling bundled BatchCharge rows, marking a shipment paid (+ its GST
    invoice via the post_save signal) and recording premium savings,
    marking a TrunkAssist request paid, or activating a premium
    subscription. Shared by VerifyPaymentView, RazorpayWebhookView, and
    PaymentAdmin.mark_captured (offline/manual payments) so every path
    that captures a payment does the same thing, not just the online
    Razorpay ones. Caller is responsible for setting payment.status
    ='captured' (and paid_at) and saving first, inside a transaction.

    Returns False (and applies nothing) when the payment no longer matches
    what it was for -- the payment stays 'captured' (money really was
    taken) with failure_reason flagged for a manual refund."""
    if payment.shipment_id:
        shipment = Shipment.objects.select_for_update().get(pk=payment.shipment_id)
        problem = _shipment_payment_problem(payment, shipment)
        if problem:
            _flag_for_refund(payment, problem)
            return False
        payment.shipment = shipment
    elif payment.personal_shop_request_id:
        from apps.personal_shop.models import PersonalShopRequest
        ps_request = PersonalShopRequest.objects.select_for_update().get(pk=payment.personal_shop_request_id)
        problem = _trunkassist_payment_problem(payment, ps_request)
        if problem:
            _flag_for_refund(payment, problem)
            return False
        payment.personal_shop_request = ps_request

    _mark_batch_charges_paid(payment)
    # Only the payment that actually flips the shipment to paid finalizes it.
    # A later storage-only payment on an already-paid shipment just settles
    # its storage above -- re-running this would re-record the shipping/
    # consolidation premium savings and overwrite paid_at.
    if payment.shipment:
        if payment.shipment.payment_status != 'paid':
            payment.shipment.payment_status = 'paid'
            payment.shipment.paid_at = payment.paid_at or timezone.now()
            payment.shipment.advance_after_payment()
            payment.shipment.save()
            _record_shipment_premium_savings(payment.shipment)
    elif payment.personal_shop_request:
        payment.personal_shop_request.mark_paid()
    elif payment.payment_type == 'storage_batch':
        logger.info(f"Storage batch payment captured: payment={payment.pk} amount={payment.amount}")
    elif payment.payment_type == 'premium_subscription':
        _activate_premium_subscription(payment)
    elif payment.payment_type == 'return_service_charge':
        from apps.locker.services.returns import finalize_return_request
        problem = finalize_return_request(payment)
        if problem:
            _flag_for_refund(payment, problem)
            return False
    return True


_STALE_ORDER_RESPONSE = {
    'error': 'This order was replaced before payment completed. '
             'Your payment will be refunded; please pay the updated amount.'
}


class CreatePaymentOrderView(LoginRequiredMixin, View):
    """Create a Razorpay order for a shipment payment.

    Prevents duplicate orders by checking for a recent pending payment
    before creating a new one (guards against double-click).
    """

    def post(self, request, shipment_pk):
        shipment = get_object_or_404(
            Shipment, pk=shipment_pk, user=request.user
        )
        if shipment.status == 'cancelled':
            return JsonResponse({'error': 'This shipment is cancelled'}, status=400)
        shipment.refresh_shipping_discount()

        if not shipment.shipping_cost and shipment.payment_status != 'paid':
            return JsonResponse({'error': 'Shipping cost not set'}, status=400)

        service = RazorpayService()
        if not service.is_enabled:
            return JsonResponse({'error': 'Payments not configured'}, status=503)

        shipping_due = shipment.shipping_cost if shipment.payment_status != 'paid' else Decimal('0.00')
        # Add-ons are created once, at shipment creation, before the first
        # payment -- so a 'paid' shipment's add-ons were necessarily already
        # covered by that payment. Gate this the same way as shipping_due/
        # consolidation_fee_due, or a second order (e.g. triggered by a new
        # storage charge accruing later) would re-charge them.
        addons_total = (
            (shipment.addons.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')).quantize(Decimal('0.01'))
        ) if shipment.payment_status != 'paid' else Decimal('0.00')
        consolidation_fee_due = (shipment.consolidation_fee or Decimal('0.00')) if shipment.payment_status != 'paid' else Decimal('0.00')
        consolidation_due = consolidation_fee_due + addons_total

        # Storage is billed per Trunk ID (Batch), not per shipment, but
        # paying for a shipment is a natural moment to settle the locker's
        # outstanding storage balance too — bundle it into the same order.
        locker = getattr(shipment.user, 'locker', None)
        pending_charges_qs = _get_pending_batch_charges_for_locker(locker) if locker else BatchCharge.objects.none()

        # A BatchCharge stays 'pending' until its payment actually completes,
        # so a second in-flight order for a *different* shipment would
        # otherwise bundle and charge for the same storage balance twice.
        # Exclude charge ids already claimed by another still-pending order.
        other_pending_payments = Payment.objects.filter(
            user=request.user,
            status='pending',
            created_at__gte=timezone.now() - timedelta(minutes=30),
        ).exclude(shipment=shipment)
        claimed_charge_ids = set()
        for other in other_pending_payments:
            claimed_charge_ids.update(_get_batch_charge_ids_from_notes(other))
        if claimed_charge_ids:
            pending_charges_qs = pending_charges_qs.exclude(id__in=claimed_charge_ids)
        pending_storage_total = pending_charges_qs.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        pending_storage_total = pending_storage_total.quantize(Decimal('0.01'))

        total_due = (shipping_due + consolidation_due + pending_storage_total).quantize(Decimal('0.01'))
        if total_due <= 0:
            return JsonResponse({'error': 'No pending charges for this shipment'}, status=400)

        # Amount in paise
        amount_paise = int(total_due * 100)

        charge_ids = [str(charge_id) for charge_id in pending_charges_qs.values_list('id', flat=True)]
        description_parts = []
        if shipping_due > 0:
            description_parts.append('shipping')
        if consolidation_fee_due > 0:
            description_parts.append('consolidation')
        if addons_total > 0:
            description_parts.append('add-ons')
        if pending_storage_total > 0:
            description_parts.append('storage')
        charge_label = ' + '.join(description_parts) if description_parts else 'charges'

        with transaction.atomic():
            # Prevent double payment: check for recent pending payment (last 30 min).
            # Only reuse it if the amount still matches -- the shipment may have
            # changed (e.g. a different service_type) since that order was created,
            # in which case it's stale and reusing it would charge the wrong amount.
            existing = Payment.objects.select_for_update().filter(
                shipment=shipment,
                user=request.user,
                status='pending',
                created_at__gte=timezone.now() - timedelta(minutes=30),
            ).order_by('-created_at').first()

            if existing and existing.razorpay_order_id and existing.amount != total_due:
                existing.status = 'failed'
                existing.failure_reason = 'Superseded by an updated shipment total before payment completed'
                existing.save(update_fields=['status', 'failure_reason'])
                existing = None

            if existing and existing.razorpay_order_id:
                logger.info(
                    f"Returning existing payment order for {shipment.display_id}: "
                    f"{existing.razorpay_order_id}"
                )
                existing_notes = json.loads(existing.notes or '{}')
                return JsonResponse({
                    'order_id': existing.razorpay_order_id,
                    'amount': int(existing.amount * 100),
                    'currency': existing.currency,
                    'key_id': service.key_id,
                    'payment_pk': str(existing.pk),
                    'shipping_due': existing_notes.get('shipping_due', '0.00'),
                    'consolidation_due': existing_notes.get('consolidation_due', '0.00'),
                    'addons_due': existing_notes.get('addons_due', '0.00'),
                    'storage_due': existing_notes.get('storage_due', '0.00'),
                })

            payment = Payment.objects.create(
                user=request.user,
                shipment=shipment,
                amount=total_due,
                currency=shipment.currency,
                payment_method='razorpay',
                status='pending',
                description=f'{charge_label.title()} for {shipment.display_id}',
                notes=json.dumps({
                    'shipment_id': str(shipment.pk),
                    'shipping_due': str(shipping_due),
                    'consolidation_due': str(consolidation_fee_due),
                    'addons_due': str(addons_total),
                    'storage_due': str(pending_storage_total),
                    'batch_charge_ids': charge_ids,
                }),
            )

            order = service.create_order(
                amount_paise=amount_paise,
                currency=shipment.currency,
                receipt=payment.display_id,
                notes={
                    'shipment_id': str(shipment.pk),
                    'shipping_due': str(shipping_due),
                    'consolidation_due': str(consolidation_fee_due),
                    'addons_due': str(addons_total),
                    'storage_due': str(pending_storage_total),
                },
            )

            if not order:
                payment.status = 'failed'
                payment.failure_reason = 'Order creation failed'
                payment.save()
                return JsonResponse({'error': 'Payment order creation failed'}, status=502)

            payment.razorpay_order_id = order['id']
            payment.save()

        return JsonResponse({
            'order_id': order['id'],
            'amount': amount_paise,
            'currency': shipment.currency,
            'key_id': service.key_id,
            'payment_pk': str(payment.pk),
            'shipping_due': str(shipping_due),
            'consolidation_due': str(consolidation_fee_due),
            'addons_due': str(addons_total),
            'storage_due': str(pending_storage_total),
        })


class CreatePremiumSubscriptionOrderView(LoginRequiredMixin, View):
    """Create a Razorpay order for a self-serve CamelTrunk Premium annual
    subscription. Operates on request.user directly (no URL-supplied
    object), so LoginRequiredMixin alone is correct — no ownership mixin
    needed since there's no pk being looked up."""

    def post(self, request):
        locker = getattr(request.user, 'locker', None)
        if locker is None:
            return JsonResponse({'error': 'No locker found'}, status=404)

        service = RazorpayService()
        if not service.is_enabled:
            return JsonResponse({'error': 'Payments not configured'}, status=503)

        from apps.notifications.models import AppSettings
        price = AppSettings.get_settings().premium_annual_price
        amount_paise = int(price * 100)

        with transaction.atomic():
            existing = Payment.objects.select_for_update().filter(
                user=request.user, payment_type='premium_subscription', status='pending',
                created_at__gte=timezone.now() - timedelta(minutes=30),
            ).order_by('-created_at').first()
            # Same rule as shipment orders: reuse only if the price still matches.
            if existing and existing.razorpay_order_id and existing.amount != price:
                existing.status = 'failed'
                existing.failure_reason = 'Superseded: premium price changed before payment completed'
                existing.save(update_fields=['status', 'failure_reason'])
                existing = None
            if existing and existing.razorpay_order_id:
                return JsonResponse({
                    'order_id': existing.razorpay_order_id,
                    'amount': int(existing.amount * 100),
                    'currency': existing.currency,
                    'key_id': service.key_id,
                    'payment_pk': str(existing.pk),
                })

            payment = Payment.objects.create(
                user=request.user, amount=price, currency='INR',
                payment_type='premium_subscription', payment_method='razorpay', status='pending',
                description='CamelTrunk Premium — annual subscription',
            )
            order = service.create_order(
                amount_paise=amount_paise, currency='INR', receipt=payment.display_id,
                notes={'user_id': str(request.user.id), 'purpose': 'premium_subscription'},
            )
            if not order:
                payment.status = 'failed'
                payment.failure_reason = 'Order creation failed'
                payment.save()
                return JsonResponse({'error': 'Payment order creation failed'}, status=502)

            payment.razorpay_order_id = order['id']
            payment.save()

        return JsonResponse({
            'order_id': order['id'], 'amount': amount_paise, 'currency': 'INR',
            'key_id': service.key_id, 'payment_pk': str(payment.pk),
        })


class VerifyPaymentView(LoginRequiredMixin, View):
    """Verify Razorpay payment signature and mark payment as captured."""

    def post(self, request):
        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return HttpResponseBadRequest('Invalid JSON')

        # Valid JSON but not an object (e.g. a bare array/number/string) has
        # no .get() -- reject cleanly here instead of letting the next line
        # raise AttributeError. Distinct message from the shape/length
        # failure below (same 400 status) -- this is "the body isn't even
        # the right shape to contain parameters" vs. "the parameters
        # themselves are invalid"; previously both cases returned the
        # identical text, making it unclear which failure occurred without
        # exposing any request content.
        if not isinstance(data, dict):
            return JsonResponse({'error': 'Malformed request body'}, status=400)

        razorpay_order_id = data.get('razorpay_order_id', '')
        razorpay_payment_id = data.get('razorpay_payment_id', '')
        razorpay_signature = data.get('razorpay_signature', '')

        if not all([razorpay_order_id, razorpay_payment_id, razorpay_signature]):
            return JsonResponse({'error': 'Missing payment parameters'}, status=400)

        # Type/length schema check on the three Razorpay-supplied identifiers
        # before they touch a DB lookup or the HMAC verifier -- not a format
        # regex (Razorpay's exact id shape is a vendor contract this repo
        # can't pin down safely), just: strings, no markup, sane length cap.
        from django.core.exceptions import ValidationError
        from indiabox.validators import validate_text_input
        try:
            razorpay_order_id = validate_text_input(
                razorpay_order_id, field_name='razorpay_order_id', min_length=1, max_length=100)
            razorpay_payment_id = validate_text_input(
                razorpay_payment_id, field_name='razorpay_payment_id', min_length=1, max_length=100)
            razorpay_signature = validate_text_input(
                razorpay_signature, field_name='razorpay_signature', min_length=1, max_length=100)
        except ValidationError:
            return JsonResponse({'error': 'Invalid payment parameters'}, status=400)

        payment = get_object_or_404(
            Payment,
            razorpay_order_id=razorpay_order_id,
            user=request.user,
        )

        service = RazorpayService()
        is_valid = service.verify_payment_signature(
            razorpay_order_id, razorpay_payment_id, razorpay_signature
        )

        if not is_valid:
            # Conditional update: only an open payment may become failed.
            Payment.objects.filter(pk=payment.pk, status__in=OPEN_STATUSES).update(
                status='failed', failure_reason='Signature verification failed'
            )
            logger.warning(
                f"Payment signature FAILED: user={request.user.email} order={razorpay_order_id}"
            )
            return JsonResponse({'error': 'Payment verification failed'}, status=400)

        with transaction.atomic():
            try:
                payment = Payment.objects.select_for_update().get(
                    razorpay_order_id=razorpay_order_id, user=request.user
                )
            except Payment.DoesNotExist:
                raise Http404

            if payment.status == 'captured':
                if _is_refund_flagged(payment):
                    return JsonResponse(_STALE_ORDER_RESPONSE, status=409)
                return JsonResponse({'status': 'success', 'payment_id': str(payment.pk)})
            if payment.status in SETTLED_STATUSES:
                logger.warning(
                    f"Verify on settled payment rejected: user={request.user.email} "
                    f"order={razorpay_order_id} status={payment.status}"
                )
                return JsonResponse({'error': 'Payment already settled'}, status=400)

            payment.razorpay_payment_id = razorpay_payment_id
            payment.razorpay_signature = razorpay_signature
            payment.status = 'captured'
            payment.paid_at = timezone.now()
            payment.save()

            applied = apply_payment_captured_side_effects(payment)

        if not applied:
            return JsonResponse(_STALE_ORDER_RESPONSE, status=409)

        logger.info(
            f"Payment VERIFIED: user={request.user.email} "
            f"order={razorpay_order_id} amount={payment.amount}"
        )
        return JsonResponse({'status': 'success', 'payment_id': str(payment.pk)})


@method_decorator(csrf_exempt, name='dispatch')
class RazorpayWebhookView(View):
    """Handle Razorpay webhook callbacks (server-to-server)."""

    def post(self, request):
        signature = request.headers.get('X-Razorpay-Signature', '')
        if not signature:
            return HttpResponseBadRequest('Missing signature')

        # Webhook secret from AppSettings (preferred) or env fallback
        import os
        from apps.notifications.models import AppSettings

        settings = AppSettings.load()
        webhook_secret = (settings.razorpay_webhook_secret or '').strip() if settings else ''
        if not webhook_secret:
            webhook_secret = os.getenv('RAZORPAY_WEBHOOK_SECRET', '').strip()

        if not webhook_secret:
            logger.error("Razorpay webhook secret not configured in AppSettings or env")
            return JsonResponse({'error': 'Webhook not configured'}, status=503)

        service = RazorpayService()
        if not service.verify_webhook_signature(request.body, signature, webhook_secret):
            logger.warning("Razorpay webhook signature verification failed")
            return HttpResponseBadRequest('Invalid signature')

        try:
            payload = json.loads(request.body)
        except json.JSONDecodeError:
            return HttpResponseBadRequest('Invalid JSON')

        event = payload.get('event', '')

        if event == 'payment.captured':
            payment_entity = payload.get('payload', {}).get('payment', {}).get('entity', {})
            order_id = payment_entity.get('order_id')
            payment_id = payment_entity.get('id')

            # Defensive shape/length guard on these two provider-supplied
            # identifiers before they reach a DB lookup (order_id) or a DB
            # write (payment_id) -- HMAC verification already establishes
            # this payload came from Razorpay, but a malformed value here
            # (wrong JSON type, or oversized) would otherwise risk an
            # unhandled TypeError from the ORM equality filter below, or --
            # for payment_id specifically -- a crash on .save(): Payment.
            # razorpay_payment_id is a CharField with no null=True, so
            # assigning None (payment_id missing from the payload) would
            # violate the column's NOT NULL constraint. Bounded at 100
            # chars to match that field's own max_length and
            # VerifyPaymentView's existing 100-char shape guard for the
            # same identifiers in the checkout flow. No dangerous-pattern
            # filtering -- these values are already signature-authenticated,
            # not attacker-controlled free text, so only shape/length is
            # checked, same scope as the error_description length fix above.
            if not (isinstance(order_id, str) and 0 < len(order_id) <= 100):
                if order_id:
                    logger.warning(
                        f"Webhook: order_id failed shape validation (type={type(order_id).__name__})"
                    )
                order_id = None
            if not (isinstance(payment_id, str) and 0 < len(payment_id) <= 100):
                payment_id = ''

            if order_id:
                try:
                    with transaction.atomic():
                        payment = Payment.objects.select_for_update().get(razorpay_order_id=order_id)

                        captured_now = payment.status not in SETTLED_STATUSES
                        if captured_now:
                            payment.razorpay_payment_id = payment_id
                            payment.status = 'captured'
                            payment.paid_at = timezone.now()
                            payment.save()
                            apply_payment_captured_side_effects(payment)
                    if captured_now:
                        logger.info(f"Webhook: Payment captured for order {order_id}")
                except Payment.DoesNotExist:
                    logger.warning(f"Webhook: Payment not found for order {order_id}")

        elif event == 'payment.failed':
            payment_entity = payload.get('payload', {}).get('payment', {}).get('entity', {})
            order_id = payment_entity.get('order_id')
            if order_id:
                try:
                    payment = Payment.objects.get(razorpay_order_id=order_id)
                    # failure_reason is a CharField(max_length=255) -- Django
                    # doesn't enforce that at .save() time (only full_clean()
                    # does, which this path never calls), so an over-length
                    # value would otherwise reach Postgres raw and raise
                    # StringDataRightTruncation. Scoped to a length check only
                    # (matching the model field's own max_length -- the same
                    # bound indiabox.validators.validate_text_input would use)
                    # -- content/pattern filtering is out of scope here, since
                    # any <=255-char value must keep behaving exactly as
                    # before. On rejection, fall back to the same default
                    # text this line already used for a missing
                    # error_description -- not a new convention, not a
                    # truncation of the oversized value.
                    error_description = payment_entity.get('error_description', 'Payment failed')
                    if isinstance(error_description, str) and len(error_description) > 255:
                        logger.warning(
                            f"Webhook: error_description for order {order_id} exceeds 255 chars "
                            f"(length={len(error_description)}) -- using default failure reason"
                        )
                        error_description = 'Payment failed'
                    # Conditional update: a late/out-of-order failed event
                    # must not overwrite a captured or refunded payment.
                    updated = Payment.objects.filter(
                        pk=payment.pk, status__in=OPEN_STATUSES
                    ).update(status='failed', failure_reason=error_description)
                    if updated:
                        logger.info(f"Webhook: Payment failed for order {order_id}")
                    else:
                        logger.info(
                            f"Webhook: ignored payment.failed for order {order_id} (status={payment.status})"
                        )
                except Payment.DoesNotExist:
                    pass

        return JsonResponse({'status': 'ok'})
