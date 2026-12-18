"""SMTP email. Requires SMTP_HOST / SMTP_FROM (+ SMTP_USER / SMTP_PASSWORD).

Marketing emails always carry an unsubscribe link and the sender's postal address
(CAN-SPAM / GDPR basics). Whether an email may be sent at all is decided by the
caller through app.safety (cold outreach needs owner approval).
"""
from __future__ import annotations

import smtplib
from email.message import EmailMessage

from app import config


class EmailNotConfigured(Exception):
    pass


def configured() -> bool:
    st = config.settings
    return bool(st.smtp_host and st.smtp_from)


def send(to: str, subject: str, body: str, *, marketing: bool = False, unsubscribe_url: str | None = None,
         attachments: list[tuple[str, bytes, str, str]] | None = None) -> None:
    """attachments: (filename, data, maintype, subtype) tuples."""
    st = config.settings
    if not configured():
        raise EmailNotConfigured("SMTP_HOST and SMTP_FROM must be set to send email")
    if marketing:
        if not unsubscribe_url or not st.business_postal_address:
            raise ValueError("marketing email needs an unsubscribe link and BUSINESS_POSTAL_ADDRESS")
        body += f"\n\n--\nUnsubscribe: {unsubscribe_url}\n{st.business_postal_address}"
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = st.smtp_from, to, subject
    if unsubscribe_url:
        msg["List-Unsubscribe"] = f"<{unsubscribe_url}>"
    msg.set_content(body)
    for name, data, maintype, subtype in attachments or []:
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    with smtplib.SMTP(st.smtp_host, st.smtp_port, timeout=30) as smtp:
        smtp.starttls()
        if st.smtp_user:
            smtp.login(st.smtp_user, st.smtp_password or "")
        smtp.send_message(msg)
