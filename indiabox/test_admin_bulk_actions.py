"""Admin bulk status actions only act on records in a sensible starting
status (skipping and reporting the rest), record the reviewer on KYC, and
fire the customer notification for TrunkAssist status changes."""
from decimal import Decimal
from unittest.mock import patch

from django.contrib import admin as django_admin
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory, TestCase

from apps.accounts.admin import KYCDocumentAdmin
from apps.accounts.models import KYCDocument, Locker, User
from apps.personal_shop.admin import PersonalShopRequestAdmin
from apps.personal_shop.models import PersonalShopRequest
from apps.shipments.admin import ShipmentAdmin
from apps.shipments.models import Shipment


def _request(user):
    request = RequestFactory().get('/')
    request.user = user
    request.session = {}
    request._messages = FallbackStorage(request)
    return request


def _messages(request):
    return ' | '.join(str(m) for m in get_messages(request))


class BulkActionTestBase(TestCase):
    def setUp(self):
        self.staff = User.objects.create(email='staff@example.com', is_staff=True, is_superuser=True)
        self.customer = User.objects.create(email='cust@example.com', is_active=True)
        self.locker = Locker.objects.create(user=self.customer)


class ShipmentBulkActionTests(BulkActionTestBase):
    def _shipment(self, status, payment_status='paid'):
        s = Shipment.objects.create(
            user=self.customer, shipment_type='international', recipient_name='J', address_line1='1',
            city='X', state='Y', postal_code='1', country='United States', shipping_cost=Decimal('1'),
        )
        Shipment.objects.filter(pk=s.pk).update(status=status, payment_status=payment_status)
        return s

    def _run(self, action, *shipments):
        request = _request(self.staff)
        getattr(ShipmentAdmin(Shipment, django_admin.site), action)(
            request, Shipment.objects.filter(pk__in=[s.pk for s in shipments]))
        for s in shipments:
            s.refresh_from_db()
        return _messages(request)

    def test_packing_does_not_move_a_delivered_or_cancelled_shipment_back(self):
        delivered, cancelled, waiting = (self._shipment('delivered'), self._shipment('cancelled'),
                                         self._shipment('pending_payment'))
        msgs = self._run('mark_packing', delivered, cancelled, waiting)
        self.assertEqual((delivered.status, cancelled.status, waiting.status),
                         ('delivered', 'cancelled', 'packing'))
        self.assertIn('2 shipment(s) skipped', msgs)

    def test_delivered_needs_the_shipment_to_have_left(self):
        packing, in_transit = self._shipment('packing'), self._shipment('in_transit')
        self._run('mark_delivered', packing, in_transit)
        self.assertEqual(packing.status, 'packing')
        self.assertEqual(in_transit.status, 'delivered')
        self.assertIsNotNone(in_transit.delivered_at)

    def test_dispatched_from_packing_only_and_unpaid_still_skipped(self):
        packing, delivered, unpaid = (self._shipment('packing'), self._shipment('delivered'),
                                      self._shipment('pending_payment', payment_status='unpaid'))
        msgs = self._run('mark_dispatched', packing, delivered, unpaid)
        self.assertEqual((packing.status, delivered.status, unpaid.status),
                         ('dispatched', 'delivered', 'pending_payment'))
        self.assertIn('not paid yet', msgs)


class KycBulkActionTests(BulkActionTestBase):
    def _doc(self, status):
        return KYCDocument.objects.create(user=self.customer, document_type='aadhaar',
                                          document_url='x.jpg', status=status)

    def test_only_pending_documents_are_decided_and_reviewer_recorded(self):
        pending, rejected = self._doc('pending'), self._doc('rejected')
        request = _request(self.staff)
        KYCDocumentAdmin(KYCDocument, django_admin.site).approve_documents(
            request, KYCDocument.objects.filter(pk__in=[pending.pk, rejected.pk]))
        pending.refresh_from_db(); rejected.refresh_from_db()
        self.assertEqual(pending.status, 'approved')
        self.assertEqual(pending.reviewed_by, self.staff)
        self.assertEqual(rejected.status, 'rejected')  # not silently flipped
        self.assertIn('1 document(s) skipped', _messages(request))


class TrunkAssistBulkActionTests(BulkActionTestBase):
    def _req(self, status):
        return PersonalShopRequest.objects.create(locker=self.locker, request_type='custom_request',
                                                  status=status)

    def test_needs_info_skips_finished_requests_and_notifies_the_customer(self):
        open_req, done = self._req('searching'), self._req('added_to_trunk')
        request = _request(self.staff)
        with patch('apps.notifications.signals.send_notification') as notify:
            PersonalShopRequestAdmin(PersonalShopRequest, django_admin.site).mark_needs_info(
                request, PersonalShopRequest.objects.filter(pk__in=[open_req.pk, done.pk]))
        open_req.refresh_from_db(); done.refresh_from_db()
        self.assertEqual(open_req.status, 'needs_info')
        self.assertEqual(done.status, 'added_to_trunk')
        self.assertEqual([c.args[1] for c in notify.call_args_list], ['personal_shop_needs_info'])
        self.assertIn('1 request(s) skipped', _messages(request))

    def test_assign_to_me_notifies_and_records_executive(self):
        req = self._req('submitted')
        with patch('apps.notifications.signals.send_notification') as notify:
            PersonalShopRequestAdmin(PersonalShopRequest, django_admin.site).assign_to_me(
                _request(self.staff), PersonalShopRequest.objects.filter(pk=req.pk))
        req.refresh_from_db()
        self.assertEqual((req.status, req.assigned_executive), ('executive_assigned', self.staff))
        self.assertIsNotNone(req.executive_assigned_at)
        self.assertEqual(notify.call_args.args[1], 'personal_shop_executive_assigned')
