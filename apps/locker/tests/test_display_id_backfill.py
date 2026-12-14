"""The backfill gives old rows numbers above newer ones. ID generators must
number after the highest used ID (not the newest row's), or every new parcel
in that locker collides with a backfilled ID forever."""
from io import StringIO

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from apps.accounts.models import Locker, User
from apps.locker.models import Parcel, max_display_seq
from apps.shipments.models import Shipment


class MaxDisplaySeqTests(SimpleTestCase):
    def test_highest_number_ignoring_junk(self):
        self.assertEqual(max_display_seq(['L-P002', None, '', 'L-P010', 'L-Pxx', 'L-P009'], '-P'), 10)
        self.assertEqual(max_display_seq([], '-P'), 0)


class BackfillThenNewRowsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(email='bf@example.com', is_active=True)
        self.locker = Locker.objects.create(user=self.user)

    def _parcel_without_id(self):
        p = Parcel.objects.create(locker=self.locker, item_name='old')
        Parcel.objects.filter(pk=p.pk).update(display_id=None)
        return p

    def test_new_parcel_after_backfill_gets_a_free_id(self):
        old = self._parcel_without_id()               # created first, no ID
        newer = Parcel.objects.create(locker=self.locker, item_name='newer')  # gets P001
        call_command('backfill_display_ids', stdout=StringIO())
        old.refresh_from_db()
        self.assertEqual(old.display_id, f'{self.locker.locker_id}-P002')
        # Old code: newest (P001) + 1 = P002 -> IntegrityError, every time.
        fresh = Parcel.objects.create(locker=self.locker, item_name='fresh')
        self.assertEqual(fresh.display_id, f'{self.locker.locker_id}-P003')
        self.assertEqual(newer.display_id, f'{self.locker.locker_id}-P001')

    def test_backfill_numbers_old_rows_in_creation_order_and_is_idempotent(self):
        a, b = self._parcel_without_id(), self._parcel_without_id()
        call_command('backfill_display_ids', stdout=StringIO())
        call_command('backfill_display_ids', stdout=StringIO())
        a.refresh_from_db(); b.refresh_from_db()
        self.assertEqual([a.display_id, b.display_id],
                         [f'{self.locker.locker_id}-P001', f'{self.locker.locker_id}-P002'])

    def test_shipments_too(self):
        def shipment():
            return Shipment.objects.create(
                user=self.user, shipment_type='international', recipient_name='J', address_line1='1',
                city='X', state='Y', postal_code='1', country='United States')
        old = shipment()
        Shipment.objects.filter(pk=old.pk).update(display_id=None)
        shipment()                                      # S001
        call_command('backfill_display_ids', stdout=StringIO())
        old.refresh_from_db()
        self.assertEqual(old.display_id, f'{self.locker.locker_id}-S002')
        self.assertEqual(shipment().display_id, f'{self.locker.locker_id}-S003')
