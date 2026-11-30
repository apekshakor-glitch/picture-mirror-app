"""Unit tests for Player Roles and Admin Conversion Security."""

import pytest
from fastapi import HTTPException

from app.api.routes.auth import signup, SignupRequest, store_key, clear_key_endpoint, SaveKeyRequest
from app.api.routes.players import (
    create_player,
    update_role,
    PlayerCreateRequest,
    PlayerRoleRequest,
)
from app.models.player import Player
from app.models.app_setting import AppSetting


class MockPlayerDB:
    def __init__(self, players=None, settings=None):
        self.players = list(players or [])
        self.settings = dict(settings or {})

    def query(self, model):
        db_self = self

        class QueryMock:
            def __init__(self, items):
                self._items = items

            def options(self, *args):
                return self

            def filter(self, *criteria):
                return self

            def order_by(self, *args):
                return self

            def all(self):
                return db_self.players

            def first(self):
                return db_self.players[0] if db_self.players else None

        return QueryMock(self.players)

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


def test_create_player_always_defaults_to_participant():
    """When creating a profile, role must always be 'participant' even if 'admin' is sent."""
    db = MockPlayerDB()
    res = create_player(PlayerCreateRequest(name="Alice", role="admin"), db=db)
    assert res["ok"] is True
    assert res["player"]["role"] == "participant"


def test_auth_signup_always_defaults_to_participant():
    """Self-signup through /api/auth/signup must strictly create a participant."""
    db = MockPlayerDB()
    res = signup(
        SignupRequest(name="Bob", email="bob@test.com", role="admin"),
        db=db,
    )
    assert res["ok"] is True
    assert res["player"]["role"] == "participant"


def test_update_role_forbidden_without_admin_id():
    """Updating role without providing an adminPlayerId must raise 403."""
    db = MockPlayerDB([Player(id="P1", name="Target", email="target@test.com", role="participant")])
    with pytest.raises(HTTPException) as excinfo:
        update_role(PlayerRoleRequest(playerId="P1", role="admin"), db=db)
    assert excinfo.value.status_code == 403
    assert "Permission denied" in excinfo.value.detail


def test_update_role_forbidden_if_caller_is_participant():
    """A participant attempting to promote someone or themselves must raise 403."""
    caller = Player(id="P2", name="Caller", email="caller@test.com", role="participant")
    target = Player(id="P1", name="Target", email="target@test.com", role="participant")
    db = MockPlayerDB([caller, target])
    with pytest.raises(HTTPException) as excinfo:
        update_role(PlayerRoleRequest(playerId="P1", role="admin", adminPlayerId="P2"), db=db)
    assert excinfo.value.status_code == 403
    assert "Permission denied" in excinfo.value.detail


def test_update_role_succeeds_when_caller_is_admin():
    """An admin created via database can successfully convert other players to admin and participant."""
    admin = Player(id="P9", name="Super Admin", email="admin@test.com", role="admin")
    target = Player(id="P1", name="Target", email="target@test.com", role="participant")
    db = MockPlayerDB([admin, target])

    # Promote to admin
    res = update_role(PlayerRoleRequest(playerId="P1", role="admin", adminPlayerId="P9"), db=db)
    assert res["ok"] is True
    assert res["player"]["role"] == "admin"

    # Demote back to participant
    res2 = update_role(PlayerRoleRequest(playerId="P1", role="participant", adminPlayerId="P9"), db=db)
    assert res2["ok"] is True
    assert res2["player"]["role"] == "participant"


def test_store_key_forbidden_without_admin_id():
    """Attempting to save OpenAI API key without an admin player ID must raise 403."""
    db = MockPlayerDB()
    with pytest.raises(HTTPException) as excinfo:
        store_key(SaveKeyRequest(api_key="sk-test-12345"), db=db)
    assert excinfo.value.status_code == 403
    assert "Permission denied" in excinfo.value.detail


def test_store_key_forbidden_if_caller_is_participant():
    """A participant attempting to save an OpenAI API key must raise 403."""
    participant = Player(id="P1", name="Target", email="target@test.com", role="participant")
    db = MockPlayerDB([participant])
    with pytest.raises(HTTPException) as excinfo:
        store_key(SaveKeyRequest(api_key="sk-test-12345", admin_player_id="P1"), db=db)
    assert excinfo.value.status_code == 403
    assert "Permission denied" in excinfo.value.detail


def test_store_key_succeeds_when_caller_is_admin():
    """An admin can successfully configure the OpenAI API key."""
    admin = Player(id="P9", name="Super Admin", email="admin@test.com", role="admin")
    db = MockPlayerDB([admin])
    res = store_key(SaveKeyRequest(api_key="sk-test-valid-key", admin_player_id="P9"), db=db)
    assert res["ok"] is True
    assert "openai_api_key" in db.settings
    assert db.settings["openai_api_key"].value == "sk-test-valid-key"


def test_clear_key_forbidden_if_caller_is_participant():
    """A participant attempting to clear the OpenAI API key must raise 403."""
    participant = Player(id="P1", name="Target", email="target@test.com", role="participant")
    db = MockPlayerDB([participant])
    with pytest.raises(HTTPException) as excinfo:
        clear_key_endpoint(admin_player_id="P1", db=db)
    assert excinfo.value.status_code == 403
    assert "Permission denied" in excinfo.value.detail


def test_clear_key_succeeds_when_caller_is_admin():
    """An admin can successfully clear the OpenAI API key."""
    admin = Player(id="P9", name="Super Admin", email="admin@test.com", role="admin")
    setting = AppSetting(key="openai_api_key", value="sk-test-key")
    db = MockPlayerDB([admin], settings={"openai_api_key": setting})
    res = clear_key_endpoint(admin_player_id="P9", db=db)
    assert res["ok"] is True
    assert "openai_api_key" not in db.settings
