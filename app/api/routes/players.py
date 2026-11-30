"""FastAPI Router for Player Profiles and Game Stats.

Matches the exact contract expected by www/app.js.
"""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy.orm import Session, joinedload

from app.db.session import get_db
from app.models.game_stat import PlayerGameStat
from app.models.player import Player, generate_player_id
from app.services.tournament_stats import (
    delete_player_tournament_stats,
    get_all_tournament_stats,
    record_player_tournament_event,
)

router = APIRouter(prefix="/api/players", tags=["Players & Profiles"])


# --- Schemas ---

class PlayerLoginRequest(BaseModel):
    id: Optional[str] = None
    name: Optional[str] = None
    deviceToken: Optional[str] = None
    force: bool = False


class PlayerResolveRequest(BaseModel):
    name: str


class PlayerCreateRequest(BaseModel):
    name: str
    role: str = "participant"
    email: Optional[str] = None
    deviceToken: Optional[str] = None


class PlayerLogoutRequest(BaseModel):
    id: Optional[str] = None
    deviceToken: Optional[str] = None


class PlayerEventRequest(BaseModel):
    playerId: str
    game: str = "prompt-mirror"
    type: str = "solo"
    score: Optional[int] = None
    level: Optional[int] = 1
    won: Optional[bool] = None
    stageLabel: Optional[str] = None
    stageRank: Optional[int] = None


class PlayerRoleRequest(BaseModel):
    playerId: Optional[str] = None
    id: Optional[str] = None
    role: str = "participant"
    adminPlayerId: Optional[str] = None
    admin_player_id: Optional[str] = None


class PlayerDeleteRequest(BaseModel):
    playerId: Optional[str] = None
    id: Optional[str] = None


# --- Endpoints ---

@router.get("")
def list_players(db: Session = Depends(get_db)):
    """List all registered players with their games/stats."""
    players = (
        db.query(Player)
        .options(joinedload(Player.game_stats))
        .order_by(Player.name.asc())
        .all()
    )
    all_tstats = get_all_tournament_stats(db)
    return {"players": [p.to_dict(all_tstats) for p in players]}


@router.get("/{player_id}")
def get_player(player_id: str, db: Session = Depends(get_db)):
    """Fetch player details by ID or Name; auto-provisions if accessed by name."""
    clean_id = player_id.strip()
    p = (
        db.query(Player)
        .options(joinedload(Player.game_stats))
        .filter(Player.id == clean_id)
        .first()
    )
    if not p:
        p = (
            db.query(Player)
            .options(joinedload(Player.game_stats))
            .filter(Player.name.ilike(clean_id))
            .first()
        )
    if not p and clean_id:
        # Auto-provision player if accessed by new name
        pid = generate_player_id()
        p = Player(
            id=pid,
            name=clean_id,
            email=f"{clean_id.lower().replace(' ', '.')}@dari.ai",
            role="participant",
        )
        db.add(p)
        db.commit()
        db.refresh(p)

    if p:
        all_tstats = get_all_tournament_stats(db)
        return {"ok": True, "player": p.to_dict(all_tstats)}
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown player ID.")


@router.post("/login")
def login_player(payload: PlayerLoginRequest, db: Session = Depends(get_db)):
    """Sign in as player by ID or Name."""
    query_id = (payload.id or "").strip()
    p = None
    if query_id:
        p = (
            db.query(Player)
            .options(joinedload(Player.game_stats))
            .filter(Player.id.ilike(query_id))
            .first()
        )
    if not p and payload.name:
        p = (
            db.query(Player)
            .options(joinedload(Player.game_stats))
            .filter(Player.name.ilike(payload.name.strip()))
            .first()
        )

    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown player ID.")

    if payload.deviceToken:
        p.device_token = payload.deviceToken
    p.last_active_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(p)

    all_tstats = get_all_tournament_stats(db)
    return {"ok": True, "status": "ok", "player": p.to_dict(all_tstats)}


@router.post("/resolve")
def resolve_player(payload: PlayerResolveRequest, db: Session = Depends(get_db)):
    """Finds an existing player by name or auto-provisions a new one."""
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Name is required.")

    p = (
        db.query(Player)
        .options(joinedload(Player.game_stats))
        .filter(Player.name.ilike(name))
        .first()
    )
    if not p:
        pid = generate_player_id()
        p = Player(
            id=pid,
            name=name,
            email=f"{name.lower().replace(' ', '.')}@dari.ai",
            role="participant",
        )
        db.add(p)
        db.commit()
        db.refresh(p)

    all_tstats = get_all_tournament_stats(db)
    return {"ok": True, "player": p.to_dict(all_tstats)}


