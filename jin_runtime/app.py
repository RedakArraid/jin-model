from __future__ import annotations

import json
from typing import Any

import httpx
from fastapi import Depends, FastAPI, File, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from fastapi.security import APIKeyCookie

from jin_runtime import __version__
from jin_runtime.learning import StatisticalAddressLearner
from jin_runtime.feedback_auth import (
    feedback_ingestion_enabled,
    feedback_retrain_on_write,
)
from jin_runtime.feedback_http import feedback_response
from jin_runtime.output_quality import audit_and_repair_output
from jin_runtime.document_router import CorpusDocumentRouter
from jin_runtime.pdf_cpu_router import CpuPdfRouter
from jin_runtime.weak_field_router import WeakFieldRouter
from jin_runtime.extraction_gate import apply_extraction_gate
from jin_runtime.offline import configure_core_offline, offline_enabled
from jin_runtime.clean_output import build_clean_output, clean_output_schema
from jin_runtime.ban_reference import LocalBanReference
from jin_runtime.delivery_addresses import enrich_delivery_addresses
from jin_runtime.customer_agency_codes import enrich_customer_agency_codes
from jin_runtime.header_fields import reconcile_header_fields
from jin_runtime.weak_field_reconciliation import reconcile_weak_fields
from jin_runtime.generic_document_fields import enrich_generic_document_fields
from jin_runtime.commercial_references import enrich_commercial_references
from jin_runtime.grouped_order_fields import enrich_grouped_order_fields
from jin_runtime.quotation_fields import extract_quotation
from jin_runtime.studio_api import _STUDIO_BEARER_SCHEME, _authorize, _cookie_name, create_studio_router
from jin_runtime.studio_store import StudioStore
from uda import api as core_api

core_app = core_api.app
configure_core_offline(getattr(core_api, "engine", None))

app = FastAPI(
    title="JIN Model Runtime",
    version=__version__,
    description="Compatibility runtime adding statistical learning on top of the packaged JIN core engine.",
)
learner = StatisticalAddressLearner()
document_router = CorpusDocumentRouter()
pdf_router = CpuPdfRouter()
field_router = WeakFieldRouter()
ban_reference = LocalBanReference()
studio_store = StudioStore()
app.include_router(create_studio_router(studio_store))
_STUDIO_SESSION_SCHEME = APIKeyCookie(name=_cookie_name(), scheme_name="StudioSession", auto_error=False)


def _forward_headers(request: Request) -> dict[str, str]:
    blocked = {"host", "content-length", "connection", "transfer-encoding"}
    return {k: v for k, v in request.headers.items() if k.lower() not in blocked}


