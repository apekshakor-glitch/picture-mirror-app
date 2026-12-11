"""Unit tests for Tournament Referee and Multiplayer Match Synchronization."""

import pytest
from fastapi import HTTPException

from app.api.routes.tournaments import (
    create_tournament,
    list_tournaments,
    get_tournament,
    join_tournament,
    leave_tournament_lobby,
    start_tournament_lobby,
    delete_tournament,
    get_match,
    start_subround,
    submit_subround_prompt,
    submit_subround_result,
    TournamentCreateRequest,
    TournamentJoinRequest,
    TournamentLeaveRequest,
    TournamentStartRequest,
    TournamentDeleteRequest,
    SubroundStartRequest,
    SubroundPromptRequest,
    SubroundResultRequest,
)
from app.models.player import Player
from app.models.app_setting import AppSetting


class MockTournamentDB:
    def __init__(self, players=None, settings=None):
        self.players = list(players or [])
        self.settings = dict(settings or {})

    def query(self, model):
        items = self.players

        class _Q:
            def __init__(self, rows):
                self._rows = list(rows)

            def filter(self, *criteria):
                filtered = self._rows
                for expr in criteria:
                    left = getattr(getattr(expr, "left", None), "name", None)
                    right_val = getattr(getattr(expr, "right", None), "value", None)
                    if left == "google_id" and right_val is not None:
                        filtered = [p for p in filtered if p.google_id == right_val]
                    elif left == "id" and right_val is not None:
                        filtered = [p for p in filtered if str(p.id).lower() == str(right_val).lower()]
                return _Q(filtered)

            def first(self):
                return self._rows[0] if self._rows else None

        return _Q(items)

    def refresh(self, item):
        pass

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


def test_create_tournament_forbidden_for_participant():
    """A participant attempting to create a tournament must be rejected with HTTP 403."""
    participant = Player(id="P1", name="Alice", email="alice@test.com", role="participant")
    db = MockTournamentDB([participant])
    with pytest.raises(HTTPException) as excinfo:
        create_tournament(TournamentCreateRequest(name="Cup", adminPlayerId="P1"), db=db, current_admin=participant)
    assert excinfo.value.status_code == 403
    assert "Permission denied" in excinfo.value.detail


def test_create_tournament_succeeds_for_admin_and_auto_resolves_byes():
    """An admin can create a tournament, and round 0 byes auto-advance."""
    admin = Player(id="P9", name="Admin", email="founder@dariai.tech", role="admin", google_id="100710738268802576074")
    db = MockTournamentDB([admin])

    bracket = [
        [
            {"matchIndex": 0, "playerA": {"id": "P1", "name": "P1"}, "playerB": None, "status": "bye"},
            {"matchIndex": 1, "playerA": {"id": "P2", "name": "P2"}, "playerB": {"id": "P3", "name": "P3"}, "status": "ready"},
        ],
        [
            {"matchIndex": 0, "playerA": None, "playerB": None, "status": "pending"}
        ]
    ]

    res = create_tournament(
        TournamentCreateRequest(
            name="Fall Invitational",
            organizerId="P9",
            levels=[1, 2],
            players=[{"id": "P1", "name": "P1"}, {"id": "P2", "name": "P2"}, {"id": "P3", "name": "P3"}],
            bracket=bracket,
        ),
        db=db,
        current_admin=admin,
    )
    assert res["ok"] is True
    t = res["tournament"]
    assert t["name"] == "Fall Invitational"
    # Match 0:0 was a bye, so it auto-advanced to 1:0 playerA
    round0_match0 = t["bracket"][0][0]
    assert round0_match0["status"] == "done"
    assert round0_match0["winnerId"] == "P1"

    round1_match0 = t["bracket"][1][0]
    assert round1_match0["playerA"]["id"] == "P1"


