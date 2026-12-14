"""H7: tracking events carrying datetime timestamps must actually be saved,
by both the sync_tracking cron and the tracking-number signal."""
from datetime import datetime, timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import User, Locker
from apps.shipments.models import Shipment, TrackingEvent
from apps.shipments.services.carrier_factory import CarrierFactory
from apps.shipments.services.dhl_service import TrackingResult


def _result(status, events):
    return TrackingResult(
        success=True, status=status, status_description=status, location='Delhi',
        timestamp=events[-1]['timestamp'] if events else None, raw_status=status, events=events,
    )


def _event(status, hours_ago):
    return {'status': status, 'description': status, 'location': 'Delhi',
            'timestamp': timezone.now().replace(microsecond=0) - timedelta(hours=hours_ago)}


class TrackingSyncTests(TestCase):
    def setUp(self):
        user = User.objects.create(email='tracking@example.com', is_active=True)
        Locker.objects.create(user=user)
        # Create without tracking first so the save signal doesn't call a carrier.
        self.shipment = Shipment.objects.create(
            user=user, shipment_type='international', status='dispatched',
            recipient_name='Jane', address_line1='1 St', city='X', state='Y',
            postal_code='1', country='United States', shipping_cost=Decimal('1.00'),
            carrier='dhl',
        )
        Shipment.objects.filter(pk=self.shipment.pk).update(tracking_number='TRK123')

    def _sync(self, result):
        with patch.object(CarrierFactory, 'track_shipment', return_value=result):
            call_command('sync_tracking', stdout=StringIO())

    def test_sync_saves_events_with_datetime_timestamps(self):
        self._sync(_result('in_transit', [_event('pickup', 5), _event('in_transit', 1)]))

        self.shipment.refresh_from_db()
        self.assertEqual(self.shipment.status, 'in_transit')
        self.assertEqual(TrackingEvent.objects.filter(shipment=self.shipment).count(), 2)

    def test_new_scans_saved_even_when_status_unchanged(self):
        pickup = _event('pickup', 5)  # built once: two now()-based builds can straddle a second
        self._sync(_result('in_transit', [pickup]))
        self._sync(_result('in_transit', [pickup, _event('arrived_facility', 1)]))
        self.assertEqual(TrackingEvent.objects.filter(shipment=self.shipment).count(), 2)

    def test_resync_does_not_duplicate_events(self):
        events = [_event('pickup', 5), _event('in_transit', 1)]
        self._sync(_result('in_transit', events))
        self._sync(_result('in_transit', events))
        self.assertEqual(TrackingEvent.objects.filter(shipment=self.shipment).count(), 2)

    def test_tracking_number_signal_saves_events(self):
        result = _result('in_transit', [_event('pickup', 3)])
        with (
            patch.object(CarrierFactory, 'track_shipment', return_value=result) as track,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.shipment.refresh_from_db()
            self.shipment.tracking_number = 'TRK999'
            self.shipment.save()
            track.assert_not_called()  # carrier is called after commit, not during the save
        self.assertEqual(TrackingEvent.objects.filter(shipment=self.shipment).count(), 1)


class BlueDartTimestampTests(TestCase):
    def test_parsed_timestamps_are_timezone_aware(self):
        from unittest.mock import MagicMock
        from apps.shipments.services.bluedart_service import BlueDartService
        svc = BlueDartService()
        svc.license_key, svc.login_id = 'k', 'l'
        resp = MagicMock()
        resp.json.return_value = {'ShipmentData': {
            'Status': 'IT', 'StatusDateTime': '2026-12-01 10:00:00',
            'Scans': [{'ScanType': 'PU', 'ScanDateTime': '2026-12-01 09:00:00'}],
        }}
        with patch('apps.shipments.services.bluedart_service.requests.post', return_value=resp):
            result = svc.track('AWB1')
        self.assertTrue(result.success, result.error)
        self.assertTrue(timezone.is_aware(result.timestamp))
        self.assertTrue(timezone.is_aware(result.events[0]['timestamp']))
