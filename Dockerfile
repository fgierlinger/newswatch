# syntax=docker/dockerfile:1

# --- build stage: install dependencies into a virtualenv -------------------
FROM python:3.13-slim AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /venv
COPY requirements.txt .
RUN /venv/bin/pip install -r requirements.txt

# --- runtime stage ---------------------------------------------------------
FROM python:3.13-slim
LABEL org.opencontainers.image.title="newswatch" \
      org.opencontainers.image.description="Watches a news page and emails confirmed subscribers" \
      org.opencontainers.image.source="https://github.com/fgierlinger/newswatch"

ENV PATH="/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATABASE_PATH=/data/newswatch.db

RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app \
 && mkdir /data && chown app:app /data

COPY --from=build /venv /venv
WORKDIR /srv
COPY app ./app

USER app
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status != 200)"]

# One worker on purpose: the scheduler runs inside the app process, and
# several workers would each run their own checks and send duplicate mails.
# FORWARDED_ALLOW_IPS controls which reverse proxies may set X-Forwarded-For.
CMD ["uvicorn", "app.main:app_factory", "--factory", "--host", "0.0.0.0", "--port", "8000", \
     "--workers", "1", "--proxy-headers", "--no-server-header"]
