"""Unit tests for Player Roles and Authenticated Admin Security."""

from unittest.mock import patch
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import get_db
from app.main import app
from app.models.app_setting import AppSetting
from app.models.player import Player
from app.services.auth_service import create_verified_google_player


class MockPlayerDB:
    def __init__(self, players=None, settings=None):
        self.players = list(players or [])
        self.settings = dict(settings or {})
        self.revoked_sessions = {}
        self.used_google_tokens = {}

    def query(self, model):
        is_app_setting = (
            getattr(model, "__tablename__", "") == "app_settings"
            or getattr(model, "__name__", "") == "AppSetting"
        )
        base_items = list(self.settings.values()) if is_app_setting else self.players

        class QueryMock:
            def __init__(self, items):
                self._items = list(items)

            def options(self, *args):
                return self

            def filter(self, *criteria):
                # Support basic google_id, email, id, role, and AppSetting key filtering for tests
                filtered = self._items
                for expr in criteria:
                    left = getattr(getattr(expr, "left", None), "name", None)
                    right_val = getattr(getattr(expr, "right", None), "value", None)
                    if left == "key" and right_val is not None:
                        filtered = [s for s in filtered if getattr(s, "key", None) == right_val]
                    elif left == "google_id" and right_val is not None:
                        filtered = [p for p in filtered if p.google_id == right_val]
                    elif left == "email" and right_val is not None:
                        filtered = [p for p in filtered if (p.email or "").lower() == str(right_val).lower()]
                    elif left == "id" and right_val is not None:
                        filtered = [p for p in filtered if str(p.id).lower() == str(right_val).lower()]
                    elif left == "role" and right_val is not None:
                        filtered = [p for p in filtered if p.role == right_val]
                    elif left == "updated_by_player_id" and right_val is not None:
                        filtered = [p for p in filtered if getattr(p, "updated_by_player_id", None) == right_val]
                return QueryMock(filtered)

            def order_by(self, *args):
                return self

            def with_for_update(self, *args, **kwargs):
                return self

            def all(self):
                return self._items

            def first(self):
                return self._items[0] if self._items else None

        return QueryMock(base_items)

    def get(self, model, item_id):
        if getattr(model, "__tablename__", "") == "app_settings" or getattr(model, "__name__", "") == "AppSetting":
            return self.settings.get(str(item_id))
        clean_id = str(item_id).strip().lower()
        for p in self.players:
            if str(p.id).strip().lower() == clean_id:
                return p
        return None

    def add(self, item):
        if getattr(item, "__tablename__", "") == "app_settings" or type(item).__name__ == "AppSetting":
            self.settings[item.key] = item
        elif item not in self.players:
            self.players.append(item)

    def delete(self, item):
        if getattr(item, "__tablename__", "") == "app_settings" or type(item).__name__ == "AppSetting":
            self.settings.pop(item.key, None)
        elif item in self.players:
            self.players.remove(item)

    def commit(self):
        pass

    def refresh(self, item):
        pass

    def flush(self):
        pass

    def rollback(self):
        pass


def _login_with_google(client: TestClient, sub: str, email: str, name: str):
    settings = get_settings()
    cid = settings.get_google_client_id()
    domain = email.split("@", 1)[1].lower()
    claims = {
        "iss": "https://accounts.google.com",
        "aud": cid,
        "sub": sub,
        "email": email,
        "email_verified": True,
        "name": name,
        "exp": 4102444800,
    }
    if domain not in ("gmail.com", "googlemail.com"):
        claims["hd"] = domain
    with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=claims):
        return client.post("/api/auth/google", json={"credential": "valid-google-jwt"})


def test_create_verified_player_defaults_to_participant():
    """New verified Google players strictly start as 'participant'."""
    db = MockPlayerDB()
    p = create_verified_google_player(db=db, sub="sub-1", email="alice@gmail.com", name="Alice")
    assert p.role == "participant"
    assert p.google_id == "sub-1"


