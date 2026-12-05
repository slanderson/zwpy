"""Tests for single-user signed-cookie auth, multi-user seam, and rate limiting."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from zwpy.auth import (
    LOGIN_RATE_MAX_FAILURES,
    clear_all_rate_limits,
    create_session_token,
    generate_auth_secret,
    hash_password,
    verify_password,
    verify_session_token,
)
from zwpy.main import create_app


@pytest.fixture()
def auth_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    clear_all_rate_limits()
    pw_hash = hash_password("correct-horse-battery-staple")
    secret = generate_auth_secret()

    monkeypatch.setenv("ZWPY_AUTH_PASSWORD_HASH", pw_hash)
    monkeypatch.setenv("ZWPY_AUTH_SECRET", secret)
    monkeypatch.setenv("ZWPY_AUTH_USER", "spenser")
    monkeypatch.setenv("ZWPY_AUTH_DISPLAY_NAME", "Spenser")
    monkeypatch.setenv("ZWPY_ENV", "dev")

    monkeypatch.setattr("zwpy.config.get_user_db_path", lambda: tmp_path / "user.db")
    monkeypatch.setattr("zwpy.db.get_user_db_path", lambda: tmp_path / "user.db")
    monkeypatch.setattr("zwpy.config.get_audio_cache_dir", lambda: tmp_path / "audio_cache")
    monkeypatch.setattr("zwpy.api.routes.get_audio_cache_dir", lambda: tmp_path / "audio_cache")

    app = create_app()
    with TestClient(app) as tc:
        yield tc
    clear_all_rate_limits()


def test_password_hashing_and_token_verification(monkeypatch: pytest.MonkeyPatch):
    h = hash_password("my-secret-pw")
    assert h.startswith("scrypt$")
    assert verify_password("my-secret-pw", h) is True
    assert verify_password("wrong-pw", h) is False
    assert verify_password("my-secret-pw", "not-a-valid-hash") is False

    monkeypatch.setenv("ZWPY_AUTH_SECRET", generate_auth_secret())
    token = create_session_token({"user_id": "spenser", "display_name": "Spenser"}, ttl_seconds=60)
    verified = verify_session_token(token)
    assert verified == {"user_id": "spenser", "display_name": "Spenser"}

    # Tampered signature fails
    payload_b64, sig_b64 = token.split(".", 1)
    bad_sig = ("A" if sig_b64[0] != "A" else "B") + sig_b64[1:]
    assert verify_session_token(f"{payload_b64}.{bad_sig}") is None

    # Expired token fails
    expired = create_session_token({"user_id": "spenser", "display_name": "Spenser"}, ttl_seconds=-10)
    assert verify_session_token(expired) is None

    # Different secret fails
    monkeypatch.setenv("ZWPY_AUTH_SECRET", generate_auth_secret())
    assert verify_session_token(token) is None


def test_auth_login_cookie_flow_and_route_protection(auth_client: TestClient):
    # Unauthenticated /auth/me reports auth_enabled=True, authenticated=False, env=dev
    me = auth_client.get("/api/v1/auth/me")
    assert me.status_code == 200
    assert me.json() == {
        "auth_enabled": True,
        "authenticated": False,
        "user": None,
        "env": "dev",
    }

    # Public /health stays minimal and does not leak user_events
    h_anon = auth_client.get("/api/v1/health")
    assert h_anon.status_code == 200
    assert h_anon.json() == {"status": "ok", "env": "dev"}

    # Protected routes reject unauthenticated requests (including audio)
    assert auth_client.get("/api/v1/stats").status_code == 401
    assert auth_client.get("/api/v1/session").status_code == 401
    assert auth_client.get("/api/v1/audio/0123456789abcdef?text=你好").status_code == 401

    # Wrong password and wrong username fail
    assert auth_client.post("/api/v1/auth/login", json={"password": "nope"}).status_code == 401
    assert (
        auth_client.post(
            "/api/v1/auth/login",
            json={"username": "someoneelse", "password": "correct-horse-battery-staple"},
        ).status_code
        == 401
    )

    # Correct password logs in and sets HttpOnly cookie
    login = auth_client.post(
        "/api/v1/auth/login",
        json={"password": "correct-horse-battery-staple"},
    )
    assert login.status_code == 200
    assert login.json()["authenticated"] is True
    assert login.json()["user"] == {"user_id": "spenser", "display_name": "Spenser"}
    set_cookie = login.headers.get("set-cookie", "").lower()
    assert "httponly" in set_cookie
    assert "samesite=lax" in set_cookie

    # Authenticated requests succeed
    assert auth_client.get("/api/v1/stats").status_code == 200
    h_auth = auth_client.get("/api/v1/health").json()
    assert "user_events" in h_auth

    # Logout clears cookie and revokes access
    out = auth_client.post("/api/v1/auth/logout")
    assert out.status_code == 200
    assert auth_client.get("/api/v1/stats").status_code == 401


def test_login_rate_limiting(auth_client: TestClient):
    for _ in range(LOGIN_RATE_MAX_FAILURES):
        r = auth_client.post("/api/v1/auth/login", json={"password": "wrong"})
        assert r.status_code == 401
    blocked = auth_client.post("/api/v1/auth/login", json={"password": "correct-horse-battery-staple"})
    assert blocked.status_code == 429
