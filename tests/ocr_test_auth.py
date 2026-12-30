"""Synthetic identities for OCR regression and security tests."""

import time

import jwt
from fastapi.testclient import TestClient

USER_ID = "000000000000000000000001"
OTHER_USER_ID = "000000000000000000000002"
JWT_SECRET = "test-only-ocr-access-secret-for-hs256"


def token(user_id=USER_ID, *, secret=JWT_SECRET, **claims):
    return jwt.encode(
        {"sub": user_id, "exp": int(time.time()) + 600, "tokenType": "access", "tokenVersion": 1,
         "state": "bihar", "stateIsoCode": "br", **claims},
        secret,
        algorithm="HS256",
    )


def bearer(user_id=USER_ID):
    return {"Authorization": f"Bearer {token(user_id)}"}


def authenticated_client(app):
    return TestClient(app, headers=bearer())
