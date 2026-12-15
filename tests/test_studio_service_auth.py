from __future__ import annotations

from pathlib import Path
from datetime import datetime, timedelta, timezone
import sqlite3

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from jin_runtime.studio_api import create_studio_router
from jin_runtime.studio_service_auth import (
    configured_service_token,
    extraction_client_headers,
    rotate_service_token,
    service_token_file,
    service_token_status,
)
from jin_runtime.studio_security import (
    SERVICE_PERMISSIONS, StudioSecurityError, normalize_service_permissions, token_digest,
)
from jin_runtime.studio_store import StudioConflictError, StudioNotFoundError, StudioStore


def test_extraction_client_header_uses_only_explicit_token(monkeypatch):
    monkeypatch.delenv("JIN_EXTRACT_TOKEN", raising=False)
    monkeypatch.setenv("JIN_STUDIO_TOKEN", "broader-service-token")
    assert extraction_client_headers() == {}
    monkeypatch.setenv("JIN_EXTRACT_TOKEN", " extraction-test-token ")
    assert extraction_client_headers() == {"Authorization": "Bearer extraction-test-token"}


def test_service_token_permissions_default_to_extraction_and_reject_privilege_escalation():
    assert normalize_service_permissions(None) == ("extraction.run",)
    assert normalize_service_permissions(["studio.read", "extraction.run", "studio.read"]) == (
        "extraction.run", "studio.read",
    )
    for invalid in ([], "studio.read", ["*"], ["users.manage"], ["unknown"], [None]):
        with pytest.raises(StudioSecurityError):
            normalize_service_permissions(invalid)


def test_legacy_named_tokens_keep_permissions_and_new_tokens_are_limited(tmp_path):
    root = tmp_path / "studio"
    root.mkdir()
    legacy = "jst_legacy-test-token"
    with sqlite3.connect(root / "studio.sqlite3") as connection:
        connection.execute("""CREATE TABLE studio_service_tokens (
            token_id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL, created_by TEXT NOT NULL, created_at TEXT NOT NULL,
            expires_at TEXT, revoked_at TEXT
        )""")
        connection.execute("INSERT INTO studio_service_tokens VALUES (?, ?, ?, ?, ?, NULL, NULL)",
                           ("legacy-id", token_digest(legacy), "Ancien", "admin", "2026-01-01T00:00:00Z"))
    store = StudioStore(root)
    assert set(store.authenticate_service_token(legacy)["permissions"]) == SERVICE_PERMISSIONS
    new = store.create_service_token(name="Extraction", created_by="admin")
    assert new["permissions"] == ["extraction.run"]
    updated = store.update_service_token_permissions(new["tokenId"], ["studio.read"])
    assert updated["permissions"] == ["studio.read"]
    assert store.authenticate_service_token(new["token"])["permissions"] == ["studio.read"]
    with pytest.raises(StudioSecurityError):
        store.update_service_token_permissions(new["tokenId"], ["*"])
    assert store.authenticate_service_token(new["token"])["permissions"] == ["studio.read"]
    for corrupt in ('"*"', 'null', 'invalid'):
        with store._connect() as connection:
            connection.execute("UPDATE studio_service_tokens SET permissions_json=? WHERE token_id=?",
                               (corrupt, new["tokenId"]))
        assert store.authenticate_service_token(new["token"])["permissions"] == []
    store.revoke_service_token(new["tokenId"])
    with pytest.raises(StudioConflictError):
        store.update_service_token_permissions(new["tokenId"], ["extraction.run"])


def test_named_service_tokens_are_independent_hashed_and_revocable(tmp_path):
    store = StudioStore(tmp_path / "studio")
    expires = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    first = store.create_service_token(name="Integration A", expires_at=expires, created_by="admin")
    second = store.create_service_token(name="Integration B", created_by="admin")

    assert first["token"] != second["token"]
    assert store.authenticate_service_token(first["token"])["tokenId"] == first["tokenId"]
    assert store.authenticate_service_token(second["token"])["tokenId"] == second["tokenId"]
    assert all("token" not in item and "token_hash" not in item for item in store.list_service_tokens())
    with store._connect() as connection:
        row = connection.execute("SELECT token_hash FROM studio_service_tokens WHERE token_id=?",
                                 (first["tokenId"],)).fetchone()
        assert row["token_hash"] != first["token"]
        assert first["token"] not in str(tuple(row))
    store.revoke_service_token(first["tokenId"])
    assert store.authenticate_service_token(first["token"]) is None
    assert store.authenticate_service_token(second["token"]) is not None
    assert store.revoke_service_token(first["tokenId"])["status"] == "REVOKED"
    with pytest.raises(StudioConflictError):
        store.update_service_token_expiration(first["tokenId"], None)
    with pytest.raises(StudioNotFoundError):
        store.revoke_service_token("unknown")


