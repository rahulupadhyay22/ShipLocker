from django.contrib import admin
from django.utils import timezone
from django.utils.html import format_html
from django import forms
from unfold.admin import ModelAdmin, TabularInline
from unfold.decorators import display
from .models import Parcel, ParcelImage, ReturnRequest, DiscardRequest, Batch, UserQuota
from .services.batch_billing import get_open_batch, check_abandonment


BATCH_STATUS_COLORS = {
    'active_free': ('badge-approved', '🆓'),
    'active_chargeable': ('badge-action-required', '💰'),
    'closed': ('badge-discarded', '🔒'),
    'pending': ('badge-pending', '⏳'),
}


# ---- Status color maps ----
PARCEL_STATUS_COLORS = {
    'pending': ('badge-pending', '⏳'),
    'action_required': ('badge-action-required', '⚠️'),
    'approved': ('badge-approved', '✅'),
    'shipped': ('badge-shipped', '📦'),
    'returned': ('badge-returned', '↩️'),
    'discarded': ('badge-discarded', '🗑️'),
}

REQUEST_STATUS_COLORS = {
    'requested': ('badge-requested', '⏳'),
    'approved': ('badge-approved', '✅'),
    'processing': ('badge-processing', '🔄'),
    'completed': ('badge-completed', '✅'),
    'confirmed': ('badge-confirmed', '✅'),
    'discarded': ('badge-discarded', '🗑️'),
    'rejected': ('badge-cancelled', '❌'),
}


class ParcelImageForm(forms.ModelForm):
    """Custom form for ParcelImage with file upload."""
    image_file = forms.ImageField(required=False, label='Upload Image')
    
    class Meta:
        model = ParcelImage
        fields = ['parcel', 'is_primary', 'caption', 'image_path']

    def clean_image_file(self):
        image_file = self.cleaned_data.get('image_file')
        if image_file:
            from django.core.exceptions import ValidationError
            from indiabox.validators import validate_file_upload
            try:
                validate_file_upload(image_file)
            except ValidationError as e:
                raise forms.ValidationError(str(e))
        return image_file

    def save(self, commit=True):
        instance = super().save(commit=False)
        
        # Handle file upload
        image_file = self.cleaned_data.get('image_file')
        if image_file:
            from .utils import upload_parcel_image, get_user_locker_id
            
            # Get locker_id from parcel
            locker_id = instance.parcel.locker.locker_id
            parcel_id = instance.parcel.display_id
            
            # Upload to Supabase
            file_path = upload_parcel_image(
                file=image_file,
                locker_id=locker_id,
                parcel_display_id=parcel_id,
                is_primary=instance.is_primary
            )
            instance.image_path = file_path
        
        if commit:
            instance.save()
        return instance


class ParcelImageInline(TabularInline):
    model = ParcelImage
    form = ParcelImageForm
    extra = 1
    readonly_fields = ['uploaded_at', 'image_preview']
    fields = ['image_file', 'image_path', 'is_primary', 'caption', 'image_preview', 'uploaded_at']
    
    def image_preview(self, obj):
        if obj.image_path:
            url = obj.image_url
            if url:
                return format_html('<a href="{}" target="_blank"><img src="{}" style="max-height: 80px; border-radius: 4px;"/></a>', url, url)
        return '-'
    image_preview.short_description = 'Preview'


