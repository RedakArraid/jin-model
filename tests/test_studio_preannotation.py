from __future__ import annotations

import json

import fitz
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from jin_runtime.studio_api import create_studio_router
from jin_runtime.studio_preannotation import (
    MACHINE_PREANNOTATION_REVIEWER,
    generate_studio_preannotation,
    machine_draft_payload,
)
from jin_runtime.studio_store import StudioStore


def _order_pdf(path) -> bytes:
    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 72), "BON DE COMMANDE")
    page.insert_text((72, 110), "Numero de commande PO-12345")
    page.insert_text((72, 148), "Date 28/10/2026")
    document.save(path)
    document.close()
    return path.read_bytes()


def _extraction() -> dict:
    return {
        "document": {"type": "purchase_order"},
        "order": {
            "customer_order_number": {"value": "PO-12345"},
            "order_date": {"value": "2026-10-28", "raw_value": "28/10/2026"},
        },
    }


def test_source_backed_preannotation_emits_normalized_studio_frames(tmp_path):
    pdf_path = tmp_path / "commande.pdf"
    _order_pdf(pdf_path)

    result = generate_studio_preannotation(pdf_path, _extraction())

    assert result["fieldCount"] >= 3
    assert result["framedFieldCount"] >= 3
    assert result["unframedFieldCount"] == (
        result["fieldCount"] - result["framedFieldCount"]
    )
    order_number = next(
        field for field in result["fields"] if field["label"] == "ORDER_NUMBER"
    )
    assert order_number["evidence"]["page"] == 1
    assert all(0 <= value <= 1000 for value in order_number["evidence"]["bbox"])

    payload = machine_draft_payload(result)
    assert payload["status"] == "DRAFT"
    assert payload["reviewed_by"] == MACHINE_PREANNOTATION_REVIEWER


def test_full_extraction_uses_normalized_output_for_preannotation(tmp_path):
    pdf_path = tmp_path / "commande.pdf"
    _order_pdf(pdf_path)
    clean = _extraction()
    full = {"document": {"primary_document_type": "purchase_order"},
            "raw_text": "Source OCR", "normalized_output": clean}

    clean_result = generate_studio_preannotation(pdf_path, clean)
    full_result = generate_studio_preannotation(pdf_path, full)

    assert full_result["fields"] == clean_result["fields"]
    assert full_result["framedFieldCount"] == clean_result["framedFieldCount"]


