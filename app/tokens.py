"""Signed, tamper-proof tokens for confirmation and unsubscribe links."""

from __future__ import annotations

from datetime import timedelta

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

CONFIRM = "confirm"
UNSUBSCRIBE = "unsubscribe"


class TokenError(Exception):
    """Token is invalid, tampered with, or expired."""


class TokenService:
    def __init__(self, secret_key: str, confirm_max_age: timedelta) -> None:
        self._confirm_max_age = int(confirm_max_age.total_seconds())
        # A different salt per purpose: an unsubscribe token can never confirm and vice versa.
        self._serializers = {
            purpose: URLSafeTimedSerializer(secret_key, salt=f"newswatch-{purpose}")
            for purpose in (CONFIRM, UNSUBSCRIBE)
        }

    def make(self, purpose: str, email: str) -> str:
        return self._serializers[purpose].dumps(email)

    def load(self, purpose: str, token: str) -> str:
        # Unsubscribe links must keep working forever; confirmation links expire.
        max_age = self._confirm_max_age if purpose == CONFIRM else None
        try:
            email = self._serializers[purpose].loads(token, max_age=max_age)
        except SignatureExpired as exc:
            raise TokenError("expired") from exc
        except BadSignature as exc:
            raise TokenError("invalid") from exc
        if not isinstance(email, str):
            raise TokenError("invalid")
        return email
