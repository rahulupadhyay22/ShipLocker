from django.shortcuts import render, redirect, get_object_or_404
from django.views import View
from django.views.generic import TemplateView, CreateView, UpdateView, DeleteView
from django.contrib.auth import login, logout
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib import messages
from django.http import JsonResponse, HttpResponse
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.urls import reverse
from django.template.loader import render_to_string
from django.utils import timezone
import logging

from indiabox.mixins import ObjectOwnershipRequiredMixin, SecureActionMixin
from .models import User, Locker, SavedAddress, ConsentRecord, ensure_locker
from .forms import SavedAddressForm
from .account_deletion import delete_user_account, DeletionBlocked
from .services import (
    SupabaseAuth,
    _monthly_category_totals,
    build_sparkline_geometry,
    calculate_premium_savings_breakdown,
    calculate_premium_savings_trend,
    windowed_savings_pct,
)


def _client_ip(request):
    return SecureActionMixin()._get_client_ip(request)


def _record_signup_consent(request, user):
    """Called only when VerifyOTPView/GoogleCallbackView actually creates a
    new User — pulls the timestamp/IP the consent checkbox was submitted
    with from the session (set in LoginView.post/GoogleLoginView.post)."""
    from apps.notifications.models import AppSettings
    if not request.session.pop('signup_consent_given', False):
        # Shouldn't happen — both signup entry points require the checkbox —
        # but never block account creation over a missing consent record.
        logger.warning(f"User {user.pk} created with no recorded signup consent.")
        return
    ip_address = request.session.pop('signup_consent_ip', None)
    ConsentRecord.objects.create(
        user=user,
        consent_type='signup',
        policy_version=AppSettings.get_settings().privacy_policy_version,
        ip_address=ip_address,
    )

logger = logging.getLogger('security')


_DEACTIVATED_MESSAGE = 'This account has been deactivated. Please contact support.'

class LoginView(View):
    """Handle email OTP login."""
    template_name = 'accounts/login.html'
    
    def get(self, request):
        if request.user.is_authenticated:
            return redirect('accounts:dashboard')
        return render(request, self.template_name)
    
    def post(self, request):
        email = request.POST.get('email', '').strip().lower()

        if not email:
            messages.error(request, 'Please enter your email address.')
            return render(request, self.template_name)

        if not request.POST.get('privacy_consent'):
            messages.error(request, 'Please agree to the Privacy Policy to continue.')
            return render(request, self.template_name)

        # Validate email format
        from indiabox.validators import validate_email
        from django.core.exceptions import ValidationError
        try:
            validate_email(email)
        except ValidationError as e:
            messages.error(request, str(e))
            return render(request, self.template_name)

        from . import otp_throttle

        # Per-email send limits never lock anyone out: when hit, no new code
        # is sent but the user still goes to the code page -- any recent code
        # (even one an attacker triggered) is in the real owner's inbox.
        blocked = otp_throttle.send_blocked(email)
        if blocked:
            logger.warning(f'OTP send throttled ({blocked}) for {email} from {_client_ip(request)}')
            self._start_otp_session(request, email)
            if blocked == otp_throttle.COOLDOWN:
                messages.info(request, f'We sent a code to {email} less than a minute ago. '
                                       f'Enter it below, or wait a minute to request a new one.')
            else:
                messages.warning(request, f'We have sent several codes to {email} recently. '
                                          f'Enter the latest code from your inbox, or try again later.')
            return redirect('accounts:verify_otp')

        # Send OTP via Supabase
        try:
            auth = SupabaseAuth()
            auth.sign_in_with_otp(email)
            otp_throttle.record_send(email)
            self._start_otp_session(request, email)
            messages.success(request, f'OTP sent to {email}. Please check your inbox.')
            return redirect('accounts:verify_otp')
        except Exception:
            logger.exception(f'OTP send failed for {email}')
            messages.error(request, 'Failed to send OTP. Please try again in a moment.')
            return render(request, self.template_name)


    @staticmethod
    def _start_otp_session(request, email):
        import secrets
        request.session['pending_email'] = email
        # H5: Generate a session-bound token for OTP verification
        request.session['otp_session_token'] = secrets.token_urlsafe(32)
        # Consent is only turned into a ConsentRecord if this OTP verify
        # actually creates a new User — see _record_signup_consent.
        request.session['signup_consent_given'] = True
        request.session['signup_consent_ip'] = _client_ip(request)


