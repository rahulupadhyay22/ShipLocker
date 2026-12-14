from django.contrib import admin
from django.utils.html import format_html
from unfold.admin import ModelAdmin
from .models import AppSettings


# Write-only in the admin: see AppSettingsAdmin.get_form.
SECRET_FIELDS = (
    'whatsapp_api_token',
    'dhl_api_secret',
    'fedex_secret_key',
    'aramex_password',
    'bluedart_api_token',
    'bluedart_license_key',
    'razorpay_key_secret',
    'razorpay_webhook_secret',
    'supabase_service_role_key',
)


@admin.register(AppSettings)
class AppSettingsAdmin(ModelAdmin):
    """
    Admin interface for managing all app settings.
    Organized into logical sections with help text.
    """
    
    fieldsets = (
        ('🏢 General Settings', {
            'fields': (
                'site_name',
                'support_email',
                'support_phone',
                'warehouse_address',
            ),
            'description': 'Basic site configuration'
        }),
        ('💬 WhatsApp Cloud API', {
            'fields': (
                'whatsapp_enabled',
                'whatsapp_api_token',
                'whatsapp_phone_number_id',
                'whatsapp_business_account_id',
            ),
            'description': 'Configure WhatsApp notifications via Meta Cloud API. Get credentials from developers.facebook.com',
            'classes': ('collapse',),
        }),
        ('📱 WhatsApp Message Templates', {
            'fields': (
                'template_parcel_added',
                'template_parcel_action_required',
                'template_shipment_created',
                'template_shipment_updated',
            ),
            'description': 'Template names must match approved templates in Meta Business Manager',
            'classes': ('collapse',),
        }),
        ('📦 DHL Express API', {
            'fields': (
                'dhl_enabled',
                'dhl_test_mode',
                'dhl_api_key',
                'dhl_api_secret',
                'dhl_account_number',
            ),
            'description': 'DHL Express shipping integration. Get API credentials from developer.dhl.com',
            'classes': ('collapse',),
        }),
        ('📦 FedEx API', {
            'fields': (
                'fedex_enabled',
                'fedex_test_mode',
                'fedex_api_key',
                'fedex_secret_key',
                'fedex_account_number',
            ),
            'description': 'FedEx shipping integration. Get API credentials from developer.fedex.com',
            'classes': ('collapse',),
        }),
        ('📦 Aramex API', {
            'fields': (
                'aramex_enabled',
                'aramex_test_mode',
                'aramex_username',
                'aramex_password',
                'aramex_account_number',
                'aramex_account_pin',
                'aramex_account_entity',
            ),
            'description': 'Aramex shipping integration',
            'classes': ('collapse',),
        }),
        ('🚚 BlueDart API', {
            'fields': (
                'bluedart_enabled',
                'bluedart_test_mode',
                'bluedart_login_id',
                'bluedart_license_key',
                'bluedart_customer_code',
                'bluedart_api_token',
                'bluedart_area_code',
            ),
            'description': 'BlueDart shipping integration for India domestic. Get credentials from bluedart.com',
            'classes': ('collapse',),
        }),
        ('💳 Razorpay Payment Gateway', {
            'fields': (
                'razorpay_enabled',
                'razorpay_test_mode',
                'razorpay_key_id',
                'razorpay_key_secret',
                'razorpay_webhook_secret',
                'premium_annual_price',
            ),
            'description': 'Razorpay payment integration. Get credentials from dashboard.razorpay.com',
            'classes': ('collapse',),
        }),
        ('☁️ Supabase Storage', {
            'fields': (
                'supabase_url',
                'supabase_anon_key',
                'supabase_service_role_key',
            ),
            'description': 'Supabase configuration for file storage',
            'classes': ('collapse',),
        }),
        ('🧾 GST / Invoice Details', {
            'fields': (
                'company_legal_name',
                'company_gstin',
                'company_pan',
                'company_registered_address',
                'company_state',
                'gst_rate_percent',
            ),
            'description': 'Shown on every generated GST invoice. company_state is compared against each domestic shipment\'s delivery state to decide CGST+SGST vs IGST.',
        }),
        ('⚖️ DPDP Act Compliance', {
            'fields': (
                'grievance_officer_name',
                'grievance_officer_email',
                'privacy_policy_version',
            ),
            'description': 'Grievance officer contact shown on the Privacy Policy page. '
                            'Bump the policy version whenever the (legally reviewed) policy text changes.',
        }),
        ('ℹ️ Status', {
            'fields': ('integration_dashboard', 'updated_at',),
        }),
    )
    
    readonly_fields = ('updated_at', 'integration_dashboard')
    
    def integration_dashboard(self, obj):
        """Show a visual dashboard of integration statuses."""
        integrations = [
            ('WhatsApp', obj.whatsapp_enabled, '💬'),
            ('DHL Express', obj.dhl_enabled, '📦'),
            ('FedEx', obj.fedex_enabled, '📦'),
            ('Aramex', obj.aramex_enabled, '📦'),
            ('BlueDart', obj.bluedart_enabled, '🚚'),
            ('Razorpay', obj.razorpay_enabled, '💳'),
        ]
        
        supabase_configured = bool(obj.supabase_url and obj.supabase_service_role_key)
        integrations.append(('Supabase', supabase_configured, '☁️'))
        
        chips = []
        for name, enabled, icon in integrations:
            css = 'chip-enabled' if enabled else 'chip-disabled'
            dot = '🟢' if enabled else '⚪'
            chips.append(f'<span class="integration-chip {css}">{icon} {dot} {name}</span>')
        
        return format_html(
            '<div class="integration-status">{}</div>',
            format_html(''.join(chips))
        )
    integration_dashboard.short_description = 'Integration Status'
    
    def has_add_permission(self, request):
        # Only allow one instance (singleton)
        return not AppSettings.objects.exists()
    
    def has_delete_permission(self, request, obj=None):
        # Don't allow deletion
        return False
    
    def changelist_view(self, request, extra_context=None):
        # Auto-redirect to the single settings instance
        obj, created = AppSettings.objects.get_or_create(pk=1)
        from django.shortcuts import redirect
        return redirect(f'/manage-rb-panel/notifications/appsettings/{obj.pk}/change/')
    
    def get_form(self, request, obj=None, **kwargs):
        """Secrets are write-only: the saved value is never sent to the
        browser (not even as a hidden or password-masked value), so it can't
        leak via screen shares, screenshots or page source. A blank box keeps
        the saved secret; typing a value replaces it."""
        from unfold.widgets import UnfoldAdminPasswordWidget

        form = super().get_form(request, obj, **kwargs)
        for name in SECRET_FIELDS:
            field = form.base_fields.get(name)
            if field is None:
                continue
            field.widget = UnfoldAdminPasswordWidget(render_value=False, attrs={'autocomplete': 'new-password'})
            field.required = False
            saved = bool(obj and getattr(obj, name))
            field.help_text = ('✅ Saved (hidden). Leave blank to keep it; type a new value to replace it.'
                               if saved else '⚪ Not set.')
            # Blank means "unchanged", so it doesn't show up as an edit.
            field.has_changed = lambda initial, data: bool(data)
        return form

    def save_model(self, request, obj, form, change):
        if change:
            saved = AppSettings.objects.filter(pk=obj.pk).values(*SECRET_FIELDS).first() or {}
            for name in SECRET_FIELDS:
                if name in form.cleaned_data and not form.cleaned_data[name]:
                    setattr(obj, name, saved.get(name, ''))
        super().save_model(request, obj, form, change)
