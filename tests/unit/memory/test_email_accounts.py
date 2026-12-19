import pytest

from db import Database
from mail.accounts import AccountStore


class FakeKeychain:
    def __init__(self): self.d = {}
    def set(self, k, v): self.d[k] = v
    def get(self, k): return self.d[k]
    def delete(self, k): self.d.pop(k, None)


@pytest.fixture
def store():
    db = Database(":memory:"); db.init()
    yield AccountStore(db, FakeKeychain())
    db.close()


def test_add_resolve_remove(store):
    a = store.add(provider="gmail", address="me@gmail.com", password="pw", label="Personal")
    assert a["imap_host"] == "imap.gmail.com"
    assert store.keychain.get(a["id"]) == "pw"
    assert store.resolve("personal")["id"] == a["id"]
    assert store.resolve("ME@gmail.com")["id"] == a["id"]
    assert store.remove(a["id"]) and store.list() == [] and a["id"] not in store.keychain.d


def test_duplicates_and_validation(store):
    store.add(provider="gmail", address="me@gmail.com", password="pw")
    with pytest.raises(ValueError): store.add(provider="gmail", address="me@gmail.com", password="pw")
    with pytest.raises(ValueError): store.add(provider="gmail", address="bad", password="pw")
    with pytest.raises(ValueError): store.add(provider="custom", address="a@b.co", password="pw")
    with pytest.raises(ValueError, match="Available"): store.resolve("nope")


def test_password_not_in_database(store):
    store.add(provider="icloud", address="x@icloud.com", password="s3cret")
    with store.db.connect() as c:
        assert "s3cret" not in str([tuple(r) for r in c.execute("SELECT * FROM email_accounts")])


# ---- Outlook OAuth ----
import time
from urllib.parse import parse_qs, urlparse

from mail import oauth


def test_authorize_url_has_pkce_and_state(monkeypatch):
    monkeypatch.setenv("OUTLOOK_CLIENT_ID", "cid")
    p = oauth.PendingLogins()
    q = parse_qs(urlparse(p.start("http://localhost:1/oauth/callback", "W")).query)
    assert q["client_id"] == ["cid"] and q["code_challenge_method"] == ["S256"]
    assert q["redirect_uri"] == ["http://localhost:1/oauth/callback"]
    state = q["state"][0]
    assert p.take(state)["label"] == "W"
    assert p.take(state) is None  # single use


def test_missing_client_id(monkeypatch):
    monkeypatch.delenv("OUTLOOK_CLIENT_ID", raising=False)
    with pytest.raises(oauth.OAuthError, match="OUTLOOK_CLIENT_ID"):
        oauth.PendingLogins().start("http://localhost:1/oauth/callback")


def test_oauth_account_refreshes_token_and_rotates(store, monkeypatch):
    a = store.add_oauth(address="me@outlook.com", refresh_token="r1")
    assert a["oauth"] and a["provider"] == "outlook_oauth"
    calls = []
    def fake_refresh(rt):
        calls.append(rt)
        return {"refresh_token": "r2", "access_token": "at", "expires_at": time.time() + 600}
    monkeypatch.setattr(oauth, "refresh", fake_refresh)
    assert store.password(a) == "at" and store.password(a) == "at"  # second call cached
    assert calls == ["r1"] and store.keychain.get(a["id"]) == "r2"


def test_oauth_provider_rejected_from_password_form(store):
    with pytest.raises(ValueError, match="Microsoft"):
        store.add(provider="outlook_oauth", address="a@outlook.com", password="x")
