"""Regression tests for real SQLAlchemy player deletion across standard and legacy UUID rounds schemas."""

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request
from starlette.responses import Response

import app.models  # noqa: F401
from app.api.routes.players import PlayerDeleteRequest, delete_player
from app.core.config import get_settings
from app.models.app_setting import AppSetting
from app.models.attempt import Attempt
from app.models.base import Base
from app.models.challenge import Challenge
from app.models.game_stat import PlayerGameStat
from app.models.job import Job
from app.models.player import Player
from app.models.result import Result
from app.models.round import Round


def _dummy_request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/api/players/delete", "headers": []})


def test_delete_player_cascades_cleanly_in_sqlalchemy():
    """Deleting a player removes game stats, rounds/attempts/results/jobs, and nulls app_settings."""
    engine = create_engine("sqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    db = Session()
    try:
        admin = Player(
            id="P1835",
            email="founder@dariai.tech",
            name="Founder",
            role="admin",
            google_id="100710738268802576074",
        )
        target = Player(
            id="P2681",
            email="player2681@gmail.com",
            name="Player 2681",
            role="participant",
            google_id="sub-2681",
        )
        ch = Challenge(
            theme="space",
            difficulty="easy",
            title="planet",
            reference_image_s3_key="challenges/p2681.png",
            metadata_json={},
        )
        db.add_all([admin, target, ch])
        db.commit()

        db.add(PlayerGameStat(player_id="P2681", game="prompt-mirror", level=1, rounds_played=3, high_score=88))
        db.add(AppSetting(key="sample_setting", value="val", is_secret=False, updated_by_player_id="P2681"))
        rnd = Round(player_id="P2681", challenge_id=ch.id, selected_difficulty="easy", status="completed")
        db.add(rnd)
        db.flush()
        att = Attempt(round_id=rnd.id, prompt_text="saturn", generation_status="completed", status="completed")
        db.add(att)
        db.flush()
        res = Result(
            attempt_id=att.id,
            score=88,
            score_category="Green",
            feedback="Great",
            ai_provider="openai",
            model_name="gpt-4o-mini",
            model_version="1",
            rubric_version="1",
            usage_metadata={},
            judging_status="completed",
        )
        job = Job(job_type="image_judging", status="completed", attempt_id=att.id)
        db.add_all([res, job])
        db.commit()

        out = delete_player(
            PlayerDeleteRequest(playerId="P2681"),
            _dummy_request(),
            Response(),
            db=db,
            settings=get_settings(),
            current_player=admin,
        )
        assert out == {"ok": True, "selfDeleted": False}
        assert db.get(Player, "P2681") is None
        assert db.query(PlayerGameStat).filter(PlayerGameStat.player_id == "P2681").count() == 0
        assert db.query(Round).count() == 0
        assert db.query(Attempt).count() == 0
        assert db.query(Result).count() == 0
        assert db.query(Job).count() == 0
        setting = db.get(AppSetting, "sample_setting")
        assert setting is not None
        assert setting.updated_by_player_id is None
    finally:
        db.close()


def test_delete_player_succeeds_when_rounds_has_legacy_uuid_player_id():
    """Deleting a player succeeds even when legacy rounds.player_id holds UUID type without FK."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        # Simulate legacy RDS schema where 002_game_schema left rounds.player_id as UUID
        conn.execute(text("DROP TABLE jobs"))
        conn.execute(text("DROP TABLE results"))
        conn.execute(text("DROP TABLE attempts"))
        conn.execute(text("DROP TABLE rounds"))
        conn.execute(
            text(
                "CREATE TABLE rounds ("
                "id CHAR(32) PRIMARY KEY, "
                "player_id UUID NOT NULL, "
                "challenge_id CHAR(32) NOT NULL, "
                "selected_difficulty VARCHAR(16) NOT NULL, "
                "status VARCHAR(32) NOT NULL, "
                "started_at DATETIME, "
                "completed_at DATETIME, "
                "created_at DATETIME NOT NULL, "
                "updated_at DATETIME NOT NULL)"
            )
        )

    Session = sessionmaker(bind=engine, expire_on_commit=False)
    db = Session()
    try:
        admin = Player(
            id="P1835",
            email="founder@dariai.tech",
            name="Founder",
            role="admin",
            google_id="100710738268802576074",
        )
        target = Player(
            id="P4873",
            email="player4873@gmail.com",
            name="Player 4873",
            role="participant",
            google_id="sub-4873",
        )
        db.add_all([admin, target])
        db.commit()

        out = delete_player(
            PlayerDeleteRequest(playerId="P4873"),
            _dummy_request(),
            Response(),
            db=db,
            settings=get_settings(),
            current_player=admin,
        )
        assert out == {"ok": True, "selfDeleted": False}
        assert db.get(Player, "P4873") is None
    finally:
        db.close()
