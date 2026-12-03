"""Cookie-based JWT authentication, CORS and CSRF. Mocked JWTs, isolated Mongo fixture, stubbed RAG."""

import jwt
import pytest
from bson import ObjectId

from tests.conftest import FakeRag
from tests.test_chat_history import LEGAL_Q, SECRET, hc, make_token, mongo, users  # noqa: F401  (fixtures)

ORIGIN = "https://app.example.test"
EVIL = "https://evil.example.test"
CSRF_COOKIE_VALUE = "c" * 32


@pytest.fixture
def cookie_env(monkeypatch):
    """Must be requested before ``client`` so CORS origins are read when the app is created."""
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", ORIGIN)
    monkeypatch.setenv("CSRF_MODE", "signed_token")
    monkeypatch.setenv("CSRF_SECRET", "csrf-test-secret-not-real-0123456789abcdef")


@pytest.fixture
def cc(cookie_env, hc):  # noqa: F811
    hc.cookie_alice = make_token(hc.users["alice"])
    hc.cookie_bob = make_token(hc.users["bob"])
    return hc


def ck(token, extra=""):
    return f"accessToken={token}" + (f"; {extra}" if extra else "")


def csrf_for(cc, token):
    r = cc.get("/python/chat/api/csrf-token", headers={"Cookie": ck(token)})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    return r.json()["data"]["csrf_token"]


def write_headers(cc, token, **extra):
    return {"Cookie": ck(token, f"csrf-token={CSRF_COOKIE_VALUE}"), "Origin": ORIGIN,
            "X-CSRF-Token": CSRF_COOKIE_VALUE, **extra}


# ------------------------------------------------------------------ authentication sources

def test_valid_cookie_and_valid_bearer_authenticate(cc):
    assert cc.get("/python/chat/api/conversations", headers={"Cookie": ck(cc.cookie_alice)}).status_code == 200
    assert cc.get("/python/chat/api/conversations", headers=cc.alice).status_code == 200
    same = {**cc.alice, "Cookie": ck(cc.cookie_alice)}
    assert cc.get("/python/chat/api/conversations", headers=same).status_code == 200  # same token twice is not ambiguous


def test_missing_credentials_on_protected_route_is_401(cc):
    r = cc.get("/python/chat/api/conversations")
    assert r.status_code == 401 and r.json()["code"] == "authentication_required"


def test_invalid_expired_and_wrong_signature_cookie_are_401_not_anonymous(cc):
    bad = {"junk": "junk", "empty": "", "wrongsig": make_token(cc.users["alice"], secret="x" * 40),
           "expired": make_token(cc.users["alice"], exp_delta=-10)}
    for name, value in bad.items():
        r = cc.get("/python/chat/api/conversations", headers={"Cookie": f"accessToken={value}"})
        assert r.status_code == 401, name
        # Chat must not fall back to anonymous (file-session) mode either.
        r = cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q},
                    headers={"Cookie": f"accessToken={value}", "Origin": ORIGIN})
        assert r.status_code == 401, name
    assert cc.get("/python/chat/api/conversations", headers={"Cookie": ck(bad["expired"])}).json()["code"] == "token_expired"


def test_malformed_authorization_header_does_not_fall_back_to_cookie(cc):
    for header in ("Basic abc", "Bearer", "Bearer   ", "garbage", ""):
        r = cc.get("/python/chat/api/conversations", headers={"Authorization": header, "Cookie": ck(cc.cookie_alice)})
        assert r.status_code == 401, header


