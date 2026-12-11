"""Comprehensive security tests for Google OAuth ID token verification, sessions, CSRF, and bypass removal."""

import time
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.security import issue_session_cookies, sign_payload
from app.db.session import get_db
from app.main import app
from app.models.app_setting import AppSetting
from app.models.player import Player
from tests.test_player_roles import MockPlayerDB


def _make_claims(**overrides):
    settings = get_settings()
    claims = {
        "iss": "https://accounts.google.com",
        "aud": settings.get_google_client_id(),
        "sub": "google-sub-12345",
        "email": "player@gmail.com",
        "email_verified": True,
        "name": "Verified Player",
        "picture": "https://example.com/avatar.png",
        "exp": int(time.time()) + 3600,
    }
    claims.update(overrides)
    return claims


def test_stale_db_google_client_id_cannot_override_config(client: TestClient):
    """Stale google_client_id in app_settings DB must NOT override trusted config/env."""
    stale = AppSetting(key="google_client_id", value="stale-old-id.apps.googleusercontent.com")
    db = MockPlayerDB(settings={"google_client_id": stale})
    app.dependency_overrides[get_db] = lambda: db
    try:
        res = client.get("/api/auth/google/config")
        assert res.status_code == 200
        cid = res.json()["clientId"]
        assert cid == get_settings().get_google_client_id()
        assert cid != "stale-old-id.apps.googleusercontent.com"
    finally:
        app.dependency_overrides.clear()


def test_valid_google_auth_signup_and_session_lifecycle(client: TestClient):
    """Valid Google token auto-provisions participant in one step -> session cookie -> /auth/me -> logout -> re-login."""
    db = MockPlayerDB()
    app.dependency_overrides[get_db] = lambda: db
    try:
        claims = _make_claims(sub="sub-new-user", email="newuser@gmail.com", name="New User")
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=claims):
            res = client.post(
                "/api/auth/google",
                json={"credential": "valid.google.jwt", "deviceToken": "dev-new-1"},
            )
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        assert body["isNew"] is True
        assert "pendingToken" not in body
        player = body["player"]
        assert player["email"] == "newuser@gmail.com"
        assert player["role"] == "participant"
        assert player["googleId"] == "sub-new-user"

        # Session cookie and CSRF cookie issued immediately
        assert client.cookies.get("dariai_session")
        csrf = client.cookies.get("dariai_csrf")
        assert csrf

        # Authenticated /api/auth/me works
        me_res = client.get("/api/auth/me")
        assert me_res.status_code == 200
        assert me_res.json()["player"]["id"] == player["id"]

        # Logout revokes session token
        logout_res = client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf})
        assert logout_res.status_code == 200

        # Replaying old session cookie after logout must fail with 401
        old_session = res.cookies.get("dariai_session")
        client.cookies.set("dariai_session", old_session)
        assert client.get("/api/auth/me").status_code == 401

        # Logging in again issues a fresh session and returns existing profile (isNew=False)
        client.cookies.clear()
        relogin_claims = _make_claims(sub="sub-new-user", email="newuser@gmail.com", name="New User")
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=relogin_claims):
            re_res = client.post("/api/auth/google", json={"credential": "relogin.google.jwt"})
        assert re_res.status_code == 200
        re_body = re_res.json()
        assert re_body["isNew"] is False
        assert re_body["player"]["id"] == player["id"]
        assert client.get("/api/auth/me").status_code == 200
    finally:
        app.dependency_overrides.clear()


def test_google_workspace_hd_domain_allowed(client: TestClient):
    """Google Workspace account with matching verified 'hd' claim is accepted."""
    existing = Player(
        id="P77",
        name="Workspace User",
        email="member@dariai.tech",
        role="participant",
        google_id="sub-ws-1",
    )
    db = MockPlayerDB([existing])
    app.dependency_overrides[get_db] = lambda: db
    try:
        claims = _make_claims(sub="sub-ws-1", email="member@dariai.tech", hd="dariai.tech")
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=claims):
            res = client.post("/api/auth/google", json={"credential": "ws.jwt"})
        assert res.status_code == 200
        assert res.json()["isNew"] is False
        assert res.json()["player"]["id"] == "P77"
    finally:
        app.dependency_overrides.clear()


def test_third_party_domain_blocked_when_no_email_provider(client: TestClient):
    """Non-Gmail domain without Google Workspace 'hd' claim is blocked under Option B."""
    db = MockPlayerDB()
    app.dependency_overrides[get_db] = lambda: db
    try:
        claims = _make_claims(sub="sub-yahoo", email="someone@yahoo.com")
        claims.pop("hd", None)
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=claims):
            res = client.post("/api/auth/google", json={"credential": "yahoo.jwt"})
        assert res.status_code == 403
        assert "email verification provider" in res.json()["detail"].lower()
    finally:
        app.dependency_overrides.clear()