def test_join_tournament_states():
    """Tests player join state resolution: playing, waiting, eliminated, champion."""
    admin = Player(id="P9", name="Admin", email="founder@dariai.tech", role="admin", google_id="100710738268802576074")
    db = MockTournamentDB([admin])

    bracket = [
        [
            {"matchIndex": 0, "playerA": {"id": "P1", "name": "P1"}, "playerB": {"id": "P2", "name": "P2"}, "status": "ready"}
        ]
    ]

    res = create_tournament(
        TournamentCreateRequest(
            name="Championship",
            adminPlayerId="P9",
            players=[{"id": "P1", "name": "P1"}, {"id": "P2", "name": "P2"}],
            bracket=bracket,
        ),
        db=db,
        current_admin=admin,
    )
    tid = res["tournament"]["id"]

    # Player 1 joins: playing, role a
    join_p1 = join_tournament(tid, TournamentJoinRequest(playerId="P1"), db=db, current_player=admin)
    assert join_p1["ok"] is True
    assert join_p1["state"] == "playing"
    assert join_p1["role"] == "a"
    assert join_p1["matchId"] == "0:0"

    # Player 2 joins: playing, role b
    join_p2 = join_tournament(tid, TournamentJoinRequest(playerId="P2"), db=db, current_player=admin)
    assert join_p2["ok"] is True
    assert join_p2["state"] == "playing"
    assert join_p2["role"] == "b"

    # Unregistered player
    join_p3 = join_tournament(tid, TournamentJoinRequest(playerId="P999"), db=db, current_player=admin)
    assert join_p3["ok"] is False
    assert "not registered" in join_p3["error"]


def test_subround_lifecycle_and_match_advancement():
    """Tests full match lifecycle: subround start, prompt submit, scoring, and winner advancement."""
    admin = Player(id="P9", name="Admin", email="founder@dariai.tech", role="admin", google_id="100710738268802576074")
    db = MockTournamentDB([admin])

    bracket = [
        [
            {"matchIndex": 0, "playerA": {"id": "P1", "name": "P1"}, "playerB": {"id": "P2", "name": "P2"}, "status": "ready"},
            {"matchIndex": 1, "playerA": {"id": "P3", "name": "P3"}, "playerB": {"id": "P4", "name": "P4"}, "status": "ready"},
        ],
        [
            {"matchIndex": 0, "playerA": None, "playerB": None, "status": "pending"}
        ]
    ]

    res = create_tournament(
        TournamentCreateRequest(
            name="Grand Prix",
            adminPlayerId="P9",
            levels=[1],  # 1 level for quick test
            players=[{"id": "P1", "name": "P1"}, {"id": "P2", "name": "P2"}, {"id": "P3", "name": "P3"}, {"id": "P4", "name": "P4"}],
            bracket=bracket,
        ),
        db=db,
        current_admin=admin,
    )
    tid = res["tournament"]["id"]
    match_id = "0:0"

    # 1. Start Subround (index 0)
    start_res = start_subround(
        tid,
        match_id,
        SubroundStartRequest(playerId="P1", index=0, level=1, hiddenPrompt="apple", originalImage={"kind": "url", "value": "img1"}),
        db=db,
        current_player=admin,
    )
    assert start_res["ok"] is True
    assert start_res["subRound"]["hiddenPrompt"] == "apple"

    # 2. Starting same subround again by Player 2 is idempotent (safe against race conditions)
    start_res2 = start_subround(
        tid,
        match_id,
        SubroundStartRequest(playerId="P2", index=0, level=1, hiddenPrompt="banana", originalImage={"kind": "url", "value": "img2"}),
        db=db,
        current_player=admin,
    )
    assert start_res2["subRound"]["hiddenPrompt"] == "apple"  # Kept canonical original

    # 3. Submit prompts
    p_p1 = submit_subround_prompt(tid, match_id, 0, SubroundPromptRequest(playerId="P1", prompt="red apple"), db=db, current_player=admin)
    assert p_p1["ok"] is True

    p_p2 = submit_subround_prompt(tid, match_id, 0, SubroundPromptRequest(playerId="P2", prompt="green apple"), db=db, current_player=admin)
    assert p_p2["ok"] is True

    # 4. Submit results (P1 gets 90, P2 gets 70)
    r_p1 = submit_subround_result(tid, match_id, 0, SubroundResultRequest(playerId="P1", score=90, feedback="Great match"), db=db, current_player=admin)
    assert r_p1["ok"] is True
    # Subround not done yet because P2 hasn't submitted
    match = r_p1["match"]
    assert match["subRounds"][0]["status"] == "active"

    r_p2 = submit_subround_result(tid, match_id, 0, SubroundResultRequest(playerId="P2", score=70, feedback="Good effort"), db=db, current_player=admin)
    assert r_p2["ok"] is True
    match = r_p2["match"]

    # Subround is done, P1 won subround, and match is completed!
    assert match["subRounds"][0]["status"] == "done"
    assert match["subRounds"][0]["winnerId"] == "P1"
    assert match["status"] == "done"
    assert match["winnerId"] == "P1"

    # Check that winner P1 advanced to Round 1, Match 0:0 playerA
    t_after = get_tournament(tid, db=db, _current_player=admin)["tournament"]
    final_match = t_after["bracket"][1][0]
    assert final_match["playerA"]["id"] == "P1"

    # Now verify join state for P2 is eliminated
    join_elim = join_tournament(tid, TournamentJoinRequest(playerId="P2"), db=db, current_player=admin)
    assert join_elim["state"] == "eliminated"

    # Verify join state for P1 is waiting (waiting for P3 vs P4 winner)
    join_wait = join_tournament(tid, TournamentJoinRequest(playerId="P1"), db=db, current_player=admin)
    assert join_wait["state"] == "waiting"


