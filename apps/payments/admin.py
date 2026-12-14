from django.contrib import admin
from django.utils.html import format_html
from unfold.admin import ModelAdmin
from unfold.decorators import display
from .models import Payment, BatchCharge, Invoice, PersonalShopInvoice


def _audit(request, action, details):
    """Write one AdminLog row for a money-changing admin action."""
    from apps.content.models import AdminLog
    from indiabox.client_ip import get_client_ip
    ip = get_client_ip(request)
    AdminLog.objects.create(
        user=request.user if request.user.is_authenticated else None,
        action=action[:255], details=details,
        ip_address=ip if ip != 'unknown' else None,
    )


# Fixed once a payment exists: status only moves through the actions below,
# which run the right side effects and write an AdminLog row.
PAYMENT_LOCKED_FIELDS = [
    'user', 'shipment', 'amount', 'currency', 'payment_method', 'status',
    'razorpay_order_id', 'razorpay_payment_id', 'razorpay_signature', 'paid_at',
]


PAYMENT_STATUS_COLORS = {
    'pending':            ('badge-pending', '⏳'),
    'authorized':         ('badge-declaration', '🔐'),
    'captured':           ('badge-delivered', '✅'),
    'failed':             ('badge-cancelled', '❌'),
    'refunded':           ('badge-returned', '↩️'),
    'partially_refunded': ('badge-returned', '↩️'),
}

CHARGE_STATUS_COLORS = {
    'pending': ('badge-pending', '⏳'),
    'paid':    ('badge-delivered', '✅'),
    'waived':  ('badge-info', 'ℹ️'),
}


class RefundRequiredFilter(admin.SimpleListFilter):
    """Payments captured by Razorpay but NOT applied (stale order, already
    paid, cancelled request) -- money must be refunded manually."""
    title = 'refund required'
    parameter_name = 'refund_required'

    def lookups(self, request, model_admin):
        return [('yes', '⚠️ Refund required')]

    def queryset(self, request, queryset):
        if self.value() == 'yes':
            from .views import REFUND_FLAG
            return queryset.filter(status='captured', failure_reason__startswith=REFUND_FLAG)
        return queryset