def test_missing_forged_expired_wrong_aud_issuer_unverified_tokens_rejected(client: TestClient):
    """Reject missing, forged, expired, wrong-audience, wrong-issuer, and unverified-email tokens."""
    db = MockPlayerDB()
    app.dependency_overrides[get_db] = lambda: db
    try:
        # 1. Missing token
        assert client.post("/api/auth/google", json={"credential": ""}).status_code == 401
        assert client.post("/api/auth/google", json={"email": "hacker@gmail.com"}).status_code == 422

        # 2. Forged / invalid signature
        with patch("app.core.security.google_id_token.verify_oauth2_token", side_effect=ValueError("Invalid signature")):
            assert client.post("/api/auth/google", json={"credential": "forged.jwt"}).status_code == 401

        # 3. Expired token
        expired_claims = _make_claims(exp=int(time.time()) - 60)
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=expired_claims):
            assert client.post("/api/auth/google", json={"credential": "expired.jwt"}).status_code == 401

        # 4. Incorrect audience
        wrong_aud = _make_claims(aud="999999-wrong.apps.googleusercontent.com")
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=wrong_aud):
            assert client.post("/api/auth/google", json={"credential": "wrongaud.jwt"}).status_code == 401

        # 5. Untrusted issuer
        wrong_iss = _make_claims(iss="https://evil.example.com")
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=wrong_iss):
            assert client.post("/api/auth/google", json={"credential": "wrongiss.jwt"}).status_code == 401

        # 6. Unverified email claim
        unverified = _make_claims(email_verified=False)
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=unverified):
            assert client.post("/api/auth/google", json={"credential": "unverified.jwt"}).status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_no_auto_link_by_email_and_secure_link_preserves_admin_role(client: TestClient):
    """Existing unlinked account cannot be hijacked solely by matching email; requires verified founder link code."""
    legacy_founder = Player(
        id="P1835",
        name="Founder Legacy",
        email="founder@dariai.tech",
        role="admin",
        google_id=None,
    )
    bootstrap_admin = Player(
        id="P_ADMIN_ACTIVE",
        name="Bootstrap Admin",
        email="bootstrap.admin@dariai.tech",
        role="admin",
        google_id="sub-active-admin",
    )
    db = MockPlayerDB([legacy_founder, bootstrap_admin])
    app.dependency_overrides[get_db] = lambda: db
    try:
        # Attempt to log into unlinked founder via matching email without prior sub link -> 409 blocked
        legacy_claims = _make_claims(sub="100710738268802576074", email="founder@dariai.tech", hd="dariai.tech")
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=legacy_claims):
            blocked = client.post("/api/auth/google", json={"credential": "legacy.jwt"})
        assert blocked.status_code == 409
        assert legacy_founder.google_id is None

        # Authorized bootstrap admin issues one-time link code for legacy_founder
        settings = get_settings()
        with patch.object(settings, "AUTHORIZED_FOUNDER_EMAIL", "bootstrap.admin@dariai.tech"):
            admin_claims = _make_claims(sub="sub-active-admin", email="bootstrap.admin@dariai.tech", hd="dariai.tech")
            with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=admin_claims):
                assert client.post("/api/auth/google", json={"credential": "admin.jwt"}).status_code == 200
            csrf = client.cookies.get("dariai_csrf")
            code_res = client.post(
                "/api/auth/link-code",
                json={"player_id": "P1835"},
                headers={"X-CSRF-Token": csrf},
            )
            assert code_res.status_code == 200
            link_code = code_res.json()["link_code"]

        # Link using verified Google token + one-time code -> binds sub & preserves founder admin role
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=legacy_claims):
            link_res = client.post(
                "/api/auth/link-google",
                json={"credential": "legacy.jwt", "link_code": link_code},
            )
        assert link_res.status_code == 200
        assert link_res.json()["player"]["id"] == "P1835"
        assert link_res.json()["player"]["role"] == "admin"
        assert link_res.json()["player"]["isFounderAdmin"] is True
        assert legacy_founder.google_id == "100710738268802576074"

        # Single-use code cannot be replayed
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=legacy_claims):
            assert client.post(
                "/api/auth/link-google",
                json={"credential": "legacy.jwt", "link_code": link_code},
            ).status_code == 409  # sub already linked
    finally:
        app.dependency_overrides.clear()


def test_account_impersonation_different_sub_rejected(client: TestClient):
    """Different Google sub claiming an already-linked email is rejected with 409."""
    victim = Player(
        id="P_VICTIM",
        name="Victim",
        email="victim@gmail.com",
        role="admin",
        google_id="sub-victim-real",
    )
    db = MockPlayerDB([victim])
    app.dependency_overrides[get_db] = lambda: db
    try:
        attacker_claims = _make_claims(sub="sub-attacker", email="victim@gmail.com")
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=attacker_claims):
            res = client.post("/api/auth/google", json={"credential": "attacker.jwt"})
        assert res.status_code == 409
    finally:
        app.dependency_overrides.clear()


def test_csrf_and_expired_session_and_removed_bypasses(client: TestClient):
    """Verify CSRF enforcement, expired backend session rejection, and removal of insecure endpoints."""
    admin = Player(id="P9", name="Admin", email="admin@gmail.com", role="admin", google_id="sub-admin")
    db = MockPlayerDB([admin])
    app.dependency_overrides[get_db] = lambda: db
    try:
        # 1. Removed bypass/demo endpoints must not work
        assert client.post("/api/auth/login", json={"email": "admin@gmail.com"}).status_code in (404, 405)
        assert client.post("/api/auth/check-email", json={"email": "admin@gmail.com"}).status_code in (404, 405)
        assert client.post("/api/auth/send-verification", json={"email": "admin@gmail.com"}).status_code in (404, 405)
        assert client.post("/api/auth/verify-code", json={"email": "admin@gmail.com", "code": "123456"}).status_code in (404, 405)
        assert client.post("/api/auth/google/config", json={"clientId": "evil"}).status_code in (404, 405)
        assert client.post("/api/players/login", json={"id": "P9"}).status_code in (404, 405)
        assert client.post("/api/players/resolve", json={"name": "Fake"}).status_code in (404, 405)
        assert client.post("/api/players/create", json={"name": "Fake"}).status_code in (404, 405)

        # 2. Protected GET endpoints reject unauthenticated requests
        assert client.get("/api/players").status_code == 401
        assert client.get("/api/key").status_code == 401
        assert client.get("/api/tournaments").status_code == 401
        assert client.get("/api/challenges").status_code == 401

        # 3. Valid login, then missing CSRF header on POST must return 403
        claims = _make_claims(sub="sub-admin", email="admin@gmail.com")
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=claims):
            assert client.post("/api/auth/google", json={"credential": "admin.jwt"}).status_code == 200
        assert client.post("/api/key", json={"api_key": "sk-123"}).status_code == 403
        assert client.post("/api/key", json={"api_key": "sk-123"}, headers={"X-CSRF-Token": "wrong"}).status_code == 403

        # 4. Expired session cookie returns 401
        settings = get_settings()
        expired_session = sign_payload(
            {
                "typ": "session",
                "pid": "P9",
                "sub": "sub-admin",
                "role": "admin",
                "jti": "expired-jti",
                "iat": int(time.time()) - 7200,
                "exp": int(time.time()) - 10,
            },
            settings.get_session_secret(),
        )
        client.cookies.set(settings.SESSION_COOKIE_NAME, expired_session)
        assert client.get("/api/auth/me").status_code == 401
    finally:
        app.dependency_overrides.clear()


