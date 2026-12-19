

## Email accounts

Open **✉ Email accounts** in the app to connect mailboxes. Passwords and refresh tokens are kept in the macOS Keychain.

### Outlook and Gmail sign-in (OAuth)

Click **Sign in with Microsoft** or **Sign in with Google**. The first time, the dialog walks you through a one-time app registration (with a link to the developer console) and asks for the client ID (and, for Google, the client secret). They're stored in your Keychain; the ⚙ button next to each provider changes them later. After that, adding an account is one click and a consent page in your browser.

Microsoft: register an app that allows personal + work accounts, add a "Mobile and desktop" redirect `http://localhost` with public client flows enabled, and grant `IMAP.AccessAsUser.All` and `SMTP.Send` (Office 365 Exchange Online) plus `offline_access`, `openid`, `email`.
Google: enable the Gmail API, publish the consent screen (Testing status expires sign-ins after 7 days), and create a **Desktop app** OAuth client.

`OUTLOOK_CLIENT_ID`, `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` in `.env` still work as a fallback.