@admin.register(Payment)
class PaymentAdmin(ModelAdmin):
    list_display = [
        'display_id', 'user', 'shipment', 'formatted_amount',
        'payment_method', 'status_badge', 'created_at'
    ]
    list_filter = [RefundRequiredFilter, 'status', 'payment_method', 'currency', 'created_at']
    search_fields = [
        'display_id', 'user__email',
        'razorpay_order_id', 'razorpay_payment_id',
        'shipment__display_id'
    ]
    readonly_fields = [
        'display_id', 'created_at', 'updated_at', 'paid_at'
    ]
    raw_id_fields = ['user', 'shipment']
    date_hierarchy = 'created_at'
    list_per_page = 25

    fieldsets = (
        ('Payment Info', {
            'fields': ('user', 'shipment', 'amount', 'currency', 'payment_method', 'status', 'description')
        }),
        ('Razorpay Details', {
            'fields': ('razorpay_order_id', 'razorpay_payment_id', 'razorpay_signature'),
            'classes': ('collapse',),
        }),
        ('Refund', {
            'fields': ('refund_amount', 'refund_id'),
            'classes': ('collapse',),
        }),
        ('Failure', {
            'fields': ('failure_reason',),
            'classes': ('collapse',),
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at', 'paid_at'),
            'classes': ('collapse',),
        }),
        ('Notes', {
            'fields': ('notes',),
            'classes': ('collapse',),
        }),
    )

    actions = ['mark_captured', 'mark_failed', 'mark_refunded']

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        if obj is not None:  # adding an offline payment keeps them editable
            fields += [f for f in PAYMENT_LOCKED_FIELDS if f not in fields]
        return fields

    def has_delete_permission(self, request, obj=None):
        return False  # financial record: never delete

    @display(
        description='Status',
        ordering='status',
        label={
            'pending': 'warning',
            'authorized': 'info',
            'captured': 'success',
            'failed': 'danger',
            'refunded': 'info',
            'partially_refunded': 'info',
        }
    )
    def status_badge(self, obj):
        return obj.status

    def formatted_amount(self, obj):
        symbol = '₹' if obj.currency == 'INR' else obj.currency
        return format_html('<strong>{} {}</strong>', symbol, obj.amount)
    formatted_amount.short_description = 'Amount'
    formatted_amount.admin_order_field = 'amount'

    @admin.action(description='✅ Mark as Captured/Paid')
    def mark_captured(self, request, queryset):
        """Per-object, not a bare queryset.update() — this is the only place
        offline payments (bank_transfer/cash/manual) get recorded, so it has
        to run the same side effects a Razorpay capture would: settling
        bundled BatchCharge rows, marking the shipment paid (+ invoice),
        marking a TrunkAssist request paid, or activating premium."""
        from django.db import transaction
        from django.utils import timezone
        from .views import apply_payment_captured_side_effects

        for payment in queryset.filter(status__in=['pending', 'authorized']):
            with transaction.atomic():
                payment.status = 'captured'
                payment.paid_at = timezone.now()
                payment.save(update_fields=['status', 'paid_at'])
                applied = apply_payment_captured_side_effects(payment)
                _audit(request, 'Payment marked captured',
                       f'{payment.display_id} amount={payment.amount} applied={applied}')
                if not applied:
                    self.message_user(
                        request,
                        f'{payment.display_id}: captured but NOT applied ({payment.failure_reason}).',
                        level='warning',
                    )

    @admin.action(description='❌ Mark as Failed')
    def mark_failed(self, request, queryset):
        targets = queryset.filter(status__in=['pending', 'authorized'])
        ids = [f'{p.display_id} amount={p.amount}' for p in targets]
        targets.update(status='failed')
        if ids:
            _audit(request, 'Payment marked failed', '\n'.join(ids))

    def _reverse_paid_state(self, request, payment):
        """A FULL refund of a payment whose effects were applied (not a
        REFUND REQUIRED one -- those never paid anything) means what it paid
        for is no longer paid. Shipments are flipped to payment_status
        'refunded' (status is left alone: a refund can be compensation for a
        parcel already shipped/lost, so staff decide whether to cancel).
        Other payment types are only warned about. Returns an audit note."""
        from .views import _is_refund_flagged
        if payment.status != 'refunded' or _is_refund_flagged(payment):
            return ''
        if payment.shipment_id:
            from apps.shipments.models import Shipment
            shipment = Shipment.objects.get(pk=payment.shipment_id)
            if shipment.payment_status == 'paid':
                shipment.payment_status = 'refunded'
                shipment.save(update_fields=['payment_status', 'updated_at'])
                self.message_user(
                    request,
                    f'Shipment {shipment.display_id} is now Refunded (status: {shipment.get_status_display()}). '
                    f'If it should not ship, cancel it.',
                    level='warning',
                )
                return f' shipment={shipment.display_id} payment_status paid->refunded'
            return ''
        self.message_user(
            request,
            f'{payment.display_id} ({payment.get_payment_type_display()}) was fully refunded but what it paid for '
            f'(premium / TrunkAssist request / return) was NOT reversed. Update it manually if needed.',
            level='warning',
        )
        return ' effects not reversed (non-shipment type)'

    @admin.action(description='↩️ Mark as Refunded (fill Refund ID + amount first)')
    def mark_refunded(self, request, queryset):
        """Closes out a refund done in the Razorpay dashboard. Needs refund_id
        and refund_amount filled in on the payment first; full refund ->
        'refunded', less -> 'partially_refunded'. Leaves the refund filter."""
        done, skipped = 0, []
        for payment in queryset.filter(status__in=['captured', 'partially_refunded']):
            if not payment.refund_id or not payment.refund_amount or payment.refund_amount <= 0:
                skipped.append(payment.display_id)
                continue
            old = payment.status
            payment.status = 'refunded' if payment.refund_amount >= payment.amount else 'partially_refunded'
            payment.save(update_fields=['status', 'updated_at'])
            note = self._reverse_paid_state(request, payment)
            _audit(request, 'Payment marked refunded',
                   f'{payment.display_id} {old}->{payment.status} refund={payment.refund_amount} '
                   f'of {payment.amount} refund_id={payment.refund_id}{note}')
            done += 1
        self.message_user(request, f'{done} payment(s) marked refunded.')
        if skipped:
            self.message_user(request, f'Skipped (fill Refund ID and Refund amount first): {", ".join(skipped)}',
                              level='warning')


@admin.register(BatchCharge)
class BatchChargeAdmin(ModelAdmin):
    list_display = [
        'batch', 'formatted_amount', 'amount_standard', 'charge_date',
        'status_badge', 'payment', 'created_at'
    ]
    list_filter = ['status', 'charge_date']
    search_fields = ['batch__locker__locker_id']
    raw_id_fields = ['batch', 'payment']
    readonly_fields = ['created_at', 'paid_at']

    actions = ['waive_charges']

    def has_delete_permission(self, request, obj=None):
        return False  # financial ledger: waive instead of deleting

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        locker_id = request.GET.get('locker_id')
        if locker_id:
            queryset = queryset.filter(batch__locker__locker_id=locker_id)
        return queryset

    @display(
        description='Status',
        ordering='status',
        label={
            'pending': 'warning',
            'paid': 'success',
            'waived': 'info',
        }
    )
    def status_badge(self, obj):
        return obj.status

    def formatted_amount(self, obj):
        symbol = '₹' if obj.currency == 'INR' else obj.currency
        return format_html('<strong>{} {}</strong>', symbol, obj.amount)
    formatted_amount.short_description = 'Amount'
    formatted_amount.admin_order_field = 'amount'

    @admin.action(description='ℹ️ Waive selected charges')
    def waive_charges(self, request, queryset):
        targets = queryset.filter(status='pending')
        rows = [f'charge={c.pk} batch={c.batch_id} date={c.charge_date} amount={c.amount}' for c in targets]
        targets.update(status='waived', waived_reason='Waived by admin')
        if rows:
            _audit(request, 'Storage charges waived', '\n'.join(rows))