def test_update_role_forbidden_without_session(client: TestClient):
    """Updating role without an authenticated session must fail with 401/403."""
    target = Player(id="P1", name="Target", email="target@gmail.com", role="participant", google_id="sub-1")
    db = MockPlayerDB([target])
    app.dependency_overrides[get_db] = lambda: db
    try:
        res = client.post("/api/players/role", json={"playerId": "P1", "role": "admin"})
        assert res.status_code in (401, 403)
    finally:
        app.dependency_overrides.clear()


def test_update_role_forbidden_if_caller_is_participant(client: TestClient):
    """A participant with a valid session & CSRF attempting to promote someone must receive 403."""
    caller = Player(id="P2", name="Caller", email="caller@gmail.com", role="participant", google_id="sub-caller")
    target = Player(id="P1", name="Target", email="target@gmail.com", role="participant", google_id="sub-target")
    db = MockPlayerDB([caller, target])
    app.dependency_overrides[get_db] = lambda: db
    try:
        login_res = _login_with_google(client, "sub-caller", "caller@gmail.com", "Caller")
        assert login_res.status_code == 200
        csrf = client.cookies.get("dariai_csrf")
        res = client.post(
            "/api/players/role",
            json={"playerId": "P1", "role": "admin"},
            headers={"X-CSRF-Token": csrf},
        )
        assert res.status_code == 403
        assert "Permission denied" in res.json()["detail"]
    finally:
        app.dependency_overrides.clear()


def test_update_role_enforces_founder_only_admin_and_demotion(client: TestClient):
    """Only verified founder@dariai.tech can call /api/players/role, cannot promote others to admin, can demote unauthorized admins."""
    founder = Player(id="P8608", name="Founder Admin", email="founder@dariai.tech", role="admin", google_id="100710738268802576074")
    target = Player(id="P1", name="Target", email="target@gmail.com", role="participant", google_id="sub-target")
    legacy_admin = Player(id="P9752", name="Legacy Admin", email="apekshakor@dariai.tech", role="admin", google_id="google-1812")
    db = MockPlayerDB([founder, target, legacy_admin])
    app.dependency_overrides[get_db] = lambda: db
    try:
        login_res = _login_with_google(client, "100710738268802576074", "founder@dariai.tech", "Founder Admin")
        assert login_res.status_code == 200
        csrf = client.cookies.get("dariai_csrf")

        # Cannot promote a non-founder user to admin (403)
        res = client.post(
            "/api/players/role",
            json={"playerId": "P1", "role": "admin"},
            headers={"X-CSRF-Token": csrf},
        )
        assert res.status_code == 403
        assert target.role == "participant"

        # Can convert an unauthorized existing admin row to participant
        res2 = client.post(
            "/api/players/role",
            json={"playerId": "P9752", "role": "participant"},
            headers={"X-CSRF-Token": csrf},
        )
        assert res2.status_code == 200
        assert res2.json()["player"]["role"] == "participant"
        assert legacy_admin.role == "participant"
    finally:
        app.dependency_overrides.clear()