@router.post("/create")
def create_player(payload: PlayerCreateRequest, db: Session = Depends(get_db)):
    """Explicitly creates a new player profile."""
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Name is required.")

    # Self-created players can only be participants; admin role can only be granted in DB or by an existing admin
    valid_role = "participant"
    email = payload.email.strip().lower() if payload.email else f"{name.lower().replace(' ', '.')}@dari.ai"

    # Ensure unique email if collision
    existing = db.query(Player).filter(Player.email == email).first()
    if existing:
        email = f"{name.lower().replace(' ', '.')}.{generate_player_id().lower()}@dari.ai"

    p = Player(
        id=generate_player_id(),
        name=name,
        email=email,
        role=valid_role,
        device_token=payload.deviceToken,
    )
    db.add(p)
    db.commit()
    db.refresh(p)

    all_tstats = get_all_tournament_stats(db)
    return {"ok": True, "player": p.to_dict(all_tstats)}


@router.post("/logout")
def logout_player(payload: Optional[PlayerLogoutRequest] = None):
    """Acknowledge player logout."""
    return {"ok": True}


@router.post("/event")
def record_event(payload: PlayerEventRequest, db: Session = Depends(get_db)):
    """Records gameplay event: solo rounds or tournament matches/levels/wins."""
    pid = payload.playerId.strip()
    p = db.get(Player, pid)
    if not p:
        p = db.query(Player).filter(Player.id.ilike(pid)).first()
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Player not found.")

    game_name = payload.game or "prompt-mirror"
    event_type = (payload.type or "solo").strip().lower()

    if event_type == "solo":
        level_num = payload.level or 1
        score_val = max(0, min(100, int(payload.score or 0)))

        # Find or create stat record
        stat = (
            db.query(PlayerGameStat)
            .filter(
                PlayerGameStat.player_id == p.id,
                PlayerGameStat.game == game_name,
                PlayerGameStat.level == level_num,
            )
            .first()
        )
        if not stat:
            stat = PlayerGameStat(
                player_id=p.id,
                game=game_name,
                level=level_num,
                rounds_played=1,
                high_score=score_val,
            )
            db.add(stat)
        else:
            stat.rounds_played += 1
            stat.high_score = max(stat.high_score, score_val)

        p.last_active_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(p)

    elif event_type in ("tournament-start", "match", "tournament-level", "tournament-won"):
        record_player_tournament_event(
            db=db,
            player_id=p.id,
            game=game_name,
            event_type=event_type,
            won=payload.won,
            stage_label=payload.stageLabel,
            stage_rank=payload.stageRank,
            score=payload.score,
            level=payload.level,
        )
        p.last_active_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(p)

    all_tstats = get_all_tournament_stats(db)
    return {"ok": True, "player": p.to_dict(all_tstats)}


@router.post("/role")
def update_role(payload: PlayerRoleRequest, db: Session = Depends(get_db)):
    """Toggles player role between 'admin' and 'participant'.

    SECURITY: Only an authenticated existing admin can change player roles.
    """
    admin_id = (payload.adminPlayerId or payload.admin_player_id or "").strip()
    if not admin_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: An admin ID is required to modify player roles.",
        )

    admin = db.get(Player, admin_id)
    if not admin:
        admin = db.query(Player).filter(Player.id.ilike(admin_id)).first()

    if not admin or admin.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: Only an existing admin can change player roles.",
        )

    pid = (payload.playerId or payload.id or "").strip()
    if not pid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Target player ID is required.",
        )

    p = db.get(Player, pid)
    if not p:
        p = db.query(Player).filter(Player.id.ilike(pid)).first()

    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Player not found.")

    p.role = "admin" if payload.role == "admin" else "participant"
    db.commit()
    db.refresh(p)

    all_tstats = get_all_tournament_stats(db)
    return {"ok": True, "player": p.to_dict(all_tstats)}


@router.post("/delete")
def delete_player(payload: PlayerDeleteRequest, db: Session = Depends(get_db)):
    """Deletes a player profile and associated stats."""
    pid = (payload.playerId or payload.id or "").strip()
    p = db.get(Player, pid)
    if not p:
        p = db.query(Player).filter(Player.id.ilike(pid)).first()
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Player not found.")

    delete_player_tournament_stats(db, p.id)
    db.delete(p)
    db.commit()
    return {"ok": True}