@admin.register(Parcel)
class ParcelAdmin(ModelAdmin):
    list_display = ['display_id', 'trunk_id', 'customer_name', 'status_badge', 'item_name', 'weight_kg', 'storage_info', 'received_at']
    list_filter = ['status', 'category', 'received_at']
    search_fields = ['display_id', 'locker__locker_id', 'locker__user__email', 'item_name']
    readonly_fields = ['display_id', 'trunk_id', 'customer_name', 'created_at', 'updated_at', 'received_at']
    autocomplete_fields = ['locker']
    inlines = [ParcelImageInline]
    date_hierarchy = 'received_at'
    list_per_page = 25

    fieldsets = (
        ('Locker Info', {
            'fields': ('locker', 'trunk_id', 'customer_name', 'status')
        }),
        ('Inspection', {
            'fields': ('weight_kg', 'inspection_notes')
        }),
        ('📐 Dimensions (for volumetric weight)', {
            'fields': ('length_cm', 'width_cm', 'height_cm'),
            'classes': ('collapse',),
            'description': 'Enter box dimensions in cm. Volumetric weight = (L × W × H) / 5000'
        }),
        ('Declaration', {
            'fields': ('item_name', 'item_price', 'item_currency', 'category', 'customs_description', 'invoice_url')
        }),
        ('Timestamps', {
            'fields': ('received_at', 'approved_at', 'created_at', 'updated_at'),
            'classes': ('collapse',)
        }),
    )
    
    actions = ['mark_action_required', 'mark_approved', 'mark_pending']

    def get_queryset(self, request):
        """Optimize admin list queries with select_related.

        Prevents N+1 queries for trunk_id, customer_name, and storage_info columns.
        Without this: 51 queries for 25 rows → with this: 2 queries.
        """
        from django.db.models import Prefetch
        from .services.batch_billing import OPEN_BATCH_STATUSES
        # storage_info used to run get_open_batch() once per row; load every
        # listed locker's open batch in one extra query instead.
        return super().get_queryset(request).select_related('locker', 'locker__user').prefetch_related(
            Prefetch('locker__batches', queryset=Batch.objects.filter(batch_status__in=OPEN_BATCH_STATUSES),
                     to_attr='open_batches'))

    @display(
        description='Status',
        ordering='status',
        label={
            'pending': 'warning',
            'action_required': 'danger',
            'approved': 'success',
            'shipped': 'info',
            'returned': 'info',
            'discarded': 'danger',
        }
    )
    def status_badge(self, obj):
        return obj.status
    
    def trunk_id(self, obj):
        # obj is None on the add-parcel form (no Parcel exists yet), not a missing relation
        if obj is None:
            return '-'
        return obj.locker.locker_id
    trunk_id.short_description = 'Trunk ID'
    trunk_id.admin_order_field = 'locker__locker_id'

    def customer_name(self, obj):
        # obj is None on the add-parcel form (no Parcel exists yet), not a missing relation
        if obj is None:
            return '-'
        return obj.locker.user.get_full_name()
    customer_name.short_description = 'Customer'
    customer_name.admin_order_field = 'locker__user__full_name'
    
    def storage_info(self, obj):
        # Storage is billed per Trunk ID (Batch), not per parcel — "days
        # remaining free" comes from the locker's one open batch. `days`
        # itself is just this parcel's own age, independent of billing.
        if obj is None or not obj.received_at:
            return '-'
        days = (timezone.now() - obj.received_at).days

        open_batches = getattr(obj.locker, 'open_batches', None)
        if open_batches is not None:  # prefetched by get_queryset
            batch = open_batches[0] if open_batches else None
        else:
            batch = get_open_batch(obj.locker)
        if batch is None or batch.free_storage_end_date is None:
            if batch is not None and batch.batch_status == 'active_chargeable':
                return format_html('<span style="color:#EF4444;font-weight:600;">{}d (overdue)</span>', days)
            return format_html('{}d', days)

        remaining = (batch.free_storage_end_date - timezone.localdate()).days
        if remaining <= 0:
            return format_html('<span style="color:#EF4444;font-weight:600;">{}d (overdue)</span>', days)
        elif remaining <= 5:
            return format_html('<span style="color:#F59E0B;font-weight:600;">{}d ({}d left)</span>', days, remaining)
        return format_html('{}d', days)
    storage_info.short_description = 'Storage'
    
    # Individual .save() calls below, not bulk .update() — Django never
    # sends pre_save/post_save signals for QuerySet.update(), and
    # apps/locker/signals.py relies on those to create/join/close the
    # locker's batch when a parcel's status crosses the warehouse boundary.

    # Excludes parcels that have already left the warehouse (shipped/
    # returned/discarded) — flipping one of those back into pending/
    # action_required/approved would re-enter it into IN_WAREHOUSE_STATUSES
    # (signals.py) and double-count an already-departed parcel into a new
    # storage batch.
    _LEFT_WAREHOUSE_STATUSES = ('shipped', 'returned', 'discarded')

    @admin.action(description='⏳ Mark as Pending')
    def mark_pending(self, request, queryset):
        for parcel in queryset.exclude(status__in=self._LEFT_WAREHOUSE_STATUSES):
            parcel.status = 'pending'
            parcel.save(update_fields=['status', 'updated_at'])

    @admin.action(description='⚠️ Mark as Action Required')
    def mark_action_required(self, request, queryset):
        for parcel in queryset.exclude(status__in=self._LEFT_WAREHOUSE_STATUSES):
            parcel.status = 'action_required'
            parcel.save(update_fields=['status', 'updated_at'])

    @admin.action(description='✅ Mark as Approved')
    def mark_approved(self, request, queryset):
        from django.utils import timezone
        for parcel in queryset.exclude(status__in=self._LEFT_WAREHOUSE_STATUSES):
            parcel.status = 'approved'
            parcel.approved_at = timezone.now()
            parcel.save(update_fields=['status', 'approved_at', 'updated_at'])


