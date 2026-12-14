"""Emails are masked and CR/LF neutralised in every log record (and in
Sentry events); templates no longer receive the decrypted AppSettings."""
import logging

from django.test import SimpleTestCase, TestCase

from indiabox.log_redaction import clean, sentry_before_send


class LogRedactionTests(SimpleTestCase):
    def test_emails_masked_in_any_logger(self):
        for name in ('security', 'apps.payments.views', 'some.new.module'):
            with self.subTest(logger=name), self.assertLogs(name, level='INFO') as logs:
                logging.getLogger(name).warning('Failed login: %s from 1.2.3.4', 'rahul.k@gmail.com')
                logging.getLogger(name).info(f'Payment VERIFIED: user=a@b.co order=1')
            self.assertIn('Failed login: r***@gmail.com from 1.2.3.4', logs.output[0])
            self.assertIn('user=a***@b.co order=1', logs.output[1])
            self.assertNotIn('rahul.k@', ''.join(logs.output))

    def test_crlf_cannot_forge_a_log_line(self):
        with self.assertLogs('security') as logs:
            logging.getLogger('security').warning(
                'Failed login: %s', 'x@y.com\nINFO Login attempt: admin@cameltrunk.com - OTP sent')
        self.assertEqual(len(logs.records[0].getMessage().splitlines()), 1)
        self.assertIn(chr(92) + 'n', logs.output[0])  # shown as a literal backslash-n

    def test_plain_messages_untouched(self):
        self.assertEqual(clean('Synced 3 shipments'), 'Synced 3 shipments')

    def test_sentry_event_scrubbed(self):
        event = {'exception': {'values': [{'value': 'duplicate key (email)=(bob@x.org)'}]},
                 'logentry': {'message': 'user bob@x.org'}}
        out = sentry_before_send(event, {})
        self.assertEqual(out['exception']['values'][0]['value'], 'duplicate key (email)=(b***@x.org)')
        self.assertEqual(out['logentry']['message'], 'user b***@x.org')

    def test_sentry_nested_request_body_frame_vars_and_breadcrumbs_scrubbed(self):
        event = {
            'request': {'data': {'email': 'bob@x.org', 'next': '/'}},
            'exception': {'values': [{'stacktrace': {'frames': [{'vars': {'email': "'bob@x.org'", 'n': 3}}]}}]},
            'breadcrumbs': {'values': [{'message': 'sent OTP to bob@x.org'}]},
        }
        out = repr(sentry_before_send(event, {}))
        self.assertNotIn('bob@x.org', out)
        self.assertIn('b***@x.org', out)
        self.assertIn("'n': 3", out)  # non-strings untouched


class TemplateContextTests(TestCase):
    def test_decrypted_settings_not_in_template_context(self):
        response = self.client.get('/faq/')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('app_settings', response.context)