def test_bearer_priority_and_duplicate_credentials(cc):
    other = {**cc.alice, "Cookie": ck(cc.cookie_bob)}
    created = cc.post("/python/chat/api/v1/chat", headers=other, json={"query": LEGAL_Q}).json()["conversation_id"]
    assert cc.get(f"/python/chat/api/conversations/{created}", headers=cc.alice).status_code == 200
    assert cc.get(f"/python/chat/api/conversations/{created}", headers=cc.bob).status_code == 404
    assert cc.get("/python/chat/api/conversations", headers={
        "Authorization": "Bearer bad", "Cookie": ck(cc.cookie_alice)
    }).status_code == 401
    for headers in (
        [("Authorization", cc.alice["Authorization"]), ("Authorization", cc.bob["Authorization"])],
        [("Cookie", ck(cc.cookie_alice)), ("Cookie", ck(cc.cookie_bob))],
        [("Cookie", ck(cc.cookie_alice, ck(cc.cookie_bob)))],
        [("Cookie", ck(cc.cookie_alice, ck(cc.cookie_bob))), ("Authorization", cc.alice["Authorization"])],
    ):
        assert cc.get("/python/chat/api/conversations", headers=headers).status_code == 401


def test_only_the_access_token_cookie_is_a_credential(cc):
    refresh_like = f"refreshToken={cc.cookie_alice}; csrf-token={cc.cookie_alice}"
    assert cc.get("/python/chat/api/conversations", headers={"Cookie": refresh_like}).status_code == 401
    r = cc.post("/python/chat/api/v1/chat", json={"query": "FIR 12/2026 theft case: sections?"}, headers={"Cookie": refresh_like})
    assert r.status_code == 401


def test_cookie_auth_can_be_disabled(cc, monkeypatch):
    from config import get_settings
    monkeypatch.setenv("COOKIE_AUTH_ENABLED", "false"); get_settings.cache_clear()
    assert cc.get("/python/chat/api/conversations", headers={"Cookie": ck(cc.cookie_alice)}).status_code == 401


def test_custom_cookie_name(cc, monkeypatch):
    from config import get_settings
    monkeypatch.setenv("AUTH_COOKIE_NAME", "igwa_at"); get_settings.cache_clear()
    assert cc.get("/python/chat/api/conversations", headers={"Cookie": f"igwa_at={cc.cookie_alice}"}).status_code == 200
    assert cc.get("/python/chat/api/conversations", headers={"Cookie": ck(cc.cookie_alice)}).status_code == 401


def test_account_checks_apply_to_cookie_tokens(cc, mongo, monkeypatch):  # noqa: F811
    assert cc.get("/python/chat/api/conversations", headers={"Cookie": ck(make_token(cc.users["alice"], tokenVersion=99))}).json()["code"] == "token_revoked"
    assert cc.get("/python/chat/api/conversations", headers={"Cookie": ck(make_token(cc.users["alice"], tokenVersion=3))}).status_code == 200
    assert cc.get("/python/chat/api/conversations", headers={"Cookie": ck(make_token(ObjectId()))}).status_code == 401
    mongo["users"].update_one({"_id": cc.users["bob"]}, {"$set": {"status": "SUSPENDED"}})
    assert cc.get("/python/chat/api/conversations", headers={"Cookie": ck(cc.cookie_bob)}).status_code == 401
    from config import get_settings
    monkeypatch.delenv("JWT_SECRET"); get_settings.cache_clear()
    assert cc.get("/python/chat/api/conversations", headers={"Cookie": ck(cc.cookie_alice)}).status_code == 503


def test_error_responses_never_contain_tokens(cc):
    token = cc.cookie_alice
    r = cc.get("/python/chat/api/conversations", headers={"Cookie": ck(token + "x")})
    assert token not in r.text and SECRET not in r.text


# ------------------------------------------------------------------ chat history over cookies

