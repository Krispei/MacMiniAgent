

## Email accounts

Open **✉ Email accounts** in the app to connect mailboxes. Passwords and refresh tokens are kept in the macOS Keychain.

### Outlook sign-in (OAuth)

1. In the Azure portal, **App registrations → New registration**. Supported account types: *Personal Microsoft accounts and work/school accounts* (or personal only).
2. **Authentication → Add a platform → Mobile and desktop applications**, add the redirect URI `http://localhost`, and enable **Allow public client flows**.
3. **API permissions → Add → APIs my organization uses → Office 365 Exchange Online → Delegated**: `IMAP.AccessAsUser.All`, `SMTP.Send` (plus Microsoft Graph `offline_access`, `openid`, `email`).
4. Put the Application (client) ID in `.env`: `OUTLOOK_CLIENT_ID=...` (optionally `OUTLOOK_TENANT`, default `common`), then restart the server.
5. Click **Sign in with Microsoft (Outlook)**; your browser opens Microsoft's consent page.
