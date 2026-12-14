"""Low performance fixes: image links signed in one storage request per page;
the admin parcel list no longer runs one batch query per row."""
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.accounts.models import Locker, User
from apps.locker.models import Parcel, ParcelImage


def fake_batch(bucket, paths, expires_in):
    return [{'path': p, 'signedURL': f'https://signed/{p}', 'error': None} for p in paths]


class SignedUrlBatchTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create(email='perf@example.com', is_active=True)
        self.locker = Locker.objects.create(user=self.user)
        for n in range(3):
            p = Parcel.objects.create(locker=self.locker, status='approved', item_name=f'i{n}')
            ParcelImage.objects.create(parcel=p, image_path=f'L/img{n}.jpg')
        self.client.force_login(self.user)

    @patch('apps.accounts.services.SupabaseStorage.get_signed_url')
    @patch('apps.accounts.services.SupabaseStorage.get_signed_urls', side_effect=fake_batch)
    @patch('apps.accounts.services.SupabaseStorage.__init__', return_value=None)
    def test_trunk_page_signs_all_images_in_one_request(self, _init, batch, single):
        response = self.client.get(reverse('locker:my_locker') + '?tab=ready_to_ship')
        self.assertEqual(batch.call_count, 1)
        self.assertEqual(sorted(batch.call_args.args[1]), ['L/img0.jpg', 'L/img1.jpg', 'L/img2.jpg'])
        single.assert_not_called()  # every image came from the batch
        self.assertContains(response, 'https://signed/L/img1.jpg')

        self.client.get(reverse('locker:my_locker') + '?tab=ready_to_ship')
        self.assertEqual(batch.call_count, 1)  # warm cache: no request at all


class ParcelAdminQueryTests(TestCase):
    """The list page renders storage_info for every row of get_queryset()."""

    def _queries_for_list(self):
        from django.contrib import admin
        from django.test import RequestFactory
        from apps.locker.admin import ParcelAdmin
        ma = ParcelAdmin(Parcel, admin.site)
        with CaptureQueriesContext(connection) as ctx:
            for parcel in ma.get_queryset(RequestFactory().get('/')):
                ma.storage_info(parcel)
        return len(ctx)

    def _add(self, n):
        from django.utils import timezone
        for k in range(n):
            u = User.objects.create(email=f'c{n}-{k}@example.com')
            Parcel.objects.create(locker=Locker.objects.create(user=u), status='approved',
                                  received_at=timezone.now())

    def test_query_count_does_not_grow_with_rows(self):
        self._add(2)
        few = self._queries_for_list()
        self._add(6)
        self.assertEqual(self._queries_for_list(), few)
