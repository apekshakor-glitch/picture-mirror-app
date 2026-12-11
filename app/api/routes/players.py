"""FastAPI Router for Authenticated Player Profiles and Game Stats."""

from datetime import datetime, timezone
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel
from sqlalchemy import String, cast, delete
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, joinedload

from app.core.config import Settings, get_settings
from app.core.security import (
    clear_session_cookies,
    is_authorized_founder_identity,
    is_verified_founder_admin,
    require_admin_mutating_player,
    require_authenticated_mutating_player,
    require_authenticated_player,
    require_csrf,
    revoke_session_token,
)
from app.db.session import get_db
from app.models.app_setting import AppSetting
from app.models.game_stat import PlayerGameStat
from app.models.player import Player
from app.models.round import Round
from app.services.auth_service import has_verified_google_sub
from app.services.tournament_stats import (
    delete_player_tournament_stats,
    get_all_tournament_stats,
    record_player_tournament_event,
)

router = APIRouter(prefix="/api/players", tags=["Players & Profiles"])
logger = logging.getLogger("dariai_picture_mirror.players")


# --- Schemas ---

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


class PlayerDeleteRequest(BaseModel):
    playerId: Optional[str] = None
    id: Optional[str] = None


def _other_active_admins_exist(db: Session, exclude_player_id: str) -> bool:
    """Lock admin rows in deterministic order and verify another verified founder admin exists."""
    q = db.query(Player).filter(Player.role == "admin").order_by(Player.id.asc())
    if hasattr(q, "with_for_update"):
        q = q.with_for_update()
    admins = q.all()
    return any(
        a.id != exclude_player_id
        and is_verified_founder_admin(a)
        for a in admins
    )


def _gaming_profile_view(player: Player, all_tstats: dict) -> dict:
    """Return strictly gaming-related profile data (no private email, Google ID, or account info)."""
    full = player.to_dict(all_tstats)
    return {
        "id": full["id"],
        "name": full["name"],
        "games": full.get("games", {}),
        "createdAt": full.get("createdAt"),
    }


def _sanitize_player_view(player: Player, viewer: Player, all_tstats: dict) -> dict:
    """Return player dictionary, redacting email/googleId for other non-admin viewers."""
    data = player.to_dict(all_tstats)
    if viewer.id != player.id and not is_verified_founder_admin(viewer):
        data["email"] = None
        data["googleId"] = None
    return data


# --- Endpoints ---

@router.get("")
def list_players(
    db: Session = Depends(get_db),
    _current_player: Player = Depends(require_authenticated_player),
):
    """List gaming profiles and stats for all players (no account credentials/emails exposed)."""
    players = (
        db.query(Player)
        .options(joinedload(Player.game_stats))
        .order_by(Player.name.asc())
        .all()
    )
    all_tstats = get_all_tournament_stats(db)
    return {"players": [_gaming_profile_view(p, all_tstats) for p in players]}


@router.get("/me")
def get_my_gaming_profile(
    db: Session = Depends(get_db),
    current_player: Player = Depends(require_authenticated_player),
):
    """Return ONLY the currently authenticated player's gaming profile from the verified session."""
    p = (
        db.query(Player)
        .options(joinedload(Player.game_stats))
        .filter(Player.id == current_player.id)
        .first()
    )
    player_row = p or current_player
    all_tstats = get_all_tournament_stats(db)
    return {"ok": True, "player": _gaming_profile_view(player_row, all_tstats)}


@router.get("/{player_id}")
def get_player(
    player_id: str,
    db: Session = Depends(get_db),
    _current_player: Player = Depends(require_authenticated_player),
):
    """Fetch an existing gaming profile by ID or Name (no account credentials/emails exposed)."""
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
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown player ID.")

    all_tstats = get_all_tournament_stats(db)
    return {"ok": True, "player": _gaming_profile_view(p, all_tstats)}


@router.post("/logout")
def logout_player(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    """Revoke current session persistently and clear session/CSRF cookies."""
    session_cookie = request.cookies.get(settings.SESSION_COOKIE_NAME)
    if session_cookie:
        require_csrf(request, settings)
        revoke_session_token(session_cookie, settings, db=db)
    clear_session_cookies(response, settings)
    return {"ok": True}


@router.post("/event")
def record_event(
    payload: PlayerEventRequest,
    db: Session = Depends(get_db),
    current_player: Player = Depends(require_authenticated_mutating_player),
):
    """Record gameplay event for the authenticated player (or any player when invoked by an admin)."""
    pid = payload.playerId.strip()
    p = db.get(Player, pid)
    if not p:
        p = db.query(Player).filter(Player.id.ilike(pid)).first()
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Player not found.")

    if current_player.id != p.id and not is_verified_founder_admin(current_player):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: You can only record events for your own player profile.",
        )

    game_name = payload.game or "prompt-mirror"
    event_type = (payload.type or "solo").strip().lower()

    if event_type == "solo":
        level_num = payload.level or 1
        score_val = max(0, min(100, int(payload.score or 0)))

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
    return {"ok": True, "player": _sanitize_player_view(p, current_player, all_tstats)}