def test_legacy_simulated_account_recovery_and_vault_verification_status(client: TestClient):
    """Legacy simulated google-* IDs never show verified; recovery preserves ID/role and enforces RBAC."""
    admin = Player(
        id="P8608",
        name="Founder Admin",
        email="founder@dariai.tech",
        role="admin",
        google_id="100710738268802576074",
    )
    participant = Player(
        id="P7650",
        name="Verified Participant",
        email="verified.user@gmail.com",
        role="participant",
        google_id="117367903890984919978",
    )
    legacy_sim = Player(
        id="P3971",
        name="Prithvii Ramesh",
        email="prithvii.ramesh@dariai.tech",
        role="participant",
        google_id="google-1850461449",
    )
    legacy_ws_cleared = Player(
        id="P7728",
        name="Workspace Legacy User",
        email="workspace.legacy@dariai.tech",
        role="participant",
        google_id=None,
    )
    gmail_unlinked = Player(
        id="P7727",
        name="Prithviiramesh1",
        email="prithviiramesh1@gmail.com",
        role="participant",
        google_id=None,
    )
    db = MockPlayerDB([admin, participant, legacy_sim, legacy_ws_cleared, gmail_unlinked])
    app.dependency_overrides[get_db] = lambda: db
    try:
        # 1a. Workspace legacy simulated and cleared accounts STILL reject auto-login with 409 recoveryRequired
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=_make_claims(sub="109998887776665554443", email="prithvii.ramesh@dariai.tech", hd="dariai.tech"),
        ):
            r_sim = client.post("/api/auth/google", json={"credential": "prithvii.jwt"})
        assert r_sim.status_code == 409
        assert r_sim.json().get("recoveryRequired") is True
        assert legacy_sim.google_id == "google-1850461449"

        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=_make_claims(sub="108887776665554443339", email="workspace.legacy@dariai.tech", hd="dariai.tech"),
        ):
            r_ws = client.post("/api/auth/google", json={"credential": "p7728.jwt"})
        assert r_ws.status_code == 409
        assert r_ws.json().get("recoveryRequired") is True
        assert legacy_ws_cleared.google_id is None

        # 1b. Consumer Gmail unlinked participant (P7727) auto-links cleanly under Option A
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=_make_claims(sub="108887776665554443332", email="prithviiramesh1@gmail.com"),
        ):
            r_gmail = client.post("/api/auth/google", json={"credential": "p7727.jwt"})
        assert r_gmail.status_code == 200
        assert r_gmail.json()["autoLinked"] is True
        assert r_gmail.json()["player"]["id"] == "P7727"
        assert gmail_unlinked.google_id == "108887776665554443332"
        client.cookies.clear()

        # 2. Unauthenticated user cannot issue recovery code
        assert client.post("/api/auth/link-code", json={"player_id": "P7728"}).status_code in (401, 403)

        # 3. Participant cannot issue recovery code
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=_make_claims(sub="117367903890984919978", email="verified.user@gmail.com"),
        ):
            assert client.post("/api/auth/google", json={"credential": "part.jwt"}).status_code == 200
        part_csrf = client.cookies.get("dariai_csrf")
        assert client.post(
            "/api/auth/link-code",
            json={"player_id": "P7728"},
            headers={"X-CSRF-Token": part_csrf},
        ).status_code == 403

        # 4. Admin inspects Vault users -> legacy simulated ID is never shown as googleVerified=True
        client.cookies.clear()
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=_make_claims(sub="100710738268802576074", email="founder@dariai.tech", hd="dariai.tech"),
        ):
            assert client.post("/api/auth/google", json={"credential": "admin.jwt"}).status_code == 200
        admin_csrf = client.cookies.get("dariai_csrf")

        users_res = client.get("/api/account/users")
        assert users_res.status_code == 200
        by_id = {u["id"]: u for u in users_res.json()["users"]}
        assert by_id["P8608"]["googleVerified"] is True
        assert by_id["P3971"]["googleVerified"] is False
        assert by_id["P3971"]["legacyUnverified"] is True
        assert by_id["P7728"]["googleVerified"] is False
        assert by_id["P7727"]["googleVerified"] is True

        # Cannot issue recovery code for already genuinely verified user
        assert client.post(
            "/api/auth/link-code",
            json={"player_id": "P7650"},
            headers={"X-CSRF-Token": admin_csrf},
        ).status_code == 409

        # Admin issues recovery code for cleared Workspace legacy account P7728
        code_res = client.post(
            "/api/auth/link-code",
            json={"player_id": "P7728"},
            headers={"X-CSRF-Token": admin_csrf},
        )
        assert code_res.status_code == 200
        code = code_res.json()["link_code"]
        assert len(db.settings) == 1
        stored_key = next(iter(db.settings.keys()))
        assert len(stored_key) <= 64
        assert code not in stored_key and code not in db.settings[stored_key].value

        # Complete recovery with genuine verified Google token -> binds real sub & preserves player ID & role
        client.cookies.clear()
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=_make_claims(sub="108887776665554443339", email="workspace.legacy@dariai.tech", hd="dariai.tech"),
        ):
            link_res = client.post(
                "/api/auth/link-google",
                json={"credential": "p7728.jwt", "link_code": code},
            )
        assert link_res.status_code == 200
        assert link_res.json()["player"]["id"] == "P7728"
        assert link_res.json()["player"]["role"] == "participant"
        assert legacy_ws_cleared.google_id == "108887776665554443339"
    finally:
        app.dependency_overrides.clear()


def test_recovery_code_rejects_expired_reused_wrong_email_and_existing_sub(client: TestClient):
    """Recovery must reject expired codes, reused codes, wrong Google emails, and duplicate Google subs."""
    import json
    from app.core.security import link_code_storage_key

    admin = Player(
        id="P_ADMIN",
        name="Founder Admin",
        email="founder@dariai.tech",
        role="admin",
        google_id="100710738268802576074",
    )
    target = Player(
        id="P3971",
        name="Prithvii Ramesh",
        email="prithvii.ramesh@dariai.tech",
        role="participant",
        google_id=None,
    )
    other_linked = Player(
        id="P_OTHER",
        name="Other User",
        email="other@gmail.com",
        role="participant",
        google_id="105554443332221110009",
    )
    expired_raw = "expired-secret-code"
    expired_setting = AppSetting(
        key=link_code_storage_key(expired_raw),
        value=json.dumps({
            "player_id": "P3971",
            "email": "prithvii.ramesh@dariai.tech",
            "issued_by": "P_ADMIN",
            "exp": int(time.time()) - 60,
        }),
        is_secret=True,
    )
    db = MockPlayerDB(
        [admin, target, other_linked],
        settings={expired_setting.key: expired_setting},
    )
    app.dependency_overrides[get_db] = lambda: db
    try:
        # 1. Expired code rejected
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=_make_claims(sub="109998887776665554443", email="prithvii.ramesh@dariai.tech", hd="dariai.tech"),
        ):
            r_exp = client.post("/api/auth/link-google", json={"credential": "ok.jwt", "link_code": expired_raw})
        assert r_exp.status_code == 403
        assert target.google_id is None

        # 2. Admin generates valid fresh code for P3971
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=_make_claims(sub="100710738268802576074", email="founder@dariai.tech", hd="dariai.tech"),
        ):
            assert client.post("/api/auth/google", json={"credential": "admin.jwt"}).status_code == 200
        csrf = client.cookies.get("dariai_csrf")
        fresh_code = client.post(
            "/api/auth/link-code",
            json={"player_id": "P3971"},
            headers={"X-CSRF-Token": csrf},
        ).json()["link_code"]

        client.cookies.clear()

        # 3. Wrong Google identity email rejected (attacker with valid Gmail cannot hijack P3971)
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=_make_claims(sub="101112223334445556667", email="attacker@gmail.com"),
        ):
            r_wrong_email = client.post("/api/auth/link-google", json={"credential": "atk.jwt", "link_code": fresh_code})
        assert r_wrong_email.status_code == 403
        assert target.google_id is None

        # 4. Already-linked sub rejected with 409
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=_make_claims(sub="105554443332221110009", email="prithvii.ramesh@dariai.tech", hd="dariai.tech"),
        ):
            r_dup_sub = client.post("/api/auth/link-google", json={"credential": "dup.jwt", "link_code": fresh_code})
        assert r_dup_sub.status_code == 409
        assert target.google_id is None

        # 5. Legitimate owner links once -> 200
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=_make_claims(sub="109998887776665554443", email="prithvii.ramesh@dariai.tech", hd="dariai.tech"),
        ):
            r_ok = client.post("/api/auth/link-google", json={"credential": "real.jwt", "link_code": fresh_code})
        assert r_ok.status_code == 200
        assert target.google_id == "109998887776665554443"

        # 6. Reused code rejected even if target somehow cleared or re-attempted
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=_make_claims(sub="109998887776665554443", email="prithvii.ramesh@dariai.tech", hd="dariai.tech"),
        ):
            r_reuse_same = client.post("/api/auth/link-google", json={"credential": "real.jwt", "link_code": fresh_code})
        assert r_reuse_same.status_code == 409

        target.google_id = None
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=_make_claims(sub="107776665554443332221", email="prithvii.ramesh@dariai.tech", hd="dariai.tech"),
        ):
            r_reuse_after_consume = client.post(
                "/api/auth/link-google",
                json={"credential": "otherreal.jwt", "link_code": fresh_code},
            )
        assert r_reuse_after_consume.status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_google_token_replay_rejected(client: TestClient):
    """Replaying a Google ID token with the same unique jti claim must be rejected with 401."""
    user = Player(
        id="P_REPLAY",
        name="Replay User",
        email="replay.user@gmail.com",
        role="participant",
        google_id="sub-replay-123",
    )
    db = MockPlayerDB([user])
    app.dependency_overrides[get_db] = lambda: db
    try:
        claims = _make_claims(
            sub="sub-replay-123",
            email="replay.user@gmail.com",
            jti="unique-google-jti-0001",
        )
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=claims):
            r1 = client.post("/api/auth/google", json={"credential": "google.jwt.once"})
            assert r1.status_code == 200

            # Replay exact same token (same sub + jti) -> blocked
            r2 = client.post("/api/auth/google", json={"credential": "google.jwt.once"})
            assert r2.status_code == 401
            assert "already been used" in r2.json()["detail"].lower()

        # Fresh token with new jti succeeds
        fresh_claims = _make_claims(
            sub="sub-replay-123",
            email="replay.user@gmail.com",
            jti="unique-google-jti-0002",
        )
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=fresh_claims):
            r3 = client.post("/api/auth/google", json={"credential": "google.jwt.fresh"})
            assert r3.status_code == 200
    finally:
        app.dependency_overrides.clear()


