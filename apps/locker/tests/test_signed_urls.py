"""Signed URLs are bearer links (no login, can't be revoked), so they must
be short-lived. Before: KYC scans 24h (reused ~23h), parcel images /
invoices / shipment docs 7 days."""
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from apps.locker import utils

LOCMEM = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache', 'LOCATION': 'signed-url-tests'}}


@override_settings(CACHES=LOCMEM)
class SignedUrlLifetimeTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.counter = 0
        patcher = mock.patch('apps.locker.utils.SupabaseStorage')
        storage_cls = patcher.start()
        self.addCleanup(patcher.stop)
        self.sign = storage_cls.return_value.get_signed_url
        self.sign.side_effect = self._fake_sign

    def _fake_sign(self, bucket, path, expires_in):
        self.counter += 1
        return {'signedURL': f'https://storage.test/{bucket}/{path}?token={self.counter}'}

    def test_kyc_link_lasts_10_minutes_and_is_never_reused(self):
        first = utils.get_signed_kyc_url('kyc/aadhaar.jpg')
        second = utils.get_signed_kyc_url('kyc/aadhaar.jpg')
        self.assertNotEqual(first, second)
        self.assertEqual(self.sign.call_count, 2)
        for call in self.sign.call_args_list:
            self.assertEqual(call.args, ('kyc-documents', 'kyc/aadhaar.jpg', 600))

    def test_other_files_last_1_hour_and_are_reused_for_at_most_half(self):
        for func, bucket in ((utils.get_signed_parcel_image_url, 'parcel-images'),
                             (utils.get_signed_invoice_url, 'invoices'),
                             (utils.get_signed_shipment_doc_url, 'invoices')):
            with self.subTest(func=func.__name__):
                cache.clear()
                self.sign.reset_mock()
                with mock.patch.object(utils.cache, 'set', wraps=utils.cache.set) as cache_set:
                    first = func('f/doc.pdf')
                    second = func('f/doc.pdf')
                self.assertEqual(first, second)  # reused...
                self.sign.assert_called_once_with(bucket, 'f/doc.pdf', 3600)
                self.assertEqual(cache_set.call_args.args[2], 1800)  # ...for at most 30 min

    def test_links_cached_by_the_old_code_are_not_served(self):
        cache.set('signed_url:parcel-images:p/old.jpg', 'https://storage.test/OLD-7-DAY-LINK', 600)
        url = utils.get_signed_parcel_image_url('p/old.jpg')
        self.assertNotIn('OLD-7-DAY-LINK', url)
        self.assertEqual(self.sign.call_count, 1)

    def test_errors_and_blank_paths_return_empty(self):
        self.assertEqual(utils.get_signed_parcel_image_url(''), '')
        self.sign.side_effect = RuntimeError('storage down')
        self.assertEqual(utils.get_signed_kyc_url('kyc/x.jpg'), '')
        self.assertEqual(utils.get_signed_invoice_url('i/x.pdf'), '')
