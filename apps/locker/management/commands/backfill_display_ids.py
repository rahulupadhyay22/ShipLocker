from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q
from apps.locker.models import Parcel, max_display_seq
from apps.shipments.models import Shipment

MISSING = Q(display_id__isnull=True) | Q(display_id='')


class Command(BaseCommand):
    help = 'Backfill display_id for Parcels and Shipments (safe to run while the app is live)'

    def handle(self, *args, **kwargs):
        self.stdout.write("Starting backfill process...")

        updated_parcels = self._backfill(
            Parcel, group_field='locker_id', sep='-P',
            id_prefix=lambda p: f"{p.locker.locker_id}-P", related='locker',
        )
        self.stdout.write(self.style.SUCCESS(f"Updated {updated_parcels} parcels."))

        updated_shipments = self._backfill(
            Shipment, group_field='user_id', sep='-S',
            id_prefix=lambda s: f"{(s.user.locker.locker_id if getattr(s.user, 'locker', None) else f'U{str(s.user_id)[:6].upper()}')}-S",
            related='user__locker',
        )
        self.stdout.write(self.style.SUCCESS(f"Updated {updated_shipments} shipments."))

    def _backfill(self, model, group_field, sep, id_prefix, related):
        """One short transaction per locker/user, holding the same row locks
        the ID generators take: a parcel created meanwhile waits, then numbers
        after the backfilled IDs instead of colliding with them."""
        group_keys = model.objects.filter(MISSING).values_list(group_field, flat=True).distinct()
        total = 0
        for key in group_keys:
            with transaction.atomic():
                rows = list(model.objects.select_for_update(of=('self',)).filter(**{group_field: key})
                            .select_related(related).order_by('created_at'))
                seq = max_display_seq([r.display_id for r in rows], sep)
                missing = [r for r in rows if not r.display_id]
                for row in missing:
                    seq += 1
                    row.display_id = f"{id_prefix(row)}{seq:03d}"
                model.objects.bulk_update(missing, ['display_id'])
                total += len(missing)
        if not total:
            self.stdout.write("Nothing to update.")
        return total