def test_match_tiebreaker_flag():
    """Tests that tied score sets needsTiebreaker to True."""
    admin = Player(id="P9", name="Admin", email="founder@dariai.tech", role="admin", google_id="100710738268802576074")
    db = MockTournamentDB([admin])

    bracket = [
        [
            {"matchIndex": 0, "playerA": {"id": "P1", "name": "P1"}, "playerB": {"id": "P2", "name": "P2"}, "status": "ready"}
        ]
    ]

    res = create_tournament(
        TournamentCreateRequest(
            name="Tie Test",
            adminPlayerId="P9",
            levels=[1],
            players=[{"id": "P1", "name": "P1"}, {"id": "P2", "name": "P2"}],
            bracket=bracket,
        ),
        db=db,
        current_admin=admin,
    )
    tid = res["tournament"]["id"]
    match_id = "0:0"

    start_subround(tid, match_id, SubroundStartRequest(playerId="P1", index=0, level=1), db=db, current_player=admin)
    submit_subround_result(tid, match_id, 0, SubroundResultRequest(playerId="P1", score=80), db=db, current_player=admin)
    r2 = submit_subround_result(tid, match_id, 0, SubroundResultRequest(playerId="P2", score=80), db=db, current_player=admin)

    match = r2["match"]
    assert match["status"] == "active"
    assert match["needsTiebreaker"] is True


def test_list_tournaments_enriched_summary():
    """Verify list_tournaments includes frontend summary fields (playerCount, roundLabel, readyCount, championName)."""
    admin = Player(id="P9", name="Admin", email="founder@dariai.tech", role="admin", google_id="100710738268802576074")
    db = MockTournamentDB([admin])

    bracket = [
        [
            {"matchIndex": 0, "playerA": {"id": "P1", "name": "Alice"}, "playerB": {"id": "P2", "name": "Bob"}, "status": "ready"}
        ]
    ]
    create_tournament(
        TournamentCreateRequest(
            name="Quick Cup",
            adminPlayerId="P9",
            game="prompt-mirror",
            levels=[1],
            players=[{"id": "P1", "name": "Alice"}, {"id": "P2", "name": "Bob"}],
            bracket=bracket,
        ),
        db=db,
        current_admin=admin,
    )

    listed = list_tournaments(game="prompt-mirror", db=db, _current_player=admin)
    assert len(listed["tournaments"]) == 1
    t = listed["tournaments"][0]
    assert t["playerCount"] == 2
    assert t["readyCount"] == 1
    assert t["roundLabel"] == "Final"
    assert t["championName"] is None