class GoogleLoginView(View):
    """Handle Google OAuth login via Supabase.

    POST only (triggered by a submit button in login.html's shared form) —
    the same consent checkbox that gates the email/OTP flow gates this one,
    which a bare GET link couldn't enforce server-side."""

    def get(self, request):
        if request.user.is_authenticated:
            return redirect('accounts:dashboard')
        return redirect('accounts:login')

    def post(self, request):
        if request.user.is_authenticated:
            return redirect('accounts:dashboard')

        if not request.POST.get('privacy_consent'):
            messages.error(request, 'Please agree to the Privacy Policy to continue.')
            return redirect('accounts:login')

        try:
            auth = SupabaseAuth()
            # Get the OAuth URL from Supabase — must point back at our callback,
            # not the dashboard directly, so we can exchange the code for a session.
            redirect_url = request.build_absolute_uri(reverse('accounts:google_callback'))
            oauth_url, code_verifier = auth.sign_in_with_google(redirect_url)
            # PKCE: the verifier has to survive until the callback request, so
            # it rides in the Django session (mirrors the OTP session token below).
            request.session['google_code_verifier'] = code_verifier
            request.session['signup_consent_given'] = True
            request.session['signup_consent_ip'] = _client_ip(request)
            return redirect(oauth_url)
        except Exception:
            logger.exception('Google login failed')
            messages.error(request, 'Google login is temporarily unavailable. Please try email login.')
            return redirect('accounts:login')


class GoogleCallbackView(View):
    """Exchange the Supabase Google OAuth callback code for a Django session."""

    def get(self, request):
        error = request.GET.get('error_description') or request.GET.get('error')
        if error:
            logger.error(f'Google login failed: {error}')
            messages.error(request, 'Google login was cancelled or failed. Please try again.')
            return redirect('accounts:login')

        code = request.GET.get('code')
        code_verifier = request.session.pop('google_code_verifier', None)
        if not code or not code_verifier:
            messages.error(request, 'Google login session expired. Please try again.')
            return redirect('accounts:login')

        try:
            auth = SupabaseAuth()
            result = auth.exchange_code_for_session(code, code_verifier)

            email = result.user.email
            with transaction.atomic():
                user, created = User.objects.get_or_create(
                    email=email,
                    defaults={'supabase_id': result.user.id}
                )
                ensure_locker(user)
                if created:
                    _record_signup_consent(request, user)
            if not user.is_active:
                messages.error(request, _DEACTIVATED_MESSAGE)
                return redirect('accounts:login')
            if not user.supabase_id:
                user.supabase_id = result.user.id
                user.save()

            login(request, user)
            messages.success(request, 'Welcome back!' if not created else 'Account created successfully!')
            return redirect('accounts:dashboard')
        except Exception:
            logger.exception('Google login callback failed')
            messages.error(request, 'Google login failed. Please try again or use email login.')
            return redirect('accounts:login')


