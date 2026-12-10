"""Unit tests for Tournament Stats Persistence and Player Profile Synchronization (Phase 2)."""

import json
import pytest
from app.models.player import Player
from app.models.app_setting import AppSetting
from app.services.tournament_stats import (
    default_tournament_stats,
    stage_rank_for_round_name,
    round_name_for_bracket,
    get_all_tournament_stats,
    get_player_tournament_stats,
    record_player_tournament_event,
    delete_player_tournament_stats,
)
from app.api.routes.players import record_event, PlayerEventRequest
from app.api.routes.tournaments import (
    create_tournament,
    start_subround,
    submit_subround_prompt,
    submit_subround_result,
    TournamentCreateRequest,
    SubroundStartRequest,
    SubroundPromptRequest,
    SubroundResultRequest,
)


class MockDB:
    def __init__(self, players=None, settings=None):
        self.players = list(players or [])
        self.settings = dict(settings or {})

    def get(self, model, item_id):
        if getattr(model, "__tablename__", "") == "app_settings" or getattr(model, "__name__", "") == "AppSetting":
            return self.settings.get(str(item_id))
        clean_id = str(item_id).strip().lower()
        for p in self.players:
            if str(p.id).strip().lower() == clean_id:
                return p
        return None

    def query(self, model):
        class QueryMock:
            def __init__(self, items):
                self._items = items

            def filter(self, *criteria):
                return self

            def order_by(self, *args):
                return self

            def options(self, *args):
                return self

            def first(self):
                return self._items[0] if self._items else None

            def all(self):
                return self._items

        if getattr(model, "__tablename__", "") == "players" or getattr(model, "__name__", "") == "Player":
            return QueryMock(self.players)
        return QueryMock([])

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


def test_helper_ranking_and_bracket_naming():
    """Verify ranking orders and bracket round naming conventions."""
    assert stage_rank_for_round_name("Champion") == 5
    assert stage_rank_for_round_name("Winner") == 5
    assert stage_rank_for_round_name("Final") == 4
    assert stage_rank_for_round_name("Semifinal") == 3
    assert stage_rank_for_round_name("Quarterfinal") == 2
    assert stage_rank_for_round_name("Round of 16") == 1

    dummy_bracket = [
        [{}, {}, {}, {}, {}, {}, {}, {}],  # Round of 16 (8 matches)
        [{}, {}, {}, {}],                  # Quarterfinal (4 matches)
        [{}, {}],                          # Semifinal (2 matches)
        [{}]                               # Final (1 match)
    ]
    assert round_name_for_bracket(dummy_bracket, 0) == "Round of 16"
    assert round_name_for_bracket(dummy_bracket, 1) == "Quarterfinal"
    assert round_name_for_bracket(dummy_bracket, 2) == "Semifinal"
    assert round_name_for_bracket(dummy_bracket, 3) == "Final"


def test_record_tournament_events_direct():
    """Verify recording all tournament lifecycle events directly via service."""
    db = MockDB()
    pid = "P1001"
    game = "prompt-mirror"

    # 1. Tournament start
    record_player_tournament_event(db, pid, game, "tournament-start")
    stats = get_player_tournament_stats(db, pid, game)
    assert stats["tournamentsPlayed"] == 1
    assert stats["tournamentsWon"] == 0

    # 2. Tournament level result
    record_player_tournament_event(db, pid, game, "tournament-level", level=1, score=85)
    record_player_tournament_event(db, pid, game, "tournament-level", level=1, score=95)
    stats = get_player_tournament_stats(db, pid, game)
    lvl1 = stats["byLevel"]["1"]
    assert lvl1["played"] == 2
    assert lvl1["totalScore"] == 180
    assert lvl1["bestScore"] == 95

    # 3. Match result (Semifinal win)
    record_player_tournament_event(
        db, pid, game, "match", won=True, stage_label="Semifinal", stage_rank=3, score=180
    )
    stats = get_player_tournament_stats(db, pid, game)
    assert stats["matchesPlayed"] == 1
    assert stats["matchesWon"] == 1
    assert stats["totalMatchScore"] == 180
    assert stats["bestRoundLabel"] == "Semifinal"
    assert stats["bestStageRank"] == 3

    # 4. Final match result (win)
    record_player_tournament_event(
        db, pid, game, "match", won=True, stage_label="Final", stage_rank=4, score=190
    )
    # 5. Tournament champion win
    record_player_tournament_event(db, pid, game, "tournament-won")
    stats = get_player_tournament_stats(db, pid, game)
    assert stats["tournamentsWon"] == 1
    assert stats["matchesPlayed"] == 2
    assert stats["matchesWon"] == 2
    assert stats["totalMatchScore"] == 370
    assert stats["bestRoundLabel"] == "Champion"
    assert stats["bestStageRank"] == 5


def test_player_to_dict_with_tournament_stats():
    """Verify Player.to_dict() merges tournament stats accurately."""
    p = Player(id="P2002", name="Bob", email="bob@test.com", role="participant")
    all_stats = {
        "P2002": {
            "prompt-mirror": {
                "tournamentsPlayed": 3,
                "tournamentsWon": 1,
                "matchesPlayed": 6,
                "matchesWon": 5,
                "bestRoundLabel": "Champion",
                "totalMatchScore": 450,
                "byLevel": {
                    "1": {"played": 6, "totalScore": 500, "bestScore": 95}
                },
            }
        }
    }

    data = p.to_dict(all_stats)
    assert data["id"] == "P2002"
    assert "prompt-mirror" in data["games"]
    pm = data["games"]["prompt-mirror"]
    assert pm["tournament"]["tournamentsPlayed"] == 3
    assert pm["tournament"]["tournamentsWon"] == 1
    assert pm["tournament"]["matchesPlayed"] == 6
    assert pm["tournament"]["matchesWon"] == 5
    assert pm["tournament"]["bestRoundLabel"] == "Champion"
    assert pm["tournament"]["totalMatchScore"] == 450
    assert pm["tournament"]["byLevel"]["1"]["bestScore"] == 95


