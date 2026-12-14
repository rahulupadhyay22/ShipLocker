"""Per-email OTP limits that never lock the real owner out.

The old per-email hard lockout (RateLimitMiddleware) let anyone lock a
victim out of login just by typing their email. Instead:

- Sending: at most one code per SEND_COOLDOWN seconds and SEND_MAX_PER_WINDOW
  codes per SEND_WINDOW per email. When a limit is hit no new code is sent,
  but the user is still taken to the code-entry page: every code an
  attacker triggers lands in the real owner's inbox, so the owner can use it.
- Verifying: MAX_WRONG_PER_CODE wrong guesses cancel the current code (we
  refuse to check it any more); sending a new code resets that. Supabase
  keeps one OTP per user, so a new code also invalidates the old one.

Brute force stays impractical: 5 guesses x 10 codes per hour against a
6-digit code is ~1 in 20,000 per hour per account, and the per-IP hard
limits in RateLimitMiddleware still apply on top.

Counters live in the shared cache (Redis in production, see settings).
"""
from django.core.cache import cache

SEND_COOLDOWN = 60
SEND_WINDOW = 3600
SEND_MAX_PER_WINDOW = 10
MAX_WRONG_PER_CODE = 5

COOLDOWN = 'cooldown'
HOURLY_CAP = 'hourly_cap'


def _key(kind, email):
    return f'otp:{kind}:{email.strip().lower()}'


def _incr(key, ttl):
    cache.add(key, 0, ttl)
    try:
        return cache.incr(key)
    except ValueError:  # expired between add and incr
        cache.set(key, 1, ttl)
        return 1


def send_blocked(email):
    """None if a new code may be sent now, else COOLDOWN or HOURLY_CAP."""
    if cache.get(_key('cooldown', email)):
        return COOLDOWN
    if cache.get(_key('sent', email), 0) >= SEND_MAX_PER_WINDOW:
        return HOURLY_CAP
    return None


def record_send(email):
    """A new code was sent: start the cooldown, count it, and give the new
    code a fresh set of guesses."""
    cache.set(_key('cooldown', email), True, SEND_COOLDOWN)
    _incr(_key('sent', email), SEND_WINDOW)
    cache.delete(_key('wrong', email))


def code_cancelled(email):
    return cache.get(_key('wrong', email), 0) >= MAX_WRONG_PER_CODE


def record_wrong_code(email):
    """Returns how many guesses are left on the current code."""
    wrong = _incr(_key('wrong', email), SEND_WINDOW)
    return max(MAX_WRONG_PER_CODE - wrong, 0)


def clear_after_login(email):
    cache.delete(_key('wrong', email))