def _get_local_pg_sessionmaker():
    """Construct a SQLAlchemy sessionmaker pointing at the local dev PostgreSQL from .env."""
    from pathlib import Path
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from app.core.config import Settings

    env_path = Path(".env")
    vals = {}
    if env_path.exists():
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            vals[k.strip()] = v.strip().strip('"').strip("'")

    pg_settings = Settings(
        APP_ENV="development",
        DATABASE_URL=vals.get("DATABASE_URL") or None,
        DB_HOST=vals.get("DB_HOST", "127.0.0.1"),
        DB_PORT=int(vals.get("DB_PORT", "5433")),
        DB_NAME=vals.get("DB_NAME", "postgres"),
        DB_USER=vals.get("DB_USER", "postgres"),
        DB_PASSWORD=vals.get("DB_PASSWORD", ""),
    )
    pg_engine = create_engine(pg_settings.sqlalchemy_database_uri, pool_pre_ping=True)
    with pg_engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    return pg_engine, sessionmaker(autocommit=False, autoflush=False, bind=pg_engine, expire_on_commit=False)


def test_real_postgres_persistent_session_revocation_across_restarts(client: TestClient):
    """Real PostgreSQL test: logout persists revocation across in-memory cache clears (restarts/ECS tasks)."""
    import uuid
    from app.core import security
    from app.models.security_state import RevokedSession

    try:
        pg_engine, LocalSession = _get_local_pg_sessionmaker()
    except Exception as exc:
        import pytest
        pytest.skip(f"Local PostgreSQL unavailable for integration test: {exc}")

    pid = f"PTEST_{uuid.uuid4().hex[:8].upper()}"
    sub = f"sub-pg-{uuid.uuid4().hex[:12]}"
    email = f"{pid.lower()}@gmail.com"
    google_jti = f"g-jti-{uuid.uuid4().hex}"
    jti_captured = None

    def _override_db():
        db = LocalSession()
        try:
            yield db
        finally:
            db.close()

    seed_db = LocalSession()
    try:
        seed_db.add(Player(id=pid, name="PG Test User", email=email, role="participant", google_id=sub))
        seed_db.commit()

        app.dependency_overrides[get_db] = _override_db
        claims = _make_claims(sub=sub, email=email, jti=google_jti)
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=claims):
            res_login = client.post("/api/auth/google", json={"credential": "pg.jwt"})
        assert res_login.status_code == 200

        session_cookie = client.cookies.get("dariai_session")
        csrf = client.cookies.get("dariai_csrf")
        assert client.get("/api/auth/me").status_code == 200

        payload = security.verify_signed_payload(
            session_cookie,
            get_settings().get_session_secret(),
            expected_type="session",
        )
        jti_captured = payload["jti"]

        # Logout persists jti in PostgreSQL revoked_sessions
        assert client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 200

        # Simulate server restart / different ECS container by clearing in-memory dicts & replaying cookie
        security._revoked_jtis.clear()
        client.cookies.set("dariai_session", session_cookie)
        res_after = client.get("/api/auth/me")
        assert res_after.status_code == 401
        assert "logged out" in res_after.json()["detail"].lower()
    finally:
        app.dependency_overrides.clear()
        cleanup_db = LocalSession()
        try:
            import hashlib
            from app.models.security_state import UsedGoogleToken
            u = cleanup_db.get(Player, pid)
            if u:
                cleanup_db.delete(u)
            if jti_captured:
                r = cleanup_db.get(RevokedSession, jti_captured)
                if r:
                    cleanup_db.delete(r)
            tok_hash = hashlib.sha256(f"{sub}:{google_jti}".encode("utf-8")).hexdigest()
            ug = cleanup_db.get(UsedGoogleToken, tok_hash)
            if ug:
                cleanup_db.delete(ug)
            cleanup_db.commit()
        finally:
            cleanup_db.close()
        seed_db.close()
        pg_engine.dispose()


