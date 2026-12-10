"""Tests for the root endpoint GET / and GET /api."""

from fastapi.testclient import TestClient


def test_read_root_api(client: TestClient) -> None:
    """Test that GET /api returns a 200 with service information and environment."""
    response = client.get("/api")
    assert response.status_code == 200
    data = response.json()
    assert "message" in data
    assert "DaRI AI Picture Mirror API" in data["message"]
    assert data["environment"] == "test"
    assert data["version"] == "0.1.0"


def test_read_root_web(client: TestClient) -> None:
    """Test that GET / returns 200 with the arcade web app index.html and legal footer links."""
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers.get("content-type", "")
    assert "DaRI AI" in response.text
    assert 'href="/privacy-policy"' in response.text
    assert 'href="/terms-of-service"' in response.text


def test_public_privacy_policy_page(client: TestClient) -> None:
    """Test that GET and HEAD /privacy-policy are publicly accessible without Google login."""
    client.cookies.clear()
    head_resp = client.head("/privacy-policy")
    assert head_resp.status_code == 200
    assert "text/html" in head_resp.headers.get("content-type", "")
    response = client.get("/privacy-policy")
    assert response.status_code == 200
    assert "text/html" in response.headers.get("content-type", "")
    assert "Privacy Policy" in response.text
    assert "https://dariai.in" in response.text
    assert "dariai_session" in response.text
    assert "Amazon RDS" in response.text
    assert "Amazon S3" in response.text


def test_public_terms_of_service_page(client: TestClient) -> None:
    """Test that GET and HEAD /terms-of-service are publicly accessible without Google login."""
    client.cookies.clear()
    head_resp = client.head("/terms-of-service")
    assert head_resp.status_code == 200
    assert "text/html" in head_resp.headers.get("content-type", "")
    response = client.get("/terms-of-service")
    assert response.status_code == 200
    assert "text/html" in response.headers.get("content-type", "")
    assert "Terms of Service" in response.text
    assert "https://dariai.in" in response.text
    assert 'href="/privacy-policy"' in response.text