@admin.register(ParcelImage)
class ParcelImageAdmin(ModelAdmin):
    form = ParcelImageForm
    list_display = ['parcel', 'is_primary', 'image_preview', 'uploaded_at']
    list_filter = ['is_primary']
    search_fields = ['parcel__locker__locker_id']
    raw_id_fields = ['parcel']
    readonly_fields = ['uploaded_at', 'image_preview']
    fields = ['parcel', 'image_file', 'image_path', 'is_primary', 'caption', 'image_preview', 'uploaded_at']
    
    def image_preview(self, obj):
        if obj.image_path:
            url = obj.image_url
            if url:
                return format_html('<a href="{}" target="_blank"><img src="{}" style="max-height: 100px; border-radius: 8px;"/></a>', url, url)
        return '-'
    image_preview.short_description = 'Preview'


@admin.register(ReturnRequest)
class ReturnRequestAdmin(ModelAdmin):
    list_display = ['parcel', 'status_badge', 'reason_preview', 'requested_at', 'processed_at']
    list_filter = ['status']
    search_fields = ['parcel__locker__locker_id', 'parcel__display_id']
    raw_id_fields = ['parcel']
    readonly_fields = ['requested_at']
    date_hierarchy = 'requested_at'
    
    actions = ['approve_requests', 'complete_requests']
    
    @display(
        description='Status',
        ordering='status',
        label={
            'requested': 'warning',
            'approved': 'success',
            'processing': 'info',
            'completed': 'success',
            'confirmed': 'success',
            'discarded': 'danger',
            'rejected': 'danger',
        }
    )
    def status_badge(self, obj):
        return obj.status
    
    def reason_preview(self, obj):
        reason = getattr(obj, 'reason', '') or ''
        if len(reason) > 60:
            return reason[:60] + '...'
        return reason or '-'
    reason_preview.short_description = 'Reason'
    
    @admin.action(description='✅ Approve selected requests')
    def approve_requests(self, request, queryset):
        queryset.filter(status='requested').update(status='approved')
    
    @admin.action(description='✅ Mark as Completed')
    def complete_requests(self, request, queryset):
        """Per-object, not a bare queryset.update() — this is the moment
        staff confirm the parcel has actually shipped back to the customer,
        so the Parcel itself must leave IN_WAREHOUSE_STATUSES too (signals.py),
        or the storage batch never decrements/closes for it."""
        from django.utils import timezone
        now = timezone.now()
        for req in queryset.select_related('parcel'):
            req.status = 'completed'
            req.completed_at = now
            req.save(update_fields=['status', 'completed_at'])
            req.parcel.status = 'returned'
            req.parcel.save(update_fields=['status', 'updated_at'])