def test_real_postgres_concurrent_recovery_code_consumption():
    """Real PostgreSQL concurrency test: 5 simultaneous threads with 1 recovery code yield strictly 1 success."""
    import threading
    import uuid
    from concurrent.futures import ThreadPoolExecutor
    from app.core.security import link_code_storage_key
    from app.services.auth_service import consume_google_link_code, create_google_link_code

    try:
        pg_engine, LocalSession = _get_local_pg_sessionmaker()
    except Exception as exc:
        import pytest
        pytest.skip(f"Local PostgreSQL unavailable for integration test: {exc}")

    admin_pid = f"PTEST_A_{uuid.uuid4().hex[:6].upper()}"
    target_pid = f"PTEST_T_{uuid.uuid4().hex[:6].upper()}"
    target_email = f"{target_pid.lower()}@gmail.com"
    real_sub = f"999{uuid.uuid4().int % (10**18):018d}"
    raw_code = None

    setup_db = LocalSession()
    try:
        assert setup_db.bind.dialect.name == "postgresql"
        admin = Player(
            id=admin_pid,
            name="PG Admin",
            email=f"{admin_pid.lower()}@gmail.com",
            role="admin",
            google_id=f"888{uuid.uuid4().int % (10**18):018d}",
        )
        target = Player(
            id=target_pid,
            name="PG Recovery Target",
            email=target_email,
            role="participant",
            google_id=None,
        )
        setup_db.add_all([admin, target])
        setup_db.commit()
        with patch.object(get_settings(), "AUTHORIZED_FOUNDER_EMAIL", admin.email):
            raw_code = create_google_link_code(setup_db, target_player=target, created_by_admin=admin)
    finally:
        setup_db.close()

    try:
        workers = 5
        barrier = threading.Barrier(workers)

        def _worker():
            worker_db = LocalSession()
            try:
                barrier.wait(timeout=10)
                linked = consume_google_link_code(
                    db=worker_db,
                    raw_code=raw_code,
                    verified_email=target_email,
                    verified_sub=real_sub,
                )
                return linked.id if linked else None
            finally:
                worker_db.close()

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(lambda _: _worker(), range(workers)))

        successes = [r for r in results if r is not None]
        assert len(successes) == 1
        assert successes[0] == target_pid
        assert results.count(None) == workers - 1

        verify_db = LocalSession()
        try:
            refreshed = verify_db.get(Player, target_pid)
            assert refreshed.google_id == real_sub
            assert verify_db.get(AppSetting, link_code_storage_key(raw_code)) is None
        finally:
            verify_db.close()
    finally:
        cleanup_db = LocalSession()
        try:
            for k_pid in (target_pid, admin_pid):
                p = cleanup_db.get(Player, k_pid)
                if p:
                    cleanup_db.delete(p)
            if raw_code:
                s = cleanup_db.get(AppSetting, link_code_storage_key(raw_code))
                if s:
                    cleanup_db.delete(s)
            cleanup_db.commit()
        finally:
            cleanup_db.close()
        pg_engine.dispose()


def test_v6_duplicate_registration_different_device_and_race_guard(client: TestClient):
    """V6 ensures zero duplicate profiles across repeat logins, different devices, and concurrent race creation."""
    from sqlalchemy.exc import IntegrityError
    from app.models.game_stat import PlayerGameStat

    db = MockPlayerDB()
    app.dependency_overrides[get_db] = lambda: db
    try:
        # 1. First Google login creates exactly one participant profile
        claims_first = _make_claims(sub="sub-v6-dup", email="v6player@gmail.com", name="V6 Player")
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=claims_first):
            r1 = client.post(
                "/api/auth/google",
                json={"credential": "v6.1.jwt", "deviceToken": "laptop-device-1"},
            )
        assert r1.status_code == 200
        p1 = r1.json()["player"]
        assert r1.json()["isNew"] is True
        assert len(db.players) == 1

        # Simulate accumulated solo game stats on that player
        created_player = next(p for p in db.players if p.id == p1["id"])
        created_player.game_stats.append(
            PlayerGameStat(player_id=p1["id"], game="prompt-mirror", level=1, rounds_played=5, high_score=92)
        )

        # 2. Second Google login from same browser returns existing account cleanly
        claims_second = _make_claims(sub="sub-v6-dup", email="v6player@gmail.com", name="V6 Player")
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=claims_second):
            r2 = client.post("/api/auth/google", json={"credential": "v6.2.jwt"})
        assert r2.status_code == 200
        assert r2.json()["isNew"] is False
        assert r2.json()["player"]["id"] == p1["id"]
        assert r2.json()["player"]["games"]["prompt-mirror"]["solo"]["bestScore"] == 92
        assert len(db.players) == 1

        # 3. Login from a completely different device (fresh TestClient, empty cookies, new deviceToken)
        with TestClient(app) as other_device:
            claims_other = _make_claims(sub="sub-v6-dup", email="v6player@gmail.com", name="V6 Player")
            with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=claims_other):
                r3 = other_device.post(
                    "/api/auth/google",
                    json={"credential": "v6.3.jwt", "deviceToken": "phone-device-2"},
                )
            assert r3.status_code == 200
            assert r3.json()["isNew"] is False
            assert r3.json()["player"]["id"] == p1["id"]
            assert r3.json()["player"]["games"]["prompt-mirror"]["solo"]["played"] == 5
            assert other_device.get("/api/auth/me").status_code == 200
            assert len(db.players) == 1

        # 4. Concurrent registration race guard: IntegrityError during creation falls back to sub lookup
        client.cookies.clear()
        winning_player = Player(
            id="P9991",
            name="Race Winner",
            email="racewinner@gmail.com",
            role="participant",
            google_id="sub-v6-race",
        )

        def _simulate_race_create(*args, **kwargs):
            db.players.append(winning_player)
            raise IntegrityError("INSERT INTO players", {}, Exception("duplicate key"))

        claims_race = _make_claims(sub="sub-v6-race", email="racewinner@gmail.com", name="Race Winner")
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=claims_race), patch(
            "app.api.routes.auth.create_verified_google_player",
            side_effect=_simulate_race_create,
        ):
            r_race = client.post("/api/auth/google", json={"credential": "v6.race.jwt"})
        assert r_race.status_code == 200
        assert r_race.json()["isNew"] is False
        assert r_race.json()["player"]["id"] == "P9991"
        assert client.get("/api/auth/me").status_code == 200
    finally:
        app.dependency_overrides.clear()


