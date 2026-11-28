"""Glue: composes emails and runs the periodic check."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import tokens
from .checker import STATE_LAST_CHECK, STATE_LAST_ERROR, Checker, CheckResult
from .config import Settings
from .db import Database, utcnow
from .mailer import Mailer, OutgoingMail
from .tokens import TokenService

log = logging.getLogger(__name__)

RETRY_AFTER_FAILURE = timedelta(minutes=30)
TEMPLATES = Path(__file__).parent / "templates"


class Service:
    def __init__(self, settings: Settings, db: Database, mailer: Mailer, checker: Checker) -> None:
        self.s = settings
        self.db = db
        self.mailer = mailer
        self.checker = checker
        self.tokens = TokenService(settings.secret_key, settings.confirm_token_max_age)
        self.mail_env = Environment(
            loader=FileSystemLoader(TEMPLATES / "email"),
            autoescape=select_autoescape(enabled_extensions=("html",), default_for_string=False),
        )
        self._lock = asyncio.Lock()

    # --- links ---------------------------------------------------------------
    def confirm_url(self, email: str) -> str:
        return f"{self.s.public_base_url}/confirm?token={self.tokens.make(tokens.CONFIRM, email)}"

    def unsubscribe_url(self, email: str) -> str:
        return f"{self.s.public_base_url}/unsubscribe?token={self.tokens.make(tokens.UNSUBSCRIBE, email)}"

    def _render(self, name: str, **ctx) -> tuple[str, str]:
        ctx.setdefault("site_name", self.s.site_name)
        ctx.setdefault("watch_url", self.s.watch_url)
        return (
            self.mail_env.get_template(f"{name}.txt").render(**ctx),
            self.mail_env.get_template(f"{name}.html").render(**ctx),
        )

    # --- mails -----------------------------------------------------------------
    def send_confirmation(self, email: str) -> None:
        hours = int(self.s.confirm_token_max_age.total_seconds() // 3600)
        text, html = self._render("confirm", confirm_url=self.confirm_url(email), valid_hours=hours)
        self.mailer.send([OutgoingMail(to=email, subject=f"Bitte bestätigen: {self.s.site_name}", text=text, html=html)])
        self.db.mark_confirmation_sent(email)

    def _update_mail(self, email: str, result: CheckResult) -> OutgoingMail:
        unsubscribe = self.unsubscribe_url(email)
        text, html = self._render("update", items=result.new_items, unsubscribe_url=unsubscribe)
        if result.new_items:
            n = len(result.new_items)
            subject = f"Neu: {result.new_items[0].title}" if n == 1 else f"{n} neue Beiträge: {self.s.site_name}"
        else:
            subject = f"Aktualisiert: {self.s.site_name}"
        return OutgoingMail(
            to=email,
            subject=subject,
            text=text,
            html=html,
            # RFC 8058 one-click unsubscribe (Gmail and Yahoo require it for bulk senders).
            headers={
                "List-Unsubscribe": f"<{unsubscribe}>",
                "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
            },
        )

    # --- the check -------------------------------------------------------------
    def run_check(self) -> CheckResult:
        purged = self.db.purge_stale_pending(self.s.confirm_token_max_age)
        if purged:
            log.info("removed %d unconfirmed subscriptions older than the token lifetime", purged)
        try:
            result = self.checker.check()
            if result.has_update:
                recipients = self.db.active_emails()
                sent = self.mailer.send(self._update_mail(e, result) for e in recipients)
                log.info("update detected, notified %d of %d subscribers", sent, len(recipients))
                if recipients and sent == 0:
                    raise RuntimeError("no notification could be delivered; will retry next check")
            self.checker.commit()
            self.db.set_state(STATE_LAST_ERROR, "")
            self.db.set_state(STATE_LAST_CHECK, utcnow().isoformat(timespec="seconds"))
            return result
        except Exception as exc:
            self.db.set_state(STATE_LAST_ERROR, f"{utcnow().isoformat(timespec='seconds')} {exc}")
            raise

    def seconds_until_next_check(self) -> float:
        last = self.db.get_state(STATE_LAST_CHECK)
        if not last:
            return 0
        due = datetime.fromisoformat(last) + self.s.check_interval
        return max(0.0, (due - utcnow()).total_seconds())

    async def scheduler(self) -> None:
        """Run checks forever. Persisted last-check time means restarts don't cause extra fetches."""
        while True:
            delay = self.seconds_until_next_check()
            if delay:
                log.info("next check in %.0f minutes", delay / 60)
                await asyncio.sleep(delay)
            async with self._lock:
                try:
                    await asyncio.to_thread(self.run_check)
                except Exception:
                    retry = min(self.s.check_interval, RETRY_AFTER_FAILURE).total_seconds()
                    log.exception("check failed, retrying in %.0f minutes", retry / 60)
                    await asyncio.sleep(retry)
            # Guard against tight loops if the clock or state is odd.
            await asyncio.sleep(1)
