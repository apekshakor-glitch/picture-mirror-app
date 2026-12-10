"""Tests for Picture API placeholder routes with authentication and CSRF protection."""

import time
from unittest.mock import MagicMock, patch
from fastapi.testclient import TestClient

from app.api.routes.pictures import get_picture_service
from app.core.config import get_settings
from app.db.session import get_db
from app.models.player import Player
from tests.test_player_roles import MockPlayerDB


def _auth_client(client: TestClient):
    player = Player(id="P_PIC", name="Pic User", email="pic@gmail.com", role="participant", google_id="sub-pic")
    db = MockPlayerDB([player])
    settings = get_settings()
    claims = {
        "iss": "https://accounts.google.com",
        "aud": settings.get_google_client_id(),
        "sub": "sub-pic",
        "email": "pic@gmail.com",
        "email_verified": True,
        "name": "Pic User",
        "exp": int(time.time()) + 3600,
    }
    return db, claims


def test_list_pictures_placeholder(client: TestClient) -> None:
    """Test that GET /api/v1/pictures requires auth and returns a documented empty list."""
    mock_service = MagicMock()
    mock_service.list_pictures.return_value = []

    from app.main import app

    db, claims = _auth_client(client)
    app.dependency_overrides[get_picture_service] = lambda: mock_service
    app.dependency_overrides[get_db] = lambda: db
    try:
        assert client.get("/api/v1/pictures").status_code == 401

        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=claims):
            assert client.post("/api/auth/google", json={"credential": "pic.jwt"}).status_code == 200

        response = client.get("/api/v1/pictures")
        assert response.status_code == 200
        data = response.json()
        assert data["items"] == []
        assert data["total"] == 0
        assert "Placeholder" in data["note"]
    finally:
        app.dependency_overrides.clear()


def test_process_picture_placeholder(client: TestClient) -> None:
    """Test that POST /api/v1/pictures/process enforces auth + CSRF and returns 202 when authorized."""
    mock_service = MagicMock()
    mock_service.request_picture_processing.return_value = {
        "status": "pending_implementation",
        "message": "Picture mirror processing pipeline is queued for future development.",
        "requested_filename": "portrait.jpg",
    }

    from app.main import app

    db, claims = _auth_client(client)
    app.dependency_overrides[get_picture_service] = lambda: mock_service
    app.dependency_overrides[get_db] = lambda: db
    try:
        payload = {
            "filename": "portrait.jpg",
            "content_type": "image/jpeg",
            "style_preset": "cyberpunk_mirror",
        }
        assert client.post("/api/v1/pictures/process", json=payload).status_code in (401, 403)

        with patch("app.core.security.google_id_token.verify_oauth2_token", return_value=claims):
            assert client.post("/api/auth/google", json={"credential": "pic.jwt"}).status_code == 200

        # Missing CSRF header -> 403
        assert client.post("/api/v1/pictures/process", json=payload).status_code == 403

        csrf = client.cookies.get("dariai_csrf")
        response = client.post(
            "/api/v1/pictures/process",
            json=payload,
            headers={"X-CSRF-Token": csrf},
        )
        assert response.status_code == 202
        data = response.json()
        assert data["status"] == "pending_implementation"
        assert data["requested_filename"] == "portrait.jpg"
    finally:
        app.dependency_overrides.clear()
