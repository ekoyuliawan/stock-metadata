"""Outgoing email: the seam the app sends through, and its SMTP adapter."""

import asyncio
import smtplib
import ssl
from email.message import EmailMessage
from typing import Protocol

from app.core.config import Settings

_IMPLICIT_TLS_PORT = 465
_TIMEOUT_SECONDS = 20


class MailSender(Protocol):
    async def send(self, to: str, subject: str, body: str) -> None: ...


class SmtpMailSender:
    """Sends only over TLS with a checked certificate; any TLS failure raises before anything is sent."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def send(self, to: str, subject: str, body: str) -> None:
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self._settings.smtp_from, to, subject
        msg.set_content(body)
        await asyncio.to_thread(self._deliver, msg)

    def _deliver(self, msg: EmailMessage) -> None:
        cfg = self._settings
        context = ssl.create_default_context()
        implicit_tls = cfg.smtp_port == _IMPLICIT_TLS_PORT
        connection = (
            smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=_TIMEOUT_SECONDS, context=context)
            if implicit_tls
            else smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=_TIMEOUT_SECONDS)
        )
        with connection as smtp:
            if not implicit_tls:
                smtp.starttls(context=context)
            if cfg.smtp_user:
                smtp.login(cfg.smtp_user, cfg.smtp_password)
            smtp.send_message(msg)
