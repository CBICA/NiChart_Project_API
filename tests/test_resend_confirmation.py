"""POST /auth/resend-confirmation: a new sign-up confirmation email for unconfirmed accounts."""

import base64
import hashlib
import hmac

import pytest

from app.services import account_confirmation as svc


class _ClientError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.response = {"Error": {"Code": code, "Message": code}}


class FakeCognito:
    def __init__(self, users: dict[str, list[dict]] | None = None):
        self.users = users or {}          # email -> [{"Username", "UserStatus"}]
        self.filters: list[str] = []
        self.resent: list[dict] = []
        self.list_error: str | None = None
        self.resend_error: str | None = None

    def list_users(self, UserPoolId, Filter, Limit):
        self.filters.append(Filter)
        if self.list_error:
            raise _ClientError(self.list_error)
        email = Filter.split('"')[1]
        return {"Users": self.users.get(email, [])}

    def resend_confirmation_code(self, **kwargs):
        if self.resend_error:
            raise _ClientError(self.resend_error)
        self.resent.append(kwargs)


@pytest.fixture
def fake(monkeypatch):
    svc.limits.reset()
    f = FakeCognito()
    monkeypatch.setattr(svc, "get_client", lambda settings: f)
    yield f
    svc.limits.reset()


def _post(client, email):
    return client.post("/auth/resend-confirmation", json={"email": email})


def test_resends_for_unconfirmed_account(cloud_client, fake):
    fake.users["a@example.com"] = [{"Username": "uuid-a", "UserStatus": "UNCONFIRMED"}]
    resp = _post(cloud_client, "  a@example.com ")
    assert resp.status_code == 202
    assert resp.json()["message"] == "If there's an account for that address that hasn't been confirmed yet, we've sent it a new confirmation email."
    assert [r["Username"] for r in fake.resent] == ["uuid-a"]
    assert fake.filters == ['email = "a@example.com"']


@pytest.mark.parametrize("users", [
    [],                                                        # no account
    [{"Username": "uuid-b", "UserStatus": "CONFIRMED"}],       # already confirmed
    [{"Username": "uuid-b", "UserStatus": "FORCE_CHANGE_PASSWORD"}],
])
def test_same_answer_and_no_email_otherwise(cloud_client, fake, users):
    fake.users["b@example.com"] = users
    resp = _post(cloud_client, "b@example.com")
    assert resp.status_code == 202
    assert resp.json()["message"].startswith("If there's an account")
    assert fake.resent == []


def test_lowercase_fallback(cloud_client, fake):
    fake.users["c@example.com"] = [{"Username": "uuid-c", "UserStatus": "UNCONFIRMED"}]
    assert _post(cloud_client, "C@Example.com").status_code == 202
    assert fake.filters == ['email = "C@Example.com"', 'email = "c@example.com"']
    assert len(fake.resent) == 1


def test_address_cooldown(cloud_client, fake):
    fake.users["d@example.com"] = [{"Username": "uuid-d", "UserStatus": "UNCONFIRMED"}]
    assert _post(cloud_client, "d@example.com").status_code == 202
    assert _post(cloud_client, "d@example.com").status_code == 202   # same answer…
    assert len(fake.resent) == 1                                     # …but nothing sent


def test_secret_hash_sent_when_client_has_secret(cloud_client, fake):
    from app.config import Settings
    settings = Settings(execution_mode="cloud", cognito_client_id="cid", cognito_client_secret="s3cret")
    fake.users["e@example.com"] = [{"Username": "uuid-e", "UserStatus": "UNCONFIRMED"}]
    svc.resend_confirmation("e@example.com", settings)
    expected = base64.b64encode(hmac.new(b"s3cret", b"uuid-ecid", hashlib.sha256).digest()).decode()
    assert fake.resent == [{"ClientId": "cid", "Username": "uuid-e", "SecretHash": expected}]


@pytest.mark.parametrize("email", ['x"@example.com', "not-an-email", 'a@b.com" or email = "c@d.com', "a\\@b.com", ""])
def test_rejects_non_plain_addresses(cloud_client, fake, email):
    resp = _post(cloud_client, email)
    assert resp.status_code == 422
    assert fake.filters == []


def test_lookup_failure_is_503(cloud_client, fake):
    fake.list_error = "AccessDeniedException"
    assert _post(cloud_client, "f@example.com").status_code == 503


def test_cognito_limit_is_429(cloud_client, fake):
    fake.users["g@example.com"] = [{"Username": "uuid-g", "UserStatus": "UNCONFIRMED"}]
    fake.resend_error = "LimitExceededException"
    assert _post(cloud_client, "g@example.com").status_code == 429


def test_server_wide_lookup_limit(cloud_client, fake, monkeypatch):
    monkeypatch.setattr(svc, "MAX_LOOKUPS_PER_MINUTE", 2)
    assert _post(cloud_client, "h1@example.com").status_code == 202
    assert _post(cloud_client, "h2@example.com").status_code == 202
    assert _post(cloud_client, "h3@example.com").status_code == 429


def test_public_no_session_needed(cloud_client, fake):
    # No session cookie: still answered (the user can't sign in yet).
    assert _post(cloud_client, "i@example.com").status_code == 202


def test_local_mode_404(local_client):
    assert _post(local_client, "j@example.com").status_code == 404
