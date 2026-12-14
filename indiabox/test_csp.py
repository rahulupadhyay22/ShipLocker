"""Strict script CSP: nonce'd inline scripts, no inline handlers, admin
exempt, report-only until CSP_ENFORCE. The template scan is the regression
guard: a new onclick= or an un-nonce'd <script> fails the build."""
import re
from pathlib import Path

from django.conf import settings
from django.test import TestCase, override_settings

from apps.accounts.models import Locker, User

TEMPLATES = Path(settings.BASE_DIR) / 'templates'
# Third-party-styled admin/2FA templates run under the admin policy.
EXEMPT_DIRS = {'admin', 'two_factor'}
# Rendered by cache_page views: a cached page would replay a stale nonce, so
# these (and what they include) must have no inline scripts at all.
CACHED_TEMPLATES = ['content/home.html', 'content/faq.html', 'content/static_page.html',
                    'content/duties.html', 'content/terms.html', 'content/privacy.html',
                    'content/about.html', 'public_base.html', 'partials/site_footer.html']

HANDLER = re.compile(r'\son[a-z]+\s*=\s*["\']', re.I)
SCRIPT_TAG = re.compile(r'<script\b([^>]*)>', re.I)


def _customer_templates():
    for path in TEMPLATES.rglob('*.html'):
        if not EXEMPT_DIRS & set(path.relative_to(TEMPLATES).parts):
            yield path


def _script_src(header):
    return next(d for d in header.split(';') if d.strip().startswith('script-src'))


class TemplateScanTests(TestCase):
    def test_no_inline_event_handlers(self):
        offenders = [f'{p.relative_to(TEMPLATES)}:{i}' for p in _customer_templates()
                     for i, line in enumerate(p.read_text(encoding='utf-8').splitlines(), 1)
                     if HANDLER.search(line)]
        self.assertEqual(offenders, [], 'use data-call/data-* hooks (static/js/csp-actions.js)')

    def test_every_inline_script_has_the_nonce(self):
        offenders = []
        for p in _customer_templates():
            for attrs in SCRIPT_TAG.findall(p.read_text(encoding='utf-8')):
                if 'src=' not in attrs and 'nonce="{{ csp_nonce }}"' not in attrs:
                    offenders.append(str(p.relative_to(TEMPLATES)))
        self.assertEqual(offenders, [])

    def test_every_data_call_name_is_allowlisted(self):
        js = (Path(settings.BASE_DIR) / 'static/js/csp-actions.js').read_text(encoding='utf-8')
        allowed = set(re.findall(r"'([A-Za-z]+)'", js[js.index('var CALLABLE'):js.index('];')]))
        used = {name for p in _customer_templates()
                for name in re.findall(r'data-call="([^"]+)"', p.read_text(encoding='utf-8'))}
        self.assertTrue(used)
        self.assertEqual(used - allowed, set())

    def test_cached_pages_have_no_inline_scripts(self):
        for name in CACHED_TEMPLATES:
            with self.subTest(template=name):
                attrs = SCRIPT_TAG.findall((TEMPLATES / name).read_text(encoding='utf-8'))
                self.assertTrue(all('src=' in a for a in attrs))


class CspHeaderTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(email='csp@example.com', full_name='Csp User', is_active=True)
        Locker.objects.create(user=self.user)

    def test_report_only_by_default_with_safe_extras(self):
        response = self.client.get('/')
        enforced = response['Content-Security-Policy']
        report_only = response['Content-Security-Policy-Report-Only']
        self.assertIn("'unsafe-inline'", _script_src(enforced))       # nothing breaks yet...
        self.assertNotIn("'unsafe-inline'", _script_src(report_only))  # ...strict one reports
        self.assertIn("'nonce-", _script_src(report_only))
        self.assertIn('report-uri /csp-report/', report_only)
        for header in (enforced, report_only):
            self.assertIn("object-src 'none'", header)
            self.assertIn("base-uri 'self'", header)
            self.assertNotIn('form-action', header)  # would break Google login redirect

    @override_settings(CSP_ENFORCE=True)
    def test_enforced_policy_nonce_matches_every_inline_script_on_a_real_page(self):
        self.client.force_login(self.user)
        response = self.client.get('/accounts/dashboard/')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('Content-Security-Policy-Report-Only', response)
        script_src = _script_src(response['Content-Security-Policy'])
        self.assertNotIn("'unsafe-inline'", script_src)
        nonce = re.search(r"'nonce-([^']+)'", script_src).group(1)
        html = response.content.decode()
        inline = [a for a in SCRIPT_TAG.findall(html) if 'src=' not in a]
        self.assertTrue(inline)
        for attrs in inline:
            self.assertIn(f'nonce="{nonce}"', attrs)
        self.assertIsNone(HANDLER.search(html))

    def test_nonce_changes_every_request(self):
        first = self.client.get('/')['Content-Security-Policy-Report-Only']
        second = self.client.get('/')['Content-Security-Policy-Report-Only']
        self.assertNotEqual(first, second)

    @override_settings(CSP_ENFORCE=True)
    def test_admin_keeps_its_own_policy_without_nonce(self):
        response = self.client.get('/manage-rb-panel/account/login/')
        script_src = _script_src(response['Content-Security-Policy'])
        self.assertIn("'unsafe-inline'", script_src)
        self.assertIn("'unsafe-eval'", script_src)
        self.assertNotIn("'nonce-", script_src)  # a nonce would disable unsafe-inline
        self.assertNotIn('Content-Security-Policy-Report-Only', response)


class CspReportEndpointTests(TestCase):
    def test_report_is_logged_and_accepted(self):
        body = '{"csp-report": {"violated-directive": "script-src-elem", "blocked-uri": "inline", "document-uri": "https://x/dashboard/"}}'
        with self.assertLogs('security', level='WARNING') as logs:
            response = self.client.post('/csp-report/', body, content_type='application/csp-report')
        self.assertEqual(response.status_code, 204)
        self.assertIn('script-src-elem', logs.output[0])

    def test_garbage_and_get_are_harmless(self):
        self.assertEqual(self.client.post('/csp-report/', 'not json', content_type='application/json').status_code, 204)
        self.assertEqual(self.client.get('/csp-report/').status_code, 405)