@router.post("/role")
def update_role(
    payload: PlayerRoleRequest,
    db: Session = Depends(get_db),
    current_admin: Player = Depends(require_admin_mutating_player),
):
    """Toggle player role between 'admin' and 'participant' (authenticated admin session required)."""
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

    target_role = "admin" if payload.role == "admin" else "participant"
    if p.role == "admin":
        if target_role != "admin" and p.is_active is not False:
            if not _other_active_admins_exist(db, p.id):
                db.rollback()
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Cannot demote the last active administrator.",
                )
    else:
        pq = db.query(Player).filter(Player.id == p.id)
        if hasattr(pq, "with_for_update"):
            pq = pq.with_for_update()
        p = pq.first() or p

    if target_role == "admin" and not has_verified_google_sub(p.google_id):
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot promote an unverified account to administrator. Complete Google OAuth verification first.",
        )
    if target_role == "admin" and not is_authorized_founder_identity(p):
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: Only the verified founder account (founder@dariai.tech) can hold the Dari Admin role.",
        )

    was_admin = p.role == "admin"
    p.role = target_role
    if was_admin and target_role != "admin":
        history_key = f"admin_history_{p.id}"
        if db.get(AppSetting, history_key) is None:
            db.add(
                AppSetting(
                    key=history_key,
                    value="demoted_from_admin",
                    is_secret=False,
                    updated_by_player_id=current_admin.id,
                )
            )
    db.commit()
    db.refresh(p)

    all_tstats = get_all_tournament_stats(db)
    return {"ok": True, "player": _sanitize_player_view(p, current_admin, all_tstats)}


def _delete_player_records(db: Session, player: Player) -> None:
    """Delete a player and dependent rows without breaking on legacy UUID rounds.player_id."""
    if isinstance(db, Session):
        pid = player.id
        db.query(PlayerGameStat).filter(PlayerGameStat.player_id == pid).delete(synchronize_session=False)
        db.query(AppSetting).filter(AppSetting.updated_by_player_id == pid).update(
            {AppSetting.updated_by_player_id: None},
            synchronize_session=False,
        )
        # Cast rounds.player_id to text so legacy UUID schemas don't fail on string IDs like 'P2681'
        for rnd in db.query(Round).filter(cast(Round.player_id, String) == pid).all():
            db.delete(rnd)
        db.flush()
        db.execute(delete(Player).where(Player.id == pid))
        db.expire_all()
        db.commit()
    else:
        db.delete(player)
        db.commit()


@router.post("/delete")
def delete_player(
    payload: PlayerDeleteRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    current_player: Player = Depends(require_authenticated_mutating_player),
):
    """Delete a player profile (restricted to authenticated admins or the player themselves)."""
    pid = (payload.playerId or payload.id or "").strip()
    if not pid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Player ID is required.",
        )

    p = db.get(Player, pid)
    if not p:
        p = db.query(Player).filter(Player.id.ilike(pid)).first()
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Player not found.")

    if not is_verified_founder_admin(current_player) and current_player.id != p.id:
        logger.warning(
            "Forbidden delete attempt: actor=%s role=%s target=%s",
            current_player.id,
            current_player.role,
            p.id,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: Only admins can delete other player profiles.",
        )

    if p.role == "admin" and p.is_active is not False and not _other_active_admins_exist(db, p.id):
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot delete the last active administrator.",
        )

    is_self_delete = current_player.id == p.id
    try:
        delete_player_tournament_stats(db, p.id)
        _delete_player_records(db, p)
        logger.info(
            "Deleted player profile: target=%s actor=%s self_delete=%s",
            p.id,
            current_player.id,
            is_self_delete,
        )
    except IntegrityError as exc:
        db.rollback()
        logger.warning("IntegrityError deleting player %s: %s", p.id, exc)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot delete player profile because dependent records prevented deletion.",
        ) from exc
    except SQLAlchemyError as exc:
        db.rollback()
        logger.exception("SQLAlchemyError deleting player %s", p.id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while deleting player profile.",
        ) from exc

    if is_self_delete:
        revoke_session_token(request.cookies.get(settings.SESSION_COOKIE_NAME), settings, db=db)
        clear_session_cookies(response, settings)

    return {"ok": True, "selfDeleted": is_self_delete}
