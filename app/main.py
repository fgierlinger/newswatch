"""Web frontend: subscribe with double opt-in, confirm, unsubscribe."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from pathlib import Path

from email_validator import EmailNotValidError, validate_email
from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import tokens
from .checker import STATE_LAST_CHECK, STATE_LAST_ERROR, Checker
from .config import Settings, get_settings
from .db import Database, utcnow
from .mailer import Mailer, SmtpMailer
from .service import Service
from .tokens import TokenError

log = logging.getLogger("newswatch")

HERE = Path(__file__).parent
RESEND_COOLDOWN = timedelta(minutes=10)

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
    # Tokens live in URLs: never leak them via the Referer header.
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "interest-cohort=()",
}


class RateLimiter:
    """Small in-memory sliding-window limiter (one process; fine for this app's scale)."""

    def __init__(self, limit: int, window: float = 3600) -> None:
        self.limit, self.window = limit, window
        self.hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        q = self.hits[key]
        while q and now - q[0] > self.window:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(now)
        return True


def create_app(
    settings: Settings | None = None,
    mailer: Mailer | None = None,
    checker: Checker | None = None,
    start_scheduler: bool = True,
) -> FastAPI:
    settings = settings or get_settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    db = Database(settings.database_path)
    service = Service(settings, db, mailer or SmtpMailer(settings), checker or Checker(settings, db))
    limiter = RateLimiter(settings.rate_limit_per_hour)
    templates = Jinja2Templates(directory=HERE / "templates" / "web")
    templates.env.globals.update(site_name=settings.site_name, watch_url=settings.watch_url)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task = asyncio.create_task(service.scheduler()) if start_scheduler else None
        log.info("watching %s every %s", settings.watch_url, settings.check_interval)
        yield
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.service = service
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        if request.url.path in ("/confirm", "/unsubscribe", "/subscribe"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def page(request: Request, name: str, status: int = 200, **ctx) -> HTMLResponse:
        return templates.TemplateResponse(request, name, ctx, status_code=status)

    def message(request: Request, title: str, text: str, status: int = 200) -> HTMLResponse:
        return page(request, "message.html", status, title=title, text=text)

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        return page(request, "index.html")

    @app.post("/subscribe", response_class=HTMLResponse)
    async def subscribe(request: Request, email: str = Form(""), website: str = Form("")):
        if website:  # honeypot field, invisible to humans
            return message(request, "Fast geschafft", "Bitte prüfe dein Postfach.")
        client_ip = request.client.host if request.client else "unknown"
        if not limiter.allow(client_ip):
            return message(request, "Zu viele Versuche", "Bitte versuche es später noch einmal.", 429)

        try:
            # Syntax check plus (optionally) a DNS check that the domain can receive mail.
            # The confirmation link then proves the mailbox exists and belongs to the user.
            valid = await asyncio.to_thread(
                validate_email, email.strip(), check_deliverability=settings.check_email_deliverability
            )
        except EmailNotValidError as exc:
            return page(request, "index.html", 422, error=str(exc), email=email)
        address = valid.normalized.lower()

        existing = db.get_subscriber(address)
        recently_sent = (
            existing
            and existing.confirmation_sent_at
            and utcnow() - existing.confirmation_sent_at < RESEND_COOLDOWN
        )
        # Same answer whether or not the address is known: no address enumeration.
        if not existing or (existing.status == "pending" and not recently_sent):
            db.add_pending(address)
            try:
                await asyncio.to_thread(service.send_confirmation, address)
            except Exception:
                log.exception("could not send confirmation mail")
                return message(
                    request, "Versand fehlgeschlagen",
                    "Die Bestätigungs-E-Mail konnte gerade nicht versendet werden. Bitte versuche es später erneut.",
                    503,
                )
        return message(
            request, "Fast geschafft",
            "Wir haben dir einen Bestätigungslink geschickt. Erst nach dem Klick darauf erhältst du Benachrichtigungen.",
        )

    # Confirmation and unsubscribe use GET to show a button and POST to act, so that
    # mail security scanners that pre-fetch links can't confirm or unsubscribe anyone.
    @app.get("/confirm", response_class=HTMLResponse)
    def confirm_form(request: Request, token: str = Query("")):
        return page(request, "action.html", action="/confirm", token=token,
                    title="Anmeldung bestätigen", button="Ja, Benachrichtigungen erhalten")

    @app.post("/confirm", response_class=HTMLResponse)
    def confirm(request: Request, token: str = Form("")):
        try:
            address = service.tokens.load(tokens.CONFIRM, token)
        except TokenError as exc:
            reason = "abgelaufen" if str(exc) == "expired" else "ungültig"
            return message(request, "Link " + reason, "Bitte melde dich erneut an.", 400)
        if not db.activate(address):
            return message(request, "Link abgelaufen", "Bitte melde dich erneut an.", 400)
        return message(
            request, "Angemeldet",
            "Danke! Du bekommst ab jetzt eine E-Mail, sobald es Neuigkeiten gibt. "
            "Jede E-Mail enthält einen Link zum Abmelden.",
        )

    @app.get("/unsubscribe", response_class=HTMLResponse)
    def unsubscribe_form(request: Request, token: str = Query("")):
        return page(request, "action.html", action="/unsubscribe", token=token,
                    title="Abmelden", button="Abmelden")

    @app.post("/unsubscribe")
    async def unsubscribe(request: Request, token: str = Query("")):
        # The token can arrive in the query (RFC 8058 one-click) or the form body.
        form = await request.form()
        token = str(form.get("token") or token)
        try:
            address = service.tokens.load(tokens.UNSUBSCRIBE, token)
        except TokenError:
            return message(request, "Link ungültig", "Dieser Abmeldelink ist ungültig.", 400)
        db.remove(address)  # deletes all stored data for this address
        if form.get("List-Unsubscribe") == "One-Click":
            return Response(status_code=200)
        return message(request, "Abgemeldet", "Du erhältst keine weiteren E-Mails. Deine Adresse wurde gelöscht.")

    @app.get("/healthz")
    def healthz():
        last_error = db.get_state(STATE_LAST_ERROR)
        return JSONResponse(
            {"status": "degraded" if last_error else "ok", "last_check_at": db.get_state(STATE_LAST_CHECK)}
        )

    return app


def app_factory() -> FastAPI:  # used by uvicorn --factory
    return create_app()
