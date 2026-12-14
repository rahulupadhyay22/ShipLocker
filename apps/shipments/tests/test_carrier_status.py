"""Carrier statuses: failed-delivery wording must not read as delivered,
unknown wording keeps the current status, and status never moves backwards
(sync_tracking cron and the tracking-number signal)."""
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from apps.accounts.models import Locker, User
from apps.shipments.models import Shipment
from apps.shipments.services.bluedart_service import BlueDartService
from apps.shipments.services.carrier_factory import CarrierFactory, should_apply_carrier_status
from apps.shipments.services.dhl_service import DHLService, TrackingResult


class StatusMappingTests(SimpleTestCase):
    def setUp(self):
        self.bluedart = BlueDartService.__new__(BlueDartService)  # skip AppSettings lookup
        self.dhl = DHLService.__new__(DHLService)

    def test_failed_delivery_is_not_delivered(self):
        for service in (self.bluedart, self.dhl):
            for text in ('Undelivered - consignee not available', 'Shipment not delivered',
                         'Delivery attempted - premises closed'):
                with self.subTest(service=type(service).__name__, text=text):
                    self.assertEqual(service._map_status(text), 'out_for_delivery')

    def test_real_delivery_still_delivered(self):
        self.assertEqual(self.bluedart._map_status('Shipment Delivered'), 'delivered')
        self.assertEqual(self.dhl._map_status('Delivered - Signed for by: J'), 'delivered')

    def test_unknown_wording_reports_no_status(self):
        self.assertEqual(self.bluedart._map_status('Weather delay'), '')
        self.assertEqual(self.dhl._map_status('Weather delay'), '')


class ForwardOnlyRuleTests(SimpleTestCase):
    def test_rule(self):
        cases = [
            ('dispatched', 'in_transit', True),
            ('in_transit', 'customs', True),
            ('customs', 'in_transit', True),          # cleared customs, travelling on
            ('in_transit', 'delivered', True),
            ('out_for_delivery', 'in_transit', False),  # stale scan
            ('dispatched', 'packing', False),         # DHL "pre-transit"
            ('delivered', 'returned', False),         # final
            ('cancelled', 'in_transit', False),       # outside the carrier flow
            ('pending_payment', 'dispatched', False),
            ('in_transit', '', False),
            ('in_transit', 'in_transit', False),
        ]
        for current, new, expected in cases:
            with self.subTest(current=current, new=new):
                self.assertEqual(should_apply_carrier_status(current, new), expected)


def _result(status):
    return TrackingResult(success=True, status=status, status_description=status, location='',
                          timestamp=None, raw_status=status, events=[])


class StatusNeverMovesBackwardsTests(TestCase):
    def setUp(self):
        user = User.objects.create(email='fwd@example.com', is_active=True)
        Locker.objects.create(user=user)
        self.shipment = Shipment.objects.create(
            user=user, shipment_type='international', status='out_for_delivery',
            recipient_name='Jane', address_line1='1 St', city='X', state='Y',
            postal_code='1', country='United States', shipping_cost=Decimal('1.00'), carrier='dhl',
        )
        Shipment.objects.filter(pk=self.shipment.pk).update(tracking_number='TRK1')

    def test_sync_ignores_a_backwards_status(self):
        with patch.object(CarrierFactory, 'track_shipment', return_value=_result('in_transit')):
            call_command('sync_tracking', stdout=StringIO())
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, 'out_for_delivery')

    def test_sync_still_moves_forward(self):
        with patch.object(CarrierFactory, 'track_shipment', return_value=_result('delivered')):
            call_command('sync_tracking', stdout=StringIO())
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, 'delivered')
        self.assertIsNotNone(self.shipment.delivered_at)

    def test_tracking_number_signal_cannot_revive_a_cancelled_shipment(self):
        Shipment.objects.filter(pk=self.shipment.pk).update(status='cancelled')
        self.shipment.refresh_from_db()
        with (
            patch.object(CarrierFactory, 'track_shipment', return_value=_result('in_transit')) as track,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.shipment.tracking_number = 'TRK2'
            self.shipment.save()
        track.assert_called_once()  # the sync really ran
        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, 'cancelled')
