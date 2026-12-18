"""Microsoft (Outlook.com / Microsoft 365) OAuth 2.0 for IMAP/SMTP.

Authorization-code flow with PKCE as a public client (no client secret).
Setup: register an Azure app ("Mobile and desktop applications" platform, redirect
URI http://localhost) with account type "personal + work", and put its Application
(client) ID in OUTLOOK_CLIENT_ID. Refresh tokens are kept in the Keychain by AccountStore.
"""

import base64
import hashlib
import json
import os
import secrets
import time
from urllib.parse import urlencode

import httpx

SCOPES = ("offline_access openid email "
          "https://outlook.office.com/IMAP.AccessAsUser.All https://outlook.office.com/SMTP.Send")
PENDING_TTL = 600


class OAuthError(RuntimeError):
    pass


def client_id() -> str:
    cid = os.environ.get("OUTLOOK_CLIENT_ID", "").strip()
    if not cid:
        raise OAuthError("OUTLOOK_CLIENT_ID is not set. Register an Azure app and add its client ID to .env "
                         "(see README: Outlook sign-in).")
    return cid


def _endpoint(path: str) -> str:
    tenant = os.environ.get("OUTLOOK_TENANT", "common")
    return f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/{path}"


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class PendingLogins:
    """In-flight sign-ins keyed by the `state` value (single use, short-lived)."""

    def __init__(self):
        self._p: dict[str, dict] = {}

    def start(self, redirect_uri: str, label: str = "") -> str:
        now = time.time()
        self._p = {k: v for k, v in self._p.items() if now - v["at"] < PENDING_TTL}
        state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        self._p[state] = {"verifier": verifier, "redirect": redirect_uri, "label": label, "at": now}
        return _authorize_url(state, verifier, redirect_uri)

    def take(self, state: str) -> dict | None:
        p = self._p.pop(state, None)
        return p if p and time.time() - p["at"] < PENDING_TTL else None


def _authorize_url(state: str, verifier: str, redirect_uri: str) -> str:
    return _endpoint("authorize") + "?" + urlencode({
        "client_id": client_id(), "response_type": "code", "redirect_uri": redirect_uri,
        "response_mode": "query", "scope": SCOPES, "state": state, "prompt": "select_account",
        "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()), "code_challenge_method": "S256",
    })


def _token_request(data: dict) -> dict:
    r = httpx.post(_endpoint("token"), data={"client_id": client_id(), "scope": SCOPES, **data}, timeout=20)
    body = r.json()
    if r.status_code != 200:
        raise OAuthError(body.get("error_description", body.get("error", "token request failed")).splitlines()[0])
    return body


def exchange_code(code: str, pending: dict) -> dict:
    """Returns {address, refresh_token, access_token, expires_at}."""
    t = _token_request({"grant_type": "authorization_code", "code": code,
                        "redirect_uri": pending["redirect"], "code_verifier": pending["verifier"]})
    claims = json.loads(base64.urlsafe_b64decode(t["id_token"].split(".")[1] + "=="))
    address = claims.get("email") or claims.get("preferred_username")
    if not address:
        raise OAuthError("Microsoft did not return an email address for this account")
    return {"address": address, "refresh_token": t["refresh_token"], "access_token": t["access_token"],
            "expires_at": time.time() + t["expires_in"] - 60}


def refresh(refresh_token: str) -> dict:
    t = _token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})
    return {"refresh_token": t.get("refresh_token", refresh_token), "access_token": t["access_token"],
            "expires_at": time.time() + t["expires_in"] - 60}


def xoauth2(user: str, token: str) -> str:
    return f"user={user}\x01auth=Bearer {token}\x01\x01"
