"""SMTP mail delivery."""

from __future__ import annotations

import logging
import smtplib
import ssl
from dataclasses import dataclass, field
from email import policy
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from typing import Iterable, Protocol

from .config import Settings

log = logging.getLogger(__name__)

MAIL_POLICY = policy.SMTP.clone(max_line_length=998)


@dataclass
class OutgoingMail:
    to: str
    subject: str
    text: str
    html: str | None = None
    headers: dict[str, str] = field(default_factory=dict)


class Mailer(Protocol):
    def send(self, mails: Iterable[OutgoingMail]) -> int: ...


class SmtpMailer:
    def __init__(self, settings: Settings) -> None:
        self.s = settings

    def _build(self, mail: OutgoingMail) -> EmailMessage:
        # Allow long header lines (RFC 5322 limit 998) so URL headers such as
        # List-Unsubscribe are never folded into encoded words that clients can't parse.
        msg = EmailMessage(policy=MAIL_POLICY)
        msg["From"] = formataddr((self.s.mail_from_name, self.s.mail_from))
        msg["To"] = mail.to
        msg["Subject"] = mail.subject
        msg["Date"] = formatdate(localtime=False)
        msg["Message-ID"] = make_msgid(domain=self.s.mail_from.rpartition("@")[2] or None)
        msg["Auto-Submitted"] = "auto-generated"
        for name, value in mail.headers.items():
            msg[name] = value
        msg.set_content(mail.text)
        if mail.html:
            msg.add_alternative(mail.html, subtype="html")
        return msg

    def _connect(self) -> smtplib.SMTP:
        ctx = ssl.create_default_context()
        if self.s.smtp_security == "ssl":
            smtp: smtplib.SMTP = smtplib.SMTP_SSL(
                self.s.smtp_host, self.s.smtp_port, timeout=self.s.smtp_timeout, context=ctx
            )
        else:
            smtp = smtplib.SMTP(self.s.smtp_host, self.s.smtp_port, timeout=self.s.smtp_timeout)
            if self.s.smtp_security == "starttls":
                smtp.starttls(context=ctx)
        if self.s.smtp_username:
            smtp.login(self.s.smtp_username, self.s.smtp_password or "")
        return smtp

    def send(self, mails: Iterable[OutgoingMail]) -> int:
        """Send mails over one connection. One bad recipient doesn't stop the rest."""
        mails = list(mails)
        if not mails:
            return 0
        sent = 0
        with self._connect() as smtp:
            for mail in mails:
                try:
                    smtp.send_message(self._build(mail))
                    sent += 1
                except smtplib.SMTPRecipientsRefused:
                    log.warning("recipient refused: %s", mail.to)
                except smtplib.SMTPException:
                    log.exception("failed to send mail to %s", mail.to)
        return sent
