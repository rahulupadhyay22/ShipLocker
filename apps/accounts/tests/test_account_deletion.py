import json
from datetime import date, timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.account_deletion import DeletionBlocked, delete_user_account
from apps.accounts.models import KYCDocument, Locker, SavedAddress, User
from apps.locker.models import Batch, Parcel
from apps.payments.models import BatchCharge, Payment
from apps.shipments.models import Shipment, ShipmentItem


def _make_user_with_locker(email='deleteme@example.com'):
    user = User.objects.create(
        email=email, full_name='Delete Me', phone='+911234567890',
        supabase_id=f'sb-{email}',
    )
    locker = Locker.objects.create(user=user)
    return user, locker


class DeleteUserAccountTests(TestCase):
    def test_kyc_documents_and_addresses_are_hard_deleted(self):
        user, locker = _make_user_with_locker()
        KYCDocument.objects.create(user=user, document_type='aadhaar', document_url='kyc/x.jpg')
        SavedAddress.objects.create(
            user=user, recipient_name='X', recipient_phone='+911234567890',
            address_line1='addr', city='Hyderabad', state='TS', postal_code='500001',
        )

        delete_user_account(user)

        self.assertEqual(KYCDocument.objects.filter(user=user).count(), 0)
        self.assertEqual(SavedAddress.objects.filter(user=user).count(), 0)

    def test_never_shipped_parcel_is_deleted_but_shipped_parcel_is_retained(self):
        user, locker = _make_user_with_locker()
        never_shipped = Parcel.objects.create(locker=locker, item_name='never shipped', status='returned')
        shipped = Parcel.objects.create(locker=locker, item_name='shipped', status='shipped')
        shipment = Shipment.objects.create(
            user=user, shipment_type='international', recipient_name='R', recipient_phone='1',
            address_line1='a', city='c', state='s', postal_code='1', status='delivered',
        )
        ShipmentItem.objects.create(shipment=shipment, parcel=shipped)

        delete_user_account(user)

        self.assertFalse(Parcel.objects.filter(pk=never_shipped.pk).exists())
        self.assertTrue(Parcel.objects.filter(pk=shipped.pk).exists())
        self.assertTrue(ShipmentItem.objects.filter(parcel=shipped).exists())

    def test_user_row_is_anonymized_not_deleted(self):
        user, locker = _make_user_with_locker()
        original_pk = user.pk

        delete_user_account(user)
        user.refresh_from_db()

        self.assertEqual(user.pk, original_pk)
        self.assertNotEqual(user.email, 'deleteme@example.com')
        self.assertIn('deleted-', user.email)
        self.assertEqual(user.full_name, '')
        self.assertEqual(user.phone, '')
        self.assertFalse(user.is_active)
        self.assertIsNone(user.supabase_id)
        self.assertIsNotNone(user.anonymized_at)

    def test_payment_and_batch_charge_survive(self):
        user, locker = _make_user_with_locker()
        Payment.objects.create(user=user, amount=100, payment_type='shipment', status='captured')
        batch = Batch.objects.create(
            locker=locker, plan_type_at_creation='free', quota_year=2026,
            first_parcel_received_date=date.today(),
        )
        BatchCharge.objects.create(
            batch=batch, charge_date=date.today(), parcel_count_snapshot=1,
            amount=50, status='paid',
        )

        delete_user_account(user)

        self.assertEqual(Payment.objects.filter(user=user).count(), 1)
        self.assertEqual(BatchCharge.objects.filter(batch=batch).count(), 1)

    def test_blocked_when_batch_charge_unpaid(self):
        user, locker = _make_user_with_locker()
        batch = Batch.objects.create(
            locker=locker, plan_type_at_creation='free', quota_year=2026,
            first_parcel_received_date=date.today(),
        )
        BatchCharge.objects.create(
            batch=batch, charge_date=date.today(), parcel_count_snapshot=1,
            amount=50, status='pending',
        )

        with self.assertRaises(DeletionBlocked):
            delete_user_account(user)

        user.refresh_from_db()
        self.assertEqual(user.email, 'deleteme@example.com')  # untouched


