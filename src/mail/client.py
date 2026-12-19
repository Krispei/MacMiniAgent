"""Blocking IMAP/SMTP helpers (call via asyncio.to_thread)."""

import imaplib
import re
import smtplib
import ssl
from email import message_from_bytes
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import parsedate_to_datetime

from mail.oauth import kind_for_provider, xoauth2

TIMEOUT = 20


def _dh(value) -> str:
    try:
        return str(make_header(decode_header(value or "")))
    except Exception:
        return str(value or "")


def _imap(acct: dict, password: str) -> imaplib.IMAP4_SSL:
    conn = imaplib.IMAP4_SSL(acct["imap_host"], acct["imap_port"], timeout=TIMEOUT,
                             ssl_context=ssl.create_default_context())
    if kind_for_provider(acct["provider"]):
        conn.authenticate("XOAUTH2", lambda _: xoauth2(acct["username"], password).encode())
    else:
        conn.login(acct["username"], password)
    return conn


def _smtp_login(s: smtplib.SMTP, acct: dict, password: str):
    if kind_for_provider(acct["provider"]):
        s.auth("XOAUTH2", lambda challenge=None: xoauth2(acct["username"], password), initial_response_ok=True)
    else:
        s.login(acct["username"], password)


def test_connection(acct: dict, password: str):
    """Raises with a readable message if either IMAP or SMTP sign-in fails."""
    try:
        _imap(acct, password).logout()
    except Exception as e:
        raise RuntimeError(f"IMAP sign-in failed: {_err(e)}") from None
    try:
        with smtplib.SMTP(acct["smtp_host"], acct["smtp_port"], timeout=TIMEOUT) as s:
            s.starttls(context=ssl.create_default_context())
            _smtp_login(s, acct, password)
    except Exception as e:
        raise RuntimeError(f"SMTP sign-in failed: {_err(e)}") from None


def _err(e: Exception) -> str:
    msg = e.args[0] if e.args else str(e)
    if isinstance(msg, bytes):
        msg = msg.decode(errors="replace")
    msg = str(msg)[:200]
    if "basic authentication is disabled" in msg.lower():
        msg += " (Microsoft no longer allows passwords here: use 'Sign in with Microsoft'.)"
    return msg


def _search_criteria(query: str, unread_only: bool) -> list[str]:
    crit = ["UNSEEN"] if unread_only else []
    q = query.strip()
    if q:
        safe = q.replace("\\", "").replace('"', "")
        crit += ["TEXT", f'"{safe}"']
    return crit or ["ALL"]


def search(acct: dict, password: str, query: str = "", unread_only: bool = False, limit: int = 10) -> list[dict]:
    conn = _imap(acct, password)
    try:
        conn.select("INBOX", readonly=True)
        _, data = conn.uid("SEARCH", None, *_search_criteria(query, unread_only))
        uids = data[0].split()[-limit:][::-1]  # newest first
        out = []
        for uid in uids:
            _, parts = conn.uid("FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
            raw = next((p[1] for p in parts if isinstance(p, tuple)), b"")
            m = message_from_bytes(raw)
            try:
                date = parsedate_to_datetime(m["Date"]).strftime("%Y-%m-%d %H:%M")
            except Exception:
                date = (m["Date"] or "")[:16]
            out.append({"uid": uid.decode(), "from": _dh(m["From"]), "subject": _dh(m["Subject"]), "date": date})
        return out
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def _body_text(msg) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    text = part.get_content()
    if part.get_content_type() == "text/html":
        text = re.sub(r"(?is)<(script|style).*?</\1>", "", text)
        text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", text)).strip()


def read(acct: dict, password: str, uid: str, max_chars: int = 3000) -> dict:
    from email import policy
    conn = _imap(acct, password)
    try:
        conn.select("INBOX", readonly=True)
        _, parts = conn.uid("FETCH", uid, "(BODY.PEEK[])")
        raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
        if raw is None:
            raise ValueError(f"No message with uid {uid}")
        msg = message_from_bytes(raw, policy=policy.default)
        body = _body_text(msg)
        return {"from": _dh(msg["From"]), "to": _dh(msg["To"]), "subject": _dh(msg["Subject"]),
                "date": msg["Date"], "body": body[:max_chars] + ("…[truncated]" if len(body) > max_chars else "")}
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def send(acct: dict, password: str, to: str, subject: str, body: str):
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = acct["address"], to, subject
    msg.set_content(body)
    with smtplib.SMTP(acct["smtp_host"], acct["smtp_port"], timeout=TIMEOUT) as s:
        s.starttls(context=ssl.create_default_context())
        _smtp_login(s, acct, password)
        s.send_message(msg)