class VerifyOTPView(View):
    """Verify OTP and create/login user."""
    template_name = 'accounts/verify_otp.html'
    
    def get(self, request):
        if 'pending_email' not in request.session:
            return redirect('accounts:login')
        return render(request, self.template_name, {
            'email': request.session.get('pending_email'),
            'otp_session_token': request.session.get('otp_session_token', ''),
        })
    
    def post(self, request):
        email = request.session.get('pending_email')
        otp = request.POST.get('otp', '').strip()
        submitted_token = request.POST.get('otp_session_token', '')
        stored_token = request.session.get('otp_session_token', '')
        
        if not email or not otp:
            messages.error(request, 'Invalid request.')
            return redirect('accounts:login')

        from indiabox.validators import validate_otp
        from django.core.exceptions import ValidationError
        try:
            validate_otp(otp)
        except ValidationError:
            messages.error(request, 'Invalid OTP format.')
            return redirect('accounts:login')

        # H5: Verify the session token matches
        if not stored_token or submitted_token != stored_token:
            messages.error(request, 'Session expired. Please request a new OTP.')
            return redirect('accounts:login')

        from . import otp_throttle
        if otp_throttle.code_cancelled(email):
            messages.error(request, 'Too many wrong attempts, so this code has been cancelled '
                                    'for your security. Please request a new code.')
            return redirect('accounts:login')

        try:
            auth = SupabaseAuth()
            result = auth.verify_otp(email, otp)
            
            # Get or create user (+ locker, atomically — a failure to create
            # the Locker shouldn't leave a Locker-less User committed, since
            # several views dereference request.user.locker directly)
            with transaction.atomic():
                user, created = User.objects.get_or_create(
                    email=email,
                    defaults={'supabase_id': result.user.id if result.user else None}
                )
                ensure_locker(user)
                if created:
                    _record_signup_consent(request, user)

            if not user.is_active:
                # The code was right, so clear the throttle -- but don't log in
                # (the auth backend would reject the session on the next request).
                otp_throttle.clear_after_login(email)
                request.session.pop('pending_email', None)
                request.session.pop('otp_session_token', None)
                messages.error(request, _DEACTIVATED_MESSAGE)
                return redirect('accounts:login')

            # Update supabase_id if not set
            if not user.supabase_id and result.user:
                user.supabase_id = result.user.id
                user.save()
            
            # Login user
            otp_throttle.clear_after_login(email)
            login(request, user)
            # Clean up session tokens
            request.session.pop('pending_email', None)
            request.session.pop('otp_session_token', None)
            
            messages.success(request, 'Welcome back!' if not created else 'Account created successfully!')
            return redirect('accounts:dashboard')
            
        except Exception as exc:
            from .services import _is_client_error
            logger.exception(f'OTP verification failed for {email}')
            if _is_client_error(exc):  # a wrong/expired code, not a Supabase outage
                left = otp_throttle.record_wrong_code(email)
                if left == 0:
                    logger.warning(f'OTP cancelled after too many wrong attempts for {email} '
                                   f'(last from {_client_ip(request)})')
                    messages.error(request, 'Too many wrong attempts, so this code has been cancelled '
                                            'for your security. Please request a new code.')
                    return redirect('accounts:login')
                messages.error(request, f'Invalid or expired OTP. {left} attempt'
                                        f'{"" if left == 1 else "s"} left for this code.')
            else:
                messages.error(request, 'Invalid or expired OTP. Please try again.')
            return render(request, self.template_name, {
                'email': email,
                'otp_session_token': stored_token,
            })


class LogoutView(View):
    """Handle logout — POST only to prevent CSRF-based logout."""
    
    def post(self, request):
        logout(request)
        messages.success(request, 'You have been logged out.')
        return redirect('content:home')
    
    def get(self, request):
        # Redirect GET requests to dashboard (don't log out on GET)
        if request.user.is_authenticated:
            return redirect('accounts:dashboard')
        return redirect('accounts:login')


