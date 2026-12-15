"""Authenticated HTTP API for JIN Studio annotation workflows."""
from __future__ import annotations

import hmac
import json
import os
from dataclasses import replace
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPBearer
from starlette.concurrency import run_in_threadpool

from jin_runtime.studio_contract import FIELD_CATALOG, StudioContractError
from jin_runtime.studio_masks import StudioMaskError
from jin_runtime.studio_preannotation import (
    generate_studio_preannotation,
    machine_draft_payload,
)
from jin_runtime.studio_security import (
    ROLE_PERMISSIONS,
    SERVICE_PERMISSIONS,
    StudioPrincipal,
    StudioSecurityError,
    password_min_length,
    service_principal,
    session_duration_hours,
)
from jin_runtime.studio_service_auth import (
    configured_service_token,
    rotate_service_token,
    service_token_status,
)
from jin_runtime.studio_region_text import StudioRegionError, extract_pdf_region_text
from jin_runtime.studio_store import MAX_PDF_BYTES, StudioConflictError, StudioNotFoundError, StudioStore


_FULL_EXTRACTION_RESPONSE = {
    "description": "Complete JIN-model extraction, including the canonical normalized output.",
    "content": {"application/json": {"schema": {
        "type": "object",
        "required": ["normalized_output"],
        "properties": {"normalized_output": {"type": "object"}},
        "anyOf": [{"required": [key]} for key in ("raw_text", "pages", "tables")],
        "additionalProperties": True,
    }}},
}
_STUDIO_BEARER_SCHEME = HTTPBearer(scheme_name="StudioBearer", auto_error=False)


def _is_full_extraction(extraction: Any) -> bool:
    return (
        isinstance(extraction, dict)
        and isinstance(extraction.get("normalized_output"), dict)
        and any(key in extraction for key in ("raw_text", "pages", "tables"))
    )


def _configured_service_token() -> str:
    return configured_service_token()


def _cookie_name() -> str:
    return str(os.getenv("JIN_STUDIO_SESSION_COOKIE") or "jin_studio_session").strip()


def _cookie_secure(request: Request) -> bool:
    configured = str(os.getenv("JIN_STUDIO_COOKIE_SECURE") or "auto").strip().lower()
    if configured in {"1", "true", "yes", "on"}:
        return True
    if configured in {"0", "false", "no", "off"}:
        return False
    forwarded = str(request.headers.get("x-forwarded-proto") or "").lower()
    return request.url.scheme == "https" or forwarded == "https"


def _client_ip(request: Request) -> str:
    forwarded = str(request.headers.get("x-forwarded-for") or "").split(",", 1)[0]
    if forwarded.strip():
        return forwarded.strip()[:128]
    return str(request.client.host if request.client else "")[:128]


def _internal_extraction_auth(request: Request) -> dict[str, str]:
    authorization = request.headers.get("authorization")
    if authorization:
        return {"Authorization": authorization}
    session = request.cookies.get(_cookie_name())
    headers = {"Cookie": f"{_cookie_name()}={session}"} if session else {}
    if request.headers.get("x-csrf-token"):
        headers["X-CSRF-Token"] = request.headers["x-csrf-token"]
    return headers