def test_store_and_clear_key_require_authenticated_admin(client: TestClient):
    """API key store/clear must block unauthenticated, participant, and non-founder admins; allow verified founder."""
    admin = Player(id="P8608", name="Founder Admin", email="founder@dariai.tech", role="admin", google_id="100710738268802576074")
    non_founder_admin = Player(id="P9", name="Other Admin", email="other.admin@gmail.com", role="admin", google_id="sub-other-admin")
    participant = Player(id="P1", name="User", email="user@gmail.com", role="participant", google_id="sub-user")
    db = MockPlayerDB([admin, non_founder_admin, participant])
    app.dependency_overrides[get_db] = lambda: db
    try:
        # Unauthenticated blocked
        assert client.post("/api/key", json={"api_key": "sk-test"}).status_code in (401, 403)
        assert client.get("/api/key").status_code == 401

        # Participant blocked
        _login_with_google(client, "sub-user", "user@gmail.com", "User")
        csrf_user = client.cookies.get("dariai_csrf")
        assert client.post("/api/key", json={"api_key": "sk-test"}, headers={"X-CSRF-Token": csrf_user}).status_code == 403

        # Non-founder DB admin also blocked
        client.cookies.clear()
        _login_with_google(client, "sub-other-admin", "other.admin@gmail.com", "Other Admin")
        csrf_other = client.cookies.get("dariai_csrf")
        assert client.post("/api/key", json={"api_key": "sk-test"}, headers={"X-CSRF-Token": csrf_other}).status_code == 403

        # Verified founder allowed
        client.cookies.clear()
        _login_with_google(client, "100710738268802576074", "founder@dariai.tech", "Founder Admin")
        csrf_admin = client.cookies.get("dariai_csrf")
        res = client.post(
            "/api/key",
            json={"api_key": "sk-test-valid-key"},
            headers={"X-CSRF-Token": csrf_admin},
        )
        assert res.status_code == 200
        assert db.settings["openai_api_key"].value == "sk-test-valid-key"

        res_clear = client.post("/api/key/clear", headers={"X-CSRF-Token": csrf_admin})
        assert res_clear.status_code == 200
        assert "openai_api_key" not in db.settings
    finally:
        app.dependency_overrides.clear()


def test_delete_player_authorization_csrf_and_self_delete(client: TestClient):
    """Participants can delete only their own profile (revoking session); verified founder admin can delete any profile."""
    from sqlalchemy.exc import IntegrityError

    admin = Player(id="P8608", name="Founder Admin", email="founder@dariai.tech", role="admin", google_id="100710738268802576074")
    p1 = Player(id="P1", name="Alice", email="alice@gmail.com", role="participant", google_id="sub-p1")
    p2 = Player(id="P2", name="Bob", email="bob@gmail.com", role="participant", google_id="sub-p2")
    db = MockPlayerDB([admin, p1, p2])
    app.dependency_overrides[get_db] = lambda: db
    try:
        # 1. Unauthenticated blocked
        assert client.post("/api/players/delete", json={"playerId": "P1"}).status_code in (401, 403)

        # 2. Participant P1 logs in
        assert _login_with_google(client, "sub-p1", "alice@gmail.com", "Alice").status_code == 200
        csrf_p1 = client.cookies.get("dariai_csrf")

        # Missing CSRF blocked
        assert client.post("/api/players/delete", json={"playerId": "P1"}).status_code == 403

        # Empty playerId -> 400
        assert client.post(
            "/api/players/delete",
            json={"playerId": "  "},
            headers={"X-CSRF-Token": csrf_p1},
        ).status_code == 400

        # Participant trying to delete another player P2 -> 403 with clear detail
        res_other = client.post(
            "/api/players/delete",
            json={"playerId": "P2"},
            headers={"X-CSRF-Token": csrf_p1},
        )
        assert res_other.status_code == 403
        assert "Only admins can delete other player profiles" in res_other.json()["detail"]
        assert p2 in db.players

        # Participant deleting own profile P1 -> 200, selfDeleted=True, session revoked
        old_session = client.cookies.get("dariai_session")
        res_self = client.post(
            "/api/players/delete",
            json={"playerId": "P1"},
            headers={"X-CSRF-Token": csrf_p1},
        )
        assert res_self.status_code == 200
        assert res_self.json() == {"ok": True, "selfDeleted": True}
        assert p1 not in db.players
        client.cookies.set("dariai_session", old_session)
        assert client.get("/api/auth/me").status_code == 401

        # 3. Admin logs in and deletes P2 -> 200, selfDeleted=False, admin session remains active
        client.cookies.clear()
        assert _login_with_google(client, "100710738268802576074", "founder@dariai.tech", "Founder Admin").status_code == 200
        csrf_admin = client.cookies.get("dariai_csrf")
        res_admin_del = client.post(
            "/api/players/delete",
            json={"playerId": "P2"},
            headers={"X-CSRF-Token": csrf_admin},
        )
        assert res_admin_del.status_code == 200
        assert res_admin_del.json() == {"ok": True, "selfDeleted": False}
        assert p2 not in db.players
        assert client.get("/api/auth/me").status_code == 200

        # 4. Missing player -> 404
        assert client.post(
            "/api/players/delete",
            json={"playerId": "P_MISSING"},
            headers={"X-CSRF-Token": csrf_admin},
        ).status_code == 404

        # 5. IntegrityError during deletion -> clean 409 Conflict
        p3 = Player(id="P3", name="Locked", email="locked@gmail.com", role="participant", google_id="sub-p3")
        db.add(p3)
        orig_delete = db.delete

        def _failing_delete(item):
            if getattr(item, "id", None) == "P3":
                raise IntegrityError("stmt", "params", Exception("fk_violation"))
            return orig_delete(item)

        db.delete = _failing_delete
        res_fk = client.post(
            "/api/players/delete",
            json={"playerId": "P3"},
            headers={"X-CSRF-Token": csrf_admin},
        )
        assert res_fk.status_code == 409
        assert "dependent records" in res_fk.json()["detail"].lower()
    finally:
        app.dependency_overrides.clear()