async def _call_core(request: Request, path: str | None = None) -> httpx.Response:
    body = await request.body()
    transport = httpx.ASGITransport(app=core_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://jin-core") as client:
        return await client.request(
            request.method,
            path or request.url.path,
            params=list(request.query_params.multi_items()),
            headers=_forward_headers(request),
            content=body,
            timeout=None,
        )


def _response_from_core(response: httpx.Response) -> Response:
    headers: dict[str, str] = {}
    content_type = response.headers.get("content-type")
    if content_type:
        headers["content-type"] = content_type
    return Response(content=response.content, status_code=response.status_code, headers=headers)


@app.on_event("startup")
def _startup_learning() -> None:
    if learner.feedback_path.exists() and not learner.status(compact=True)["trained"]:
        learner.train()


@app.get("/learning/status")
def learning_status(request: Request) -> dict[str, Any]:
    _authorize(request, studio_store, "studio.read")
    status = learner.status()
    status["feedback_ingestion"] = {
        "enabled": feedback_ingestion_enabled(),
        "requires_bearer_token": True,
        "requires_human_validation": True,
        "retrain_on_write": feedback_retrain_on_write(),
    }
    return status


@app.get("/schemas/jin-clean-extraction-v2")
def get_clean_output_schema_v2() -> dict[str, Any]:
    """Published legacy schema for consumers finishing a V2 migration."""
    return clean_output_schema("v2")


@app.get("/schemas/jin-clean-extraction-v3")
def get_clean_output_schema() -> dict[str, Any]:
    return clean_output_schema("v3")


@app.post("/learning/document-route")
def document_route(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
    _authorize(request, studio_store, "extraction.run", csrf=True)
    prediction = document_router.predict(
        filename=str(payload.get("filename") or ""),
        subject=str(payload.get("subject") or ""),
        sender=str(payload.get("sender") or ""),
        text=str(payload.get("text") or payload.get("text_preview") or ""),
    )
    return {"prediction": prediction, "router": document_router.status()}


async def _uploaded_pdf(request: Request) -> tuple[bytes | None, str | None]:
    if "multipart/form-data" not in request.headers.get("content-type", ""):
        return None, None
    try:
        form = await request.form()
        uploaded = form.get("file")
        if uploaded is None or not hasattr(uploaded, "read"):
            return None, None
        data = await uploaded.read()
        try:
            await uploaded.seek(0)
        except Exception:
            pass
        return (data, str(getattr(uploaded, "filename", "") or "")) if data.startswith(b"%PDF-") else (None, None)
    except Exception:
        return None, None


@app.post("/learning/pdf-route")
async def pdf_document_route(request: Request, file: UploadFile = File(...)) -> Response:
    _authorize(request, studio_store, "extraction.run", csrf=True)
    if not pdf_router.loaded:
        return JSONResponse(
            status_code=503,
            content={"detail": "CPU PDF router model is not mounted", "router": pdf_router.status()},
        )
    data = await file.read()
    try:
        prediction = pdf_router.predict_bytes(data)
    except (ValueError, RuntimeError) as exc:
        return JSONResponse(status_code=422, content={"detail": str(exc), "router": pdf_router.status()})
    return JSONResponse(content={"prediction": prediction, "router": pdf_router.status()})


@app.post("/learning/field-route")
async def field_document_route(request: Request, file: UploadFile = File(...)) -> Response:
    _authorize(request, studio_store, "extraction.run", csrf=True)
    if not field_router.loaded:
        return JSONResponse(
            status_code=503,
            content={
                "detail": "CPU weak field router model is not mounted",
                "router": field_router.status(),
            },
        )
    data = await file.read()
    try:
        prediction = field_router.predict_bytes(data)
    except (ValueError, RuntimeError) as exc:
        return JSONResponse(
            status_code=422,
            content={"detail": str(exc), "router": field_router.status()},
        )
    return JSONResponse(
        content={"prediction": prediction, "router": field_router.status()}
    )


@app.post("/feedback")
def record_feedback(request: Request, payload: dict[str, Any]) -> Response:
    return feedback_response(request, payload, learner)


@app.api_route("/health", methods=["GET", "HEAD"])
async def health(request: Request) -> Response:
    response = await _call_core(request, "/health")
    if response.status_code >= 400 or "application/json" not in response.headers.get("content-type", ""):
        return _response_from_core(response)
    try:
        payload = response.json()
    except json.JSONDecodeError:
        return _response_from_core(response)
    if isinstance(payload, dict):
        payload["runtime_layer"] = {
            "version": __version__,
            "offline": offline_enabled(),
            "statistical_learning": learner.status(compact=True),
            "corpus_document_router": document_router.status(),
            "cpu_pdf_router": pdf_router.status(),
            "weak_field_router": field_router.status(),
            "local_ban_reference": ban_reference.status(),
        }
    return JSONResponse(status_code=response.status_code, content=payload)


@app.api_route("/extract/", methods=["POST"], include_in_schema=False)
@app.api_route(
    "/extract", methods=["POST"],
    dependencies=[Depends(_STUDIO_BEARER_SCHEME), Depends(_STUDIO_SESSION_SCHEME)],
    description="Requires extraction.run. Browser sessions must send X-CSRF-Token.",
)
async def extract(request: Request) -> Response:
    _authorize(request, studio_store, "extraction.run", csrf=True)
    response = await _call_core(request, "/extract")
    if response.status_code >= 400 or "application/json" not in response.headers.get("content-type", ""):
        return _response_from_core(response)
    try:
        payload = response.json()
    except json.JSONDecodeError:
        return _response_from_core(response)
    if isinstance(payload, dict):
        payload = learner.enrich(payload)
        route = document_router.predict_payload(payload)
        if route:
            payload["document_statistical_router"] = route
        pdf_data, source_filename = await _uploaded_pdf(request)
        if pdf_data:
            if pdf_router.loaded:
                try:
                    payload["document_pdf_router"] = pdf_router.predict_bytes(pdf_data)
                except (ValueError, RuntimeError) as exc:
                    payload.setdefault("runtime_warnings", []).append({"component": "pdf_router", "detail": str(exc)})
            else:
                payload.setdefault("runtime_warnings", []).append({"component": "pdf_router", "detail": "MODEL_NOT_LOADED"})
            if field_router.loaded:
                try:
                    payload["weak_field_suggestions"] = field_router.predict_bytes(pdf_data)
                except (ValueError, RuntimeError) as exc:
                    payload.setdefault("runtime_warnings", []).append({"component": "field_router", "detail": str(exc)})
            else:
                payload.setdefault("runtime_warnings", []).append({"component": "field_router", "detail": "MODEL_NOT_LOADED"})
        payload = reconcile_weak_fields(payload)
        payload = reconcile_header_fields(payload)
        payload = audit_and_repair_output(payload, repair=True)
        payload = ban_reference.enrich(payload)
        payload = enrich_customer_agency_codes(payload)
        payload = enrich_delivery_addresses(payload)
        payload = enrich_generic_document_fields(payload)
        payload = enrich_commercial_references(payload)
        payload = enrich_grouped_order_fields(payload)
        if pdf_data:
            payload = extract_quotation(pdf_data, payload)
        payload = apply_extraction_gate(payload)
        payload.setdefault("runtime_layer_version", __version__)
        payload["normalized_output"] = build_clean_output(payload, source_filename=source_filename)
        if request.query_params.get("view") == "clean":
            return JSONResponse(status_code=response.status_code, content=payload["normalized_output"])
    return JSONResponse(status_code=response.status_code, content=payload)


@app.api_route(
    "/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
    include_in_schema=False,
)
async def proxy_other_core_routes(request: Request, path: str) -> Response:
    if path.strip("/") == "extract":
        _authorize(request, studio_store, "extraction.run", csrf=True)
    if path.strip("/") == "feedback/stats":
        _authorize(request, studio_store, "studio.read")
    return _response_from_core(await _call_core(request, "/" + path))