class DashboardView(LoginRequiredMixin, TemplateView):
    """Main user dashboard."""
    template_name = 'accounts/dashboard.html'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        
        # Get user's locker
        locker = ensure_locker(user)
        
        # Get announcements
        from apps.content.services import get_active_announcements
        announcements = get_active_announcements()
        
        # Get parcel counts with single aggregate query (instead of 3 separate counts)
        from apps.locker.models import Parcel
        parcel_counts = Parcel.objects.filter(locker=locker).aggregate(
            action_required_count=Count('id', filter=Q(status='action_required')),
            ready_to_ship_count=Count('id', filter=Q(status='approved')),
        )
        action_required_count = parcel_counts['action_required_count']
        ready_to_ship_count = parcel_counts['ready_to_ship_count']
        
        # Urgent items queryset (only evaluated if template needs it)
        action_required_parcels = Parcel.objects.filter(
            locker=locker, 
            status='action_required'
        )
        
        # Get active shipments
        from apps.shipments.models import Shipment
        active_shipments = Shipment.objects.filter(
            user=user,
            status__in=['packing', 'dispatched', 'in_transit']
        ).count()

        # Parcels currently held in the trunk (inspected, not yet shipped)
        trunk_parcels = list(Parcel.objects.filter(
            locker=locker, status__in=['action_required', 'approved']
        ))
        parcels_in_trunk = len(trunk_parcels)
        from apps.personal_shop.models import PersonalShopRequest
        incoming_count = PersonalShopRequest.objects.filter(locker=locker, status='purchased').count()

        weights = [float(p.weight_kg) for p in trunk_parcels if p.weight_kg]
        total_weight_kg = sum(weights)
        avg_weight_per_item = round(total_weight_kg / parcels_in_trunk, 2) if parcels_in_trunk else 0

        # Storage is billed per Trunk ID (Batch), not per parcel — "days left"
        # comes from the locker's one open batch, not a per-parcel property.
        from apps.locker.services.batch_billing import get_open_batch
        open_batch = get_open_batch(locker)
        if open_batch and open_batch.free_storage_end_date:
            storage_days_left = max(0, (open_batch.free_storage_end_date - timezone.localdate()).days)
        else:
            storage_days_left = 0

        avg_storage_days = round(
            sum((timezone.now() - p.received_at).days for p in trunk_parcels if p.received_at) / parcels_in_trunk, 1
        ) if parcels_in_trunk else 0

        declared_value_total = sum(float(p.item_price) for p in trunk_parcels if p.item_price)

        est_shipping_cost = None
        try:
            from apps.content.models import ShippingZone
            zone = ShippingZone.objects.filter(is_active=True).order_by('order').first()
            if zone and total_weight_kg:
                rate = zone.rates.filter(
                    is_active=True, min_weight__lte=total_weight_kg, max_weight__gt=total_weight_kg
                ).first()
                if rate:
                    est_shipping_cost = rate.calculate_price(total_weight_kg)
        except Exception:
            est_shipping_cost = None

        recent_activity = Parcel.objects.filter(locker=locker).order_by('-updated_at')[:5]
        recent_shipments = Shipment.objects.filter(user=user).annotate(
            items_count=Count('items')
        ).order_by('-created_at')[:5]

        context.update({
            'locker': locker,
            'is_premium': locker.is_premium,
            'premium_savings': locker.premium_savings_display,
            'announcements': announcements,
            'action_required_count': action_required_count,
            'urgent_items': action_required_parcels,
            'ready_to_ship_count': ready_to_ship_count,
            'active_shipments': active_shipments,
            'parcels_in_trunk': parcels_in_trunk,
            'incoming_count': incoming_count,
            'total_weight_kg': round(total_weight_kg, 2),
            'storage_days_left': storage_days_left,
            'avg_weight_per_item': avg_weight_per_item,
            'avg_storage_days': avg_storage_days,
            'declared_value_total': round(declared_value_total, 2),
            'est_shipping_cost': est_shipping_cost,
            'recent_activity': recent_activity,
            'recent_shipments': recent_shipments,
            'trunk_capacity': 30,
        })
        return context


class ProfileView(LoginRequiredMixin, View):
    """User profile management."""
    template_name = 'accounts/profile.html'
    
    def get(self, request):
        from apps.notifications.models import AppSettings

        app_settings = AppSettings.get_settings()
        return render(request, self.template_name, {
            'user': request.user,
            'locker': request.user.locker,
            'is_premium': request.user.locker.is_premium,
            'premium_savings': request.user.locker.premium_savings_display,
            'support_email': app_settings.support_email,
            'support_phone': app_settings.support_phone,
            'kyc_verified': request.user.kyc_documents.filter(status='approved').exists(),
            'total_shipments': request.user.shipments.count(),
            'total_parcels': request.user.locker.parcels.count(),
            'saved_addresses': request.user.saved_addresses.all(),
            'payments': request.user.payments.all()[:10],
        })
    
    def post(self, request):
        from .forms import ProfileUpdateForm

        # ProfileUpdateForm wraps the same indiabox.validators calls this
        # view used to make directly -- see apps/accounts/forms.py.
        form = ProfileUpdateForm(request.POST, user=request.user)
        if not form.is_valid():
            first_error = next(iter(form.errors.get_json_data().values()))[0]['message']
            messages.error(request, first_error)
            return redirect('accounts:profile')

        user = request.user
        user.full_name = form.cleaned_data['full_name']
        user.phone = form.cleaned_data['phone']
        user.whatsapp_number = form.cleaned_data['whatsapp_number']
        user.save()

        messages.success(request, 'Profile updated successfully.')
        return redirect('accounts:profile')