def test_lobby_join_leave_and_host_start_flow():
    """Verify creating an open lobby, dynamic player join/leave, admin-only start, and bracket generation."""
    admin = Player(id="P9", name="HostAdmin", email="founder@dariai.tech", role="admin", google_id="100710738268802576074")
    p1 = Player(id="P1", name="Alice", email="a@test.com", role="participant")
    p2 = Player(id="P2", name="Bob", email="b@test.com", role="participant")
    p3 = Player(id="P3", name="Charlie", email="c@test.com", role="participant")
    db = MockTournamentDB([admin, p1, p2, p3])

    # 1. Host creates open lobby without specifying players or bracket
    created = create_tournament(
        TournamentCreateRequest(
            name="PSG Tech Open",
            adminPlayerId="P9",
            game="prompt-mirror",
            levels=[2, 2, 2],
            theme="space-odyssey",
        ),
        db=db,
        current_admin=admin,
    )
    assert created["ok"] is True
    t = created["tournament"]
    tid = t["id"]
    assert t["status"] == "lobby"
    assert t["playerCount"] == 0
    assert t["roundLabel"] == "Lobby — open to join"
    assert t["difficultyLevel"] == 2
    assert t["roundsPerMatch"] == 3
    assert t["theme"] == "space-odyssey"

    # 2. Cannot start with < 2 players
    j1 = join_tournament(tid, TournamentJoinRequest(playerId="P1"), db=db, current_player=p1)
    assert j1["ok"] is True
    assert j1["state"] == "lobby"
    assert j1["tournament"]["playerCount"] == 1

    with pytest.raises(HTTPException) as exc_too_few:
        start_tournament_lobby(tid, TournamentStartRequest(adminPlayerId="P9"), db=db, current_admin=admin)
    assert exc_too_few.value.status_code == 400

    # 3. More players join dynamically (joining twice is deduplicated)
    join_tournament(tid, TournamentJoinRequest(playerId="P1"), db=db, current_player=p1)
    join_tournament(tid, TournamentJoinRequest(playerId="P2"), db=db, current_player=p2)
    j3 = join_tournament(tid, TournamentJoinRequest(playerId="P3"), db=db, current_player=p3)
    assert j3["tournament"]["playerCount"] == 3

    # Test leave & re-join
    left = leave_tournament_lobby(tid, TournamentLeaveRequest(playerId="P3"), db=db, current_player=p3)
    assert left["ok"] is True
    assert left["tournament"]["playerCount"] == 2
    join_tournament(tid, TournamentJoinRequest(playerId="P3"), db=db, current_player=p3)

    # 4. Non-admin cannot start tournament
    with pytest.raises(HTTPException) as exc_forbidden:
        start_tournament_lobby(tid, TournamentStartRequest(adminPlayerId="P1"), db=db, current_admin=p1)
    assert exc_forbidden.value.status_code == 403

    # 5. Admin starts tournament -> bracket built for 3 players (2 rounds, 1 bye auto-resolved)
    started = start_tournament_lobby(tid, TournamentStartRequest(adminPlayerId="P9"), db=db, current_admin=admin)
    assert started["ok"] is True
    st = started["tournament"]
    assert st["status"] == "ready"
    assert len(st["bracket"]) == 2
    assert len(st["bracket"][0]) == 2  # 1 real match + 1 bye
    assert len(st["bracket"][1]) == 1  # Final
    assert st["levels"] == [2, 2, 2]
    assert st["theme"] == "space-odyssey"

    # Joined player gets matching levels and theme when joining match
    j_p1 = join_tournament(tid, TournamentJoinRequest(playerId="P1"), db=db, current_player=p1)
    if j_p1["state"] == "playing":
        assert j_p1["levels"] == [2, 2, 2]
        assert j_p1["theme"] == "space-odyssey"

    # Joined players can now join into active play/waiting; late unregistered user is rejected
    late = join_tournament(tid, TournamentJoinRequest(playerId="P999"), db=db, current_player=admin)
    assert late["ok"] is False
    assert "already started" in late["error"]


def test_delete_tournament_admin_only():
    """Verify only admins can delete tournaments and deleted tournaments disappear from list."""
    admin = Player(id="P9", name="HostAdmin", email="founder@dariai.tech", role="admin", google_id="100710738268802576074")
    participant = Player(id="P1", name="Alice", email="a@test.com", role="participant")
    db = MockTournamentDB([admin, participant])

    created = create_tournament(
        TournamentCreateRequest(name="Temp Cup", adminPlayerId="P9", game="prompt-mirror", levels=[1]),
        db=db,
        current_admin=admin,
    )
    tid = created["tournament"]["id"]
    assert len(list_tournaments(game="prompt-mirror", db=db, _current_player=admin)["tournaments"]) == 1

    # Non-admin session -> 403
    with pytest.raises(HTTPException) as exc1:
        delete_tournament(tid, TournamentDeleteRequest(), db=db, current_admin=participant)
    assert exc1.value.status_code == 403

    # Participant -> 403
    with pytest.raises(HTTPException) as exc2:
        delete_tournament(tid, TournamentDeleteRequest(adminPlayerId="P1"), db=db, current_admin=participant)
    assert exc2.value.status_code == 403

    # Admin deleting non-existent ID -> 404
    with pytest.raises(HTTPException) as exc3:
        delete_tournament("T0000", TournamentDeleteRequest(adminPlayerId="P9"), db=db, current_admin=admin)
    assert exc3.value.status_code == 404

    # Admin deletes valid tournament -> removed
    deleted = delete_tournament(tid, TournamentDeleteRequest(adminPlayerId="P9"), db=db, current_admin=admin)
    assert deleted["ok"] is True
    assert deleted["deletedId"] == tid
    assert len(list_tournaments(game="prompt-mirror", db=db, _current_player=admin)["tournaments"]) == 0


