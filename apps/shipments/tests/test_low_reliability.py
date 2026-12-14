"""Low reliability fixes: old-value snapshots live on the instance (no Redis,
no shared dicts), the tracking-number sync runs after commit, DHL 5xx count
toward the circuit breaker, and malformed carrier replies return a result."""
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import TestCase

from apps.accounts.models import Locker, User
from apps.locker.models import Parcel
from apps.shipments.services import dhl_service
from apps.shipments.services.bluedart_service import BlueDartService
from apps.shipments.services.dhl_service import DHLService


class SaveSurvivesRedisOutageTests(TestCase):
    def test_parcel_status_change_saves_and_notifies_without_the_cache(self):
        user = User.objects.create(email='redis@example.com', whatsapp_number='+919999999999')
        parcel = Parcel.objects.create(locker=Locker.objects.create(user=user), item_name='Kurta')
        with patch.object(cache, 'set', side_effect=ConnectionError('redis down')), \
                patch.object(cache, 'get', side_effect=ConnectionError('redis down')), \
                patch('apps.notifications.signals.send_notification') as notify:
            parcel.status = 'action_required'
            parcel.save()  # used to raise from the notification pre_save cache.set
        self.assertEqual(Parcel.objects.get(pk=parcel.pk).status, 'action_required')
        self.assertEqual(notify.call_args.args[1], 'parcel_action_required')

    def test_no_shared_module_level_snapshot_dicts(self):
        from apps.locker import signals as locker_signals
        from apps.shipments import signals as shipment_signals
        for module, name in ((locker_signals, '_original_statuses'),
                             (shipment_signals, '_original_tracking_numbers'),
                             (shipment_signals, '_original_payment_status')):
            self.assertFalse(hasattr(module, name), name)


def _response(status, payload=None):
    response = MagicMock(status_code=status)
    response.json.return_value = payload
    if status >= 400:
        import requests
        response.raise_for_status.side_effect = requests.exceptions.HTTPError(f'{status}')
    return response


class CarrierResponseHandlingTests(TestCase):
    def setUp(self):
        cache.clear()
        self.dhl = DHLService.__new__(DHLService)
        self.dhl.api_key = 'key'
        self.bluedart = BlueDartService.__new__(BlueDartService)
        self.bluedart.license_key, self.bluedart.login_id = 'lic', 'login'

    def _fails(self):
        return cache.get(dhl_service._breaker._fail_key) or 0

    def test_dhl_server_error_counts_toward_the_breaker(self):
        with patch('requests.get', return_value=_response(503)):
            result = self.dhl.track('X1')
        self.assertFalse(result.success)
        self.assertEqual(self._fails(), 1)

    def test_dhl_not_found_does_not(self):
        with patch('requests.get', return_value=_response(404)):
            result = self.dhl.track('X1')
        self.assertEqual(result.error, 'Tracking number not found')
        self.assertEqual(self._fails(), 0)

    def test_malformed_replies_return_a_result_instead_of_raising(self):
        for service, method, payload in ((self.dhl, 'requests.get', ['not', 'a', 'dict']),
                                         (self.bluedart, 'requests.post', ['not', 'a', 'dict'])):
            with self.subTest(service=type(service).__name__), \
                    patch(method, return_value=_response(200, payload)):
                result = service.track('X1')
            self.assertFalse(result.success)
            self.assertIn('Unexpected response', result.error)
