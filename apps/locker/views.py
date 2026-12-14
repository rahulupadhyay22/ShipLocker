import json
import logging
from datetime import timedelta
from decimal import Decimal

from django.shortcuts import render, redirect, get_object_or_404
from django.views import View
from django.views.generic import ListView, DetailView
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib import messages
from django.http import JsonResponse
from django.utils import timezone
from django.db import transaction
from django.db.models import Count, Q
from django.core.paginator import Paginator

from .models import Parcel, ParcelImage, ReturnRequest, DiscardRequest

logger = logging.getLogger('security')


def _first_form_error_message(form):
    """Return the first Form error, formatted exactly like the
    pre-migration `messages.error(request, str(e))` /
    `JsonResponse({'error': str(e)})` did for a raised ValidationError --
    Django's ValidationError.__str__() renders as a repr'd single-item list
    (e.g. "['Invalid category.']"), which this reproduces so error text
    stays byte-identical to what these views flashed/returned before the
    Forms migration."""
    from django.core.exceptions import ValidationError
    for errors in form.errors.values():
        return str(ValidationError(errors[0]))
    return str(ValidationError('Invalid input.'))


def _get_locker_tab_counts(locker):
    """Get all locker tab counts in a single aggregate query.

    Returns dict with action_count, ready_count, return_count, discard_count.
    Replaces 4 separate count() queries with 1 aggregate call.
    """
    from django.db.models import Count, Q, Subquery, OuterRef

    parcel_counts = Parcel.objects.filter(locker=locker).aggregate(
        action_count=Count('id', filter=Q(status='action_required')),
        ready_count=Count('id', filter=Q(status='approved')),
    )

    # Return and discard counts come from different models, but are small queries
    parcel_counts['return_count'] = ReturnRequest.objects.filter(
        parcel__locker=locker
    ).exclude(status='completed').count()
    parcel_counts['discard_count'] = DiscardRequest.objects.filter(
        parcel__locker=locker
    ).exclude(status='discarded').count()

    return parcel_counts