def test_active_subround_hides_prompt_until_done():
    """Verify get_match and get_tournament do not expose hiddenPrompt while subround is active."""
    admin = Player(id="P9", name="HostAdmin", email="founder@dariai.tech", role="admin", google_id="100710738268802576074")
    p1 = Player(id="P1", name="Alice", email="a@test.com", role="participant")
    p2 = Player(id="P2", name="Bob", email="b@test.com", role="participant")
    db = MockTournamentDB([admin, p1, p2])

    t_res = create_tournament(
        TournamentCreateRequest(name="Fair Cup", adminPlayerId="P9", levels=[1]),
        db=db,
        current_admin=admin,
    )
    tid = t_res["tournament"]["id"]
    join_tournament(tid, TournamentJoinRequest(playerId="P1"), db=db, current_player=p1)
    join_tournament(tid, TournamentJoinRequest(playerId="P2"), db=db, current_player=p2)
    start_tournament_lobby(tid, TournamentStartRequest(adminPlayerId="P9"), db=db, current_admin=admin)
    match_id = "0:0"

    start_subround(
        tid,
        match_id,
        SubroundStartRequest(
            playerId="P1",
            index=0,
            level=1,
            hiddenPrompt="secret golden ringed planet",
            originalImage={"kind": "url", "value": "img1"},
        ),
        db=db,
        current_player=p1,
    )

    # Active subround -> hiddenPrompt redacted in match polling and tournament bracket
    live_match = get_match(tid, match_id, db=db, _current_player=p1)["match"]
    assert live_match["subRounds"][0]["status"] == "active"
    assert live_match["subRounds"][0]["hiddenPrompt"] == ""

    live_tournament = get_tournament(tid, db=db, _current_player=p1)["tournament"]
    assert live_tournament["bracket"][0][0]["subRounds"][0]["hiddenPrompt"] == ""

    # Complete the subround for both players
    submit_subround_prompt(tid, match_id, 0, SubroundPromptRequest(playerId="P1", prompt="planet"), db=db, current_player=p1)
    submit_subround_prompt(tid, match_id, 0, SubroundPromptRequest(playerId="P2", prompt="saturn"), db=db, current_player=p2)
    submit_subround_result(tid, match_id, 0, SubroundResultRequest(playerId="P1", score=80, feedback="Good"), db=db, current_player=p1)
    submit_subround_result(tid, match_id, 0, SubroundResultRequest(playerId="P2", score=85, feedback="Better"), db=db, current_player=p2)

    # Done subround -> hiddenPrompt revealed for post-round review
    done_match = get_match(tid, match_id, db=db, _current_player=p1)["match"]
    assert done_match["subRounds"][0]["status"] == "done"
    assert done_match["subRounds"][0]["hiddenPrompt"] == "secret golden ringed planet"


def test_tournament_lifecycle_endpoints_require_session_csrf_and_admin(client):
    """HTTP routes /leave, /start, and /delete must reject unauthenticated callers and forged admin IDs."""
    from unittest.mock import patch
    from app.core.config import get_settings
    from app.db.session import get_db
    from app.main import app

    admin = Player(id="P9", name="HostAdmin", email="host@gmail.com", role="admin", google_id="sub-admin")
    p1 = Player(id="P1", name="Alice", email="a@gmail.com", role="participant", google_id="sub-p1")
    db = MockTournamentDB([admin, p1])
    app.dependency_overrides[get_db] = lambda: db
    try:
        # Unauthenticated rejected
        assert client.post("/api/tournaments/T1234/leave", json={"playerId": "P1"}).status_code in (401, 403)
        assert client.post("/api/tournaments/T1234/start", json={"adminPlayerId": "P9"}).status_code in (401, 403)
        assert client.post("/api/tournaments/T1234/delete", json={"adminPlayerId": "P9"}).status_code in (401, 403)

        # Sign in as participant P1 and verify forged adminPlayerId is rejected with 403
        cid = get_settings().get_google_client_id()
        with patch(
            "app.core.security.google_id_token.verify_oauth2_token",
            return_value={
                "iss": "https://accounts.google.com",
                "aud": cid,
                "sub": "sub-p1",
                "email": "a@gmail.com",
                "email_verified": True,
                "name": "Alice",
                "exp": 4102444800,
            },
        ):
            assert client.post("/api/auth/google", json={"credential": "ok"}).status_code == 200
        csrf = client.cookies.get("dariai_csrf")
        assert client.post(
            "/api/tournaments/T1234/start",
            json={"adminPlayerId": "P9"},
            headers={"X-CSRF-Token": csrf},
        ).status_code == 403
        assert client.post(
            "/api/tournaments/T1234/delete",
            json={"adminPlayerId": "P9"},
            headers={"X-CSRF-Token": csrf},
        ).status_code == 403
    finally:
        app.dependency_overrides.clear()




