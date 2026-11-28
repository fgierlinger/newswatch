# newswatch

A small container that watches a news page, by default
[Turnsport Kärnten – Kärnten News](https://turnsport-kaernten.at/startseite-kft/kaernten-news/),
and emails subscribers when a new article appears. People sign up on a simple web page and
must confirm their address (double opt-in) before they get any notifications.

## How it works

- **Detecting updates:** the watcher collects every link on the page whose path matches
  `ITEM_LINK_PATTERN`. The default matches WordPress permalinks such as `/2026/11/17/slug/`.
  New URLs count as new articles, and the notification lists their titles and links.
  If a page has no matching links, the watcher compares a hash of the page's visible text
  instead (scripts and styles are ignored).
- **First run:** existing articles are stored as a baseline. Nobody gets mailed about old news.
- **Safety net:** if a page that used to list articles suddenly lists none (a layout change or
  a maintenance page), nothing is sent. The check is marked as failed and `/healthz` reports
  `degraded`.
- **Reliability:** articles are marked as seen only after the notifications have gone out. If
  the SMTP server is down, the next attempt (after at most 30 minutes) sends them. The time of
  the last check is stored, so restarting the container doesn't trigger extra fetches. Requests
  use `ETag`/`Last-Modified`, are retried, and identify themselves with a User-Agent.

## Subscriptions and privacy

- **Validation:** addresses are checked for valid syntax and for a domain that can receive mail
  (DNS MX). The confirmation link then proves the mailbox exists and belongs to the person.
- **Signed links:** tokens are signed with `SECRET_KEY` and tied to their purpose, so an
  unsubscribe token can never confirm a subscription. Confirmation links expire after
  `CONFIRM_TOKEN_MAX_AGE`.
- **Link scanners:** opening a confirm or unsubscribe link only shows a button. The action
  happens when the button is clicked. This stops mail security scanners, which open every
  link in a mail, from confirming or unsubscribing anyone.
- **Abuse protection:** the form has a per-IP rate limit and a honeypot field. Confirmation
  mails can only be re-sent after a 10-minute cooldown. The response is the same whether or
  not an address is already subscribed, so nobody can find out who is on the list.
- **Unsubscribing:** every mail has an unsubscribe link and supports RFC 8058 one-click
  unsubscribe (`List-Unsubscribe` / `List-Unsubscribe-Post`). Unsubscribing deletes the address.
- **Data kept to a minimum:** only the email address and timestamps are stored. Unconfirmed
  sign-ups are deleted automatically.
- **HTTP hardening:** strict security headers (CSP, `Referrer-Policy: no-referrer` so tokens
  can't leak, frame denial), and the API docs are disabled.

## Quick start (local, with a test mail server)

```bash
cp .env.example .env
# set SECRET_KEY:  python -c "import secrets; print(secrets.token_urlsafe(48))"
# for testing set: SMTP_HOST=mailpit SMTP_PORT=1025 SMTP_SECURITY=none
docker compose --profile dev up --build
```

- Sign-up page: <http://localhost:8000>
- Captured mails (Mailpit): <http://localhost:8025>

## Production

1. Put a TLS reverse proxy (Caddy, Traefik, nginx) in front of the container and set
   `PUBLIC_BASE_URL` to the public `https://` URL.
2. Set `FORWARDED_ALLOW_IPS` to the proxy's IP so rate limiting sees real client addresses.
3. Use a real SMTP provider, and set up SPF, DKIM and DMARC for the `MAIL_FROM` domain so
   mails don't land in spam.
4. Prefer a secret file for the SMTP password: mount it at `/run/secrets/smtp_password`.
   Any setting can be provided that way, named after the variable in lower case.
5. Back up the `/data` volume, which holds the SQLite database.

Run exactly one container (one worker). The scheduler runs inside the app process, so
several replicas would each send their own notifications.

CI runs the tests and publishes `ghcr.io/fgierlinger/newswatch` on every push to `main`.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `WATCH_URL` | Turnsport Kärnten news page | Page to watch |
| `CHECK_INTERVAL` | `1d` | How often to check (`30m`, `6h`, `1d`; minimum `5m`) |
| `SITE_NAME` | `Turnsport Kärnten – Kärnten News` | Name shown in mails and on the page |
| `ITEM_LINK_PATTERN` | WordPress date permalinks | Regex for article link paths |
| `CONTENT_SELECTOR` | – | CSS selector that limits which part of the page is watched |
| `PUBLIC_BASE_URL` | `http://localhost:8000` | Base URL used in mail links |
| `SECRET_KEY` | **required** | Signs the tokens; at least 32 characters |
| `CONFIRM_TOKEN_MAX_AGE` | `2d` | How long confirmation links stay valid |
| `CHECK_EMAIL_DELIVERABILITY` | `true` | Check the domain's DNS when someone signs up |
| `RATE_LIMIT_PER_HOUR` | `5` | Sign-ups allowed per IP per hour |
| `SMTP_HOST` / `SMTP_PORT` | `localhost` / `587` | Mail server |
| `SMTP_SECURITY` | `starttls` | `starttls`, `ssl` or `none` |
| `SMTP_USERNAME` / `SMTP_PASSWORD` | – | SMTP login |
| `MAIL_FROM` / `MAIL_FROM_NAME` | – | Sender address and name |
| `DATABASE_PATH` | `/data/newswatch.db` | SQLite file |
| `LOG_LEVEL` | `INFO` | Log level |

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```