class AccountDataExportView(LoginRequiredMixin, View):
    """DPDP Act self-service data export — everything CamelTrunk holds about
    the requesting user, as a downloadable JSON file. KYC document *files*
    are deliberately excluded (only type/status/dates) — re-exporting raw ID
    scans through a second, less-audited download path isn't worth adding."""

    def get(self, request):
        import json
        from django.core.serializers.json import DjangoJSONEncoder
        from django.http import HttpResponse

        user = request.user
        locker = getattr(user, 'locker', None)

        data = {
            'exported_at': timezone.now(),
            'profile': {
                'email': user.email,
                'full_name': user.full_name,
                'phone': user.phone,
                'whatsapp_number': user.whatsapp_number,
                'date_joined': user.date_joined,
                'locker_id': locker.locker_id if locker else None,
                'plan_type': locker.plan_type if locker else None,
            },
            'kyc_documents': list(
                user.kyc_documents.values('document_type', 'status', 'uploaded_at', 'reviewed_at')
            ),
            'saved_addresses': list(
                user.saved_addresses.values(
                    'label', 'recipient_name', 'address_line1', 'address_line2',
                    'city', 'state', 'postal_code', 'country',
                )
            ),
            'parcels': list(
                locker.parcels.values('display_id', 'item_name', 'status', 'received_at')
            ) if locker else [],
            'shipments': list(
                user.shipments.values(
                    'display_id', 'status', 'tracking_number', 'carrier',
                    'shipping_cost', 'created_at',
                )
            ),
            'payments': list(
                user.payments.values(
                    'display_id', 'amount', 'currency', 'payment_type',
                    'status', 'created_at', 'paid_at',
                )
            ),
        }

        response = HttpResponse(
            json.dumps(data, cls=DjangoJSONEncoder, indent=2),
            content_type='application/json',
        )
        response['Content-Disposition'] = f'attachment; filename="cameltrunk-data-{user.pk}.json"'
        logger.info(f"Data export: {user.email}")
        return response


class AccountDeletionRequestView(LoginRequiredMixin, View):
    """DPDP Act self-service account deletion. See apps/accounts/account_deletion.py
    for what's actually retained vs. erased and why.

    Deliberately doesn't use SecureActionMixin — that mixin logs
    request.user.email *after* dispatch() returns, but this view calls
    logout() partway through, which replaces request.user with an
    AnonymousUser before the mixin's post-dispatch logging line runs.
    Logged manually here instead, before logout."""
    template_name = 'accounts/delete_account.html'

    def get(self, request):
        return render(request, self.template_name)

    def post(self, request):
        if request.POST.get('confirm', '').strip().upper() != 'DELETE':
            messages.error(request, 'Please type DELETE to confirm.')
            return render(request, self.template_name)

        request.user.deletion_requested_at = timezone.now()
        request.user.save(update_fields=['deletion_requested_at'])
        logger.info(f"Secure action: AccountDeletionRequestView by {request.user.email} from {_client_ip(request)}")

        try:
            delete_user_account(request.user)
        except DeletionBlocked as e:
            messages.error(request, str(e))
            return render(request, self.template_name)

        logout(request)
        messages.success(request, 'Your account has been deleted. Financial and shipment '
                                   'records are retained as required by law, no longer linked to your identity.')
        return redirect('content:home')


class SubscriptionSavingsView(LoginRequiredMixin, View):
    """Account > Subscription: itemized Premium savings breakdown, run as a
    live aggregate query (calculate_premium_savings_breakdown) rather than
    the denormalized Locker.premium_savings_amount — see that function's
    docstring for why (occasional-visit page, not the per-render banner)."""
    template_name = 'accounts/subscription.html'

    def get(self, request):
        from django.http import Http404
        from apps.notifications.models import AppSettings

        locker = getattr(request.user, 'locker', None)
        if locker is None:
            raise Http404
        breakdown = calculate_premium_savings_breakdown(locker)
        monthly = _monthly_category_totals(locker)
        trend = calculate_premium_savings_trend(locker, monthly=monthly)
        chart = build_sparkline_geometry(trend) or {}
        return render(request, self.template_name, {
            'locker': locker,
            'breakdown': breakdown,
            'trend': trend,
            'trend_points': chart.get('points_str'),
            'trend_dots': chart.get('dots'),
            'trend_growth_pct': windowed_savings_pct(locker, monthly=monthly),
            'premium_annual_price': AppSettings.get_settings().premium_annual_price,
            **Locker.premium_rate_percentages(),
        })


