from datetime import timedelta

from django.db import migrations, models
from django.db.models import F


def mark_already_reminded(apps, schema_editor):
    """Lockers 1-6 days from expiry got their reminder on day 7 under the old
    exact-day rule; mark them so the catch-up rule doesn't send a second."""
    from django.utils import timezone
    Locker = apps.get_model('accounts', 'Locker')
    today = timezone.localdate()
    Locker.objects.filter(
        plan_type='paid', payment_grace_until__isnull=True,
        premium_expires_at__gt=today, premium_expires_at__lt=today + timedelta(days=7),
    ).update(renewal_reminder_sent_for=F('premium_expires_at'))


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0009_user_anonymized_at_user_deletion_requested_at_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='locker',
            name='renewal_reminder_sent_for',
            field=models.DateField(blank=True, editable=False, help_text='premium_expires_at the renewal reminder was sent for (a renewal changes the date, re-arming it).', null=True),
        ),
        migrations.RunPython(mark_already_reminded, migrations.RunPython.noop),
    ]
