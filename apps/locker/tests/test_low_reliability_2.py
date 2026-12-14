"""Low reliability fixes, batch 2: KYC upload atomic + bad IPs, one shipment
per parcel, invoice upload outside the row lock, no orphaned declaration
PDF, and GET pages that don't write."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import ConsentRecord, KYCDocument, Locker, User
from apps.locker.models import Parcel
from apps.shipments.models import Shipment, ShipmentItem

MINIMAL_PDF = b'%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF'


class Base(TestCase):
    def setUp(self):
        self.user = User.objects.create(email='rel2@example.com', full_name='Signer Name', is_active=True)
        self.locker = Locker.objects.create(user=self.user)
        self.client.force_login(self.user)


class KycUploadTests(Base):
    def _post(self, **extra):
        return self.client.post(reverse('kyc:upload'), {
            'document_type': 'aadhaar', 'kyc_consent': 'on',
            'document': SimpleUploadedFile('doc.pdf', MINIMAL_PDF, content_type='application/pdf'),
        }, **extra)

    @patch('apps.kyc.views.upload_kyc_document', return_value='L/aadhaar_x.pdf')
    def test_non_ip_value_is_stored_as_null_not_a_failure(self, _upload):
        with patch('indiabox.client_ip.get_client_ip', return_value='unknown'):
            self._post()
        self.assertEqual(KYCDocument.objects.filter(user=self.user).count(), 1)
        self.assertIsNone(ConsentRecord.objects.get(user=self.user, consent_type='kyc_upload').ip_address)

    @patch('apps.accounts.services.delete_storage_file')
    @patch('apps.kyc.views.upload_kyc_document', return_value='L/aadhaar_x.pdf')
    def test_consent_failure_rolls_back_the_document_and_deletes_the_file(self, _upload, delete):
        with patch.object(ConsentRecord.objects, 'create', side_effect=RuntimeError('db')):
            self._post()
        self.assertFalse(KYCDocument.objects.filter(user=self.user).exists())  # no duplicate on retry
        delete.assert_called_once_with('kyc-documents', 'L/aadhaar_x.pdf')


class OneShipmentPerParcelTests(Base):
    def test_database_refuses_a_parcel_in_two_shipments(self):
        parcel = Parcel.objects.create(locker=self.locker, item_name='x')

        def shipment():
            return Shipment.objects.create(user=self.user, shipment_type='international', recipient_name='J',
                                           address_line1='1', city='X', state='Y', postal_code='1',
                                           country='United States')
        ShipmentItem.objects.create(shipment=shipment(), parcel=parcel)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ShipmentItem.objects.create(shipment=shipment(), parcel=parcel)


class ApproveInvoiceTests(Base):
    def _post(self, parcel):
        return self.client.post(reverse('locker:approve_parcel', kwargs={'pk': parcel.pk}), {
            'invoice': SimpleUploadedFile('inv.pdf', MINIMAL_PDF, content_type='application/pdf'),
        })

    @patch('apps.locker.utils.upload_invoice', return_value='inv/x.pdf')
    def test_missing_fields_refused_before_uploading(self, upload):
        parcel = Parcel.objects.create(locker=self.locker, status='action_required', item_name='',
                                       category='', customs_description='')
        self._post(parcel)
        parcel.refresh_from_db()
        self.assertEqual(parcel.status, 'action_required')
        upload.assert_not_called()

    @patch('apps.accounts.services.delete_storage_file')
    @patch('apps.locker.utils.upload_invoice', return_value='inv/x.pdf')
    def test_status_changed_during_upload_deletes_the_invoice(self, upload, delete):
        parcel = Parcel.objects.create(locker=self.locker, status='action_required', item_name='Shoes',
                                       category='clothing', customs_description='Shoes')

        def upload_then_admin_acts(**kwargs):
            Parcel.objects.filter(pk=parcel.pk).update(status='returned')  # meanwhile
            return 'inv/x.pdf'
        upload.side_effect = upload_then_admin_acts
        self._post(parcel)
        parcel.refresh_from_db()
        self.assertEqual(parcel.status, 'returned')
        delete.assert_called_once_with('invoices', 'inv/x.pdf')


class DeclarationPdfOrphanTests(Base):
    @patch('apps.accounts.services.delete_storage_file')
    @patch('apps.shipments.services.declaration_service.DeclarationService.upload_pdf', return_value='decl/x.pdf')
    @patch('apps.shipments.services.declaration_service.DeclarationService.generate_pdf', return_value=b'%PDF')
    def test_pdf_deleted_when_shipment_creation_rolls_back(self, _gen, _upload, delete):
        parcel = Parcel.objects.create(locker=self.locker, status='approved', item_name='Item',
                                       item_price=Decimal('2000'), category='electronics',
                                       customs_description='thing', weight_kg=Decimal('1'))
        with patch.object(ShipmentItem.objects, 'bulk_create', side_effect=RuntimeError('db')):
            self.client.post(reverse('shipments:create'), {
                'parcels': [str(parcel.id)], 'declaration_purpose': 'gift', 'signature_agree': 'on',
                'signature_name': 'Signer Name', 'recipient_name': 'Jane Doe', 'recipient_phone': '9999999999',
                'recipient_email': 'jane@example.com', 'address_line1': '1 Test Street', 'address_line2': '',
                'city': 'Testville', 'state': 'Test State', 'postal_code': '123456', 'country': 'United States',
            })
        self.assertFalse(Shipment.objects.exists())
        delete.assert_called_once_with('invoices', 'decl/x.pdf')


class GetPagesDoNotWriteTests(Base):
    def test_shipment_detail_shows_but_does_not_save_the_refreshed_price(self):
        s = Shipment.objects.create(user=self.user, shipment_type='international', recipient_name='J',
                                    address_line1='1', city='X', state='Y', postal_code='1', country='US',
                                    shipping_cost=Decimal('999.00'), shipping_cost_standard=Decimal('1000.00'))
        self.client.get(reverse('shipments:detail', kwargs={'pk': s.pk}))
        s.refresh_from_db()
        self.assertEqual(s.shipping_cost, Decimal('999.00'))

    def test_viewing_expires_only_a_still_pending_quotation(self):
        from apps.personal_shop.models import PersonalShopQuotation, PersonalShopRequest
        past = timezone.now() - timedelta(days=1)
        for quote_status, expected_request, expected_quote in (('pending', 'quotation_expired', 'expired'),
                                                               ('approved', 'paid', 'approved')):
            with self.subTest(quote_status=quote_status):
                req = PersonalShopRequest.objects.create(
                    locker=self.locker, request_type='custom_request',
                    status='quotation_ready' if quote_status == 'pending' else 'paid')
                quote = PersonalShopQuotation.objects.create(
                    request=req, quotation_type='purchase', status=quote_status, valid_until=past,
                    service_fee_standard_amount=Decimal('100'), service_fee_amount=Decimal('100'),
                    total_amount=Decimal('100'))
                req.active_quotation = quote
                req.save()
                self.client.get(reverse('personal_shop:quotation_detail', kwargs={'pk': req.pk}))
                req.refresh_from_db(); quote.refresh_from_db()
                self.assertEqual((req.status, quote.status), (expected_request, expected_quote))