@admin.register(Invoice)
class InvoiceAdmin(ModelAdmin):
    list_display = ['invoice_number', 'shipment', 'customer_name', 'invoice_date', 'total_amount', 'is_zero_rated']
    list_filter = ['is_zero_rated', 'invoice_date']
    search_fields = ['invoice_number', 'shipment__display_id', 'customer_name', 'customer_email']
    raw_id_fields = ['shipment']
    readonly_fields = [
        'shipment', 'invoice_number', 'invoice_date',
        'customer_name', 'customer_email', 'billing_address', 'customer_gstin',
        'payment_reference', 'payment_method', 'amount_paid',
        'shipping_amount', 'storage_fee_amount', 'consolidation_fee_amount', 'taxable_amount',
        'is_zero_rated', 'gst_rate', 'cgst_amount', 'sgst_amount', 'igst_amount', 'total_amount',
        'pdf_document_url', 'created_at',
    ]
    date_hierarchy = 'invoice_date'
    list_per_page = 25

    def download_link(self, obj):
        if not obj.pdf_document_url:
            return '-'
        from apps.locker.utils import get_signed_shipment_doc_url
        try:
            signed_url = get_signed_shipment_doc_url(obj.pdf_document_url)
            return format_html('<a href="{}" target="_blank">📄 Download PDF</a>', signed_url)
        except Exception:
            return 'Unavailable'
    download_link.short_description = 'PDF'

    fieldsets = (
        ('Invoice', {
            'fields': ('shipment', 'invoice_number', 'invoice_date', 'download_link')
        }),
        ('Customer', {
            'fields': ('customer_name', 'customer_email', 'billing_address', 'customer_gstin')
        }),
        ('Payment', {
            'fields': ('payment_reference', 'payment_method', 'amount_paid')
        }),
        ('Charges', {
            'fields': ('shipping_amount', 'storage_fee_amount', 'consolidation_fee_amount', 'taxable_amount')
        }),
        ('GST', {
            'fields': ('is_zero_rated', 'gst_rate', 'cgst_amount', 'sgst_amount', 'igst_amount', 'total_amount')
        }),
    )
    readonly_fields = readonly_fields + ['download_link']

    def has_add_permission(self, request):
        return False  # Invoices are only created by InvoiceService

    def has_delete_permission(self, request, obj=None):
        return False  # PROTECT on the FK already blocks this; admin shouldn't offer it either


@admin.register(PersonalShopInvoice)
class PersonalShopInvoiceAdmin(ModelAdmin):
    list_display = ['invoice_number', 'quotation', 'customer_name', 'invoice_date', 'total_amount']
    list_filter = ['invoice_date']
    search_fields = ['invoice_number', 'quotation__request__display_id', 'customer_name', 'customer_email']
    raw_id_fields = ['quotation']
    readonly_fields = [
        'quotation', 'invoice_number', 'invoice_date',
        'customer_name', 'customer_email',
        'payment_reference', 'payment_method',
        'domestic_shipping_amount', 'service_fee_amount', 'research_fee_amount',
        'travel_expense_amount', 'payment_gateway_charge', 'subtotal', 'total_amount',
        'pdf_document_url', 'created_at', 'download_link',
    ]
    date_hierarchy = 'invoice_date'
    list_per_page = 25

    def download_link(self, obj):
        if not obj.pdf_document_url:
            return '-'
        try:
            return format_html('<a href="{}" target="_blank">📄 Download PDF</a>', obj.signed_url)
        except Exception:
            return 'Unavailable'
    download_link.short_description = 'PDF'

    fieldsets = (
        ('Invoice', {
            'fields': ('quotation', 'invoice_number', 'invoice_date', 'download_link')
        }),
        ('Customer', {
            'fields': ('customer_name', 'customer_email')
        }),
        ('Payment', {
            'fields': ('payment_reference', 'payment_method')
        }),
        ('Amounts', {
            'fields': (
                'domestic_shipping_amount', 'service_fee_amount', 'research_fee_amount',
                'travel_expense_amount', 'payment_gateway_charge', 'subtotal', 'total_amount',
            )
        }),
    )

    def has_add_permission(self, request):
        return False  # Invoices are only created by PersonalShopInvoiceService

    def has_delete_permission(self, request, obj=None):
        return False  # PROTECT on the FK already blocks this; admin shouldn't offer it either
