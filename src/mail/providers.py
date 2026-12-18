"""Known mail providers: IMAP/SMTP endpoints so the user only picks one."""

PROVIDERS: dict[str, dict] = {
    "gmail":   {"name": "Gmail",           "imap_host": "imap.gmail.com",        "smtp_host": "smtp.gmail.com",
                "help": "Needs an app password (Google Account > Security > App passwords)."},
    "outlook": {"name": "Outlook / Hotmail", "imap_host": "outlook.office365.com", "smtp_host": "smtp.office365.com",
                "help": "Microsoft has disabled password sign-in for many personal accounts; an app password only works if your account still allows it."},
    "outlook_oauth": {"name": "Outlook (Microsoft sign-in)", "imap_host": "outlook.office365.com",
                "smtp_host": "smtp.office365.com", "oauth": True, "help": ""},
    "icloud":  {"name": "iCloud",          "imap_host": "imap.mail.me.com",      "smtp_host": "smtp.mail.me.com",
                "help": "Needs an app-specific password from appleid.apple.com."},
    "yahoo":   {"name": "Yahoo",           "imap_host": "imap.mail.yahoo.com",   "smtp_host": "smtp.mail.yahoo.com",
                "help": "Needs an app password (Account security)."},
    "custom":  {"name": "Other (IMAP/SMTP)", "imap_host": "", "smtp_host": "", "help": "Enter your server hosts."},
}
IMAP_PORT = 993   # SSL
SMTP_PORT = 587   # STARTTLS
