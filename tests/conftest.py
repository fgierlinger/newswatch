from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from app.checker import Checker
from app.config import Settings
from app.db import Database
from app.main import create_app

WATCH_URL = "https://example.org/news/"


def page(*articles: tuple[str, str]) -> str:
    """A WordPress-like listing: each post linked twice (title + embed card), plus noise links."""
    body = "".join(
        f'<h2>Datum</h2><blockquote><a href="{url}">{title}</a></blockquote>'
        f'<iframe src="{url}embed/#?secret=abc"></iframe><a href="{url}"></a>'
        for url, title in articles
    )
    return (
        f"<html><body><nav><a href='/kontakt/'>Kontakt</a><a href='https://other.org/2026/01/01/x/'>x</a></nav>"
        f"<main>{body}</main></body></html>"
    )


class FakeSite:
    def __init__(self) -> None:
        self.html = page()
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, html=self.html)


class FakeMailer:
    def __init__(self) -> None:
        self.outbox = []
        self.fail = False

    def send(self, mails):
        mails = list(mails)
        if self.fail:
            raise ConnectionError("smtp down")
        self.outbox.extend(mails)
        return len(mails)


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        _env_file=None,
        watch_url=WATCH_URL,
        secret_key="x" * 40,
        database_path=str(tmp_path / "test.db"),
        public_base_url="http://testserver",
        check_email_deliverability=False,
        rate_limit_per_hour=100,
    )


@pytest.fixture
def site() -> FakeSite:
    return FakeSite()


@pytest.fixture
def mailer() -> FakeMailer:
    return FakeMailer()


@pytest.fixture
def app(settings, site, mailer):
    db = Database(settings.database_path)
    client = httpx.Client(transport=httpx.MockTransport(site.handler))
    checker = Checker(settings, db, client=client)
    return create_app(settings, mailer=mailer, checker=checker, start_scheduler=False)


@pytest.fixture
def client(app) -> TestClient:
    with TestClient(app) as c:
        yield c