class MyTrunkView(LoginRequiredMixin, View):
    """Unified trunk view: action-required + ready-to-ship + returns + discards in one grid."""
    template_name = 'locker/my_trunk.html'

    def get(self, request):
        locker = request.user.locker

        # Storage is billed per Trunk ID (Batch), not per parcel — every
        # parcel in this locker shares the same "days left" figure, so
        # compute it once from the locker's one open batch instead of a
        # removed per-parcel property.
        from .services.batch_billing import get_open_batch
        open_batch = get_open_batch(locker)
        if open_batch and open_batch.free_storage_end_date:
            locker_days_left = max(0, (open_batch.free_storage_end_date - timezone.localdate()).days)
        else:
            locker_days_left = 0

        active_tab = request.GET.get('tab', 'ready_to_ship')
        if active_tab not in ('action_required', 'ready_to_ship', 'returns', 'discards'):
            active_tab = 'ready_to_ship'

        # Only the tab being shown is loaded (it used to load all four and
        # throw three away); the tab badges come from _get_locker_tab_counts.
        items = []
        if active_tab in ('action_required', 'ready_to_ship'):
            status = 'action_required' if active_tab == 'action_required' else 'approved'
            label, css = (('Action Required', 'status-action') if active_tab == 'action_required'
                          else ('Ready to Ship', 'status-approved'))
            for p in Parcel.objects.filter(locker=locker, status=status).prefetch_related('images'):
                items.append({
                    'parcel': p, 'kind': active_tab, 'status_label': label,
                    'status_class': css, 'title': p.item_name or 'Unnamed Item',
                    'weight_kg': p.weight_kg, 'display_id': p.display_id, 'date': p.received_at,
                    'image': p.images.first(), 'pk': p.pk, 'days_left': locker_days_left,
                })
        elif active_tab == 'returns':
            return_status_class = {
                'completed': 'status-delivered', 'rejected': 'status-action',
            }
            for r in ReturnRequest.objects.filter(parcel__locker=locker).exclude(status='completed').select_related('parcel').prefetch_related('parcel__images'):
                items.append({
                    'parcel': r.parcel, 'kind': 'returns', 'status_label': r.get_status_display(),
                    'status_class': return_status_class.get(r.status, 'status-pending'),
                    'title': r.parcel.item_name or r.parcel.tracking_number,
                    'weight_kg': r.parcel.weight_kg, 'display_id': r.parcel.display_id, 'date': r.requested_at,
                    'image': r.parcel.images.first(), 'pk': r.parcel.pk, 'days_left': locker_days_left,
                })
        else:
            discard_status_class = {'discarded': 'status-delivered'}
            for d in DiscardRequest.objects.filter(parcel__locker=locker).exclude(status='discarded').select_related('parcel').prefetch_related('parcel__images'):
                items.append({
                    'parcel': d.parcel, 'kind': 'discards', 'status_label': d.get_status_display(),
                    'status_class': discard_status_class.get(d.status, 'status-action'),
                    'title': d.parcel.item_name or d.parcel.tracking_number,
                    'weight_kg': d.parcel.weight_kg, 'display_id': d.parcel.display_id, 'date': d.requested_at,
                    'image': d.parcel.images.first(), 'pk': d.parcel.pk, 'days_left': locker_days_left,
                })

        items.sort(key=lambda i: i['date'] or timezone.now(), reverse=True)

        paginator = Paginator(items, 20)
        page_obj = paginator.get_page(request.GET.get('page'))
        from .utils import prefetch_signed_urls
        prefetch_signed_urls('parcel-images', [i['image'].image_path for i in page_obj if i['image']])

        context = {
            'page_obj': page_obj,
            'items': page_obj.object_list,
            'active_tab': active_tab,
            'locker': locker,
            'has_kyc': request.user.kyc_documents.filter(status='approved').exists(),
        }
        context.update(_get_locker_tab_counts(locker))
        return render(request, self.template_name, context)


class ParcelDetailView(LoginRequiredMixin, DetailView):
    """Parcel detail with approval form."""
    template_name = 'locker/parcel_detail.html'
    context_object_name = 'parcel'
    
    def get_queryset(self):
        return Parcel.objects.filter(
            locker=self.request.user.locker
        ).prefetch_related('images', 'shipment_items__shipment')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        images = list(self.object.images.all())
        from .utils import prefetch_signed_urls
        prefetch_signed_urls('parcel-images', [img.image_path for img in images])
        context['primary_image'] = images[0] if images else None
        context['earliest_image'] = images[-1] if images else None

        shipment_items = list(self.object.shipment_items.all())
        context['shipment_item'] = shipment_items[0] if shipment_items else None

        # Latest request drives the timeline's return/discard branch below —
        # a parcel can have more than one historically (e.g. a rejected
        # return followed by a new one).
        context['return_request'] = self.object.return_requests.order_by('-requested_at').first()
        context['discard_request'] = self.object.discard_requests.order_by('-requested_at').first()
        context['is_return_flow'] = self.object.status in ('return_requested', 'return_approved', 'returned')
        context['is_discard_flow'] = self.object.status in ('discard_requested', 'discarded')

        # Storage is billed per Trunk ID (Batch) now, not per parcel — this
        # parcel's "storage left" comes from its locker's one open batch.
        from .services.batch_billing import get_open_batch
        batch = get_open_batch(self.object.locker)
        if batch and batch.free_storage_end_date:
            context['storage_days_remaining'] = max(0, (batch.free_storage_end_date - timezone.localdate()).days)
            context['storage_is_overdue'] = context['storage_days_remaining'] <= 0
        else:
            context['storage_days_remaining'] = 0
            context['storage_is_overdue'] = batch is not None and batch.batch_status == 'active_chargeable'

        return context


