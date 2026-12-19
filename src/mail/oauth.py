"""OAuth 2.0 sign-in for Microsoft (Outlook) and Google (Gmail), used for IMAP/SMTP via XOAUTH2.

Authorization-code flow with PKCE. The app needs its own client ID (a one-time registration
by the user, entered in the Email accounts dialog and kept in the Keychain). Refresh tokens
are kept in the Keychain by AccountStore.
"""

import base64
import hashlib
import json
import os
import secrets
import time
from urllib.parse import urlencode

import httpx

PENDING_TTL = 600

KINDS: dict[str, dict] = {
    "microsoft": {
        "name": "Microsoft",
        "account_provider": "outlook_oauth",
        "auth_url": lambda: f"https://login.microsoftonline.com/{os.environ.get('OUTLOOK_TENANT', 'common')}/oauth2/v2.0/authorize",
        "token_url": lambda: f"https://login.microsoftonline.com/{os.environ.get('OUTLOOK_TENANT', 'common')}/oauth2/v2.0/token",
        "scopes": "offline_access openid email https://outlook.office.com/IMAP.AccessAsUser.All https://outlook.office.com/SMTP.Send",
        "auth_extra": {"prompt": "select_account", "response_mode": "query"},
        "send_scope_on_token": True,
        "needs_secret": False,
        "env": ("OUTLOOK_CLIENT_ID", ""),
        "portal": "https://entra.microsoft.com/#view/Microsoft_AAD_RegisteredApps/CreateApplicationBlade/quickStartType~/null/isMSAApp~/false",
        "steps": [
            "Register a new app. Supported account types: personal Microsoft accounts and work/school accounts.",
            "Under Authentication, add a Mobile and desktop applications redirect URI: http://localhost, and allow public client flows.",
            "Under API permissions add Office 365 Exchange Online (delegated): IMAP.AccessAsUser.All and SMTP.Send, plus Microsoft Graph: offline_access, openid, email.",
            "Copy the Application (client) ID from the Overview page.",
        ],
    },
    "google": {
        "name": "Google",
        "account_provider": "gmail_oauth",
        "auth_url": lambda: "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": lambda: "https://oauth2.googleapis.com/token",
        "scopes": "openid email https://mail.google.com/",
        "auth_extra": {"access_type": "offline", "prompt": "consent select_account"},
        "send_scope_on_token": False,
        "needs_secret": True,
        "env": ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"),
        "portal": "https://console.cloud.google.com/apis/credentials",
        "steps": [
            "In a Google Cloud project, enable the Gmail API and configure the OAuth consent screen (External).",
            "Publish the consent screen (status: In production). In Testing status, Google expires sign-ins after 7 days. You'll see an 'unverified app' warning on first sign-in; that's expected for a personal app.",
            "Create credentials: OAuth client ID, application type Desktop app.",
            "Copy the client ID and client secret.",
        ],
    },
}
PROVIDER_TO_KIND = {v["account_provider"]: k for k, v in KINDS.items()}


class OAuthError(RuntimeError):
    pass


def kind_for_provider(provider: str) -> str | None:
    return PROVIDER_TO_KIND.get(provider)