@admin.register(DiscardRequest)
class DiscardRequestAdmin(ModelAdmin):
    list_display = ['parcel', 'status_badge', 'requested_at', 'discarded_at']
    list_filter = ['status']
    search_fields = ['parcel__locker__locker_id', 'parcel__display_id']
    raw_id_fields = ['parcel']
    readonly_fields = ['requested_at']
    date_hierarchy = 'requested_at'
    
    actions = ['confirm_requests', 'mark_discarded']
    
    @display(
        description='Status',
        ordering='status',
        label={
            'requested': 'warning',
            'approved': 'success',
            'processing': 'info',
            'completed': 'success',
            'confirmed': 'success',
            'discarded': 'danger',
            'rejected': 'danger',
        }
    )
    def status_badge(self, obj):
        return obj.status
    
    @admin.action(description='✅ Confirm selected requests')
    def confirm_requests(self, request, queryset):
        queryset.filter(status='requested').update(status='confirmed')
    
    @admin.action(description='🗑️ Mark as Discarded')
    def mark_discarded(self, request, queryset):
        """Per-object, not a bare queryset.update() — same reason as
        ReturnRequestAdmin.complete_requests: the Parcel must also leave
        IN_WAREHOUSE_STATUSES once it's actually been thrown away."""
        from django.utils import timezone
        now = timezone.now()
        for req in queryset.select_related('parcel'):
            req.status = 'discarded'
            req.discarded_at = now
            req.save(update_fields=['status', 'discarded_at'])
            req.parcel.status = 'discarded'
            req.parcel.save(update_fields=['status', 'updated_at'])


@admin.register(Batch)
class BatchAdmin(ModelAdmin):
    """Read-mostly view of the batch storage/billing state machine — see
    apps/locker/README_STORAGE_BILLING.md. Batches are created/updated by
    apps/locker/services/batch_billing.py, not edited by hand; this admin
    exists for visibility (manual testing, support lookups), not data entry."""
    list_display = [
        'locker', 'status_badge', 'plan_type_at_creation', 'current_parcel_count',
        'first_parcel_received_date', 'free_storage_end_date', 'first_unpaid_charge_date',
        'abandonment_status', 'closed_at',
    ]
    list_filter = ['batch_status', 'plan_type_at_creation', 'quota_year']
    search_fields = ['locker__locker_id', 'locker__user__email']

    def has_delete_permission(self, request, obj=None):
        # A batch is the storage-billing record its charges hang off; it is
        # opened/closed by batch_billing.py, never removed by hand.
        return False
    raw_id_fields = ['locker']
    readonly_fields = ['created_at', 'updated_at']
    date_hierarchy = 'first_parcel_received_date'

    @display(
        description='Status',
        ordering='batch_status',
        label={
            'active_free': 'success',
            'active_chargeable': 'warning',
            'closed': 'info',
            'pending': 'warning',
        }
    )
    def status_badge(self, obj):
        return obj.batch_status

    def abandonment_status(self, obj):
        """Visibility only — mirrors batch_billing.check_abandonment() so
        staff can see the 60-day clock without dropping into a shell. This
        admin does not lock the Trunk ID or restrict shipments itself; that
        enforcement is still a future view/action, per the storage-fee spec."""
        if obj.first_unpaid_charge_date is None:
            return '—'
        overdue_days = (timezone.localdate() - obj.first_unpaid_charge_date).days
        if check_abandonment(obj, timezone.localdate()):
            return format_html(
                '<span style="color:#EF4444;font-weight:600;">⚠️ Abandoned ({}d)</span>', overdue_days
            )
        elif overdue_days >= 45:
            return format_html(
                '<span style="color:#F59E0B;font-weight:600;">{}d overdue</span>', overdue_days
            )
        return f'{overdue_days}d overdue'
    abandonment_status.short_description = 'Abandonment Clock'


@admin.register(UserQuota)
class UserQuotaAdmin(ModelAdmin):
    """Free-plan annual batch-pass pool, one row per user (shared across
    every Trunk ID that user has). Visibility only — passes_remaining/
    passes_used are managed by batch_billing.py, not hand-edited here."""
    list_display = ['user', 'passes_remaining', 'passes_used', 'annual_quota', 'quota_year', 'updated_at']
    list_filter = ['quota_year']
    search_fields = ['user__email']
    raw_id_fields = ['user']
    readonly_fields = ['updated_at']
