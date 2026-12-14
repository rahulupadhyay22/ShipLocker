"""
Management command to send Premium renewal reminders, start grace periods,
and auto-downgrade lapsed Premium lockers.

Usage:
    python manage.py sync_premium_renewals             # process all Premium lockers
    python manage.py sync_premium_renewals --dry-run    # show what would happen, no writes

Schedule to run once per day, alongside sync_storage_batches:
    0 2 * * * cd /path/to/project && python manage.py sync_premium_renewals
"""

from datetime import timedelta
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from apps.accounts.models import Locker
from apps.locker.services import batch_billing
from apps.notifications.signals import send_notification


class Command(BaseCommand):
    help = 'Send renewal reminders, start grace periods, and auto-downgrade lapsed Premium lockers.'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true')

    def handle(self, *args, **options):
        dry_run = options.get('dry_run', False)
        today = timezone.localdate()
        queryset = Locker.objects.filter(
            plan_type='paid', premium_expires_at__isnull=False
        ).select_related('user')
        reminded = entered_grace = downgraded = errors = 0

        for locker in queryset:
            try:
                with transaction.atomic():
                    counts = self._process(locker, today, dry_run)
                reminded += counts == 'reminded'
                entered_grace += counts == 'grace'
                downgraded += counts == 'downgraded'
            except Exception as e:
                errors += 1
                self.stdout.write(self.style.ERROR(f"  {locker.locker_id}: {e}"))

        self.stdout.write(self.style.SUCCESS(
            f"Reminders: {reminded}, entered grace: {entered_grace}, downgraded: {downgraded}, errors: {errors}"
        ))
        if dry_run:
            self.stdout.write(self.style.WARNING("(Dry run — no changes saved)"))

    def _process(self, locker, today, dry_run):
        """One locker, in one transaction (the caller's): a failure part-way
        rolls back its steps together. Returns what happened, or None."""
        days_until_expiry = (locker.premium_expires_at - today).days
        # Any day in the last week, once per term: a missed cron run on day 7
        # no longer skips the reminder.
        if (0 < days_until_expiry <= 7 and locker.payment_grace_until is None
                and locker.renewal_reminder_sent_for != locker.premium_expires_at):
            if not dry_run:
                renewal_link = settings.SITE_URL + reverse('accounts:subscription')
                components = [
                    {
                        "type": "body",
                        "parameters": [
                            {"type": "text", "text": locker.user.get_full_name()},
                            {"type": "text", "text": locker.premium_expires_at.strftime('%d %b %Y')},
                            {"type": "text", "text": renewal_link},
                        ]
                    }
                ]
                locker.renewal_reminder_sent_for = locker.premium_expires_at
                locker.save(update_fields=['renewal_reminder_sent_for'])
                send_notification(locker.user, 'premium_renewal_reminder', components=components)
            return 'reminded'
        if today >= locker.premium_expires_at and locker.payment_grace_until is None:
            if not dry_run:
                batch_billing.enter_grace_period(locker, today)
            return 'grace'
        if (
            locker.payment_grace_until is not None
            and today > timezone.localtime(locker.payment_grace_until).date()
        ):
            if not dry_run:
                batch_billing.resolve_grace_period(locker, today, payment_succeeded=False)
                locker.premium_expires_at = None
                locker.save(update_fields=['premium_expires_at'])
            return 'downgraded'
        return None