def test_full_chat_history_flow_with_cookie(cc, mongo):  # noqa: F811
    wh = lambda: write_headers(cc, cc.cookie_alice)
    created = cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers=wh())
    assert created.status_code == 200
    cid = created.json()["conversation_id"]

    chat = cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q, "conversation_id": cid, "request_id": "ck-1"}, headers=wh())
    assert chat.status_code == 200
    body = chat.json()
    assert body["conversation_id"] == cid and body["user_message_id"] and body["assistant_message_id"]
    assert mongo["messages"].count_documents({"conversation_id": ObjectId(cid)}) == 4  # persisted
    assert mongo["messages"].find_one({"role": "user"})["user_id"] == str(cc.users["alice"])  # token's sub, not client input

    # Idempotent retry over cookies, via the legacy path too.
    retry = cc.post("/python/chat/api/chat", json={"query": LEGAL_Q, "conversation_id": cid, "request_id": "ck-1"}, headers=wh())
    assert retry.json()["replayed"] is True and mongo["messages"].count_documents({}) == 4

    cc.post("/python/chat/api/v1/chat", json={"query": "What is the punishment under this section?", "conversation_id": cid}, headers=wh())
    assert "Section 302" in FakeRag.last["scenario"]

    read = {"Cookie": ck(cc.cookie_alice)}  # GET: no CSRF, no Origin needed
    listing = cc.get("/python/chat/api/conversations", headers=read).json()["data"]["conversations"]
    assert [c["conversation_id"] for c in listing] == [cid]
    msgs = cc.get(f"/python/chat/api/conversations/{cid}/messages", headers=read).json()["data"]["messages"]
    assert [m["sequence_number"] for m in msgs] == [1, 2, 3, 4, 5, 6]
    assert cc.get(f"/python/chat/api/conversations/{cid}", headers=read).status_code == 200

    assert cc.patch(f"/python/chat/api/conversations/{cid}", json={"title": "Renamed"}, headers=wh()).json()["data"]["title"] == "Renamed"
    assert cc.delete(f"/python/chat/api/conversations/{cid}", headers=wh()).status_code == 200
    assert cc.get(f"/python/chat/api/conversations/{cid}", headers=read).status_code == 404


def test_cross_user_access_over_cookies_is_404(cc):
    cid = cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers=write_headers(cc, cc.cookie_alice)).json()["conversation_id"]
    bob_read = {"Cookie": ck(cc.cookie_bob)}
    bob_write = write_headers(cc, cc.cookie_bob)
    assert cc.get(f"/python/chat/api/conversations/{cid}", headers=bob_read).status_code == 404
    assert cc.patch(f"/python/chat/api/conversations/{cid}", json={"title": "x"}, headers=bob_write).status_code == 404
    assert cc.delete(f"/python/chat/api/conversations/{cid}", headers=bob_write).status_code == 404
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q, "conversation_id": cid}, headers=bob_write).status_code == 404


def test_bearer_writes_work_and_anonymous_writes_are_rejected(cc, mongo):  # noqa: F811
    # Bearer-only: no Origin, no CSRF token, no cookie.
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers=cc.alice).status_code == 200
    r = cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers=cc.alice)
    assert r.status_code == 200 and r.json()["conversation_id"]
    anon = cc.post("/python/chat/api/v1/chat", json={"query": "FIR 12/2026 theft: sections?"})
    assert anon.status_code == 401
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}).status_code == 401
    assert cc.delete(f"/python/chat/api/conversations/{ObjectId()}").status_code == 401
    assert mongo["messages"].count_documents({}) == 4


# ------------------------------------------------------------------ CSRF

def test_cookie_writes_need_matching_tokens_and_trust_supplied_origin(cc):
    token = cc.cookie_alice
    good = write_headers(cc, token)
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers=good).status_code == 200

    no_csrf = {"Cookie": ck(token), "Origin": ORIGIN}
    r = cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers=no_csrf)
    assert r.status_code == 403 and r.json()["code"] == "csrf_invalid"

    bad = {**good, "X-CSRF-Token": "v1.9999999999.abcd.deadbeef" + "0" * 40}
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers=bad).json()["code"] == "csrf_invalid"
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers={**good, "X-CSRF-Token": "short"}).status_code == 403

    evil = {**good, "Origin": EVIL}
    r = cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers=evil)
    assert r.status_code == 403 and r.json()["code"] == "untrusted_origin"
    no_origin = {k: v for k, v in good.items() if k != "Origin"}
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers=no_origin).status_code == 200
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers={**good, "Origin": "null"}).status_code == 403
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers=[*good.items(), ("Origin", ORIGIN)]).status_code == 403