class _XhrAddressFormMixin:
    """Shared XHR behavior for the address create/update forms: the profile
    page's addresses tab loads the form fragment inline (instead of
    navigating to a separate page) and submits it optimistically. Non-XHR
    requests (JS disabled, direct URL visit) fall through to the normal
    Django form page + redirect."""

    def _is_xhr(self):
        return self.request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    def _render_form_fragment(self, form):
        return render_to_string('accounts/_address_form_fields.html', {
            'form': form,
            'form_action': self.form_action_url(),
            'object': getattr(self, 'object', None),
        }, request=self.request)

    def form_valid(self, form):
        response = super().form_valid(form)
        if self._is_xhr():
            card_html = render_to_string(
                'accounts/_address_card.html', {'address': self.object}, request=self.request,
            )
            return JsonResponse({'success': True, 'pk': str(self.object.pk), 'card_html': card_html})
        return response

    def form_invalid(self, form):
        if self._is_xhr():
            return JsonResponse({'success': False, 'form_html': self._render_form_fragment(form)}, status=400)
        return super().form_invalid(form)


class SavedAddressCreateView(_XhrAddressFormMixin, LoginRequiredMixin, SecureActionMixin, CreateView):
    model = SavedAddress
    form_class = SavedAddressForm
    template_name = 'accounts/address_form.html'

    def form_action_url(self):
        return reverse('accounts:address_add')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['form_action'] = self.form_action_url()
        return context

    def get(self, request, *args, **kwargs):
        self.object = None
        if self._is_xhr():
            return HttpResponse(self._render_form_fragment(self.get_form()))
        return super().get(request, *args, **kwargs)

    def form_valid(self, form):
        form.instance.user = self.request.user
        response = super().form_valid(form)
        if not self._is_xhr():
            messages.success(self.request, 'Address saved.')
        return response

    def get_success_url(self):
        return reverse('accounts:profile') + '?tab=addresses'


class SavedAddressUpdateView(_XhrAddressFormMixin, LoginRequiredMixin, ObjectOwnershipRequiredMixin, SecureActionMixin, UpdateView):
    model = SavedAddress
    form_class = SavedAddressForm
    template_name = 'accounts/address_form.html'

    def get_queryset(self):
        return SavedAddress.objects.filter(user=self.request.user)

    def form_action_url(self):
        return reverse('accounts:address_edit', kwargs={'pk': self.object.pk})

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['form_action'] = self.form_action_url()
        return context

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self._is_xhr():
            return HttpResponse(self._render_form_fragment(self.get_form()))
        return super().get(request, *args, **kwargs)

    def form_valid(self, form):
        response = super().form_valid(form)
        if not self._is_xhr():
            messages.success(self.request, 'Address updated.')
        return response

    def get_success_url(self):
        return reverse('accounts:profile') + '?tab=addresses'


class SavedAddressDeleteView(LoginRequiredMixin, ObjectOwnershipRequiredMixin, SecureActionMixin, DeleteView):
    model = SavedAddress
    template_name = 'accounts/address_confirm_delete.html'

    def get_queryset(self):
        return SavedAddress.objects.filter(user=self.request.user)

    def form_valid(self, form):
        messages.success(self.request, 'Address deleted.')
        return super().form_valid(form)

    def get_success_url(self):
        return reverse('accounts:profile') + '?tab=addresses'


class SavedAddressSetDefaultView(LoginRequiredMixin, SecureActionMixin, View):
    def post(self, request, pk):
        address = get_object_or_404(SavedAddress, pk=pk, user=request.user)
        address.is_default = True
        address.save()

        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': True, 'pk': str(address.pk)})

        messages.success(request, 'Default address updated.')
        return redirect(reverse('accounts:profile') + '?tab=addresses')
