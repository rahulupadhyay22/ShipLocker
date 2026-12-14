from django.db import migrations, models
from django.db.models import Count


def refuse_if_duplicates(apps, schema_editor):
    """Fail with a readable list (instead of a raw IntegrityError) if any
    parcel is already in more than one shipment; fix those rows first."""
    ShipmentItem = apps.get_model('shipments', 'ShipmentItem')
    dupes = list(ShipmentItem.objects.values('parcel_id').annotate(n=Count('id'))
                 .filter(n__gt=1).values_list('parcel_id', flat=True)[:50])
    if dupes:
        raise RuntimeError(
            'Cannot add uniq_shipmentitem_parcel: these parcels are in more than one '
            f'shipment, remove the extra ShipmentItem rows first: {dupes}'
        )


class Migration(migrations.Migration):

    dependencies = [
        ('shipments', '0011_trackingevent_raw_data_encoder'),
    ]

    operations = [
        migrations.RunPython(refuse_if_duplicates, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name='shipmentitem',
            constraint=models.UniqueConstraint(fields=('parcel',), name='uniq_shipmentitem_parcel'),
        ),
    ]
