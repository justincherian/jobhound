"""SMTP email notifier: disabled until SMTP_HOST, SMTP_FROM and SMTP_TO are set (SPEC §9)."""

from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage

from app.config import Settings


class SMTPNotifier:
    name = "smtp"

    def __init__(self, settings: Settings) -> None:
        self.s = settings

    @property
    def enabled(self) -> bool:
        return self.s.smtp_configured

    def send(self, subject: str, text: str, html: str | None = None) -> None:
        if not self.enabled:
            raise RuntimeError("SMTP is not configured")
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = self.s.smtp_from
        msg["To"] = self.s.smtp_to
        msg.set_content(text)
        if html:
            msg.add_alternative(html, subtype="html")
        with smtplib.SMTP(self.s.smtp_host, self.s.smtp_port, timeout=30) as smtp:
            if self.s.smtp_starttls:
                smtp.starttls(context=ssl.create_default_context())
            if self.s.smtp_user:
                smtp.login(self.s.smtp_user, self.s.smtp_pass.get_secret_value())
            smtp.send_message(msg)
