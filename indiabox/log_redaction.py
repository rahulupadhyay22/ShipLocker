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


def _mask(value):
    """Mask emails in every string of a nested event (dicts, lists, tuples)."""
    if isinstance(value, str):
        return EMAIL_RE.sub(r'\1***@\2', value)
    if isinstance(value, dict):
        return {k: _mask(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mask(v) for v in value]
    return value


def sentry_before_send(event, hint):
    """Mask emails anywhere in the event: exception messages, log entries,
    stack-frame local variables, request bodies, breadcrumbs. Sentry's own
    scrubber keys off names like 'password', not email values."""
    return _mask(event)