def test_named_service_token_expiration_requires_a_future_timezone(tmp_path):
    store = StudioStore(tmp_path / "studio")
    for bad in ("invalid", "2026-12-15T12:00:00", "2020-01-01T00:00:00Z",
                "9999-12-31T23:59:59-14:00", 123):
        with pytest.raises(StudioSecurityError):
            store.create_service_token(name="Integration", expires_at=bad, created_by="admin")
    with pytest.raises(StudioSecurityError):
        store.create_service_token(name=" ", created_by="admin")
    token = store.create_service_token(name="Integration", created_by="admin")
    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    assert store.update_service_token_expiration(token["tokenId"], future)["expiresAt"]
    assert store.update_service_token_expiration(token["tokenId"], None)["expiresAt"] is None
    with store._connect() as connection:
        connection.execute("UPDATE studio_service_tokens SET expires_at=? WHERE token_id=?",
                           ("2020-01-01T00:00:00+00:00", token["tokenId"]))
    assert store.authenticate_service_token(token["token"]) is None
    with pytest.raises(StudioConflictError):
        store.update_service_token_expiration(token["tokenId"], future)


def test_service_token_creation_rolls_back_if_audit_fails(tmp_path):
    store = StudioStore(tmp_path / "studio")
    with store._connect() as connection:
        connection.execute("""CREATE TRIGGER reject_token_audit BEFORE INSERT ON studio_audit_events
                              WHEN NEW.action = 'service_token.create'
                              BEGIN SELECT RAISE(FAIL, 'audit unavailable'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="audit unavailable"):
        store.create_service_token(name="Client", created_by="admin", audit_actor={"username": "admin"})
    assert store.list_service_tokens() == []


def test_service_token_permission_update_rolls_back_if_audit_fails(tmp_path):
    store = StudioStore(tmp_path / "studio")
    token = store.create_service_token(name="Client", created_by="admin")
    with store._connect() as connection:
        connection.execute("""CREATE TRIGGER reject_permission_audit BEFORE INSERT ON studio_audit_events
                              WHEN NEW.action = 'service_token.update_permissions'
                              BEGIN SELECT RAISE(FAIL, 'audit unavailable'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="audit unavailable"):
        store.update_service_token_permissions(token["tokenId"], ["studio.read"],
                                               audit_actor={"username": "admin"})
    assert store.authenticate_service_token(token["token"])["permissions"] == ["extraction.run"]


def test_admin_manages_named_tokens_and_preserves_legacy_access(tmp_path, monkeypatch):
    monkeypatch.setenv("JIN_STUDIO_TOKEN", "existing-service-token")
    monkeypatch.delenv("JIN_STUDIO_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("JIN_STUDIO_SERVICE_TOKEN_FILE", raising=False)
    store = StudioStore(tmp_path / "studio")
    store.create_user(username="admin", display_name="Admin", password="password123",
                      roles=["ADMIN"], created_by="test")
    store.create_user(username="viewer", display_name="Viewer", password="password123",
                      roles=["VIEWER"], created_by="test")
    app = FastAPI()
    app.include_router(create_studio_router(store))

    @app.post("/extract")
    async def extract(request: Request):
        clean = {"schema_version": "jin-clean-extraction-v3"}
        return clean if request.query_params.get("view") == "clean" else {
            "raw_text": "OCR", "normalized_output": clean,
        }

    admin = TestClient(app)
    login = admin.post("/studio/auth/login", json={"username": "admin", "password": "password123"})
    csrf = {"X-CSRF-Token": login.json()["user"]["csrfToken"]}
    viewer = TestClient(app)
    viewer.post("/studio/auth/login", json={"username": "viewer", "password": "password123"})
    machine = TestClient(app)
    legacy_headers = {"Authorization": "Bearer existing-service-token"}
    assert machine.get("/studio/admin/service-tokens", headers=legacy_headers).status_code == 403
    assert viewer.get("/studio/admin/service-tokens").status_code == 403
    assert admin.post("/studio/admin/service-tokens", json={"name": "A"}).status_code == 403
    assert admin.post("/studio/admin/service-tokens", headers=csrf, json={"name": " "}).status_code == 422
    assert admin.post("/studio/admin/service-tokens", headers=csrf, json={"name": None}).status_code == 422

    first_response = admin.post("/studio/admin/service-tokens", headers=csrf,
                                json={"name": "Client A", "permissions": ["studio.read", "extraction.run"]})
    second_response = admin.post("/studio/admin/service-tokens", headers=csrf,
                                 json={"name": "Client B", "permissions": ["studio.read", "extraction.run"]})
    assert first_response.status_code == second_response.status_code == 201
    assert first_response.headers["cache-control"] == "no-store"
    first, second = first_response.json(), second_response.json()
    assert first["token"] != second["token"]
    listed = admin.get("/studio/admin/service-tokens").json()["items"]
    assert len(listed) == 2
    assert all("token" not in item and "token_hash" not in item for item in listed)
    assert machine.get("/studio/status", headers=legacy_headers).status_code == 200
    files = {"file": ("commande.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")}
    for token in (first["token"], second["token"]):
        headers = {"Authorization": f"Bearer {token}"}
        assert machine.get("/studio/status", headers=headers).status_code == 200
        assert machine.post("/studio/extract", files=files, headers=headers).status_code == 200
        assert machine.post("/studio/extract?view=clean", files=files, headers=headers).status_code == 200
        assert machine.get("/studio/admin/service-tokens", headers=headers).status_code == 403
    expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    update = admin.patch(f"/studio/admin/service-tokens/{second['tokenId']}", headers=csrf,
                         json={"expiresAt": expires})
    assert update.status_code == 200 and update.json()["expiresAt"]
    assert admin.patch(f"/studio/admin/service-tokens/{second['tokenId']}", headers=csrf,
                       json={"expiresAt": None}).json()["expiresAt"] is None
    assert admin.post(f"/studio/admin/service-tokens/{first['tokenId']}/revoke", headers=csrf,
                      json={"confirm": False}).status_code == 422
    revoked = admin.post(f"/studio/admin/service-tokens/{first['tokenId']}/revoke", headers=csrf,
                         json={"confirm": True})
    assert revoked.status_code == 200 and revoked.json()["status"] == "REVOKED"
    assert machine.get("/studio/status", headers={"Authorization": f"Bearer {first['token']}"}).status_code == 401
    assert machine.get("/studio/status", headers={"Authorization": f"Bearer {second['token']}"}).status_code == 200
    assert machine.get("/studio/status", headers=legacy_headers).status_code == 200
    assert admin.patch(f"/studio/admin/service-tokens/{first['tokenId']}", headers=csrf,
                       json={"expiresAt": None}).status_code == 409
    assert admin.post("/studio/admin/service-tokens/missing/revoke", headers=csrf,
                      json={"confirm": True}).status_code == 404
    for event in store.list_audit_events():
        assert first["token"] not in str(event) and second["token"] not in str(event)


def test_scoped_tokens_enforce_extraction_and_studio_access_independently(tmp_path, monkeypatch):
    monkeypatch.setenv("JIN_STUDIO_TOKEN", "legacy-test-token")
    store = StudioStore(tmp_path / "studio")
    store.create_user(username="admin", display_name="Admin", password="password123",
                      roles=["ADMIN"], created_by="test")
    extraction = store.create_service_token(name="Extraction", created_by="admin")
    reading = store.create_service_token(name="Lecture", created_by="admin", permissions=["studio.read"])
    app = FastAPI()
    app.include_router(create_studio_router(store))

    @app.post("/extract")
    async def extract(request: Request):
        clean = {"schema_version": "jin-clean-extraction-v3"}
        return clean if request.query_params.get("view") == "clean" else {
            "raw_text": "OCR", "normalized_output": clean,
        }

    client = TestClient(app)
    extraction_headers = {"Authorization": f"Bearer {extraction['token']}"}
    reading_headers = {"Authorization": f"Bearer {reading['token']}"}
    files = {"file": ("commande.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")}
    assert client.post("/studio/extract", files=files, headers=extraction_headers).status_code == 200
    assert client.post("/studio/extract?view=clean", files=files, headers=extraction_headers).status_code == 200
    assert client.get("/studio/status", headers=extraction_headers).status_code == 403
    assert client.get("/studio/documents", headers=extraction_headers).status_code == 403
    assert client.get("/studio/status", headers=reading_headers).status_code == 200
    assert client.post("/studio/extract", files=files, headers=reading_headers).status_code == 403
    login = client.post("/studio/auth/login", json={"username": "admin", "password": "password123"})
    assert login.status_code == 200
    assert client.get("/studio/status").status_code == 200
    assert client.get("/studio/status", headers=extraction_headers).status_code == 403
    csrf = {"X-CSRF-Token": login.json()["user"]["csrfToken"]}
    updated = client.patch(f"/studio/admin/service-tokens/{extraction['tokenId']}", headers=csrf,
                           json={"permissions": ["extraction.run", "studio.read"]})
    assert updated.status_code == 200
    assert client.get("/studio/status", headers=extraction_headers).status_code == 200
    assert client.patch(f"/studio/admin/service-tokens/{extraction['tokenId']}", headers=csrf,
                        json={"permissions": ["users.manage"]}).status_code == 422
    assert client.patch(f"/studio/admin/service-tokens/{extraction['tokenId']}", headers=csrf,
                        json={"permissions": None}).status_code == 422


TOKEN_ENVIRONMENTS = (
    "JIN_STUDIO_SERVICE_TOKEN",
    "JIN_STUDIO_TOKEN",
    "JIN_FEEDBACK_TOKEN",
)


def _use_file_backed_token(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    for name in TOKEN_ENVIRONMENTS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JIN_STUDIO_SERVICE_TOKEN_FILE", str(path))


def test_file_backed_service_token_is_created_once_and_shared(tmp_path, monkeypatch):
    token_path = tmp_path / "studio" / "service-token"
    _use_file_backed_token(monkeypatch, token_path)

    first = configured_service_token()
    second = configured_service_token()

    assert len(first) >= 32
    assert second == first
    assert token_path.read_text(encoding="utf-8").strip() == first
    assert service_token_file() == token_path.resolve()
    assert service_token_status() == {
        "configured": True,
        "source": "file",
        "rotatable": True,
        "mcpShared": True,
    }


def test_file_backed_service_token_rotation_revokes_previous_value(tmp_path, monkeypatch):
    token_path = tmp_path / "service-token"
    _use_file_backed_token(monkeypatch, token_path)
    previous = configured_service_token()

    rotated = rotate_service_token()

    assert rotated != previous
    assert configured_service_token() == rotated
    assert token_path.read_text(encoding="utf-8").strip() == rotated


def test_environment_service_token_can_be_replaced_inside_studio(
    tmp_path, monkeypatch
):
    token_path = tmp_path / "service-token"
    _use_file_backed_token(monkeypatch, token_path)
    monkeypatch.setenv("JIN_STUDIO_SERVICE_TOKEN", "managed-outside-studio")

    assert configured_service_token() == "managed-outside-studio"
    assert not token_path.exists()
    assert service_token_status() == {
        "configured": True,
        "source": "environment",
        "rotatable": True,
        "mcpShared": True,
    }
    rotated = rotate_service_token()

    assert rotated != "managed-outside-studio"
    assert token_path.read_text(encoding="utf-8").strip() == rotated
    assert configured_service_token() == rotated
    assert service_token_status() == {
        "configured": True,
        "source": "file",
        "rotatable": True,
        "mcpShared": True,
    }


def test_stale_file_does_not_override_environment_until_studio_rotation(
    tmp_path, monkeypatch
):
    token_path = tmp_path / "service-token"
    _use_file_backed_token(monkeypatch, token_path)
    token_path.write_text("stale-file-token-that-is-long-enough-to-be-valid\n", encoding="utf-8")
    monkeypatch.setenv("JIN_STUDIO_SERVICE_TOKEN", "current-environment-token")

    assert configured_service_token() == "current-environment-token"
    assert service_token_status()["source"] == "environment"

    rotated = rotate_service_token()

    assert configured_service_token() == rotated
    assert rotated != "stale-file-token-that-is-long-enough-to-be-valid"
    assert service_token_status()["source"] == "file"


def test_environment_service_token_needs_shared_storage_for_studio_rotation(
    monkeypatch,
):
    for name in TOKEN_ENVIRONMENTS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("JIN_STUDIO_SERVICE_TOKEN_FILE", raising=False)
    monkeypatch.setenv("JIN_STUDIO_SERVICE_TOKEN", "managed-without-shared-file")

    assert configured_service_token() == "managed-without-shared-file"
    assert service_token_status() == {
        "configured": True,
        "source": "environment",
        "rotatable": False,
        "mcpShared": True,
    }
    with pytest.raises(RuntimeError, match="SERVICE_TOKEN_FILE"):
        rotate_service_token()