class OAuthClients:
    """The app's own OAuth client ID/secret per provider. In the Keychain; env vars are a fallback."""

    def __init__(self, keychain):
        self.keychain = keychain

    @staticmethod
    def _key(kind: str) -> str:
        return f"oauth-client-{kind}"

    def get(self, kind: str) -> dict | None:
        try:
            c = json.loads(self.keychain.get(self._key(kind)))
            if c.get("client_id"):
                return c
        except Exception:
            pass
        id_var, secret_var = KINDS[kind]["env"]
        cid = os.environ.get(id_var, "").strip()
        if cid:
            return {"client_id": cid, "client_secret": os.environ.get(secret_var, "").strip() if secret_var else ""}
        return None

    def set(self, kind: str, client_id: str, client_secret: str = ""):
        client_id, client_secret = client_id.strip(), client_secret.strip()
        if not client_id:
            raise OAuthError("Client ID is required")
        if KINDS[kind]["needs_secret"] and not client_secret:
            raise OAuthError("Client secret is required for Google")
        self.keychain.set(self._key(kind), json.dumps({"client_id": client_id, "client_secret": client_secret}))

    def require(self, kind: str) -> dict:
        c = self.get(kind)
        if c is None:
            raise OAuthError(f"{KINDS[kind]['name']} sign-in isn't set up yet. Add its client ID in the Email accounts dialog.")
        return c

    def status(self) -> dict:
        return {k: {"name": v["name"], "configured": self.get(k) is not None, "needs_secret": v["needs_secret"],
                    "portal": v["portal"], "steps": v["steps"], "redirect": None} for k, v in KINDS.items()}


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class PendingLogins:
    """In-flight sign-ins keyed by the `state` value (single use, short-lived)."""

    def __init__(self):
        self._p: dict[str, dict] = {}

    def start(self, kind: str, client: dict, redirect_uri: str, label: str = "") -> str:
        now = time.time()
        self._p = {k: v for k, v in self._p.items() if now - v["at"] < PENDING_TTL}
        state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        self._p[state] = {"kind": kind, "verifier": verifier, "redirect": redirect_uri, "label": label, "at": now}
        cfg = KINDS[kind]
        return cfg["auth_url"]() + "?" + urlencode({
            "client_id": client["client_id"], "response_type": "code", "redirect_uri": redirect_uri,
            "scope": cfg["scopes"], "state": state,
            "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()), "code_challenge_method": "S256",
            **cfg["auth_extra"],
        })

    def take(self, state: str) -> dict | None:
        p = self._p.pop(state, None)
        return p if p and time.time() - p["at"] < PENDING_TTL else None


def _token_request(kind: str, client: dict, data: dict) -> dict:
    cfg = KINDS[kind]
    body = {"client_id": client["client_id"], **data}
    if client.get("client_secret"):
        body["client_secret"] = client["client_secret"]
    if cfg["send_scope_on_token"]:
        body["scope"] = cfg["scopes"]
    r = httpx.post(cfg["token_url"](), data=body, timeout=20)
    try:
        payload = r.json()
    except ValueError:
        raise OAuthError(f"Unexpected response from {cfg['name']} ({r.status_code})") from None
    if r.status_code != 200:
        raise OAuthError(str(payload.get("error_description", payload.get("error", "token request failed"))).splitlines()[0])
    return payload


def exchange_code(kind: str, client: dict, code: str, pending: dict) -> dict:
    """Returns {address, refresh_token, access_token, expires_at}."""
    t = _token_request(kind, client, {"grant_type": "authorization_code", "code": code,
                                      "redirect_uri": pending["redirect"], "code_verifier": pending["verifier"]})
    claims = json.loads(base64.urlsafe_b64decode(t["id_token"].split(".")[1] + "=="))
    address = claims.get("email") or claims.get("preferred_username")
    if not address:
        raise OAuthError("The provider did not return an email address for this account")
    if not t.get("refresh_token"):
        raise OAuthError("No refresh token was granted. Remove the app from your account's connected apps and try again.")
    return {"address": address, "refresh_token": t["refresh_token"], "access_token": t["access_token"],
            "expires_at": time.time() + t["expires_in"] - 60}


def refresh(kind: str, client: dict, refresh_token: str) -> dict:
    t = _token_request(kind, client, {"grant_type": "refresh_token", "refresh_token": refresh_token})
    return {"refresh_token": t.get("refresh_token", refresh_token), "access_token": t["access_token"],
            "expires_at": time.time() + t["expires_in"] - 60}


def xoauth2(user: str, token: str) -> str:
    return f"user={user}\x01auth=Bearer {token}\x01\x01"