def _apply_declaration(parcel, cleaned):
    """Apply submitted declaration fields to parcel (in memory); return the
    labels of required ones still empty. These feed the customs declaration:
    the page marks them required, but that's only HTML -- enforce it here on
    the resulting values (submitted now or already on file)."""
    for field in ('item_name', 'item_price', 'category', 'customs_description'):
        if cleaned[field] is not None:
            setattr(parcel, field, cleaned[field])
    return [label for field, label in (
        ('item_name', 'Item name'),
        ('category', 'Category'),
        ('customs_description', 'Customs description'),
    ) if not (getattr(parcel, field) or '').strip()]


class ApproveParcelView(LoginRequiredMixin, View):
    """Handle parcel approval."""

    def post(self, request, pk):
        from .forms import ParcelApprovalForm

        # Strict schema, not sanitize-and-store: these values feed the
        # customs declaration. ParcelApprovalForm wraps the same
        # indiabox.validators calls -- see apps/locker/forms.py.
        form = ParcelApprovalForm(request.POST, request.FILES)
        if not form.is_valid():
            messages.error(request, _first_form_error_message(form))
            return redirect('locker:parcel_detail', pk=pk)
        cleaned = form.cleaned_data

        parcel = get_object_or_404(Parcel, pk=pk, locker=request.user.locker)
        if parcel.status != 'action_required':
            messages.error(request, 'This parcel cannot be approved.')
            return redirect('locker:parcel_detail', pk=pk)
        missing = _apply_declaration(parcel, cleaned)
        if missing:  # before any upload: nothing to clean up
            messages.error(request, f"Please fill in: {', '.join(missing)}")
            return redirect('locker:parcel_detail', pk=pk)

        # Upload the invoice (up to 5 MB) BEFORE taking the row lock, so the
        # parcel isn't locked for the whole storage call. If approval is then
        # refused under the lock, the uploaded file is deleted again.
        invoice_path, upload_failed = None, False
        if cleaned['invoice']:
            try:
                from .utils import upload_invoice
                invoice_path = upload_invoice(
                    file=cleaned['invoice'],
                    locker_id=str(request.user.locker.locker_id),
                    parcel_display_id=parcel.display_id,
                    is_personal_shop=parcel.personal_shop_request.exists(),
                )
            except Exception:
                logger.exception(f'Invoice upload failed for parcel {parcel.pk}')
                upload_failed = True

        def refuse(message):
            if invoice_path:
                from apps.accounts.services import delete_storage_file
                delete_storage_file('invoices', invoice_path)
            messages.error(request, message)
            return redirect('locker:parcel_detail', pk=pk)

        with transaction.atomic():
            parcel = get_object_or_404(
                Parcel.objects.select_for_update(), pk=pk, locker=request.user.locker
            )
            if parcel.status != 'action_required':  # changed while uploading
                return refuse('This parcel cannot be approved.')
            missing = _apply_declaration(parcel, cleaned)  # re-check on the locked row
            if missing:
                return refuse(f"Please fill in: {', '.join(missing)}")

            if invoice_path:
                parcel.invoice_url = invoice_path
            parcel.status = 'approved'
            parcel.approved_at = timezone.now()
            parcel.save()

        if upload_failed:
            messages.warning(request, 'Invoice upload failed. Parcel still approved.')
        messages.success(request, f'Parcel {parcel.tracking_number} approved and ready to ship!')
        return redirect('locker:ready_to_ship')