def test_api_player_event_records_tournament_stats():
    """Verify /api/players/event endpoint handles tournament event types."""
    p = Player(id="P3003", name="Charlie", email="charlie@test.com", role="participant")
    db = MockDB([p])

    # Record tournament start
    res1 = record_event(
        PlayerEventRequest(playerId="P3003", game="prompt-mirror", type="tournament-start"),
        db=db,
        current_player=p,
    )
    assert res1["ok"] is True
    assert res1["player"]["games"]["prompt-mirror"]["tournament"]["tournamentsPlayed"] == 1

    # Record match win
    res2 = record_event(
        PlayerEventRequest(
            playerId="P3003",
            game="prompt-mirror",
            type="match",
            won=True,
            stageLabel="Final",
            stageRank=4,
            score=92,
        ),
        db=db,
        current_player=p,
    )
    t = res2["player"]["games"]["prompt-mirror"]["tournament"]
    assert t["matchesPlayed"] == 1
    assert t["matchesWon"] == 1
    assert t["bestRoundLabel"] == "Final"
    assert t["totalMatchScore"] == 92


def test_tournament_referee_auto_updates_player_stats():
    """Verify that match completion in the referee engine automatically synchronizes player tournament profile stats."""
    pA = Player(id="P_ALICE", name="Alice", email="alice@test.com", role="admin")
    pB = Player(id="P_BOB", name="Bob", email="bob@test.com", role="participant")
    db = MockDB([pA, pB])

    # 1. Create a 2-player tournament (1 match, Final)
    req = TournamentCreateRequest(
        name="Grand Finals",
        adminPlayerId="P_ALICE",
        game="prompt-mirror",
        levels=[1],
        players=[{"id": "P_ALICE", "name": "Alice"}, {"id": "P_BOB", "name": "Bob"}],
        bracket=[[
            {
                "roundIndex": 0,
                "matchIndex": 0,
                "playerA": {"id": "P_ALICE", "name": "Alice"},
                "playerB": {"id": "P_BOB", "name": "Bob"},
                "status": "ready",
            }
        ]],
    )
    t_res = create_tournament(req, db=db, current_admin=pA)
    tid = t_res["tournament"]["id"]

    # 2. Start subround 0
    start_subround(
        tid,
        "0:0",
        SubroundStartRequest(playerId="P_ALICE", index=0, level=1, hiddenPrompt="A crystal palace"),
        db=db,
        current_player=pA,
    )

    # 3. Submit prompts
    submit_subround_prompt(tid, "0:0", 0, SubroundPromptRequest(playerId="P_ALICE", prompt="A crystal palace"), db=db, current_player=pA)
    submit_subround_prompt(tid, "0:0", 0, SubroundPromptRequest(playerId="P_BOB", prompt="A glassy castle"), db=db, current_player=pB)

    # 4. Submit results: Alice scores 90, Bob scores 75
    submit_subround_result(
        tid, "0:0", 0, SubroundResultRequest(playerId="P_ALICE", score=90, feedback="Crisp"), db=db, current_player=pA
    )
    match_final = submit_subround_result(
        tid, "0:0", 0, SubroundResultRequest(playerId="P_BOB", score=75, feedback="Good"), db=db, current_player=pB
    )

    # Match and Tournament should be completed
    assert match_final["match"]["status"] == "done"
    assert match_final["match"]["winnerId"] == "P_ALICE"

    # Check Alice's profile stats
    alice_stats = get_player_tournament_stats(db, "P_ALICE", "prompt-mirror")
    assert alice_stats["matchesPlayed"] == 1
    assert alice_stats["matchesWon"] == 1
    assert alice_stats["totalMatchScore"] == 90
    assert alice_stats["tournamentsWon"] == 1
    assert alice_stats["bestRoundLabel"] == "Champion"
    assert alice_stats["byLevel"]["1"]["bestScore"] == 90

    # Check Bob's profile stats
    bob_stats = get_player_tournament_stats(db, "P_BOB", "prompt-mirror")
    assert bob_stats["matchesPlayed"] == 1
    assert bob_stats["matchesWon"] == 0
    assert bob_stats["totalMatchScore"] == 75
    assert bob_stats["tournamentsWon"] == 0
    assert bob_stats["bestRoundLabel"] == "Final"
    assert bob_stats["byLevel"]["1"]["bestScore"] == 75


def test_delete_player_removes_tournament_stats():
    """Verify that deleting a player cleans up their tournament statistics."""
    db = MockDB()
    pid = "P_DEL"
    record_player_tournament_event(db, pid, "prompt-mirror", "tournament-start")
    assert get_player_tournament_stats(db, pid, "prompt-mirror")["tournamentsPlayed"] == 1

    delete_player_tournament_stats(db, pid)
    assert get_player_tournament_stats(db, pid, "prompt-mirror")["tournamentsPlayed"] == 0
