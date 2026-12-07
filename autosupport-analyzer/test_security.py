"""CSRF guards, upload size limit and archive extraction limit.

Run: python -m unittest -v test_security. Uses temporary storage only.
"""
import io
import json
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import server
from inventory import Inventory


class SecurityHttpTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="asup-security-")
        root = Path(self.directory.name)
        store = Inventory(root / "reports")
        self.patcher = patch.multiple(server, inventory=store, REPORTS=store.root,
                                      UPLOADS=root / "uploads", EXTRACTED=root / "work")
        self.patcher.start()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.patcher.stop()
        self.directory.cleanup()

    def request(self, path, method="GET", data=None, headers=None):
        body = json.dumps(data).encode() if isinstance(data, dict) else data
        req = urllib.request.Request(self.base + path, body, {"Content-Type": "application/json", **(headers or {})}, method=method)
        try:
            with urllib.request.urlopen(req) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read() or b"{}")

    def test_csrf_guards(self):
        status, _ = self.request("/api/sites", "POST", {"name": "외부"}, {"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        status, _ = self.request("/api/sites", "POST", {"name": "외부"}, {"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 403)
        status, payload = self.request("/api/sites", "POST", json.dumps({"name": "외부"}).encode(), {"Content-Type": "text/plain"})
        self.assertEqual(status, 400)
        self.assertIn("application/json", payload["error"])
        status, site = self.request("/api/sites", "POST", {"name": "내부"}, {"Origin": self.base})
        self.assertEqual(status, 201)
        self.assertEqual(self.request(f"/api/sites/{site['id']}", "DELETE", headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.request(f"/api/sites/{site['id']}", "DELETE")[0], 200)

    def test_upload_size_and_extraction_limits(self):
        multipart = {"Content-Type": "multipart/form-data; boundary=x"}
        with patch.object(server, "MAX_UPLOAD_BYTES", 10):
            status, payload = self.request("/api/upload", "POST", b"0" * 100, multipart)
        self.assertEqual(status, 400)
        self.assertIn("업로드할 수 있는 용량", payload["error"])

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("asup/big.txt", b"\0" * 200_000)
        body = (b'--x\r\nContent-Disposition: form-data; name="files"; filename="bomb.zip"\r\n\r\n'
                + buffer.getvalue() + b"\r\n--x--\r\n")
        with patch.object(server, "MAX_EXTRACTED_BYTES", 100_000):
            status, payload = self.request("/api/upload", "POST", body, multipart)
        self.assertEqual(status, 400)
        self.assertIn("압축 해제 용량 제한", payload["error"])
        self.assertEqual(list(server.UPLOADS.iterdir()), [])


class ExtractionTests(unittest.TestCase):
    def test_7z_declared_size_and_symlink_removal(self):
        if not server.find_7za():
            self.skipTest("7z is not installed")
        with tempfile.TemporaryDirectory(prefix="asup-7z-") as directory:
            root = Path(directory)
            source = root / "src"
            source.mkdir()
            source.joinpath("data.bin").write_bytes(b"\0" * 50_000)
            source.joinpath("passwd-link").symlink_to("/etc/passwd")
            archive = root / "test.7z"
            subprocess.run([server.find_7za(), "a", "-snl", str(archive), f"{source}/*"], check=True, capture_output=True)
            self.assertGreaterEqual(server.archive_uncompressed_size(archive), 50_000)
            with self.assertRaises(ValueError):
                server.extract_archive(archive, root / "small", budget=10_000)
            self.assertEqual(server.extract_archive(archive, root / "out"), 50_000)
            self.assertFalse((root / "out" / "passwd-link").is_symlink())


if __name__ == "__main__":
    unittest.main(verbosity=2)