class CreateReturnPaymentOrderView(LoginRequiredMixin, View):
    """Create a Razorpay order for the Return Service Charge. The actual
    ReturnRequest is only created once this payment is captured — see
    apps/locker/services/returns.py's finalize_return_request, invoked from
    apps/payments/views.py's apply_payment_captured_side_effects."""

    def post(self, request, pk):
        from apps.content.services import get_service_charge
        from apps.payments.models import Payment
        from apps.payments.services import RazorpayService
        from .forms import ReasonForm

        form = ReasonForm(request.POST, required=True, field_name='Reason for return')
        if not form.is_valid():
            return JsonResponse({'error': _first_form_error_message(form)}, status=400)
        reason = form.cleaned_data['reason']

        parcel = get_object_or_404(Parcel, pk=pk, locker=request.user.locker)
        if parcel.status not in ('action_required', 'approved'):
            return JsonResponse({'error': 'Return cannot be requested for this parcel.'}, status=400)

        charge = get_service_charge('return_service_charge')
        amount = charge.compute() if charge else Decimal('0.00')

        if amount <= 0:
            # Inactive/misconfigured charge -> free return, same as a
            # misconfigured consolidation fee is treated as "not charged"
            # rather than "returns are blocked".
            from .services.returns import create_return_request
            with transaction.atomic():
                parcel = Parcel.objects.select_for_update().get(pk=parcel.pk)
                # Re-check under the lock: the check above read an unlocked
                # row, so a concurrent ship/discard/return may have won.
                if parcel.status not in ('action_required', 'approved'):
                    return JsonResponse({'error': 'Return cannot be requested for this parcel.'}, status=400)
                create_return_request(parcel, reason)
            return JsonResponse({'status': 'success'})

        amount_paise = int(amount * 100)

        service = RazorpayService()
        if not service.is_enabled:
            return JsonResponse({'error': 'Payments not configured'}, status=503)

        with transaction.atomic():
            # Dedupe by parcel — Payment has no dedicated FK for this charge
            # type (parcel_id lives in notes, same as batch_charge_ids does
            # for shipment payments), so check recent pending orders in Python.
            recent = Payment.objects.select_for_update().filter(
                user=request.user,
                payment_type='return_service_charge',
                status='pending',
                created_at__gte=timezone.now() - timedelta(minutes=30),
            ).order_by('-created_at')
            existing = None
            for candidate in recent:
                try:
                    candidate_notes = json.loads(candidate.notes)
                except (TypeError, ValueError):
                    continue
                if candidate_notes.get('parcel_id') == str(parcel.pk):
                    existing = candidate
                    break

            if existing and existing.razorpay_order_id and existing.amount == amount:
                return JsonResponse({
                    'order_id': existing.razorpay_order_id,
                    'amount': int(existing.amount * 100),
                    'currency': existing.currency,
                    'key_id': service.key_id,
                    'payment_pk': str(existing.pk),
                })

            payment = Payment.objects.create(
                user=request.user,
                amount=amount,
                payment_type='return_service_charge',
                payment_method='razorpay',
                status='pending',
                description=f'Return Service Charge for {parcel.display_id}',
                notes=json.dumps({'parcel_id': str(parcel.pk), 'reason': reason}),
            )

            order = service.create_order(
                amount_paise=amount_paise,
                currency=charge.currency if charge else 'INR',
                receipt=payment.display_id,
                notes={'parcel_id': str(parcel.pk)},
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
            'currency': charge.currency if charge else 'INR',
            'key_id': service.key_id,
            'payment_pk': str(payment.pk),
        })


class RequestDiscardView(LoginRequiredMixin, View):
    """Request discard for a parcel."""
    
    def post(self, request, pk):
        from .forms import ReasonForm

        form = ReasonForm(request.POST, required=False, field_name='Reason for discard')
        if not form.is_valid():
            messages.error(request, _first_form_error_message(form))
            return redirect('locker:parcel_detail', pk=pk)
        reason = form.cleaned_data['reason']

        with transaction.atomic():
            parcel = get_object_or_404(
                Parcel.objects.select_for_update(), pk=pk, locker=request.user.locker
            )

            if parcel.status not in ['action_required', 'approved']:
                messages.error(request, 'Discard cannot be requested for this parcel.')
                return redirect('locker:parcel_detail', pk=pk)

            DiscardRequest.objects.create(parcel=parcel, reason=reason)
            parcel.status = 'discard_requested'
            parcel.save()

        messages.warning(request, 'Discard request submitted. This action is irreversible once confirmed.')
        return redirect('locker:discards')
