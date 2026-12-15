import unittest
import tempfile
from unittest.mock import patch

from fastapi.testclient import TestClient

from jin_runtime import standalone_app
from jin_runtime.studio_store import StudioStore


class StandaloneAppTests(unittest.TestCase):
    def test_analysis_and_status_require_separate_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            store = StudioStore(directory)
            extraction = store.create_service_token(name="Extraction", created_by="test")
            reader = store.create_service_token(name="Lecture", created_by="test", permissions=["studio.read"])
            with patch.object(standalone_app, "studio_store", store):
                client = TestClient(standalone_app.app)
                extraction_headers = {"Authorization": f"Bearer {extraction['token']}"}
                reader_headers = {"Authorization": f"Bearer {reader['token']}"}
                self.assertEqual(client.get("/learning/status").status_code, 401)
                self.assertEqual(client.get("/learning/status", headers=extraction_headers).status_code, 403)
                self.assertEqual(client.get("/learning/status", headers=reader_headers).status_code, 200)
                self.assertEqual(client.post("/learning/document-route", json={}).status_code, 401)
                self.assertEqual(client.post("/learning/document-route", json={}, headers=reader_headers).status_code, 403)
                self.assertEqual(client.post("/learning/document-route", json={}, headers=extraction_headers).status_code, 200)
                for path in ("/learning/pdf-route", "/learning/field-route", "/analyze"):
                    upload = {"file": ("test.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")}
                    self.assertEqual(client.post(path, files=upload).status_code, 401)
                    self.assertEqual(client.post(path, files=upload, headers=reader_headers).status_code, 403)
                    self.assertNotIn(client.post(path, files=upload, headers=extraction_headers).status_code, (401, 403))

    def test_health_does_not_require_uda_core(self):
        payload = standalone_app.health()
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["mode"], "standalone")
        self.assertIn("cpu_pdf_router", payload["models"])
        self.assertIn("weak_field_router", payload["models"])
        self.assertIn("corpus_document_router", payload["models"])

    def test_ready_requires_pdf_and_field_models(self):
        payload = standalone_app.health()
        expected = bool(
            standalone_app.pdf_router.loaded
            and standalone_app.field_router.loaded
        )
        self.assertEqual(payload["ready"], expected)


if __name__ == "__main__":
    unittest.main()