def test_upload_saves_frames_and_reread_returns_unsaved_geometric_proposal(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("JIN_STUDIO_TOKEN", "studio-secret")
    pdf_path = tmp_path / "commande.pdf"
    pdf_bytes = _order_pdf(pdf_path)
    store = StudioStore(tmp_path / "studio")
    app = FastAPI()
    app.include_router(create_studio_router(store))
    client = TestClient(app)
    headers = {"Authorization": "Bearer studio-secret"}

    response = client.post(
        "/studio/documents",
        headers=headers,
        files={"file": ("commande.pdf", pdf_bytes, "application/pdf")},
        data={
            "extraction_json": json.dumps(_extraction()),
            "source_json": json.dumps({"application": "test"}),
        },
    )

    assert response.status_code == 201
    created = response.json()
    assert created["preannotation"]["status"] == "READY"
    assert created["preannotation"]["framedFieldCount"] >= 3
    assert created["latestAnnotation"]["reviewed_by"] == MACHINE_PREANNOTATION_REVIEWER
    assert any(
        field.get("evidence", {}).get("bbox")
        for field in created["latestAnnotation"]["field_annotations"]
    )

    document_id = created["documentId"]
    proposal = client.post(
        f"/studio/documents/{document_id}/preannotation",
        headers=headers,
        json={"extraction": _extraction()},
    )
    assert proposal.status_code == 200
    assert proposal.json()["framedFieldCount"] >= 3

    revisions = client.get(
        f"/studio/documents/{document_id}/annotations", headers=headers
    ).json()
    assert revisions["count"] == 1


def test_studio_full_extraction_contract_preserves_existing_documents(tmp_path, monkeypatch):
    monkeypatch.setenv("JIN_STUDIO_TOKEN", "studio-secret")
    pdf_path = tmp_path / "commande.pdf"
    pdf_bytes = _order_pdf(pdf_path)
    store = StudioStore(tmp_path / "studio")
    clean = _extraction()
    full = {"document": {"primary_document_type": "purchase_order"}, "raw_text": "source text",
            "tables": [{"data": [["A", "B"]]}], "normalized_output": clean}
    legacy = store.create_document(filename="ancien.pdf", pdf_bytes=pdf_bytes, extraction=clean)
    stored = store.create_document(filename="complet.pdf", pdf_bytes=pdf_bytes, extraction=full)
    original_annotation = store.save_annotation(
        legacy["documentId"], machine_draft_payload(generate_studio_preannotation(pdf_path, clean))
    )
    assert any(item["extraction"] == full for item in store.list_documents())
    assert all("extraction" not in item for item in store.list_documents(include_extraction=False))
    app = FastAPI()
    app.include_router(create_studio_router(store))
    schema = app.openapi()["paths"]["/studio/documents/{document_id}/extraction"]
    assert schema["get"]["responses"]["200"]["content"]["application/json"]["schema"]["required"] == ["normalized_output"]
    assert "409" in schema["get"]["responses"]
    assert "502" in schema["post"]["responses"]

    @app.post("/extract")
    async def extract(request: Request):
        form = await request.form()
        assert await form["file"].read() == pdf_bytes
        assert not request.query_params
        return full

    client = TestClient(app)
    headers = {"Authorization": "Bearer studio-secret"}
    path = f"/studio/documents/{legacy['documentId']}/extraction"
    assert client.get(path).status_code == 401
    assert client.post(path).status_code == 401
    assert client.get(path, headers=headers).status_code == 409
    result = client.post(path, headers=headers)
    assert result.status_code == 200
    assert result.json() == full
    assert result.headers["cache-control"] == "no-store"
    assert store.get_document(legacy["documentId"])["extraction"] == clean
    assert store.list_annotations(legacy["documentId"]) == [original_annotation]
    saved = client.get(f"/studio/documents/{stored['documentId']}/extraction", headers=headers)
    assert saved.status_code == 200
    assert saved.json() == full
    assert client.get("/studio/documents/jdoc-missing/extraction", headers=headers).status_code == 404
    assert client.post("/studio/documents/jdoc-missing/extraction", headers=headers).status_code == 404

    uploaded = client.post(
        "/studio/documents", headers=headers,
        files={"file": ("nouveau.pdf", pdf_bytes, "application/pdf")},
        data={"extraction_json": json.dumps(full)},
    )
    assert uploaded.status_code == 201
    assert uploaded.json()["preannotation"]["framedFieldCount"] >= 3
    uploaded_path = f"/studio/documents/{uploaded.json()['documentId']}/extraction"
    assert client.get(uploaded_path, headers=headers).json() == full

    store.create_user(username="reviewer", display_name="Reviewer", password="password123",
                      roles=["ADMIN"], created_by="test")
    session = TestClient(app)
    login = session.post("/studio/auth/login", json={"username": "reviewer", "password": "password123"})
    assert login.status_code == 200
    assert session.post(path).status_code == 403
    csrf = login.json()["user"]["csrfToken"]
    assert session.post(path, headers={"X-CSRF-Token": csrf}).json() == full


def test_studio_full_extraction_reports_an_unavailable_engine(tmp_path, monkeypatch):
    monkeypatch.setenv("JIN_STUDIO_TOKEN", "studio-secret")
    pdf_path = tmp_path / "commande.pdf"
    store = StudioStore(tmp_path / "studio")
    document = store.create_document(filename="commande.pdf", pdf_bytes=_order_pdf(pdf_path),
                                     extraction=_extraction())
    app = FastAPI()
    app.include_router(create_studio_router(store))
    client = TestClient(app)
    path = f"/studio/documents/{document['documentId']}/extraction"

    response = client.post(path, headers={"Authorization": "Bearer studio-secret"})

    assert response.status_code == 502
    assert store.get_document(document["documentId"])["extraction"] == _extraction()
    assert store.list_annotations(document["documentId"]) == []