def test_v6_legacy_one_time_recovery_and_privileged_takeover_block(client: TestClient):
    """Legacy/privileged unlinked accounts block email takeover; once recovered, returning logins need no code."""
    from app.models.game_stat import PlayerGameStat

    admin = Player(
        id="P8608",
        name="Founder Admin",
        email="founder@dariai.tech",
        role="admin",
        google_id="100710738268802576074",
    )
    legacy_admin = Player(
        id="P1835",
        name="Privileged Legacy",
        email="privileged.legacy@dariai.tech",
        role="admin",
        google_id="google-1900001835",
        game_stats=[PlayerGameStat(player_id="P1835", game="prompt-mirror", level=1, rounds_played=12, high_score=98)],
    )
    legacy_participant = Player(
        id="P3971",
        name="Legacy Participant",
        email="legacy.player@dariai.tech",
        role="participant",
        google_id=None,
        game_stats=[PlayerGameStat(player_id="P3971", game="prompt-mirror", level=1, rounds_played=4, high_score=85)],
    )
    db = MockPlayerDB([admin, legacy_admin, legacy_participant])
    app.dependency_overrides[get_db] = lambda: db
    try:
        # 1. Privileged legacy account refuses email-only auto-login and flags isPrivileged=True
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=_make_claims(sub="111222333444555666777", email="privileged.legacy@dariai.tech", hd="dariai.tech"),
        ):
            r_priv = client.post("/api/auth/google", json={"credential": "founder.attempt.jwt"})
        assert r_priv.status_code == 409
        priv_body = r_priv.json()
        assert priv_body["recoveryRequired"] is True
        assert priv_body["legacyAccount"] is True
        assert priv_body["isPrivileged"] is True
        assert legacy_admin.google_id == "google-1900001835"

        # 2. Unlinked participant also requires one-time recovery code (isPrivileged=False)
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=_make_claims(sub="999888777666555444333", email="legacy.player@dariai.tech", hd="dariai.tech"),
        ):
            r_part = client.post("/api/auth/google", json={"credential": "legacy.part.attempt.jwt"})
        assert r_part.status_code == 409
        part_body = r_part.json()
        assert part_body["recoveryRequired"] is True
        assert part_body["isPrivileged"] is False

        # 3. Verified founder admin issues one-time recovery code for P3971
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=_make_claims(sub="100710738268802576074", email="founder@dariai.tech", hd="dariai.tech"),
        ):
            assert client.post("/api/auth/google", json={"credential": "admin.login.jwt"}).status_code == 200
        admin_csrf = client.cookies.get("dariai_csrf")
        code_res = client.post(
            "/api/auth/link-code",
            json={"player_id": "P3971"},
            headers={"X-CSRF-Token": admin_csrf},
        )
        assert code_res.status_code == 200
        one_time_code = code_res.json()["link_code"]

        # 4. Complete recovery for P3971 -> preserves Player ID, stats, and role
        client.cookies.clear()
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=_make_claims(sub="999888777666555444333", email="legacy.player@dariai.tech", hd="dariai.tech"),
        ):
            link_res = client.post(
                "/api/auth/link-google",
                json={"credential": "legacy.part.link.jwt", "link_code": one_time_code},
            )
        assert link_res.status_code == 200
        assert link_res.json()["player"]["id"] == "P3971"
        assert link_res.json()["player"]["games"]["prompt-mirror"]["solo"]["bestScore"] == 85
        assert legacy_participant.google_id == "999888777666555444333"

        # 5. Returning user after linking NEVER gets prompted for a recovery code again (even on a new device)
        with TestClient(app) as fresh_client:
            with patch(
                "app.core.security.google_id_token.verify_oauth2_token",
                return_value=_make_claims(sub="999888777666555444333", email="legacy.player@dariai.tech", hd="dariai.tech"),
            ):
                direct_res = fresh_client.post(
                    "/api/auth/google",
                    json={"credential": "legacy.part.return.jwt", "deviceToken": "tablet-9"},
                )
            assert direct_res.status_code == 200
            assert direct_res.json()["isNew"] is False
            assert direct_res.json()["player"]["id"] == "P3971"
            assert direct_res.json()["player"]["games"]["prompt-mirror"]["solo"]["played"] == 4
            assert fresh_client.get("/challenges.html").status_code == 403

        # 6. UI cleanup check: no Google onboarding modal in index.html; Vault accessible only to verified founder admin
        index_html = client.get("/")
        assert index_html.status_code == 200
        assert "modal-google-onboarding" not in index_html.text

        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=_make_claims(sub="100710738268802576074", email="founder@dariai.tech", hd="dariai.tech"),
        ):
            assert client.post("/api/auth/google", json={"credential": "admin.vault.jwt"}).status_code == 200
        vault_html = client.get("/challenges.html")
        assert vault_html.status_code == 200
        assert "admin-user-filter" in vault_html.text
    finally:
        app.dependency_overrides.clear()


