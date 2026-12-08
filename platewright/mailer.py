"""Outgoing mail for the request portal: sign-in links, and replies to requests.

Plain SMTP from the standard library: port 465 is TLS from the start, any other port
upgrades with STARTTLS when the server offers it. Sending runs in a thread so a slow mail
server doesn't hold up the event loop.
"""

from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from platewright.config import Settings as AppConfig

logger = logging.getLogger(__name__)


class MailError(Exception):
    pass


@dataclass(frozen=True)
class Mail:
    to: str
    subject: str
    text: str
    sender: str = "Platewright"  # the From display name


class Mailer:
    def __init__(self, cfg: AppConfig):
        self.cfg = cfg
        self.sent: list[Mail] = []  # development only: what went to the log instead

    @property
    def ready(self) -> bool:
        return self.cfg.mail_configured or self.cfg.dev

    async def send(self, mail: Mail) -> None:
        if not self.cfg.mail_configured:
            if not self.cfg.dev:
                raise MailError("Outgoing mail isn't set up")
            self.sent.append(mail)
            logger.info("Mail to %s (development, not sent): %s\n%s", mail.to, mail.subject, mail.text)
            return
        try:
            await asyncio.to_thread(self._send, mail)
        except (OSError, smtplib.SMTPException) as exc:
            logger.warning("Mail to %s failed: %s", mail.to, exc)
            raise MailError(str(exc)) from exc

    def _send(self, mail: Mail) -> None:
        c = self.cfg
        msg = EmailMessage()
        msg["From"] = formataddr((" ".join(mail.sender.split()) or "Platewright", c.smtp_from))
        msg["To"] = mail.to
        msg["Subject"] = mail.subject
        msg["Message-ID"] = make_msgid(domain=c.smtp_from.rpartition("@")[2] or None)
        msg.set_content(mail.text)
        context = ssl.create_default_context()
        if c.smtp_port == 465:
            server: smtplib.SMTP = smtplib.SMTP_SSL(c.smtp_host, c.smtp_port, timeout=20, context=context)
        else:
            server = smtplib.SMTP(c.smtp_host, c.smtp_port, timeout=20)
        with server:
            if c.smtp_port != 465:
                server.ehlo()
                if server.has_extn("starttls"):
                    server.starttls(context=context)
                    server.ehlo()
            if c.smtp_user:
                server.login(c.smtp_user, c.smtp_password)
            server.send_message(msg)