def test_profiles_and_vault_account_separation(client):
    """Profiles endpoint exposes only gaming data; Vault endpoints expose account data with strict founder-only RBAC."""
    admin = Player(id="P8608", name="Founder Admin", email="founder@dariai.tech", role="admin", google_id="100710738268802576074")
    p1 = Player(id="P1", name="Alice", email="alice@gmail.com", role="participant", google_id="sub-p1")
    p2 = Player(id="P2", name="Bob", email="bob@gmail.com", role="participant", google_id="sub-p2")
    db = MockPlayerDB([admin, p1, p2])
    app.dependency_overrides[get_db] = lambda: db
    try:
        # 1. Unauthenticated access to Vault account endpoints is rejected
        assert client.get("/api/account/me").status_code == 401
        assert client.get("/api/account/users").status_code == 401

        # 2. Participant logs in
        assert _login_with_google(client, "sub-p1", "alice@gmail.com", "Alice").status_code == 200

        # Profiles endpoint exposes gaming stats only (no email, googleId, role, authProvider)
        res_players = client.get("/api/players")
        assert res_players.status_code == 200
        players_payload = res_players.json()["players"]
        assert len(players_payload) == 3
        for item in players_payload:
            assert set(item.keys()) == {"id", "name", "games", "createdAt"}
            assert "email" not in item
            assert "googleId" not in item
            assert "role" not in item
            assert "authProvider" not in item

        res_single = client.get("/api/players/P2")
        assert res_single.status_code == 200
        single_player = res_single.json()["player"]
        assert set(single_player.keys()) == {"id", "name", "games", "createdAt"}

        # Vault own-account endpoint returns only the authenticated participant's account info
        res_me = client.get("/api/account/me")
        assert res_me.status_code == 200
        me_data = res_me.json()
        assert me_data["ok"] is True
        assert me_data["account"]["id"] == "P1"
        assert me_data["account"]["email"] == "alice@gmail.com"
        assert me_data["account"]["role"] == "participant"

        # Participant cannot list other registered accounts in Vault
        assert client.get("/api/account/users").status_code == 403

        # 3. Admin logs in and can view all registered user accounts in Vault
        client.cookies.clear()
        assert _login_with_google(client, "100710738268802576074", "founder@dariai.tech", "Founder Admin").status_code == 200
        res_users = client.get("/api/account/users")
        assert res_users.status_code == 200
        users_data = res_users.json()
        assert users_data["ok"] is True
        emails = {u["email"] for u in users_data["users"]}
        assert emails == {"founder@dariai.tech", "alice@gmail.com", "bob@gmail.com"}
    finally:
        app.dependency_overrides.clear()