def test_v7_option_a_gmail_auto_link_preserves_profile_and_blocks_high_risk(client: TestClient, caplog):
    """Option A auto-links active low-risk Gmail participants while blocking privileged/Workspace/keyed accounts."""
    import logging
    from app.models.game_stat import PlayerGameStat

    unlinked_gmail = Player(
        id="P5101",
        name="LegacyGamer99",
        email="legacygamer99@gmail.com",
        role="participant",
        google_id=None,
        game_stats=[PlayerGameStat(player_id="P5101", game="prompt-mirror", level=1, rounds_played=7, high_score=94)],
    )
    legacy_googlemail = Player(
        id="P5102",
        name="OldGoogleMailPlayer",
        email="oldplayer@googlemail.com",
        role="participant",
        google_id="google-1234567890",
        game_stats=[PlayerGameStat(player_id="P5102", game="prompt-mirror", level=2, rounds_played=3, high_score=88)],
    )
    unlinked_admin_gmail = Player(
        id="P5103",
        name="AdminGmail",
        email="admingmail@gmail.com",
        role="admin",
        google_id=None,
    )
    keyed_participant = Player(
        id="P5104",
        name="KeyedParticipant",
        email="keyholder@gmail.com",
        role="participant",
        google_id=None,
        openai_api_key="sk-legacy-hidden-key",
    )
    demoted_history_user = Player(
        id="P5105",
        name="ExAdminParticipant",
        email="exadmin@gmail.com",
        role="participant",
        google_id=None,
    )
    workspace_participant = Player(
        id="P5106",
        name="WorkspaceParticipant",
        email="student@university.edu",
        role="participant",
        google_id=None,
    )
    disabled_gmail = Player(
        id="P5107",
        name="DisabledGmail",
        email="disableduser@gmail.com",
        role="participant",
        google_id=None,
        is_active=False,
    )
    hist_setting = AppSetting(
        key="old_admin_setting",
        value="1",
        updated_by_player_id="P5105",
    )
    db = MockPlayerDB(
        [
            unlinked_gmail,
            legacy_googlemail,
            unlinked_admin_gmail,
            keyed_participant,
            demoted_history_user,
            workspace_participant,
            disabled_gmail,
        ],
        settings={hist_setting.key: hist_setting},
    )
    app.dependency_overrides[get_db] = lambda: db
    caplog.set_level(logging.INFO, logger="dariai_picture_mirror.auth.audit")
    try:
        # 1. Eligible unlinked Gmail participant auto-links, preserves Player ID/username/scores/role
        c1 = _make_claims(
            sub="100111222333444555661",
            email="legacygamer99@gmail.com",
            name="NewGoogleDisplayName",
            jti="v7-jti-1",
        )
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=c1):
            r1 = client.post("/api/auth/google", json={"credential": "g1.jwt", "deviceToken": "dev-1"})
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["ok"] is True
        assert b1["isNew"] is False
        assert b1["autoLinked"] is True
        assert b1["player"]["id"] == "P5101"
        assert b1["player"]["name"] == "LegacyGamer99"
        assert b1["player"]["role"] == "participant"
        assert b1["player"]["googleVerified"] is True
        assert b1["player"]["games"]["prompt-mirror"]["solo"]["bestScore"] == 94
        assert unlinked_gmail.google_id == "100111222333444555661"
        assert "AUTO_LINKED_PARTICIPANT player_id=P5101 prev_state=unlinked" in caplog.text
        assert "sk-legacy-hidden-key" not in caplog.text
        assert "100111222333444555661" not in caplog.text

        # Token replay on the auto-link credential is rejected (401)
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=c1):
            assert client.post("/api/auth/google", json={"credential": "g1.jwt"}).status_code == 401

        # Different Google sub cannot overwrite the newly verified sub
        client.cookies.clear()
        c1_hijack = _make_claims(sub="999999999999999999999", email="legacygamer99@gmail.com")
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=c1_hijack):
            assert client.post("/api/auth/google", json={"credential": "hijack.jwt"}).status_code == 409
        assert unlinked_gmail.google_id == "100111222333444555661"

        # 2. Eligible legacy simulated @googlemail.com participant auto-links and subsequently logs in directly via sub
        c2 = _make_claims(sub="100111222333444555662", email="oldplayer@googlemail.com", jti="v7-jti-2")
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=c2):
            r2 = client.post("/api/auth/google", json={"credential": "g2.jwt"})
        assert r2.status_code == 200
        assert r2.json()["autoLinked"] is True
        assert r2.json()["player"]["id"] == "P5102"
        assert legacy_googlemail.google_id == "100111222333444555662"
        assert "AUTO_LINKED_PARTICIPANT player_id=P5102 prev_state=legacy_simulated" in caplog.text

        client.cookies.clear()
        c2_return = _make_claims(sub="100111222333444555662", email="oldplayer@googlemail.com", jti="v7-jti-2b")
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=c2_return):
            r2_ret = client.post("/api/auth/google", json={"credential": "g2b.jwt"})
        assert r2_ret.status_code == 200
        assert r2_ret.json()["isNew"] is False
        assert r2_ret.json()["player"]["id"] == "P5102"
        assert r2_ret.json()["player"]["games"]["prompt-mirror"]["solo"]["bestScore"] == 88

        # 3. High-risk / uncertain ownership accounts MUST NOT auto-link
        blocked_cases = [
            (unlinked_admin_gmail, _make_claims(sub="100111222333444555663", email="admingmail@gmail.com"), "privileged_role"),
            (keyed_participant, _make_claims(sub="100111222333444555664", email="keyholder@gmail.com"), "holds_api_key"),
            (demoted_history_user, _make_claims(sub="100111222333444555665", email="exadmin@gmail.com"), "admin_history"),
            (workspace_participant, _make_claims(sub="100111222333444555666", email="student@university.edu", hd="university.edu"), "non_consumer_gmail_domain"),
        ]
        for player_obj, claims_obj, expected_reason in blocked_cases:
            client.cookies.clear()
            with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=claims_obj):
                resp = client.post("/api/auth/google", json={"credential": f"{player_obj.id}.jwt"})
            assert resp.status_code == 409, f"Expected 409 for {player_obj.id}, got {resp.status_code}"
            body = resp.json()
            assert body["recoveryRequired"] is True
            assert body["recoveryReason"] == expected_reason
            assert player_obj.google_id is None

        # 4. Disabled Gmail account is rejected with 403 and never linked
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value=_make_claims(sub="100111222333444555667", email="disableduser@gmail.com"),
        ):
            r_dis = client.post("/api/auth/google", json={"credential": "dis.jwt"})
        assert r_dis.status_code == 403
        assert disabled_gmail.google_id is None
    finally:
        app.dependency_overrides.clear()


def test_real_postgres_v7_concurrent_auto_link_and_conflict_safety():
    """Real PostgreSQL concurrency test: simultaneous logins link once safely and block conflicting subs."""
    import uuid
    from concurrent.futures import ThreadPoolExecutor
    from app.models.game_stat import PlayerGameStat
    from app.services.auth_service import auto_link_verified_gmail_participant

    try:
        pg_engine, LocalSession = _get_local_pg_sessionmaker()
    except Exception as exc:
        import pytest
        pytest.skip(f"Local PostgreSQL unavailable for integration test: {exc}")

    pid = f"PTEST_V7_{uuid.uuid4().hex[:6].upper()}"
    email = f"{pid.lower()}@gmail.com"
    owner_sub = f"777{uuid.uuid4().int % (10**18):018d}"
    other_sub = f"666{uuid.uuid4().int % (10**18):018d}"

    setup_db = LocalSession()
    try:
        assert setup_db.bind.dialect.name == "postgresql"
        target = Player(
            id=pid,
            name="PG Concurrent Gmail User",
            email=email,
            role="participant",
            google_id="google-99887766",
            game_stats=[PlayerGameStat(player_id=pid, game="prompt-mirror", level=1, rounds_played=6, high_score=95)],
        )
        setup_db.add(target)
        setup_db.commit()
    finally:
        setup_db.close()

    try:
        claims_owner = {
            "sub": owner_sub,
            "email": email,
            "email_verified": True,
            "picture": "https://example.com/p.png",
        }
        workers = 4

        def _worker_same_user(_):
            wdb = LocalSession()
            try:
                st, pl, _reason = auto_link_verified_gmail_participant(
                    db=wdb,
                    player_id=pid,
                    sub=owner_sub,
                    idinfo=claims_owner,
                    device_token="pg-concurrent-dev",
                )
                return st, (pl.id if pl else None)
            finally:
                wdb.close()

        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(_worker_same_user, range(workers)))

        statuses = [s for s, _ in outcomes]
        assert statuses.count("linked") == 1
        assert statuses.count("already_linked_same_sub") == workers - 1
        assert all(resolved_id == pid for _, resolved_id in outcomes)

        # Conflicting different sub cannot overwrite the bound sub
        conflict_db = LocalSession()
        try:
            st_conflict, pl_conflict, reason_conflict = auto_link_verified_gmail_participant(
                db=conflict_db,
                player_id=pid,
                sub=other_sub,
                idinfo={"sub": other_sub, "email": email, "email_verified": True},
            )
            assert st_conflict == "conflict_different_sub"
            assert pl_conflict is None
            assert reason_conflict == "already_verified_sub"
        finally:
            conflict_db.close()

        # Verify Player ID, name, role, google_id, and stats remained preserved
        verify_db = LocalSession()
        try:
            refreshed = verify_db.get(Player, pid)
            assert refreshed is not None
            assert refreshed.name == "PG Concurrent Gmail User"
            assert refreshed.role == "participant"
            assert refreshed.google_id == owner_sub
            assert refreshed.game_stats[0].high_score == 95
            assert refreshed.game_stats[0].rounds_played == 6
        finally:
            verify_db.close()
    finally:
        cleanup_db = LocalSession()
        try:
            p = cleanup_db.get(Player, pid)
            if p:
                cleanup_db.delete(p)
            cleanup_db.commit()
        finally:
            cleanup_db.close()
        pg_engine.dispose()