class AccountDeletionRequestViewTests(TestCase):
    def test_get_requires_login(self):
        response = self.client.get(reverse('accounts:delete_account'))
        self.assertNotEqual(response.status_code, 200)

    def test_post_without_confirmation_text_does_not_delete(self):
        user, locker = _make_user_with_locker('novconfirm@example.com')
        self.client.force_login(user)

        response = self.client.post(reverse('accounts:delete_account'), {'confirm': 'nope'})

        self.assertEqual(response.status_code, 200)
        user.refresh_from_db()
        self.assertEqual(user.email, 'novconfirm@example.com')

    def test_post_with_confirmation_deletes_and_logs_out(self):
        user, locker = _make_user_with_locker('confirmed@example.com')
        self.client.force_login(user)

        response = self.client.post(reverse('accounts:delete_account'), {'confirm': 'DELETE'})

        self.assertRedirects(response, reverse('content:home'))
        user.refresh_from_db()
        self.assertNotEqual(user.email, 'confirmed@example.com')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_blocked_deletion_shows_message_and_keeps_user(self):
        user, locker = _make_user_with_locker('blocked@example.com')
        batch = Batch.objects.create(
            locker=locker, plan_type_at_creation='free', quota_year=2026,
            first_parcel_received_date=date.today(),
        )
        BatchCharge.objects.create(
            batch=batch, charge_date=date.today(), parcel_count_snapshot=1,
            amount=50, status='pending',
        )
        self.client.force_login(user)

        response = self.client.post(reverse('accounts:delete_account'), {'confirm': 'DELETE'})

        self.assertEqual(response.status_code, 200)
        user.refresh_from_db()
        self.assertEqual(user.email, 'blocked@example.com')


class AccountDataExportViewTests(TestCase):
    def test_export_scoped_to_requesting_user_only(self):
        user, locker = _make_user_with_locker('exportme@example.com')
        Parcel.objects.create(locker=locker, item_name='mine')
        other_user, other_locker = _make_user_with_locker('other@example.com')
        Parcel.objects.create(locker=other_locker, item_name='not mine')
        self.client.force_login(user)

        response = self.client.get(reverse('accounts:data_export'))

        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertEqual(data['profile']['email'], 'exportme@example.com')
        self.assertEqual(len(data['parcels']), 1)
        self.assertEqual(data['parcels'][0]['item_name'], 'mine')

    def test_requires_login(self):
        response = self.client.get(reverse('accounts:data_export'))
        self.assertNotEqual(response.status_code, 200)


class DeletionBlockedByWarehouseGoodsTests(TestCase):
    """Parcels still physically held, and shipments still in progress, must
    block deletion (and nothing may be changed when they do)."""

    def _shipment(self, user, status):
        return Shipment.objects.create(
            user=user, shipment_type='international', recipient_name='R', recipient_phone='1',
            address_line1='a', city='c', state='s', postal_code='1', status=status,
        )

    def _assert_blocked(self, user, parcel=None):
        with self.assertRaises(DeletionBlocked):
            delete_user_account(user)
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertEqual(user.email, 'deleteme@example.com')
        if parcel is not None:
            self.assertTrue(Parcel.objects.filter(pk=parcel.pk).exists())

    def test_each_in_warehouse_parcel_status_blocks(self):
        for i, status in enumerate(['pending', 'action_required', 'approved', 'return_requested',
                                    'return_approved', 'discard_requested']):
            with self.subTest(status=status):
                user, locker = _make_user_with_locker(email='deleteme@example.com')
                parcel = Parcel.objects.create(locker=locker, item_name='held', status=status)
                self._assert_blocked(user, parcel)
                User.objects.filter(pk=user.pk).delete()

    def test_finished_parcels_do_not_block(self):
        user, locker = _make_user_with_locker()
        for status in ('returned', 'discarded'):
            Parcel.objects.create(locker=locker, item_name=status, status=status)
        delete_user_account(user)
        user.refresh_from_db()
        self.assertFalse(user.is_active)

    def test_shipment_in_progress_blocks(self):
        for status in ['declaration_pending', 'pending_payment', 'packing', 'dispatched',
                       'in_transit', 'customs', 'out_for_delivery']:
            with self.subTest(status=status):
                user, locker = _make_user_with_locker(email='deleteme@example.com')
                self._shipment(user, status)
                self._assert_blocked(user)
                User.objects.filter(pk=user.pk).delete()

    def test_finished_or_draft_shipments_do_not_block(self):
        user, locker = _make_user_with_locker()
        for status in ('draft', 'delivered', 'returned', 'cancelled'):
            self._shipment(user, status)
        delete_user_account(user)
        user.refresh_from_db()
        self.assertFalse(user.is_active)

    def test_view_shows_parcel_message_and_keeps_account(self):
        user, locker = _make_user_with_locker()
        Parcel.objects.create(locker=locker, item_name='held', status='approved')
        self.client.force_login(user)
        response = self.client.post(reverse('accounts:delete_account'), {'confirm': 'DELETE'})
        self.assertContains(response, 'You still have parcels in your locker')
        user.refresh_from_db()
        self.assertTrue(user.is_active)


