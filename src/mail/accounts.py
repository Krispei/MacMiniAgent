"""Email accounts: metadata in SQLite, passwords in the macOS Keychain.

Passwords are never written to the database or logs.
"""

import re
import subprocess
import uuid

import time

from mail import oauth
from mail.providers import IMAP_PORT, PROVIDERS, SMTP_PORT

KEYCHAIN_SERVICE = "MacMiniAgent.email"


class KeychainError(RuntimeError):
    pass


class Keychain:
    """Thin wrapper over the `security` CLI (generic passwords)."""

    def set(self, account_id: str, password: str):
        # -U updates if present. The password is visible in the process list
        # for the instant `security` runs; acceptable for a single-user local app.
        r = subprocess.run(
            ["security", "add-generic-password", "-U", "-s", KEYCHAIN_SERVICE, "-a", account_id, "-w", password],
            capture_output=True, text=True)
        if r.returncode:
            raise KeychainError(r.stderr.strip() or "Could not save to Keychain")

    def get(self, account_id: str) -> str:
        r = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account_id, "-w"],
            capture_output=True, text=True)
        if r.returncode:
            raise KeychainError("Password not found in Keychain; re-add the account")
        return r.stdout.rstrip("\n")

    def delete(self, account_id: str):
        subprocess.run(["security", "delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account_id],
                       capture_output=True, text=True)


_ADDR = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class AccountStore:
    def __init__(self, database, keychain: Keychain | None = None):
        self.db = database
        self.keychain = keychain or Keychain()
        self._tokens: dict[str, dict] = {}
        self.clients = oauth.OAuthClients(self.keychain)

    @staticmethod
    def _public(row) -> dict:
        d = dict(row)
        d["oauth"] = oauth.kind_for_provider(d["provider"]) is not None
        d["provider_name"] = PROVIDERS.get(d["provider"], {}).get("name", d["provider"])
        return d

    def list(self) -> list[dict]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM email_accounts ORDER BY created_at").fetchall()
        return [self._public(r) for r in rows]

    def resolve(self, key: str) -> dict:
        """Find an account by id, label or address (case-insensitive)."""
        k = key.strip().lower()
        for a in self.list():
            if k in (a["id"], a["label"].lower(), a["address"].lower()):
                return a
        names = ", ".join(a["label"] for a in self.list()) or "none connected"
        raise ValueError(f"Unknown email account '{key}'. Available: {names}")

    def add(self, *, provider: str, address: str, password: str, label: str = "",
            username: str = "", imap_host: str = "", smtp_host: str = "", _oauth: bool = False) -> dict:
        if provider not in PROVIDERS:
            raise ValueError(f"Unknown provider '{provider}'")
        address = address.strip()
        if not _ADDR.match(address):
            raise ValueError("Enter a valid email address")
        if PROVIDERS[provider].get("oauth") and not _oauth:
            raise ValueError("Use the Microsoft sign-in button for this provider")
        if not password:
            raise ValueError("Password is required")
        preset = PROVIDERS[provider]
        imap_host = imap_host.strip() or preset["imap_host"]
        smtp_host = smtp_host.strip() or preset["smtp_host"]
        if not imap_host or not smtp_host:
            raise ValueError("IMAP and SMTP hosts are required")
        label = label.strip() or address.split("@")[0]
        if any(a["address"].lower() == address.lower() for a in self.list()):
            raise ValueError(f"{address} is already connected")
        if any(a["label"].lower() == label.lower() for a in self.list()):
            raise ValueError(f"The label '{label}' is already used")

        acct = {"id": uuid.uuid4().hex[:8], "label": label, "address": address, "provider": provider,
                "username": username.strip() or address, "imap_host": imap_host, "imap_port": IMAP_PORT,
                "smtp_host": smtp_host, "smtp_port": SMTP_PORT}
        self.keychain.set(acct["id"], password)
        try:
            with self.db.transaction() as conn:
                conn.execute(
                    "INSERT INTO email_accounts (id,label,address,provider,username,imap_host,imap_port,"
                    "smtp_host,smtp_port,created_at) VALUES (:id,:label,:address,:provider,:username,"
                    ":imap_host,:imap_port,:smtp_host,:smtp_port,strftime('%s','now'))", acct)
        except BaseException:
            self.keychain.delete(acct["id"])
            raise
        return self.resolve(acct["id"])

    def remove(self, account_id: str) -> bool:
        with self.db.transaction() as conn:
            n = conn.execute("DELETE FROM email_accounts WHERE id = ?", (account_id,)).rowcount
        if n:
            self.keychain.delete(account_id)
        return bool(n)

    def add_oauth(self, *, kind: str, address: str, refresh_token: str, label: str = "") -> dict:
        """Store an account signed in via OAuth; the Keychain holds the refresh token."""
        provider = oauth.KINDS[kind]["account_provider"]
        existing = next((a for a in self.list() if a["address"].lower() == address.lower()), None)
        if existing:  # re-signing in refreshes the stored token
            self.keychain.set(existing["id"], refresh_token)
            self._tokens.pop(existing["id"], None)
            return existing
        preset = PROVIDERS[provider]
        return self.add(provider=provider, address=address, password=refresh_token, label=label,
                        imap_host=preset["imap_host"], smtp_host=preset["smtp_host"], _oauth=True)

    def password(self, account: dict) -> str:
        """The secret to sign in with: the password, or a fresh OAuth access token. Blocking."""
        stored = self.keychain.get(account["id"])
        kind = oauth.kind_for_provider(account["provider"])
        if kind is None:
            return stored
        cached = self._tokens.get(account["id"])
        if cached and cached["expires_at"] > time.time():
            return cached["access_token"]
        try:
            t = oauth.refresh(kind, self.clients.require(kind), stored)
        except oauth.OAuthError as e:
            raise RuntimeError(f"Sign-in expired ({e}). Remove and re-add the account.") from None
        self._tokens[account["id"]] = t
        if t["refresh_token"] != stored:
            self.keychain.set(account["id"], t["refresh_token"])
        return t["access_token"]