def test_legacy_csrf_issuance_does_not_replace_double_submit(cc):
    token = csrf_for(cc, cc.cookie_alice)
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers={
        "Cookie": ck(cc.cookie_alice), "X-CSRF-Token": token,
    }).status_code == 403
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers={
        "Cookie": ck(cc.cookie_alice, f"csrf-token={token}"), "X-CSRF-Token": token,
    }).status_code == 200


def test_bearer_writes_require_csrf_only_if_csrf_cookie_present(cc):
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers={
        **cc.alice, "Cookie": ck(cc.cookie_bob),
    }).status_code == 200
    h = {**cc.alice, "Cookie": f"csrf-token={CSRF_COOKIE_VALUE}"}
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers=h).status_code == 403
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers={**h, "X-CSRF-Token": "wrong"}).status_code == 403
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers={
        **h, "X-CSRF-Token": CSRF_COOKIE_VALUE,
    }).status_code == 200


@pytest.mark.parametrize("cookie,header", [("a%2Bb", "a+b"), ("a+b", "a+b")])
def test_csrf_decodes_cookie_like_browser(cc, cookie, header):
    headers = {"Cookie": ck(cc.cookie_alice, f"csrf-token={cookie}"), "X-CSRF-Token": header}
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers=headers).status_code == 200


@pytest.mark.parametrize("cookie", ["", "%xx", "%FF", "a,b", "%00"])
def test_invalid_csrf_cookie(cc, cookie):
    headers = {"Cookie": ck(cc.cookie_alice, f"csrf-token={cookie}"), "X-CSRF-Token": cookie}
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers=headers).status_code == 403


def test_duplicate_csrf_credentials_rejected(cc):
    headers = list(write_headers(cc, cc.cookie_alice).items())
    for extra in (("Cookie", f"csrf-token={CSRF_COOKIE_VALUE}"), ("X-CSRF-Token", CSRF_COOKIE_VALUE)):
        assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers=[*headers, extra]).status_code == 403


def test_get_requests_do_not_need_csrf_or_origin(cc):
    for url in ("/python/chat/api/conversations", "/python/chat/api/csrf-token"):
        assert cc.get(url, headers={"Cookie": ck(cc.cookie_alice)}).status_code == 200


def test_double_submit_works_without_legacy_issuance(cc, monkeypatch):
    from config import get_settings
    monkeypatch.delenv("CSRF_MODE"); get_settings.cache_clear()
    r = cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers={"Cookie": ck(cc.cookie_alice), "Origin": ORIGIN, "X-CSRF-Token": "x" * 40})
    assert r.status_code == 403 and r.json()["code"] == "csrf_invalid"
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers=write_headers(cc, cc.cookie_alice)).status_code == 200
    assert cc.get("/python/chat/api/conversations", headers={"Cookie": ck(cc.cookie_alice)}).status_code == 200  # reads still work
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers=cc.alice).status_code == 200              # Bearer unaffected
    assert cc.get("/python/chat/api/csrf-token", headers={"Cookie": ck(cc.cookie_alice)}).status_code == 503


def test_double_submit_mode(cc, monkeypatch):
    from config import get_settings
    monkeypatch.setenv("CSRF_MODE", "double_submit"); get_settings.cache_clear()
    base = {"Cookie": ck(cc.cookie_alice, f"csrf-token={CSRF_COOKIE_VALUE}"), "Origin": ORIGIN}
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers={**base, "X-CSRF-Token": CSRF_COOKIE_VALUE}).status_code == 200
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers={**base, "X-CSRF-Token": "d" * 32}).json()["code"] == "csrf_invalid"
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers=base).json()["code"] == "csrf_invalid"
    no_cookie = {"Cookie": ck(cc.cookie_alice), "Origin": ORIGIN, "X-CSRF-Token": CSRF_COOKIE_VALUE}
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers=no_cookie).json()["code"] == "csrf_invalid"