def test_my_player_profile_session_isolation_and_account_switching(client):
    """GET /api/players/me returns only the verified session user's gaming profile and switches cleanly."""
    alice = Player(id="P1", name="Alice", email="alice@gmail.com", role="participant", google_id="sub-alice")
    bob = Player(id="P2", name="Bob", email="bob@gmail.com", role="admin", google_id="sub-bob")
    db = MockPlayerDB([alice, bob])
    app.dependency_overrides[get_db] = lambda: db
    try:
        # 1. Unauthenticated access rejected
        assert client.get("/api/players/me").status_code == 401

        # 2. Alice signs in -> sees only Alice's gaming profile (ignores client-supplied params)
        assert _login_with_google(client, "sub-alice", "alice@gmail.com", "Alice").status_code == 200
        res_alice = client.get("/api/players/me?playerId=P2&email=bob@gmail.com")
        assert res_alice.status_code == 200
        alice_payload = res_alice.json()
        assert alice_payload["ok"] is True
        assert alice_payload["player"]["id"] == "P1"
        assert alice_payload["player"]["name"] == "Alice"
        assert set(alice_payload["player"].keys()) == {"id", "name", "games", "createdAt"}
        assert "email" not in alice_payload["player"]
        assert "role" not in alice_payload["player"]

        # Rankings/leaderboards endpoint still returns gaming stats for all players (without account info)
        res_board = client.get("/api/players")
        assert res_board.status_code == 200
        assert {p["id"] for p in res_board.json()["players"]} == {"P1", "P2"}

        # 3. Switch to Bob's Google account -> /api/players/me returns Bob without retaining Alice
        csrf_alice = client.cookies.get("dariai_csrf")
        assert client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf_alice}).status_code == 200
        assert client.get("/api/players/me").status_code == 401

        assert _login_with_google(client, "sub-bob", "bob@gmail.com", "Bob").status_code == 200
        res_bob = client.get("/api/players/me?playerId=P1")
        assert res_bob.status_code == 200
        bob_payload = res_bob.json()
        assert bob_payload["ok"] is True
        assert bob_payload["player"]["id"] == "P2"
        assert bob_payload["player"]["name"] == "Bob"
        assert set(bob_payload["player"].keys()) == {"id", "name", "games", "createdAt"}
    finally:
        app.dependency_overrides.clear()


