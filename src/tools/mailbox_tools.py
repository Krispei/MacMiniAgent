import asyncio

from mail import client


class MailboxTools:
    """Agent tools over the connected email accounts. Kept to three short schemas."""

    def __init__(self, store):
        self.store = store

    def _run(self, fn, acct, *args):
        # Runs in a worker thread: fetching the secret may refresh an OAuth token.
        return fn(acct, self.store.password(acct), *args)

    async def search_mailbox(self, account: str = "all", query: str = "", unread_only: bool = False) -> str:
        """
        List recent inbox emails (newest first, max 10 per account). Use account "all" or an account label.

        Args:
            account: Account label, or "all" for every connected account.
            query: Text to search for. Empty lists the latest.
            unread_only: Only unread emails.
        """
        accounts = self.store.list()
        if not accounts:
            return "No email accounts connected. Ask Wonu to add one in the Email manager."
        if account.strip().lower() not in ("", "all"):
            accounts = [self.store.resolve(account)]

        async def one(a):
            try:
                rows = await asyncio.to_thread(self._run, client.search, a, query, unread_only, 10)
            except Exception as e:
                return f"[{a['label']}] error: {e}"
            if not rows:
                return f"[{a['label']}] no matches"
            lines = [f"[{a['label']}] uid={r['uid']} {r['date']} | {r['from'][:40]} | {r['subject'][:80]}" for r in rows]
            return "\n".join(lines)

        return "\n".join(await asyncio.gather(*(one(a) for a in accounts)))

    async def read_mailbox(self, account: str, uid: str) -> str:
        """
        Read one email by the uid shown in search_mailbox.

        Args:
            account: Account label.
            uid: Message uid.
        """
        a = self.store.resolve(account)
        m = await asyncio.to_thread(self._run, client.read, a, uid)
        return f"From: {m['from']}\nTo: {m['to']}\nDate: {m['date']}\nSubject: {m['subject']}\n\n{m['body']}"

    async def send_mailbox(self, account: str, to: str, subject: str, body: str) -> str:
        """
        Send a plain-text email from one account. Only after Wonu approved the content.

        Args:
            account: Account label to send from.
            to: Recipient address.
            subject: Subject line.
            body: Plain-text body.
        """
        a = self.store.resolve(account)
        await asyncio.to_thread(self._run, client.send, a, to, subject, body)
        return f"Sent from {a['address']} to {to}."
