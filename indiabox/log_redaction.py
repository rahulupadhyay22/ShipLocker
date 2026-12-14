"""Mask email addresses and neutralise line breaks in every log record.

Raw customer emails were logged in ~30 places (login, payments, KYC,
WhatsApp) and forwarded to Sentry: send_default_pii=False does not scrub
message text. A crafted email containing CR/LF could also forge log lines.
Cleaning at record creation (one place) covers every logger, handler and
the Sentry logging integration, and future log lines too.
"""
import logging
import re

EMAIL_RE = re.compile(r'([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)')


def clean(text):
    """'rahul@gmail.com' -> 'r***@gmail.com'; CR/LF -> escaped as backslash-r / backslash-n."""
    text = EMAIL_RE.sub(r'\1***@\2', text)
    return text.replace('\r', '\\r').replace('\n', '\\n')


def install():
    base_factory = logging.getLogRecordFactory()
    if getattr(base_factory, '_redacts', False):
        return

    def factory(*args, **kwargs):
        record = base_factory(*args, **kwargs)
        try:
            message = record.getMessage()
        except Exception:
            return record  # leave a malformed record for logging to report
        cleaned = clean(message)
        if cleaned != message:
            record.msg, record.args = cleaned, ()
        return record

    factory._redacts = True
    logging.setLogRecordFactory(factory)


def sentry_before_send(event, hint):
    """Exception messages can carry emails too (e.g. a DB error quoting a row)."""
    for exc in (event.get('exception') or {}).get('values') or []:
        if isinstance(exc.get('value'), str):
            exc['value'] = clean(exc['value'])
    logentry = event.get('logentry') or {}
    for key in ('message', 'formatted'):
        if isinstance(logentry.get(key), str):
            logentry[key] = clean(logentry[key])
    return event