def test_signed_mode_requires_secret(cc, monkeypatch):
    from config import get_settings
    monkeypatch.delenv("CSRF_SECRET"); get_settings.cache_clear()
    r = cc.get("/python/chat/api/csrf-token", headers={"Cookie": ck(cc.cookie_alice)})
    assert r.status_code == 503


# ------------------------------------------------------------------ CORS

def test_cors_allows_only_configured_origins_with_credentials(cc):
    ok = cc.get("/python/chat/api/conversations", headers={"Cookie": ck(cc.cookie_alice), "Origin": ORIGIN})
    assert ok.headers["access-control-allow-origin"] == ORIGIN and ok.headers["access-control-allow-credentials"] == "true"
    bad = cc.get("/python/chat/api/conversations", headers={"Cookie": ck(cc.cookie_alice), "Origin": EVIL})
    assert "access-control-allow-origin" not in bad.headers
    # Errors carry CORS headers too, so the frontend can read the 401.
    err = cc.get("/python/chat/api/conversations", headers={"Origin": ORIGIN})
    assert err.status_code == 401 and err.headers["access-control-allow-origin"] == ORIGIN


def test_preflight_succeeds_without_authentication(cc):
    pre = cc.options("/python/chat/api/v1/chat", headers={
        "Origin": ORIGIN, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type,x-csrf-token,authorization,x-api-key"})
    assert pre.status_code == 200
    assert pre.headers["access-control-allow-origin"] == ORIGIN and pre.headers["access-control-allow-credentials"] == "true"
    allowed = pre.headers["access-control-allow-headers"].lower()
    assert all(h in allowed for h in ("x-csrf-token", "authorization", "content-type", "x-api-key"))
    for method in ("PATCH", "DELETE"):
        assert cc.options("/python/chat/api/conversations/abc", headers={"Origin": ORIGIN, "Access-Control-Request-Method": method}).status_code == 200
    unapproved = cc.options("/python/chat/api/v1/chat", headers={"Origin": EVIL, "Access-Control-Request-Method": "POST"})
    assert unapproved.status_code == 400 and "access-control-allow-origin" not in unapproved.headers


def test_wildcard_origin_is_never_enabled(monkeypatch):
    from config import get_settings
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "*, https://ok.example.test/")
    get_settings.cache_clear()
    assert get_settings().cors_origins == ["https://ok.example.test"]
    monkeypatch.delenv("CORS_ALLOWED_ORIGINS")
    monkeypatch.setenv("CHATBOT_CORS_ORIGINS", "https://legacy.example.test")
    get_settings.cache_clear()
    assert get_settings().cors_origins == ["https://legacy.example.test"]  # old variable still honoured


def test_openapi_documents_bearer_and_cookie_schemes(cc):
    spec = cc.get("/python/chat/openapi.json").json()
    schemes = spec["components"]["securitySchemes"]
    assert any(v.get("scheme") == "bearer" for v in schemes.values())
    assert any(v.get("in") == "cookie" and v.get("name") == "accessToken" for v in schemes.values())
    assert "/python/chat/api/csrf-token" in spec["paths"]
    chat = spec["paths"]["/python/chat/api/v1/chat"]["post"]
    assert len(chat["security"]) == 2
    assert {"401", "403", "404"} <= set(chat["responses"])
    assert any(p["in"] == "header" and p["name"].lower() == "x-csrf-token" for p in chat["parameters"])


def test_signed_issuance_expiration_and_user_binding(cc, monkeypatch):
    from backend import csrf

    token = csrf_for(cc, cc.cookie_alice)
    def headers(access_token):
        return {"Cookie": ck(access_token, f"csrf-token={token}"), "X-CSRF-TOKEN": token}

    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers=headers(cc.cookie_bob)).status_code == 403
    # Replace the module's time reference without changing JWT validation's clock.
    from types import SimpleNamespace
    monkeypatch.setattr(csrf, "time", SimpleNamespace(time=lambda: 10 ** 11))
    assert cc.post("/python/chat/api/v1/chat", json={"query": LEGAL_Q}, headers=headers(cc.cookie_alice)).status_code == 403
