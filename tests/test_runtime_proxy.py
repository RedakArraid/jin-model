import importlib
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from jin_runtime import __version__
from jin_runtime.studio_store import StudioStore


fake_uda = types.ModuleType("uda")
fake_api = types.ModuleType("uda.api")
core_app = FastAPI()


@core_app.get("/health")
def core_health():
    return {"status": "ok", "version": "core-test"}


@core_app.post("/extract")
async def core_extract(request: Request):
    await request.body()
    return {
        "raw_text": "OCR",
        "tables": [],
        "business_addresses": [
            {
                "role": "ship_to",
                "role_confidence": 0.99,
                "formatted_address": "30 RUE DES GRANDS MORTIERS 37705 ST PIERRE DES CORPS",
                "address": {"house_number": "30", "postal_code": "37705"},
            }
        ]
    }


fake_api.app = core_app
sys.modules.setdefault("uda", fake_uda)
sys.modules.setdefault("uda.api", fake_api)
runtime_app = importlib.import_module("jin_runtime.app")


class RuntimeProxyTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        store_patch = patch.object(runtime_app, "studio_store", StudioStore(self.directory.name))
        store_patch.start()
        self.addCleanup(store_patch.stop)
        token_patch = patch("jin_runtime.studio_api._configured_service_token", return_value="runtime-test-token")
        token_patch.start()
        self.addCleanup(token_patch.stop)
        self.client = TestClient(runtime_app.app)
        self.client.headers.update({"Authorization": "Bearer runtime-test-token"})

    def test_extract_requires_permission_and_session_csrf(self):
        security = self.client.get("/openapi.json").json()["paths"]["/extract"]["post"]["security"]
        self.assertIn({"StudioBearer": []}, security)
        self.assertIn({"StudioSession": []}, security)
        self.assertEqual(self.client.post("/extract", headers={"Authorization": ""}, content=b"dummy").status_code, 401)
        self.assertEqual(self.client.post("/extract/", headers={"Authorization": ""}, content=b"dummy").status_code, 401)
        self.assertEqual(self.client.post("/extract%2F", headers={"Authorization": ""}, content=b"dummy").status_code, 401)
        self.assertEqual(self.client.post("/%2Fextract", headers={"Authorization": ""}, content=b"dummy").status_code, 401)
        limited = runtime_app.studio_store.create_service_token(name="Lecture", created_by="test",
                                                                permissions=["studio.read"])
        allowed = runtime_app.studio_store.create_service_token(name="Extraction", created_by="test")
        self.assertEqual(self.client.post("/extract", headers={"Authorization": f"Bearer {limited['token']}"},
                                          content=b"dummy").status_code, 403)
        self.assertEqual(self.client.post("/extract", headers={"Authorization": f"Bearer {allowed['token']}"},
                                          content=b"dummy").status_code, 200)
        self.assertEqual(self.client.get("/learning/status", headers={"Authorization": ""}).status_code, 401)
        self.assertEqual(self.client.get("/learning/status", headers={"Authorization": f"Bearer {allowed['token']}"}).status_code, 403)
        self.assertEqual(self.client.get("/learning/status", headers={"Authorization": f"Bearer {limited['token']}"}).status_code, 200)
        self.assertEqual(self.client.get("/feedback/stats", headers={"Authorization": ""}).status_code, 401)
        self.assertEqual(self.client.get("/feedback/stats", headers={"Authorization": f"Bearer {allowed['token']}"}).status_code, 403)
        self.assertEqual(self.client.post("/learning/document-route", headers={"Authorization": ""}, json={}).status_code, 401)
        self.assertEqual(self.client.post("/learning/document-route", headers={"Authorization": f"Bearer {limited['token']}"}, json={}).status_code, 403)
        for path in ("/learning/pdf-route", "/learning/field-route"):
            upload = {"file": ("test.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")}
            self.assertEqual(self.client.post(path, headers={"Authorization": ""}, files=upload).status_code, 401)
            self.assertEqual(self.client.post(path, headers={"Authorization": f"Bearer {limited['token']}"}, files=upload).status_code, 403)
        user = runtime_app.studio_store.create_user(username="viewer", display_name="Viewer", password="password123",
                                                    roles=["VIEWER"], created_by="test")
        session, principal = runtime_app.studio_store.create_session(user["userId"])
        self.client.cookies.set("jin_studio_session", session)
        self.assertEqual(self.client.post("/extract", headers={"Authorization": ""}, content=b"dummy").status_code, 403)
        self.assertEqual(self.client.post("/extract", headers={"Authorization": "", "X-CSRF-Token": principal.csrf_token},
                                          content=b"dummy").status_code, 200)

    def test_health_keeps_core_and_adds_runtime_layer(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["version"], "core-test")
        self.assertEqual(body["runtime_layer"]["version"], __version__)
        self.assertIn("statistical_learning", body["runtime_layer"])
        self.assertIn("local_ban_reference", body["runtime_layer"])

    def test_extract_keeps_core_payload_and_adds_learning_metadata(self):
        response = self.client.post("/extract", content=b"dummy")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["business_addresses"][0]["address"]["postal_code"], "37705")
        self.assertEqual(body["runtime_layer_version"], __version__)
        self.assertIn("statistical_memory", body["learning"])
        self.assertIn("normalized_output", body)

    def test_clean_view_returns_only_versioned_contract(self):
        response = self.client.post("/extract?view=clean", content=b"dummy")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["schema_version"], "jin-clean-extraction-v3")
        self.assertNotIn("raw_text", body)
        self.assertNotIn("weak_field_suggestions", body)

    def test_clean_contract_schema_is_published(self):
        response = self.client.get("/schemas/jin-clean-extraction-v3")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["$id"], "/schemas/jin-clean-extraction-v3")

        legacy = self.client.get("/schemas/jin-clean-extraction-v2")
        self.assertEqual(legacy.status_code, 200)
        self.assertEqual(legacy.json()["$id"], "/schemas/jin-clean-extraction-v2")

    def test_studio_extraction_forwards_bearer_to_protected_runtime(self):
        files = {"file": ("commande.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")}
        full = self.client.post("/studio/extract", files=files)
        self.assertEqual(full.status_code, 200)
        self.assertIn("raw_text", full.json())
        clean = self.client.post("/studio/extract?view=clean", files=files)
        self.assertEqual(clean.status_code, 200)
        self.assertEqual(clean.json()["schema_version"], "jin-clean-extraction-v3")


if __name__ == "__main__":
    unittest.main()