def test_v7_ambiguous_case_variant_email_blocks_auto_link(client: TestClient):
    """If case-variant duplicate emails exist (Alice@gmail.com & alice@gmail.com), block auto-link cleanly."""
    p1 = Player(id="P_CASE1", name="Case One", email="CaseUser@gmail.com", role="participant", google_id=None)
    p2 = Player(id="P_CASE2", name="Case Two", email="caseuser@gmail.com", role="participant", google_id=None)
    db = MockPlayerDB([p1, p2])
    app.dependency_overrides[get_db] = lambda: db
    try:
        claims = _make_claims(sub="100111222333444555699", email="caseuser@gmail.com")
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=claims):
            res = client.post("/api/auth/google", json={"credential": "case.jwt"})
        assert res.status_code == 409
        assert res.json()["recoveryRequired"] is True
        assert res.json()["recoveryReason"] == "ambiguous_email_match"
        assert p1.google_id is None and p2.google_id is None
    finally:
        app.dependency_overrides.clear()


def test_real_postgres_v7_affected_gmail_participant_fixture_end_to_end(client: TestClient):
    """Isolated local PG fixture matching production unlinked Gmail participant -> direct login + atomic JTI."""
    import hashlib
    import uuid
    from app.models.game_stat import PlayerGameStat
    from app.models.security_state import UsedGoogleToken

    try:
        pg_engine, LocalSession = _get_local_pg_sessionmaker()
    except Exception as exc:
        import pytest
        pytest.skip(f"Local PostgreSQL unavailable for integration test: {exc}")

    pid = f"P_FX_{uuid.uuid4().hex[:6].upper()}"
    email = f"affected.{uuid.uuid4().hex[:8]}@gmail.com"
    real_sub = f"104{uuid.uuid4().int % (10**18):018d}"
    jti_first = f"fx-jti-1-{uuid.uuid4().hex[:8]}"
    jti_second = f"fx-jti-2-{uuid.uuid4().hex[:8]}"

    seed_db = LocalSession()
    try:
        fixture_player = Player(
            id=pid,
            name="Affected Gmail Participant",
            email=email,
            role="participant",
            google_id=None,
            game_stats=[PlayerGameStat(player_id=pid, game="prompt-mirror", level=1, rounds_played=9, high_score=97)],
        )
        seed_db.add(fixture_player)
        seed_db.commit()
    finally:
        seed_db.close()

    def _pg_db():
        s = LocalSession()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _pg_db
    try:
        # 1. Previously affected unlinked Gmail participant logs in without recovery code
        c1 = _make_claims(sub=real_sub, email=email, name="Google Name Ignored", jti=jti_first)
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=c1):
            r1 = client.post("/api/auth/google", json={"credential": "fx.1.jwt", "deviceToken": "fx-dev-1"})
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["ok"] is True
        assert b1["isNew"] is False
        assert b1["autoLinked"] is True
        assert b1["player"]["id"] == pid
        assert b1["player"]["name"] == "Affected Gmail Participant"
        assert b1["player"]["role"] == "participant"
        assert b1["player"]["games"]["prompt-mirror"]["solo"]["bestScore"] == 97
        assert client.get("/api/players/me").status_code == 200

        # 2. Replay of the same Google credential JTI fails (committed atomically with google_id)
        client.cookies.clear()
        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=c1):
            assert client.post("/api/auth/google", json={"credential": "fx.1.jwt"}).status_code == 401

        # 3. Returning login on a new device succeeds directly by sub without recovery or autoLinked
        with TestClient(app) as client2:
            c2 = _make_claims(sub=real_sub, email=email, jti=jti_second)
            with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=c2):
                r2 = client2.post("/api/auth/google", json={"credential": "fx.2.jwt", "deviceToken": "fx-dev-2"})
            assert r2.status_code == 200
            b2 = r2.json()
            assert b2["isNew"] is False
            assert b2.get("autoLinked") is not True
            assert b2["player"]["id"] == pid
            assert b2["player"]["games"]["prompt-mirror"]["solo"]["played"] == 9
    finally:
        app.dependency_overrides.clear()
        cleanup_db = LocalSession()
        try:
            p = cleanup_db.get(Player, pid)
            if p:
                cleanup_db.delete(p)
            for j in (jti_first, jti_second):
                th = hashlib.sha256(f"{real_sub}:{j}".encode("utf-8")).hexdigest()
                ug = cleanup_db.get(UsedGoogleToken, th)
                if ug:
                    cleanup_db.delete(ug)
            cleanup_db.commit()
        finally:
            cleanup_db.close()
        pg_engine.dispose()


def test_v9_demoted_legacy_gmail_admins_blocked_from_option_a_auto_link(client: TestClient):
    """Demoted legacy admins (e.g. P1471, P9030) recorded in admin_history must NEVER auto-link via Gmail Option A."""
    import json

    demoted_gmail_1 = Player(
        id="P1471",
        name="Nitharshana",
        email="nitharshana@gmail.com",
        role="participant",
        google_id="google-1471000001",
    )
    demoted_gmail_2 = Player(
        id="P9030",
        name="Sindhiyaus",
        email="sindhiyaus@gmail.com",
        role="participant",
        google_id="google-9030000002",
    )
    hist_marker_1 = AppSetting(key="admin_history_P1471", value="demoted_from_admin", is_secret=False)
    demoted_list = AppSetting(key="demoted_admin_player_ids", value=json.dumps(["P9030"]), is_secret=False)
    db = MockPlayerDB(
        [demoted_gmail_1, demoted_gmail_2],
        settings={hist_marker_1.key: hist_marker_1, demoted_list.key: demoted_list},
    )
    app.dependency_overrides[get_db] = lambda: db
    try:
        for pid, email, old_sub, new_sub in [
            ("P1471", "nitharshana@gmail.com", "google-1471000001", "105111222333444555111"),
            ("P9030", "sindhiyaus@gmail.com", "google-9030000002", "105111222333444555222"),
        ]:
            claims = _make_claims(sub=new_sub, email=email)
            with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=claims):
                res = client.post("/api/auth/google", json={"credential": f"{pid}.jwt"})
            assert res.status_code == 409
            body = res.json()
            assert body["recoveryRequired"] is True
            assert body["recoveryReason"] == "admin_history"
            target = db.get(Player, pid)
            assert target.google_id == old_sub
    finally:
        app.dependency_overrides.clear()