def _authenticate_bearer(request: Request, repository: StudioStore) -> StudioPrincipal:
    expected = _configured_service_token()
    header = str(request.headers.get("authorization") or "").strip()
    scheme, _, supplied = header.partition(" ")
    if scheme.lower() == "bearer" and supplied:
        supplied = supplied.strip()
        token = repository.authenticate_service_token(supplied)
        if token:
            return replace(service_principal(), user_id=f"service:{token['tokenId']}",
                           username=f"token:{token['name']}", display_name=token["name"],
                           permissions=frozenset(token["permissions"]))
        if expected and hmac.compare_digest(supplied, expected):
            return service_principal()

    raise HTTPException(
        status_code=401,
        detail="Authentification JIN Studio requise",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _authenticate(request: Request, repository: StudioStore) -> StudioPrincipal:
    if request.headers.get("authorization"):
        return _authenticate_bearer(request, repository)
    session_token = str(request.cookies.get(_cookie_name()) or "").strip()
    if session_token:
        principal = repository.resolve_session(session_token)
        if principal is not None:
            return principal
    return _authenticate_bearer(request, repository)


def _authorize(
    request: Request,
    repository: StudioStore,
    permission: str,
    *,
    csrf: bool = False,
) -> StudioPrincipal:
    principal = _authenticate(request, repository)
    if not principal.allows(permission):
        raise HTTPException(status_code=403, detail="Droit insuffisant pour cette action")
    if csrf and principal.auth_type == "session":
        supplied = str(request.headers.get("x-csrf-token") or "").strip()
        if not supplied or not hmac.compare_digest(supplied, principal.csrf_token):
            raise HTTPException(status_code=403, detail="Protection CSRF invalide")
    return principal


def _json_object(raw: str, *, field: str) -> dict[str, Any]:
    if not str(raw or "").strip():
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"{field} is not valid JSON") from exc
    if not isinstance(value, dict):
        raise HTTPException(status_code=400, detail=f"{field} must be a JSON object")
    return value


async def _request_json_object(request: Request, *, field: str) -> dict[str, Any]:
    try:
        value = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"{field} is not valid JSON") from exc
    if not isinstance(value, dict):
        raise HTTPException(status_code=400, detail=f"{field} must be a JSON object")
    return value


def _audit(
    repository: StudioStore,
    request: Request,
    principal: StudioPrincipal,
    action: str,
    target_type: str,
    target_id: str = "",
    details: dict[str, Any] | None = None,
) -> None:
    repository.record_audit(
        actor_user_id=principal.user_id,
        actor_username=principal.username,
        action=action,
        target_type=target_type,
        target_id=target_id,
        details=details,
        client_ip=_client_ip(request),
    )