class AdminCannotDeleteLockerOrBatchTests(TestCase):
    """Lockers and storage batches can't be deleted from the admin: no
    delete button, no 'delete selected' bulk action, delete URL refused."""

    def setUp(self):
        self.admin = User.objects.create(email='ops-locker@example.com', is_active=True,
                                         is_staff=True, is_superuser=True)
        self.user, self.locker = _make_user_with_locker()
        self.parcel = Parcel.objects.create(locker=self.locker, item_name='held', status='approved')
        # Receiving the parcel opens the locker's batch (locker signals).
        self.batch = Batch.objects.filter(locker=self.locker).first() or Batch.objects.create(
            locker=self.locker, plan_type_at_creation='free', quota_year=2026,
            first_parcel_received_date=date.today())

    def _request(self):
        from django.test import RequestFactory
        request = RequestFactory().get('/')
        request.user = self.admin
        return request

    def test_locker_and_batch_admin_refuse_delete(self):
        from django.contrib.admin.sites import site
        from apps.accounts.admin import LockerAdmin
        from apps.locker.admin import BatchAdmin
        for admin_cls, model, obj in ((LockerAdmin, Locker, self.locker), (BatchAdmin, Batch, self.batch)):
            with self.subTest(model=model.__name__):
                model_admin = admin_cls(model, site)
                self.assertFalse(model_admin.has_delete_permission(self._request(), obj))
                self.assertNotIn('delete_selected', model_admin.get_actions(self._request()))

    def test_delete_page_is_forbidden_and_data_survives(self):
        from django.contrib.admin.sites import site
        from django.core.exceptions import PermissionDenied
        from apps.accounts.admin import LockerAdmin
        request = self._request()
        request.method = 'POST'
        request.POST = {'post': 'yes'}
        request._dont_enforce_csrf_checks = True  # as django.test.Client does
        with self.assertRaises(PermissionDenied):
            LockerAdmin(Locker, site).delete_view(request, str(self.locker.pk))
        self.assertTrue(Locker.objects.filter(pk=self.locker.pk).exists())
        self.assertTrue(Parcel.objects.filter(pk=self.parcel.pk).exists())
        self.assertTrue(Batch.objects.filter(pk=self.batch.pk).exists())


class DeletionExternalCleanupAfterCommitTests(TestCase):
    """Storage files and the Supabase login are removed only AFTER the
    database changes commit. If deletion fails part-way and rolls back, the
    restored rows must still point at existing files and the user must still
    be able to log in."""

    def setUp(self):
        from apps.locker.models import ParcelImage
        self.user, self.locker = _make_user_with_locker()
        KYCDocument.objects.create(user=self.user, document_type='aadhaar', document_url='kyc/a.jpg')
        parcel = Parcel.objects.create(locker=self.locker, item_name='old', status='returned')
        ParcelImage.objects.create(parcel=parcel, image_path='parcels/p.jpg')

    def _patches(self):
        from unittest import mock
        storage = mock.patch('apps.accounts.services.delete_storage_file')
        client = mock.patch('apps.accounts.services.get_supabase_client')
        return storage, client

    def test_failure_part_way_touches_no_files_and_keeps_login(self):
        from unittest import mock
        from django.db import transaction
        storage_p, client_p = self._patches()
        with storage_p as storage, client_p as client, \
                mock.patch.object(Locker, 'save', side_effect=RuntimeError('db failure')), \
                self.captureOnCommitCallbacks(execute=True) as callbacks:
            with self.assertRaises(RuntimeError):
                with transaction.atomic():
                    delete_user_account(self.user)
        self.assertEqual(callbacks, [])
        storage.assert_not_called()
        client.return_value.auth.admin.delete_user.assert_not_called()
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertEqual(self.user.supabase_id, 'sb-deleteme@example.com')
        self.assertTrue(KYCDocument.objects.filter(user=self.user).exists())

    def test_success_deletes_files_and_login_after_commit(self):
        storage_p, client_p = self._patches()
        with storage_p as storage, client_p as client:
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                delete_user_account(self.user)
            storage.assert_not_called()  # nothing external before commit
            client.return_value.auth.admin.delete_user.assert_not_called()
            for callback in callbacks:
                callback()
        storage.assert_any_call('kyc-documents', 'kyc/a.jpg')
        storage.assert_any_call('parcel-images', 'parcels/p.jpg')
        client.return_value.auth.admin.delete_user.assert_called_once_with('sb-deleteme@example.com')

    def test_supabase_outage_after_commit_does_not_raise(self):
        storage_p, client_p = self._patches()
        with storage_p, client_p as client:
            client.return_value.auth.admin.delete_user.side_effect = RuntimeError('supabase down')
            with self.captureOnCommitCallbacks(execute=True):
                delete_user_account(self.user)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
