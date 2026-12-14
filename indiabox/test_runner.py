"""Clears the cache before every test. Rate-limit counters live in the cache
and every test client shares 127.0.0.1, so without this, tests later in the
run get 403 'Too Many Requests' depending on test order."""
import unittest

from django.core.cache import cache
from django.test.runner import DiscoverRunner


class _CacheClearingResult(unittest.TextTestResult):
    def startTest(self, test):
        cache.clear()
        super().startTest(test)


class CacheClearingTestRunner(DiscoverRunner):
    def get_resultclass(self):
        return super().get_resultclass() or _CacheClearingResult
