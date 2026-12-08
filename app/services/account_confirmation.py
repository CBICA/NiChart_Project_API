"""
Resending the sign-up confirmation email (cloud mode).

Cognito's managed login only offers "Send a new code" on the page right after sign-up;
a user who closed it, or whose link expired (24 h), has no way back there. This lets
them ask for a new email by address, from a page in the app.

What it does: look the address up in the user pool (``ListUsers``, an admin call: the
server's IAM role needs ``cognito-idp:ListUsers`` on the pool) and, only for accounts
still ``UNCONFIRMED``, call ``ResendConfirmationCode`` (a public call; needs the app
client's ``SecretHash`` when the client has a secret).

The caller always gets the same answer, so the endpoint can't be used to learn whether
an address has an account or whether it's confirmed. Limits, per server process:
each address gets at most one email per ``ADDRESS_COOLDOWN`` seconds (further requests
are answered as usual but send nothing), and the whole server at most ``MAX_SENDS_PER_HOUR``
emails and ``MAX_LOOKUPS_PER_MINUTE`` lookups (beyond that: 429, which says nothing about
any one address). The Cognito email quota is shared with sign-up, so it's worth protecting.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import threading
import time
from collections import deque
from functools import lru_cache

from app.config import Settings

_log = logging.getLogger(__name__)

ADDRESS_COOLDOWN = 120          # seconds between emails to one address
MAX_SENDS_PER_HOUR = 60         # emails sent, whole server
MAX_LOOKUPS_PER_MINUTE = 60     # ListUsers calls, whole server

# Plain addresses only: the value goes into a ListUsers filter string, so quotes and
# backslashes must never get through.
_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$")


class InvalidEmail(ValueError):
    """The address isn't a plain email address."""


class TooManyRequests(Exception):
    """The server-wide limit was reached; try again later."""


class ConfirmationUnavailable(Exception):
    """The server can't reach or isn't allowed to use the user pool (configuration)."""


def normalize_email(raw: str) -> str:
    email = raw.strip()
    if len(email) > 254 or not _EMAIL_RE.match(email):
        raise InvalidEmail("Enter a valid email address.")
    return email


class _Limits:
    """In-memory rate limits (per process; good enough to stop floods and loops)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_sent: dict[str, float] = {}
        self._sends: deque[float] = deque()
        self._lookups: deque[float] = deque()

    @staticmethod
    def _trim(q: deque[float], window: float, now: float) -> None:
        while q and now - q[0] > window:
            q.popleft()

    def take_lookup(self) -> None:
        now = time.monotonic()
        with self._lock:
            self._trim(self._lookups, 60, now)
            if len(self._lookups) >= MAX_LOOKUPS_PER_MINUTE:
                raise TooManyRequests()
            self._lookups.append(now)

    def may_send(self, key: str) -> bool:
        """False while the address is cooling down. Raises when the hourly cap is hit."""
        now = time.monotonic()
        with self._lock:
            last = self._last_sent.get(key)
            if last is not None and now - last < ADDRESS_COOLDOWN:
                return False
            self._trim(self._sends, 3600, now)
            if len(self._sends) >= MAX_SENDS_PER_HOUR:
                raise TooManyRequests()
            return True

    def record_send(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._sends.append(now)
            self._last_sent[key] = now
            if len(self._last_sent) > 10_000:   # forget old entries
                cutoff = now - ADDRESS_COOLDOWN
                self._last_sent = {k: t for k, t in self._last_sent.items() if t > cutoff}

    def reset(self) -> None:   # tests
        with self._lock:
            self._last_sent.clear()
            self._sends.clear()
            self._lookups.clear()


limits = _Limits()


@lru_cache
def _client(region: str):
    import boto3
    return boto3.client("cognito-idp", region_name=region)


def get_client(settings: Settings):
    """The cognito-idp client (patched in tests)."""
    return _client(settings.cognito_region)


def _secret_hash(username: str, settings: Settings) -> str | None:
    if not settings.cognito_client_secret:
        return None
    digest = hmac.new(
        settings.cognito_client_secret.encode(),
        (username + settings.cognito_client_id).encode(),
        hashlib.sha256,
    ).digest()
    return base64.b64encode(digest).decode()


def _error_code(exc: Exception) -> str:
    """A botocore ClientError's code ("" for anything else)."""
    resp = getattr(exc, "response", None)
    return resp.get("Error", {}).get("Code", "") if isinstance(resp, dict) else ""


def _unconfirmed_usernames(client, settings: Settings, email: str) -> list[str]:
    """Usernames of UNCONFIRMED accounts with this email. Tries the address as typed, then lowercased."""
    tried: list[str] = []
    for candidate in dict.fromkeys([email, email.lower()]):
        tried.append(candidate)
        limits.take_lookup()
        try:
            resp = client.list_users(
                UserPoolId=settings.cognito_user_pool_id,
                Filter=f'email = "{candidate}"',
                Limit=10,
            )
        except Exception as exc:   # botocore ClientError / EndpointConnectionError / NoCredentialsError
            _log.error("Cognito ListUsers failed (%s): %s", _error_code(exc) or type(exc).__name__, exc)
            raise ConfirmationUnavailable() from exc
        users = resp.get("Users", [])
        if users:
            return [u["Username"] for u in users if u.get("UserStatus") == "UNCONFIRMED"]
    return []


def resend_confirmation(email: str, settings: Settings) -> None:
    """
    Send a new confirmation email if ``email`` belongs to an unconfirmed account.
    Returns nothing either way (the caller answers the same in every case).
    Raises InvalidEmail, TooManyRequests or ConfirmationUnavailable.
    """
    email = normalize_email(email)
    key = email.lower()
    client = get_client(settings)
    usernames = _unconfirmed_usernames(client, settings, email)
    if not usernames or not limits.may_send(key):
        return
    sent = False
    for username in usernames:
        kwargs = {"ClientId": settings.cognito_client_id, "Username": username}
        secret_hash = _secret_hash(username, settings)
        if secret_hash:
            kwargs["SecretHash"] = secret_hash
        try:
            client.resend_confirmation_code(**kwargs)
            sent = True
            _log.info("Resent sign-up confirmation for Cognito user %s", username)
        except Exception as exc:
            code = _error_code(exc)
            if code in ("LimitExceededException", "TooManyRequestsException", "CodeDeliveryFailureException"):
                _log.warning("Cognito couldn't resend confirmation for %s: %s", username, exc)
                if code != "CodeDeliveryFailureException":
                    raise TooManyRequests() from exc
                continue
            if code in ("NotAuthorizedException", "ResourceNotFoundException", "InvalidParameterException",
                        "UserNotFoundException"):
                # Not about this address in a way the caller may learn (e.g. confirmed meanwhile);
                # a wrong client secret / client id also lands here and is worth seeing in the logs.
                _log.error("Cognito ResendConfirmationCode refused for %s (%s): %s", username, code, exc)
                continue
            _log.error("Cognito ResendConfirmationCode failed (%s): %s", code or type(exc).__name__, exc)
            raise ConfirmationUnavailable() from exc
    if sent:
        limits.record_send(key)