def create_studio_router(store: StudioStore | None = None) -> APIRouter:
    repository = store or StudioStore()
    router = APIRouter(prefix="/studio", tags=["jin-studio"])

    @router.get("/auth/config")
    def auth_config() -> dict[str, Any]:
        return {
            "passwordMinLength": password_min_length(),
            "roles": [
                {"code": role, "permissions": sorted(permissions)}
                for role, permissions in ROLE_PERMISSIONS.items()
            ],
            "hasUsers": repository.user_count() > 0,
            "serviceAccessConfigured": bool(_configured_service_token()),
            "serviceTokenPermissions": sorted(SERVICE_PERMISSIONS),
            "mcpEndpoint": "/mcp",
        }

    @router.post("/auth/login")
    async def login(request: Request) -> JSONResponse:
        payload = await _request_json_object(request, field="Connexion")
        username = str(payload.get("username") or "").strip().lower()
        user = repository.authenticate_user(username, str(payload.get("password") or ""))
        if user is None:
            repository.record_audit(
                actor_username=username or "unknown",
                action="auth.login_failed",
                target_type="session",
                client_ip=_client_ip(request),
            )
            raise HTTPException(status_code=401, detail="Identifiants invalides")
        token, principal = repository.create_session(
            user["userId"],
            client_ip=_client_ip(request),
            user_agent=str(request.headers.get("user-agent") or ""),
        )
        _audit(repository, request, principal, "auth.login", "session")
        response = JSONResponse({"user": principal.public(include_csrf=True)})
        response.set_cookie(
            key=_cookie_name(),
            value=token,
            max_age=60 * 60 * session_duration_hours(),
            httponly=True,
            secure=_cookie_secure(request),
            samesite="strict",
            path="/",
        )
        return response

    @router.get("/auth/me")
    def current_user(request: Request) -> dict[str, Any]:
        principal = _authenticate(request, repository)
        if principal.auth_type != "session":
            raise HTTPException(status_code=403, detail="Une session utilisateur est requise")
        return {"user": principal.public(include_csrf=True)}

    @router.post("/auth/logout")
    def logout(request: Request) -> JSONResponse:
        principal = _authorize(request, repository, "studio.read", csrf=True)
        if principal.auth_type == "session":
            _audit(repository, request, principal, "auth.logout", "session")
            repository.revoke_session(principal.session_hash)
        response = JSONResponse({"loggedOut": True})
        response.delete_cookie(_cookie_name(), path="/")
        return response

    @router.post("/auth/change-password")
    async def change_password(request: Request) -> dict[str, Any]:
        principal = _authorize(request, repository, "studio.read", csrf=True)
        if principal.auth_type != "session":
            raise HTTPException(status_code=403, detail="Une session utilisateur est requise")
        payload = await _request_json_object(request, field="Mot de passe")
        if not repository.verify_user_password(
            principal.user_id, str(payload.get("currentPassword") or "")
        ):
            raise HTTPException(status_code=422, detail="Mot de passe actuel incorrect")
        try:
            repository.set_user_password(
                principal.user_id, str(payload.get("newPassword") or "")
            )
        except StudioSecurityError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _audit(repository, request, principal, "user.password_change", "user", principal.user_id)
        return {"updated": True, "reauthenticationRequired": True}

    @router.get("/status")
    def studio_status(request: Request) -> dict[str, Any]:
        _authorize(request, repository, "studio.read")
        return {"enabled": True, "annotationSchemaVersion": 2, **repository.status()}

    @router.get("/field-catalog")
    def field_catalog(request: Request) -> dict[str, Any]:
        _authorize(request, repository, "studio.read")
        return {"fields": list(FIELD_CATALOG)}

    @router.post("/extract", dependencies=[Depends(_STUDIO_BEARER_SCHEME)], responses={
        200: {
            "description": "Complete JIN-model JSON, or normalized JSON when view=clean.",
            "content": {"application/json": {"schema": {"anyOf": [
                _FULL_EXTRACTION_RESPONSE["content"]["application/json"]["schema"],
                {"type": "object", "required": ["schema_version"],
                 "properties": {"schema_version": {"type": "string"}},
                 "additionalProperties": True},
            ]}}},
        },
        502: {"description": "JIN-model did not return valid extraction JSON."},
    })
    async def extract_uploaded_document(
        request: Request,
        file: UploadFile = File(...),
        view: Literal["full", "clean"] = "full",
        schema_json_value: str | None = Form(default=None, alias="schema_json"),
        document_type: str | None = Form(default=None),
    ) -> JSONResponse:
        principal = _authenticate_bearer(request, repository)
        if not principal.allows("extraction.run"):
            raise HTTPException(status_code=403, detail="Droit insuffisant pour cette action")
        pdf = await file.read(MAX_PDF_BYTES + 1)
        if not pdf.startswith(b"%PDF-"):
            raise HTTPException(status_code=422, detail="JIN Studio accepts PDF documents only")
        if len(pdf) > MAX_PDF_BYTES:
            raise HTTPException(status_code=413, detail="PDF exceeds the 100 MB limit")
        form = {key: value for key, value in (
            ("schema_json", schema_json_value), ("document_type", document_type),
        ) if value is not None}
        try:
            transport = httpx.ASGITransport(app=request.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://jin-runtime") as client:
                response = await client.post(
                    "/extract",
                    params={"view": "clean"} if view == "clean" else None,
                    headers=_internal_extraction_auth(request),
                    files={"file": (file.filename or "document.pdf", pdf, "application/pdf")},
                    data=form,
                    timeout=None,
                )
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail="Extraction JIN-model indisponible") from exc
        if response.status_code in {400, 413, 415, 422}:
            try:
                error = response.json()
            except ValueError:
                error = {}
            detail = error.get("detail") if isinstance(error, dict) else None
            raise HTTPException(status_code=response.status_code, detail=detail or "PDF invalide")
        if response.status_code != 200:
            raise HTTPException(status_code=502, detail="Extraction JIN-model impossible")
        try:
            extraction = response.json()
        except ValueError as exc:
            raise HTTPException(status_code=502, detail="Réponse JIN-model non JSON") from exc
        if not isinstance(extraction, dict) or (
            view == "full" and not _is_full_extraction(extraction)
        ) or (
            view == "clean" and not isinstance(extraction.get("schema_version"), str)
        ):
            raise HTTPException(status_code=502, detail="Réponse JIN-model incomplète")
        return JSONResponse(extraction, headers={"Cache-Control": "no-store"})

    @router.post("/documents", status_code=201)
    async def create_document(
        request: Request,
        file: UploadFile = File(...),
        extraction_json: str = Form("{}"),
        source_json: str = Form("{}"),
    ) -> dict[str, Any]:
        principal = _authorize(request, repository, "documents.write", csrf=True)
        extraction = _json_object(extraction_json, field="extraction_json")
        source = _json_object(source_json, field="source_json")
        try:
            document = repository.create_document(
                filename=file.filename or "document.pdf",
                pdf_bytes=await file.read(),
                extraction=extraction,
                source=source,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        preannotation: dict[str, Any] | None = None
        preannotation_warning = ""
        if extraction:
            try:
                preannotation = await run_in_threadpool(
                    generate_studio_preannotation,
                    repository.pdf_path(document["documentId"]),
                    extraction,
                )
                if preannotation["fields"]:
                    repository.save_annotation(
                        document["documentId"],
                        machine_draft_payload(preannotation),
                    )
                    document = repository.get_document(document["documentId"])
            except Exception:  # optional enrichment must never lose the uploaded PDF
                preannotation_warning = (
                    "Le document a été créé, mais ses cadres automatiques n'ont pas "
                    "pu être localisés. Relancez la relecture JIN-model."
                )
        _audit(
            repository,
            request,
            principal,
            "document.create",
            "document",
            document["documentId"],
            {
                "filename": document["filename"],
                "preannotationFieldCount": int(
                    (preannotation or {}).get("fieldCount") or 0
                ),
                "preannotationFramedFieldCount": int(
                    (preannotation or {}).get("framedFieldCount") or 0
                ),
                "preannotationWarning": bool(preannotation_warning),
            },
        )
        document["preannotation"] = {
            "status": (
                "READY"
                if preannotation and preannotation.get("fields")
                else "UNAVAILABLE"
            ),
            "fieldCount": int((preannotation or {}).get("fieldCount") or 0),
            "framedFieldCount": int(
                (preannotation or {}).get("framedFieldCount") or 0
            ),
            **({"warning": preannotation_warning} if preannotation_warning else {}),
        }
        return document

    @router.get("/documents")
    def list_documents(request: Request, status: str = "", limit: int = 200) -> dict[str, Any]:
        _authorize(request, repository, "studio.read")
        documents = repository.list_documents(status=status, limit=limit, include_extraction=False)
        summaries = [
            {key: value for key, value in document.items() if key != "extraction"}
            for document in documents
        ]
        return {"items": summaries, "count": len(summaries)}

    @router.get("/documents/{document_id}")
    def get_document(document_id: str, request: Request) -> dict[str, Any]:
        _authorize(request, repository, "studio.read")
        try:
            return repository.get_document(document_id)
        except StudioNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Studio document not found") from exc

    @router.get("/documents/{document_id}/extraction", responses={
        200: _FULL_EXTRACTION_RESPONSE,
        409: {"description": "No full extraction is stored for this document."},
    })
    def get_document_extraction(document_id: str, request: Request) -> JSONResponse:
        _authorize(request, repository, "studio.read")
        try:
            document = repository.get_document(document_id)
        except StudioNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Studio document not found") from exc
        extraction = document.get("extraction") or {}
        if not _is_full_extraction(extraction):
            raise HTTPException(
                status_code=409,
                detail="Extraction complète non enregistrée ; relancer l'extraction du document",
            )
        return JSONResponse(extraction, headers={"Cache-Control": "no-store"})

    @router.post("/documents/{document_id}/extraction", responses={
        200: _FULL_EXTRACTION_RESPONSE,
        502: {"description": "JIN-model did not return a full extraction."},
    })
    async def extract_studio_document(document_id: str, request: Request) -> JSONResponse:
        principal = _authorize(request, repository, "studio.read", csrf=True)
        if not principal.allows("extraction.run"):
            raise HTTPException(status_code=403, detail="Droit insuffisant pour cette action")
        try:
            document = repository.get_document(document_id)
            pdf_path = repository.pdf_path(document_id)
        except StudioNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Studio document not found") from exc
        try:
            transport = httpx.ASGITransport(app=request.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://jin-runtime") as client:
                with pdf_path.open("rb") as pdf:
                    response = await client.post(
                        "/extract",
                        headers=_internal_extraction_auth(request),
                        files={"file": (document["filename"], pdf, "application/pdf")},
                        timeout=None,
                    )
        except (OSError, httpx.HTTPError) as exc:
            raise HTTPException(status_code=502, detail="Extraction JIN-model indisponible") from exc
        if response.status_code != 200:
            raise HTTPException(status_code=502, detail="Extraction JIN-model impossible")
        try:
            extraction = response.json()
        except ValueError as exc:
            raise HTTPException(status_code=502, detail="Réponse JIN-model non JSON") from exc
        if not _is_full_extraction(extraction):
            raise HTTPException(status_code=502, detail="Réponse JIN-model incomplète")
        _audit(repository, request, principal, "document.extract", "document", document_id,
               {"saved": False})
        return JSONResponse(extraction, headers={"Cache-Control": "no-store"})

    @router.get("/documents/{document_id}/pdf")
    def get_document_pdf(document_id: str, request: Request) -> FileResponse:
        _authorize(request, repository, "studio.read")
        try:
            document = repository.get_document(document_id)
            path = repository.pdf_path(document_id)
        except StudioNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Studio document not found") from exc
        return FileResponse(
            path,
            media_type="application/pdf",
            filename=document["filename"],
            content_disposition_type="inline",
        )

    @router.post("/documents/{document_id}/region-text")
    async def document_region_text(document_id: str, request: Request) -> dict[str, Any]:
        """Read the value inside a human-drawn box, with OCR as a scan fallback."""
        _authorize(request, repository, "annotations.draft", csrf=True)
        payload = await _request_json_object(request, field="Zone PDF")
        try:
            path = repository.pdf_path(document_id)
            return extract_pdf_region_text(
                path,
                page_number=payload.get("page"),
                bbox=payload.get("bbox"),
            )
        except StudioNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Studio document not found") from exc
        except StudioRegionError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/documents/{document_id}/preannotation")
    async def document_preannotation(document_id: str, request: Request) -> dict[str, Any]:
        """Locate the latest JIN extraction in the PDF without saving a revision."""

        principal = _authorize(request, repository, "annotations.draft", csrf=True)
        payload = await _request_json_object(request, field="Préannotation JIN-model")
        try:
            document = repository.get_document(document_id)
            pdf_path = repository.pdf_path(document_id)
        except StudioNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Studio document not found") from exc

        extraction = payload.get("extraction", document.get("extraction") or {})
        if not isinstance(extraction, dict) or not extraction:
            raise HTTPException(
                status_code=422,
                detail="Aucune extraction JIN-model n'est disponible pour ce document",
            )
        try:
            result = await run_in_threadpool(
                generate_studio_preannotation,
                pdf_path,
                extraction,
            )
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Préannotation géométrique impossible : {exc}",
            ) from exc
        _audit(
            repository,
            request,
            principal,
            "annotation.preannotate",
            "document",
            document_id,
            {
                "fieldCount": result["fieldCount"],
                "framedFieldCount": result["framedFieldCount"],
                "saved": False,
            },
        )
        return result

    @router.get("/annotation-masks")
    def list_annotation_masks(
        request: Request,
        document_type: str = "",
        all_versions: bool = False,
    ) -> dict[str, Any]:
        """List reusable annotation layouts without source document values."""
        _authorize(request, repository, "studio.read")
        items = repository.list_annotation_masks(
            document_type=document_type,
            latest_only=not all_versions,
        )
        return {"items": items, "count": len(items)}

    @router.post("/annotation-masks", status_code=201)
    async def create_annotation_mask(request: Request) -> dict[str, Any]:
        principal = _authorize(request, repository, "annotations.draft", csrf=True)
        payload = await _request_json_object(request, field="Masque d'annotation")
        try:
            mask = repository.create_annotation_mask(
                name=str(payload.get("name") or ""),
                source_document_id=str(payload.get("sourceDocumentId") or ""),
                document_type=str(payload.get("documentType") or ""),
                field_annotations=list(payload.get("fieldAnnotations") or []),
                created_by=principal.username,
            )
        except StudioNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Document source introuvable") from exc
        except (StudioMaskError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _audit(
            repository,
            request,
            principal,
            "annotation_mask.create",
            "annotation_mask",
            mask["maskId"],
            {
                "name": mask["name"],
                "version": mask["version"],
                "fieldCount": mask["fieldCount"],
                "sourceDocumentId": mask["sourceDocumentId"],
            },
        )
        return mask

    @router.post("/documents/{document_id}/annotation-masks/{mask_id}/apply")
    def apply_annotation_mask(document_id: str, mask_id: str, request: Request) -> dict[str, Any]:
        """Read mask regions from a target PDF and return an unreviewed proposal."""
        principal = _authorize(request, repository, "annotations.draft", csrf=True)
        try:
            result = repository.apply_annotation_mask(document_id=document_id, mask_id=mask_id)
        except StudioNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Document ou masque introuvable") from exc
        except StudioMaskError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _audit(
            repository,
            request,
            principal,
            "annotation_mask.apply",
            "document",
            document_id,
            {
                "maskId": mask_id,
                "appliedFieldCount": result["appliedFieldCount"],
                "compatibility": result["compatibility"],
            },
        )
        return result

    @router.put("/documents/{document_id}/annotation", status_code=201)
    async def save_annotation(document_id: str, request: Request) -> dict[str, Any]:
        payload = await _request_json_object(request, field="Annotation")
        validated = str(payload.get("status") or "DRAFT").strip().upper() == "HUMAN_VALIDATED"
        permission = "annotations.validate" if validated else "annotations.draft"
        principal = _authorize(request, repository, permission, csrf=True)
        payload["reviewed_by"] = principal.username
        try:
            annotation = repository.save_annotation(document_id, payload)
        except StudioNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Studio document not found") from exc
        except StudioContractError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _audit(
            repository,
            request,
            principal,
            "annotation.validate" if validated else "annotation.save_draft",
            "document",
            document_id,
            {"revision": annotation["revision"], "digest": annotation["annotation_digest"]},
        )
        return annotation

    @router.get("/documents/{document_id}/annotations")
    def list_annotations(document_id: str, request: Request) -> dict[str, Any]:
        _authorize(request, repository, "studio.read")
        try:
            items = repository.list_annotations(document_id)
        except StudioNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Studio document not found") from exc
        return {"items": items, "count": len(items)}

    @router.get("/datasets")
    def list_datasets(request: Request) -> dict[str, Any]:
        _authorize(request, repository, "studio.read")
        items = repository.list_datasets()
        return {"items": items, "count": len(items)}

    @router.post("/datasets", status_code=201)
    async def create_dataset(request: Request) -> dict[str, Any]:
        principal = _authorize(request, repository, "datasets.write", csrf=True)
        try:
            payload = await _request_json_object(request, field="Dataset request")
            dataset = repository.create_dataset(
                name=str(payload.get("name") or ""),
                document_ids=list(payload.get("documentIds") or []),
            )
        except StudioNotFoundError as exc:
            raise HTTPException(status_code=404, detail="A selected document was not found") from exc
        except StudioConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _audit(repository, request, principal, "dataset.create", "dataset", dataset["datasetId"])
        return dataset

    @router.get("/training-runs")
    def list_training_runs(request: Request) -> dict[str, Any]:
        _authorize(request, repository, "studio.read")
        items = repository.list_training_runs()
        return {"items": items, "count": len(items)}

    @router.post("/training-runs", status_code=201)
    async def prepare_training_run(request: Request) -> dict[str, Any]:
        principal = _authorize(request, repository, "training.write", csrf=True)
        try:
            payload = await _request_json_object(request, field="Training request")
            run = repository.prepare_training_run(
                dataset_id=str(payload.get("datasetId") or ""),
                model_family=str(payload.get("modelFamily") or "layoutlmv3"),
                base_model=str(payload.get("baseModel") or "microsoft/layoutlmv3-base"),
            )
        except StudioNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Dataset not found") from exc
        except StudioConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _audit(repository, request, principal, "training.queue", "training_run", run["runId"])
        return run

    @router.get("/users")
    def list_users(request: Request) -> dict[str, Any]:
        _authorize(request, repository, "users.manage")
        items = repository.list_users()
        return {"items": items, "count": len(items)}

    @router.get("/admin/service-token")
    def get_service_token_status(request: Request) -> dict[str, Any]:
        principal = _authorize(request, repository, "users.manage")
        if principal.auth_type != "session":
            raise HTTPException(status_code=403, detail="Une session ADMIN est requise")
        return service_token_status()

    @router.get("/admin/service-tokens")
    def list_named_service_tokens(request: Request) -> JSONResponse:
        principal = _authorize(request, repository, "users.manage")
        if principal.auth_type != "session":
            raise HTTPException(status_code=403, detail="Une session ADMIN est requise")
        items = repository.list_service_tokens()
        return JSONResponse({"items": items, "count": len(items)}, headers={"Cache-Control": "no-store"})

    @router.post("/admin/service-tokens", status_code=201)
    async def create_named_service_token(request: Request) -> JSONResponse:
        principal = _authorize(request, repository, "users.manage", csrf=True)
        if principal.auth_type != "session":
            raise HTTPException(status_code=403, detail="Une session ADMIN est requise")
        payload = await _request_json_object(request, field="Jeton")
        if set(payload) - {"name", "expiresAt", "permissions"}:
            raise HTTPException(status_code=422, detail="Champ de jeton inconnu")
        name = payload.get("name")
        if not isinstance(name, str):
            raise HTTPException(status_code=422, detail="Le nom du jeton est requis")
        try:
            token = repository.create_service_token(
                name=name, expires_at=payload.get("expiresAt"), created_by=principal.username,
                permissions=payload.get("permissions"),
                audit_actor={"user_id": principal.user_id, "username": principal.username,
                             "client_ip": _client_ip(request)},
            )
        except StudioSecurityError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return JSONResponse(token, status_code=201, headers={"Cache-Control": "no-store"})

    @router.patch("/admin/service-tokens/{token_id}")
    async def update_named_service_token(token_id: str, request: Request) -> dict[str, Any]:
        principal = _authorize(request, repository, "users.manage", csrf=True)
        if principal.auth_type != "session":
            raise HTTPException(status_code=403, detail="Une session ADMIN est requise")
        payload = await _request_json_object(request, field="Jeton")
        if set(payload) not in ({"expiresAt"}, {"permissions"}):
            raise HTTPException(status_code=422, detail="Fournir uniquement expiresAt ou permissions")
        try:
            if "permissions" in payload:
                token = repository.update_service_token_permissions(
                    token_id, payload["permissions"],
                    audit_actor={"user_id": principal.user_id, "username": principal.username,
                                 "client_ip": _client_ip(request)},
                )
            else:
                token = repository.update_service_token_expiration(token_id, payload["expiresAt"])
        except StudioNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Jeton introuvable") from exc
        except StudioConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except StudioSecurityError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if "expiresAt" in payload:
            _audit(repository, request, principal, "service_token.update_expiration", "service_token", token_id,
                   {"expiresAt": token["expiresAt"]})
        return token

    @router.post("/admin/service-tokens/{token_id}/revoke")
    async def revoke_named_service_token(token_id: str, request: Request) -> dict[str, Any]:
        principal = _authorize(request, repository, "users.manage", csrf=True)
        if principal.auth_type != "session":
            raise HTTPException(status_code=403, detail="Une session ADMIN est requise")
        payload = await _request_json_object(request, field="Révocation du jeton")
        if payload.get("confirm") is not True:
            raise HTTPException(status_code=422, detail="La révocation doit être confirmée")
        try:
            token = repository.revoke_service_token(token_id)
        except StudioNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Jeton introuvable") from exc
        _audit(repository, request, principal, "service_token.revoke", "service_token", token_id)
        return token

    @router.post("/admin/service-token/rotate")
    async def rotate_studio_service_token(request: Request) -> dict[str, Any]:
        principal = _authorize(request, repository, "users.manage", csrf=True)
        if principal.auth_type != "session":
            raise HTTPException(status_code=403, detail="Une session ADMIN est requise")
        payload = await _request_json_object(request, field="Rotation du jeton")
        if payload.get("confirm") is not True:
            raise HTTPException(
                status_code=422,
                detail="La révocation de l'ancien jeton doit être confirmée",
            )
        try:
            token = rotate_service_token()
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        _audit(
            repository,
            request,
            principal,
            "service_token.rotate",
            "service_token",
            details={"source": "file"},
        )
        return {"token": token, **service_token_status()}

    @router.post("/users", status_code=201)
    async def create_user(request: Request) -> dict[str, Any]:
        principal = _authorize(request, repository, "users.manage", csrf=True)
        payload = await _request_json_object(request, field="Utilisateur")
        try:
            user = repository.create_user(
                username=str(payload.get("username") or ""),
                display_name=str(payload.get("displayName") or ""),
                password=str(payload.get("password") or ""),
                roles=list(payload.get("roles") or []),
                created_by=principal.username,
            )
        except StudioConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (StudioSecurityError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _audit(repository, request, principal, "user.create", "user", user["userId"], {"roles": user["roles"]})
        return user

    @router.patch("/users/{user_id}")
    async def update_user(user_id: str, request: Request) -> dict[str, Any]:
        principal = _authorize(request, repository, "users.manage", csrf=True)
        payload = await _request_json_object(request, field="Utilisateur")
        if "active" in payload and not isinstance(payload["active"], bool):
            raise HTTPException(status_code=422, detail="active doit être un booléen")
        try:
            previous = repository.get_user(user_id)
            user = repository.update_user(
                user_id,
                display_name=payload.get("displayName") if "displayName" in payload else None,
                roles=list(payload.get("roles") or []) if "roles" in payload else None,
                active=payload.get("active") if "active" in payload else None,
            )
        except StudioNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Utilisateur introuvable") from exc
        except StudioConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (StudioSecurityError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _audit(
            repository,
            request,
            principal,
            "user.update",
            "user",
            user_id,
            {
                "before": {
                    "displayName": previous["displayName"],
                    "roles": previous["roles"],
                    "active": previous["active"],
                },
                "after": {
                    "displayName": user["displayName"],
                    "roles": user["roles"],
                    "active": user["active"],
                },
            },
        )
        return user

    @router.post("/users/{user_id}/password")
    async def reset_user_password(user_id: str, request: Request) -> dict[str, Any]:
        principal = _authorize(request, repository, "users.manage", csrf=True)
        payload = await _request_json_object(request, field="Mot de passe")
        try:
            repository.set_user_password(user_id, str(payload.get("password") or ""))
        except StudioNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Utilisateur introuvable") from exc
        except StudioSecurityError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        _audit(repository, request, principal, "user.password_reset", "user", user_id)
        return {"updated": True}

    @router.get("/audit-events")
    def list_audit_events(request: Request, limit: int = 200) -> dict[str, Any]:
        _authorize(request, repository, "audit.read")
        items = repository.list_audit_events(limit=limit)
        return {"items": items, "count": len(items)}

    return router


__all__ = ["create_studio_router"]
