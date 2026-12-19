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


# ---- OAuth (Microsoft / Google) ----
import time
from urllib.parse import parse_qs, urlparse

from mail import oauth

CLIENT = {"client_id": "cid", "client_secret": ""}


def test_authorize_urls_have_pkce_and_state():
    p = oauth.PendingLogins()
    for kind, host in (("microsoft", "login.microsoftonline.com"), ("google", "accounts.google.com")):
        u = urlparse(p.start(kind, CLIENT, "http://localhost:1/oauth/callback", "W"))
        q = parse_qs(u.query)
        assert u.netloc == host and q["client_id"] == ["cid"] and q["code_challenge_method"] == ["S256"]
        pending = p.take(q["state"][0])
        assert pending["kind"] == kind and pending["label"] == "W"
        assert p.take(q["state"][0]) is None  # single use
    assert parse_qs(urlparse(p.start("google", CLIENT, "r")).query)["access_type"] == ["offline"]


def test_clients_stored_in_keychain_and_env_fallback(store, monkeypatch):
    monkeypatch.delenv("OUTLOOK_CLIENT_ID", raising=False)
    c = store.clients
    assert c.get("microsoft") is None
    with pytest.raises(oauth.OAuthError, match="isn't set up"):
        c.require("microsoft")
    c.set("microsoft", " abc ")
    assert c.get("microsoft")["client_id"] == "abc"
    with pytest.raises(oauth.OAuthError, match="secret"):
        c.set("google", "gid")  # Google needs a secret
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "envid"); monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "envsec")
    assert c.get("google") == {"client_id": "envid", "client_secret": "envsec"}
    assert c.status()["google"]["configured"] and c.status()["microsoft"]["configured"]


@pytest.mark.parametrize("kind,provider", [("microsoft", "outlook_oauth"), ("google", "gmail_oauth")])
def test_oauth_account_refreshes_token_and_rotates(store, monkeypatch, kind, provider):
    store.clients.set(kind, "cid", "sec")
    a = store.add_oauth(kind=kind, address=f"me@{kind}.com", refresh_token="r1")
    assert a["oauth"] and a["provider"] == provider
    calls = []
    def fake_refresh(k, client, rt):
        calls.append((k, client["client_id"], rt))
        return {"refresh_token": "r2", "access_token": "at", "expires_at": time.time() + 600}
    monkeypatch.setattr(oauth, "refresh", fake_refresh)
    assert store.password(a) == "at" and store.password(a) == "at"  # second call cached
    assert calls == [(kind, "cid", "r1")] and store.keychain.get(a["id"]) == "r2"


def test_oauth_provider_rejected_from_password_form(store):
    for p in ("outlook_oauth", "gmail_oauth"):
        with pytest.raises(ValueError, match="sign-in button"):
            store.add(provider=p, address="a@b.com", password="x")
