"""Login, admin approval, permissions, CSRF guards and upload limits.

Run: python -m unittest -v test_auth. Uses temporary storage only.
"""
import io
import json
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
from auth import Auth, AuthError
from inventory import Inventory


class AuthStoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="asup-auth-")
        self.auth = Auth(Path(self.directory.name) / "db.sqlite3")

    def tearDown(self):
        self.directory.cleanup()

    def test_default_admin_and_approval_flow(self):
        token, admin = self.auth.login("admin", "1234qwer")
        self.assertIn("admin", admin["permissions"])
        self.assertTrue(admin["defaultPassword"])
        self.assertEqual(self.auth.user_for_token(token)["username"], "admin")

        pending = self.auth.register("kim", "김엔지니어", "password-1", ["upload", "export"])
        self.assertEqual(pending["status"], "pending")
        with self.assertRaises(AuthError) as caught:
            self.auth.login("kim", "password-1")
        self.assertEqual(caught.exception.status, 403)
        with self.assertRaises(ValueError):
            self.auth.register("KIM", "중복", "password-1", [])
        with self.assertRaises(ValueError):
            self.auth.register("lee", "이", "password-1", ["admin"])  # admin is granted, never requested

        approved = self.auth.approve(pending["id"], ["upload"], admin)
        self.assertEqual(approved["permissions"], ["upload"])
        self.assertEqual(approved["requestedPermissions"], ["upload", "export"])
        user_token, _ = self.auth.login("kim", "password-1")

        self.auth.update_user(pending["id"], {"status": "disabled"}, admin)
        with self.assertRaises(AuthError):
            self.auth.user_for_token(user_token)  # disabling ends existing sessions

    def test_last_admin_and_self_protection(self):
        _, admin = self.auth.login("admin", "1234qwer")
        with self.assertRaises(ValueError):
            self.auth.update_user(admin["id"], {"permissions": []}, admin)
        with self.assertRaises(ValueError):
            self.auth.delete_user(admin["id"], admin)

    def test_password_change_reset_and_lockout(self):
        token, admin = self.auth.login("admin", "1234qwer")
        with self.assertRaises(ValueError):
            self.auth.change_password(admin["id"], "wrong-pass", "new-password-1")
        self.auth.change_password(admin["id"], "1234qwer", "new-password-1")
        self.assertFalse(self.auth.user_for_token(token)["defaultPassword"])
        for _ in range(5):
            with self.assertRaises(AuthError):
                self.auth.login("admin", "bad-password")
        with self.assertRaises(AuthError) as caught:
            self.auth.login("admin", "new-password-1")
        self.assertIn("잠겼습니다", str(caught.exception))
        self.auth.failures.clear()
        self.auth.reset_admin()
        self.auth.login("admin", "1234qwer")


class AuthHttpTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="asup-auth-http-")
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

    def request(self, path, method="GET", data=None, cookie=None, headers=None):
        body = json.dumps(data).encode() if isinstance(data, dict) else data
        all_headers = {"Content-Type": "application/json", **(headers or {})}
        if cookie:
            all_headers["Cookie"] = cookie
        req = urllib.request.Request(self.base + path, body, all_headers, method=method)
        try:
            with urllib.request.urlopen(req) as response:
                return response.status, json.loads(response.read() or b"{}"), response.headers.get("Set-Cookie")
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read() or b"{}"), None

    def login(self, username, password):
        status, payload, cookie = self.request("/api/auth/login", "POST", {"username": username, "password": password})
        self.assertEqual(status, 200, payload)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        return cookie.split(";")[0]

    def test_permissions_are_enforced_per_route(self):
        self.assertEqual(self.request("/api/sites")[0], 401)
        self.assertEqual(self.request("/report-data.js")[0], 401)
        admin = self.login("admin", "1234qwer")
        status, user, _ = self.request("/api/auth/register", "POST",
                                       {"username": "viewer", "name": "조회자", "password": "password-1", "permissions": ["upload"]})
        self.assertEqual(status, 201)
        self.assertEqual(self.request("/api/auth/login", "POST", {"username": "viewer", "password": "password-1"})[0], 403)
        status, users, _ = self.request("/api/admin/users", cookie=admin)
        self.assertEqual([item["username"] for item in users if item["status"] == "pending"], ["viewer"])
        self.assertEqual(self.request(f"/api/admin/users/{user['user']['id']}/approve", "POST", {"permissions": []}, admin)[0], 200)

        viewer = self.login("viewer", "password-1")
        self.assertEqual(self.request("/api/sites", cookie=viewer)[0], 200)
        self.assertEqual(self.request("/api/sites", "POST", {"name": "고객사"}, viewer)[0], 403)
        self.assertEqual(self.request("/api/admin/users", cookie=viewer)[0], 403)
        upload = self.request("/api/upload", "POST", b"x", viewer, {"Content-Type": "multipart/form-data; boundary=x"})
        self.assertEqual(upload[0], 403)

        self.assertEqual(self.request(f"/api/admin/users/{user['user']['id']}", "PATCH", {"permissions": ["manage"]}, admin)[0], 200)
        status, site, _ = self.request("/api/sites", "POST", {"name": "고객사"}, viewer)
        self.assertEqual(status, 201)
        self.assertEqual(self.request(f"/api/sites/{site['id']}", "DELETE", cookie=viewer)[0], 403)
        self.assertEqual(self.request(f"/api/sites/{site['id']}", "DELETE", cookie=admin)[0], 200)

        self.request("/api/auth/logout", "POST", {}, viewer)
        self.assertEqual(self.request("/api/sites", cookie=viewer)[0], 401)

    def test_csrf_guards(self):
        admin = self.login("admin", "1234qwer")
        status, payload, _ = self.request("/api/sites", "POST", {"name": "외부"}, admin, {"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        status, payload, _ = self.request("/api/sites", "POST", json.dumps({"name": "외부"}).encode(), admin,
                                          {"Content-Type": "text/plain"})
        self.assertEqual(status, 400)
        self.assertIn("application/json", payload["error"])
        same_origin = {"Origin": self.base}
        self.assertEqual(self.request("/api/sites", "POST", {"name": "내부"}, admin, same_origin)[0], 201)

    def test_upload_size_and_extraction_limits(self):
        admin = self.login("admin", "1234qwer")
        multipart = {"Content-Type": "multipart/form-data; boundary=x"}
        with patch.object(server, "MAX_UPLOAD_BYTES", 10):
            status, payload, _ = self.request("/api/upload", "POST", b"0" * 100, admin, multipart)
        self.assertEqual(status, 400)
        self.assertIn("업로드할 수 있는 용량", payload["error"])

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("asup/big.txt", b"\0" * 200_000)
        body = (b'--x\r\nContent-Disposition: form-data; name="files"; filename="bomb.zip"\r\n\r\n'
                + buffer.getvalue() + b"\r\n--x--\r\n")
        with patch.object(server, "MAX_EXTRACTED_BYTES", 100_000):
            status, payload, _ = self.request("/api/upload", "POST", body, admin, multipart)
        self.assertEqual(status, 400)
        self.assertIn("압축 해제 용량 제한", payload["error"])
        self.assertEqual(list(server.UPLOADS.iterdir()), [])


class ExtractionTests(unittest.TestCase):
    def test_7z_declared_size_and_symlink_removal(self):
        if not server.find_7za():
            self.skipTest("7z is not installed")
        import subprocess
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
            used = server.extract_archive(archive, root / "out")
            self.assertEqual(used, 50_000)
            self.assertFalse((root / "out" / "passwd-link").exists() or (root / "out" / "passwd-link").is_symlink())


if __name__ == "__main__":
    unittest.main(verbosity=2)