def test_cannot_promote_unverified_or_demote_delete_last_admin(client):
    """Block promoting unverified or non-founder users to admin and block deleting/demoting the last active admin."""
    admin = Player(
        id="P8608",
        name="Founder Admin",
        email="founder@dariai.tech",
        role="admin",
        google_id="100710738268802576074",
    )
    unlinked = Player(
        id="P3971",
        name="Prithvii",
        email="prithvii.ramesh@dariai.tech",
        role="participant",
        google_id=None,
    )
    legacy_sim = Player(
        id="P7727",
        name="Legacy",
        email="legacy@gmail.com",
        role="participant",
        google_id="google-1894591157",
    )
    verified_user = Player(
        id="P7650",
        name="Verified User",
        email="verified@gmail.com",
        role="participant",
        google_id="117367903890984919978",
    )
    db = MockPlayerDB([admin, unlinked, legacy_sim, verified_user])
    app.dependency_overrides[get_db] = lambda: db
    try:
        assert _login_with_google(client, "100710738268802576074", "founder@dariai.tech", "Founder Admin").status_code == 200
        csrf = client.cookies.get("dariai_csrf")

        # 1. Cannot promote unverified (None or legacy simulated) accounts to admin
        r_unlinked = client.post(
            "/api/players/role",
            json={"playerId": "P3971", "role": "admin"},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_unlinked.status_code == 409
        assert "unverified" in r_unlinked.json()["detail"].lower()
        assert unlinked.role == "participant"

        r_sim = client.post(
            "/api/players/role",
            json={"playerId": "P7727", "role": "admin"},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_sim.status_code == 409
        assert legacy_sim.role == "participant"

        # 2. Cannot demote or delete the founder/last active admin
        r_demote_last = client.post(
            "/api/players/role",
            json={"playerId": "P8608", "role": "participant"},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_demote_last.status_code == 409
        assert "last active administrator" in r_demote_last.json()["detail"].lower()
        assert admin.role == "admin"

        r_del_last = client.post(
            "/api/players/delete",
            json={"playerId": "P8608"},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_del_last.status_code == 409
        assert "last active administrator" in r_del_last.json()["detail"].lower()
        assert admin in db.players

        # 3. Non-founder verified user CANNOT be promoted to admin (strict founder-only rule)
        r_promote_other = client.post(
            "/api/players/role",
            json={"playerId": "P7650", "role": "admin"},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_promote_other.status_code == 403
        assert verified_user.role == "participant"
    finally:
        app.dependency_overrides.clear()


def test_bottom_nav_vault_admin_gating_and_session_flags(client):
    """Bottom & top Vault links are hidden for participants; session returns isFounderAdmin & canAccessVault."""
    import re
    from pathlib import Path

    html = Path("www/index.html").read_text(encoding="utf-8")
    assert 'id="nav-vault-link"' in html and "hidden>Vault</a>" in html
    assert 'id="profile-vault-link-wrap" hidden' in html
    nav_match = re.search(r'<nav class="mobile-bottom-nav" id="mobile-bottom-nav" hidden>(.*?)</nav>', html, re.S)
    assert nav_match is not None
    labels = re.findall(r"<span>(.*?)</span>", nav_match.group(1))
    assert labels == ["Home", "Setup", "Arcade", "My Profile", "Vault", "Settings"]
    assert 'id="bottom-nav-vault" class="bottom-nav-item" data-nav="vault" hidden' in nav_match.group(1)

    app_js = Path("www/app.js").read_text(encoding="utf-8")
    assert 'el("nav-vault-link").hidden = !isAdmin' in app_js
    assert 'el("bottom-nav-vault").hidden = !isAdmin' in app_js
    assert 'el("profile-vault-link-wrap").hidden = !isAdmin' in app_js

    admin = Player(
        id="P8608",
        name="Founder Admin",
        email="founder@dariai.tech",
        role="admin",
        google_id="100710738268802576074",
    )
    participant = Player(
        id="P7650",
        name="Participant",
        email="part@gmail.com",
        role="participant",
        google_id="117367903890984919978",
    )
    db = MockPlayerDB([admin, participant])
    app.dependency_overrides[get_db] = lambda: db
    try:
        r_admin = _login_with_google(client, "100710738268802576074", "founder@dariai.tech", "Founder Admin")
        assert r_admin.status_code == 200
        assert r_admin.json()["player"]["role"] == "admin"
        assert r_admin.json()["player"]["isFounderAdmin"] is True
        assert r_admin.json()["player"]["canAccessVault"] is True
        assert r_admin.json()["player"]["googleVerified"] is True
        me_admin = client.get("/api/auth/me").json()
        assert me_admin["player"]["role"] == "admin"
        assert me_admin["player"]["isFounderAdmin"] is True
        assert me_admin["player"]["canAccessVault"] is True

        client.cookies.clear()
        r_part = _login_with_google(client, "117367903890984919978", "part@gmail.com", "Participant")
        assert r_part.status_code == 200
        assert r_part.json()["player"]["role"] == "participant"
        assert r_part.json()["player"]["isFounderAdmin"] is False
        assert r_part.json()["player"]["canAccessVault"] is False
        assert r_part.json()["player"]["googleVerified"] is True
        me_part = client.get("/api/auth/me").json()
        assert me_part["player"]["role"] == "participant"
        assert me_part["player"]["isFounderAdmin"] is False
        assert me_part["player"]["canAccessVault"] is False
    finally:
        app.dependency_overrides.clear()


def test_founder_only_vault_and_admin_operations_denial(client: TestClient):
    """Only verified founder@dariai.tech can access Vault, /challenges.html, API keys, user list, or role/tournament ops."""
    founder = Player(
        id="P8608",
        name="Sriraag Subramonian",
        email="founder@dariai.tech",
        role="admin",
        google_id="100710738268802576074",
    )
    unauthorized_db_admin = Player(
        id="P9752",
        name="Unauthorized Admin",
        email="apekshakor@dariai.tech",
        role="admin",
        google_id="105556667778889990001",
    )
    participant = Player(
        id="P3971",
        name="Participant",
        email="prithvii.ramesh@dariai.tech",
        role="participant",
        google_id="108788439071764145614",
    )
    db = MockPlayerDB([founder, unauthorized_db_admin, participant])
    app.dependency_overrides[get_db] = lambda: db
    try:
        # 1. Unauthenticated blocked from /challenges.html and Vault/Admin APIs
        assert client.get("/challenges.html").status_code == 401
        assert client.get("/challenges").status_code == 401
        assert client.get("/api/challenges").status_code == 401
        assert client.get("/api/account/users").status_code == 401

        # 2. Regular participant denied from direct Vault URL & all admin operations (including self-promotion)
        assert _login_with_google(client, "108788439071764145614", "prithvii.ramesh@dariai.tech", "Participant").status_code == 200
        csrf_p = client.cookies.get("dariai_csrf")
        assert client.get("/challenges.html").status_code == 403
        assert client.get("/challenges").status_code == 403
        assert client.get("/api/challenges").status_code == 403
        assert client.get("/api/account/users").status_code == 403
        assert client.post("/api/key", json={"api_key": "sk-evil"}, headers={"X-CSRF-Token": csrf_p}).status_code == 403
        assert client.post("/api/auth/link-code", json={"player_id": "P3971"}, headers={"X-CSRF-Token": csrf_p}).status_code == 403
        assert client.post(
            "/api/players/role",
            json={"playerId": "P3971", "role": "admin"},
            headers={"X-CSRF-Token": csrf_p},
        ).status_code == 403
        assert participant.role == "participant"

        # 3. Non-founder account even with legacy DB role='admin' is ALSO denied all Vault & admin rights
        client.cookies.clear()
        res_unauth_login = _login_with_google(
            client, "105556667778889990001", "apekshakor@dariai.tech", "Unauthorized Admin"
        )
        assert res_unauth_login.status_code == 200
        assert res_unauth_login.json()["player"]["role"] == "participant"
        assert res_unauth_login.json()["player"]["isFounderAdmin"] is False
        assert res_unauth_login.json()["player"]["canAccessVault"] is False
        csrf_ua = client.cookies.get("dariai_csrf")
        assert client.get("/challenges.html").status_code == 403
        assert client.get("/api/challenges").status_code == 403
        assert client.get("/api/account/users").status_code == 403
        assert client.post("/api/key", json={"api_key": "sk-evil"}, headers={"X-CSRF-Token": csrf_ua}).status_code == 403
        assert client.post("/api/auth/link-code", json={"player_id": "P3971"}, headers={"X-CSRF-Token": csrf_ua}).status_code == 403

        # 4. Verified founder@dariai.tech has full Vault & admin access (and can demote unauthorized admin)
        client.cookies.clear()
        res_founder = _login_with_google(
            client, "100710738268802576074", "founder@dariai.tech", "Sriraag Subramonian"
        )
        assert res_founder.status_code == 200
        assert res_founder.json()["player"]["isFounderAdmin"] is True
        assert res_founder.json()["player"]["canAccessVault"] is True
        csrf_f = client.cookies.get("dariai_csrf")

        vault_page = client.get("/challenges.html")
        assert vault_page.status_code == 200
        assert "admin-user-filter" in vault_page.text
        assert client.get("/api/account/users").status_code == 200
        assert client.post("/api/key", json={"api_key": "sk-founder-key"}, headers={"X-CSRF-Token": csrf_f}).status_code == 200
        demote = client.post(
            "/api/players/role",
            json={"playerId": "P9752", "role": "participant"},
            headers={"X-CSRF-Token": csrf_f},
        )
        assert demote.status_code == 200
        assert unauthorized_db_admin.role == "participant"
        assert db.get(AppSetting, "admin_history_P9752") is not None
    finally:
        app.dependency_overrides.clear()


def test_production_founder_pins_require_p1835_and_verified_sub_and_preserve_gameplay_setup(client: TestClient):
    """Production pins require P1835 + exact Google sub for admin access; gameplay Setup remains open for participants."""
    from pathlib import Path
    from app.core.config import Settings

    html = Path("www/index.html").read_text(encoding="utf-8")
    app_js = Path("www/app.js").read_text(encoding="utf-8")
    assert 'data-nav="picture-mirror-setup"' in html
    assert 'id="bottom-nav-setup" class="bottom-nav-item" data-nav="setup" hidden' in html
    assert 'if (navTarget === "setup" && !isVerifiedAdmin())' in app_js
    assert 'data-nav="picture-mirror-setup"' in html and 'showScreen("picture-mirror-setup")' in app_js

    prod_founder = Player(
        id="P1835",
        name="Sriraag Subramonian",
        email="founder@dariai.tech",
        role="admin",
        google_id="100710738268802576074",
    )
    wrong_id_founder = Player(
        id="P8608",
        name="Wrong Player ID",
        email="founder@dariai.tech",
        role="admin",
        google_id="999999999999999999999",
    )
    db = MockPlayerDB([prod_founder, wrong_id_founder])
    prod_settings = Settings(
        APP_ENV="production",
        SESSION_SECRET_KEY="X8$kL9#pQ2mV7!nR4vW6yZ1cB5tH0jD3",
        CORS_ORIGINS="https://dariai.in",
        GOOGLE_CLIENT_ID=get_settings().get_google_client_id(),
        AUTHORIZED_FOUNDER_EMAIL="founder@dariai.tech",
        AUTHORIZED_FOUNDER_GOOGLE_SUB="100710738268802576074",
        AUTHORIZED_FOUNDER_PLAYER_ID="P1835",
    )
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_settings] = lambda: prod_settings
    try:
        with TestClient(app, base_url="https://testserver") as https_client:
            # Wrong Player ID / wrong sub denied even if email='founder@dariai.tech' and DB role='admin'
            r_wrong = _login_with_google(https_client, "999999999999999999999", "founder@dariai.tech", "Wrong Player ID")
            assert r_wrong.status_code == 200
            assert r_wrong.json()["player"]["isFounderAdmin"] is False
            assert r_wrong.json()["player"]["canAccessVault"] is False
            assert https_client.get("/challenges.html").status_code == 403
            assert https_client.get("/api/account/users").status_code == 403

            # Exact production P1835 + sub 100710738268802576074 succeeds
            https_client.cookies.clear()
            r_ok = _login_with_google(https_client, "100710738268802576074", "founder@dariai.tech", "Sriraag Subramonian")
            assert r_ok.status_code == 200
            assert r_ok.json()["player"]["isFounderAdmin"] is True
            assert r_ok.json()["player"]["canAccessVault"] is True
            assert https_client.get("/challenges.html").status_code == 200
            assert https_client.get("/api/account/users").status_code == 200
    finally:
        app.dependency_overrides.clear()


def test_session_revoked_before_marker_invalidates_demoted_admin_sessions(client: TestClient):
    """Writing session_revoked_before_<pid> in app_settings revokes all prior sessions for demoted admins across tasks."""
    import time

    demoted = Player(
        id="P9752",
        name="Apekshakor",
        email="apekshakor@dariai.tech",
        role="participant",
        google_id="105556667778889990001",
    )
    db = MockPlayerDB([demoted])
    app.dependency_overrides[get_db] = lambda: db
    try:
        assert _login_with_google(
            client, "105556667778889990001", "apekshakor@dariai.tech", "Apekshakor"
        ).status_code == 200
        assert client.get("/api/auth/me").status_code == 200

        # Simulate transactional migration recording session_revoked_before_P9752 at NOW
        db.add(AppSetting(key="session_revoked_before_P9752", value=str(int(time.time()) + 1), is_secret=False))
        assert client.get("/api/auth/me").status_code == 401
    finally:
        app.dependency_overrides.clear()
