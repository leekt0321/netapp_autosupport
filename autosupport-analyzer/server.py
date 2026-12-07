from __future__ import annotations

import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
import zipfile
from datetime import datetime
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse


def ensure_sqlite_runtime() -> None:
    """Some minimal Python distributions omit _sqlite3; use a complete local runtime.

    Keeps the existing service command working without installing packages or
    editing its system configuration. All application dependencies are stdlib.
    """
    try:
        import sqlite3  # noqa: F401
        return
    except ImportError:
        pass
    candidates = [shutil.which("python3"), "/usr/bin/python3"]
    checked = {str(Path(sys.executable).resolve())}
    for candidate in candidates:
        if not candidate or not Path(candidate).is_file():
            continue
        resolved = str(Path(candidate).resolve())
        if resolved in checked:
            continue
        checked.add(resolved)
        result = subprocess.run([candidate, "-c", "import sqlite3; import sys; assert sys.version_info >= (3, 9)"],
                                capture_output=True, timeout=10)
        if result.returncode == 0:
            print(f"SQLite-enabled Python runtime: {candidate}", flush=True)
            os.execv(candidate, [candidate, str(Path(__file__).resolve()), *sys.argv[1:]])
    raise RuntimeError("SQLite 모듈이 포함된 Python 3.9 이상으로 server.py를 실행하세요.")


if __name__ == "__main__":
    ensure_sqlite_runtime()

from auth import PERMISSIONS, REQUESTABLE, SESSION_SECONDS, Auth, AuthError
from inventory import Inventory, build_chassis_reports
from excel_export import export_report_xlsx


ROOT = Path(__file__).resolve().parent
UPLOADS = ROOT / "uploads"
EXTRACTED = ROOT / "work" / "extracted"
REPORTS = ROOT / "reports"
STATIC_FILES = {"", "index.html", "app.js", "styles.css", "report-data.js"}
# Files the login screen needs; everything else requires a session.
PUBLIC_FILES = {"", "index.html", "app.js", "styles.css"}
GiB = 1024 * 1024 * 1024
# One upload is held in memory while parsed (about 2-3x its size), so keep it
# well below free RAM. A 12-node batch of ~100 MB ASUPs still fits.
MAX_UPLOAD_BYTES = 1 * GiB
MAX_EXPORT_BYTES = 64 * 1024 * 1024
# Total size after extracting every archive of one upload (ASUPs expand ~4-6x).
MAX_EXTRACTED_BYTES = 3 * GiB
SESSION_COOKIE = "asup_session"
inventory = Inventory(REPORTS)
_auth_stores: dict[str, Auth] = {}


def get_auth() -> Auth:
    """Accounts live in the inventory database, so one backup covers both."""
    key = str(inventory.database)
    if key not in _auth_stores:
        _auth_stores[key] = Auth(inventory.database)
    return _auth_stores[key]


def ensure_dirs() -> None:
    UPLOADS.mkdir(exist_ok=True)
    EXTRACTED.mkdir(parents=True, exist_ok=True)
    REPORTS.mkdir(exist_ok=True)
    inventory.ensure()
    get_auth().ensure()


def find_7za() -> str | None:
    for name in ["7za", "7z", "7zr"]:
        found = shutil.which(name)
        if found:
            return found
    candidates = [
        Path(r"C:\Program Files\7-Zip\7z.exe"),
        Path(r"C:\Program Files (x86)\7-Zip\7z.exe"),
        Path(r"C:\Program Files (x86)\VMware\VMware Workstation\7za.exe"),
    ]
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return None


def safe_relative_name(name: str) -> Path:
    name = name.replace("\\", "/").strip("/")
    parts = [part for part in name.split("/") if part and part not in {".", ".."}]
    return Path(*parts) if parts else Path(f"upload-{uuid.uuid4().hex}")


def parse_multipart(body: bytes, content_type: str) -> list[tuple[str, bytes]]:
    match = re.search(r"boundary=(?:\"([^\"]+)\"|([^;]+))", content_type)
    if not match:
        raise ValueError("multipart boundary not found")
    boundary = (match.group(1) or match.group(2)).encode()
    parts: list[tuple[str, bytes]] = []
    delimiter = b"--" + boundary

    for raw_part in body.split(delimiter):
        # Remove MIME framing only; binary archives may themselves end in CR/LF.
        if raw_part.startswith(b"\r\n"):
            raw_part = raw_part[2:]
        if raw_part.endswith(b"\r\n"):
            raw_part = raw_part[:-2]
        if not raw_part or raw_part == b"--":
            continue
        if b"\r\n\r\n" not in raw_part:
            continue
        header_blob, data = raw_part.split(b"\r\n\r\n", 1)
        headers = header_blob.decode("latin-1", errors="replace")
        filename_match = re.search(r'filename="([^"]*)"', headers)
        if not filename_match:
            continue
        filename = filename_match.group(1).encode("latin-1", errors="replace").decode("utf-8", errors="replace")
        if filename:
            parts.append((filename, data))
    return parts


def format_bytes(value: int) -> str:
    return f"{value / GiB:.2f} GB" if value >= GiB else f"{value / 1024 / 1024:.0f} MB"


def archive_uncompressed_size(path: Path) -> int:
    """Total size the archive declares for its contents, read before extracting."""
    suffix = path.suffix.lower()
    if suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            return sum(info.file_size for info in archive.infolist())
    if suffix == ".7z":
        exe = find_7za()
        if not exe:
            raise RuntimeError("7z/7za executable not found. Install 7-Zip or upload an extracted AutoSupport folder.")
        result = subprocess.run([exe, "l", "-slt", str(path)], capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            raise RuntimeError(result.stderr or result.stdout or "7z listing failed")
        return sum(int(match) for match in re.findall(r"^Size = (\d+)\s*$", result.stdout, re.MULTILINE))
    raise RuntimeError(f"Unsupported archive type: {path.name}")


def extracted_size(root: Path) -> int:
    """Actual bytes on disk after extraction; symbolic links are removed, never followed."""
    total = 0
    for directory, folders, files in os.walk(root):
        for name in folders + files:
            item = Path(directory) / name
            if item.is_symlink():
                item.unlink()
            elif name in files:
                total += item.stat().st_size
    return total


def extract_archive(path: Path, destination: Path, budget: int = MAX_EXTRACTED_BYTES) -> int:
    """Extract one archive within the remaining byte budget; returns the bytes used."""
    declared = archive_uncompressed_size(path)
    if declared > budget:
        raise ValueError(f"압축 해제 용량 제한({format_bytes(MAX_EXTRACTED_BYTES)})을 넘습니다: {path.name} "
                         f"해제 시 {format_bytes(declared)}. ASUP 파일이 맞는지 확인하거나 나누어 업로드하세요.")
    destination.mkdir(parents=True, exist_ok=True)
    suffix = path.suffix.lower()
    if suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            archive.extractall(destination)
    elif suffix == ".7z":
        exe = find_7za()
        if not exe:
            raise RuntimeError("7z/7za executable not found. Install 7-Zip or upload an extracted AutoSupport folder.")
        command = [exe, "x", str(path), f"-o{destination}", "-y"]
        result = subprocess.run(command, capture_output=True, text=True, timeout=600)
        if result.returncode != 0:
            raise RuntimeError(result.stderr or result.stdout or "7z extraction failed")
    else:
        raise RuntimeError(f"Unsupported archive type: {path.name}")
    # Headers can understate sizes; verify what actually landed on disk.
    used = extracted_size(destination)
    if used > budget:
        raise ValueError(f"압축 해제 용량 제한({format_bytes(MAX_EXTRACTED_BYTES)})을 넘어 중단했습니다: {path.name}")
    return used


def discover_asup_folders(root: Path) -> list[Path]:
    folders = []
    for path in root.rglob("system-info.xml"):
        folder = path.parent
        if (folder / "CLUSTER-INFO.xml").exists():
            folders.append(folder)
    return sorted(set(folders), key=lambda item: str(item).lower())


class Handler(SimpleHTTPRequestHandler):
    server_version = "NetAppASUPAnalyzer/0.5"

    # ---- authentication helpers ------------------------------------------------

    def session_token(self) -> str | None:
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            return None
        morsel = cookie.get(SESSION_COOKIE)
        return morsel.value if morsel else None

    def current_user(self) -> dict:
        return get_auth().user_for_token(self.session_token())

    def require(self, permission: str | None = None) -> dict:
        """Any approved account may view; other actions need the named permission."""
        user = self.current_user()
        if permission and permission not in user["permissions"]:
            raise AuthError(f"'{PERMISSIONS[permission]}' 권한이 없습니다. 관리자에게 요청하세요.", 403)
        return user

    def check_origin(self) -> None:
        """Block cross-site form posts (CSRF). Browsers send Origin on POST/PATCH/DELETE."""
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc.lower() != (self.headers.get("Host") or "").lower():
            raise AuthError("다른 사이트에서 보낸 요청은 허용하지 않습니다.", 403)
        if (self.headers.get("Sec-Fetch-Site") or "").lower() == "cross-site":
            raise AuthError("다른 사이트에서 보낸 요청은 허용하지 않습니다.", 403)

    def session_cookie(self, token: str, max_age: int) -> str:
        return f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"

    def dispatch(self, handler) -> None:
        try:
            handler()
        except AuthError as exc:
            # Unread request bodies would corrupt a kept-alive connection.
            self.close_connection = True
            self.send_json({"error": str(exc), "auth": exc.status == 401}, HTTPStatus(exc.status))
        except (ValueError, TypeError, RuntimeError, KeyError, json.JSONDecodeError) as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:  # unexpected: keep details in the server log
            print(f"[{time.strftime('%H:%M:%S')}] {self.command} {self.path} failed: {exc!r}", flush=True)
            self.send_json({"error": f"서버 처리 중 오류가 발생했습니다: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    # ---- HTTP verbs ------------------------------------------------------------

    def do_GET(self) -> None:
        self.dispatch(self.handle_get)

    def do_POST(self) -> None:
        self.dispatch(self.handle_post)

    def do_PATCH(self) -> None:
        self.dispatch(self.handle_patch)

    def do_DELETE(self) -> None:
        self.dispatch(self.handle_delete)

    def handle_get(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        if path == "/api/auth/me":
            self.send_json({"user": self.current_user(), "permissions": PERMISSIONS, "requestable": REQUESTABLE})
            return
        if path == "/api/auth/options":
            self.send_json({"permissions": PERMISSIONS, "requestable": REQUESTABLE})
            return
        if path == "/api/admin/users":
            self.require("admin")
            self.send_json(get_auth().users())
            return
        if path.startswith("/api/"):
            self.require()
        if path == "/api/sites":
            self.send_json(inventory.sites())
            return
        if path == "/api/reports":
            site_id = parse_qs(parsed.query).get("siteId", [None])[0]
            self.send_json(inventory.reports(site_id))
            return
        if path == "/api/storage":
            ensure_dirs()
            self.send_json({"reportsDir": str(REPORTS), "database": str(inventory.database),
                            "reportsCount": len(inventory.reports())})
            return
        if path.startswith("/api/reports/"):
            self.send_report(path.rsplit("/", 1)[-1])
            return
        if path == "/":
            self.serve_file(ROOT / "index.html")
            return
        name = path.lstrip("/")
        if name in STATIC_FILES:
            if name not in PUBLIC_FILES:
                self.require()
            self.serve_file(ROOT / (name or "index.html"))
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def handle_post(self) -> None:
        self.check_origin()
        path = urlparse(self.path).path
        auth = get_auth()
        if path == "/api/auth/login":
            data = self.read_json()
            token, user = auth.login(data.get("username"), data.get("password"))
            print(f"[{time.strftime('%H:%M:%S')}] login: {user['username']}", flush=True)
            self.send_json({"user": user}, headers={"Set-Cookie": self.session_cookie(token, SESSION_SECONDS)})
            return
        if path == "/api/auth/logout":
            auth.logout(self.session_token())
            self.send_json({"ok": True}, headers={"Set-Cookie": self.session_cookie("", 0)})
            return
        if path == "/api/auth/register":
            data = self.read_json()
            user = auth.register(data.get("username"), data.get("name"), data.get("password"), data.get("permissions"))
            print(f"[{time.strftime('%H:%M:%S')}] registration requested: {user['username']}", flush=True)
            self.send_json({"user": user}, HTTPStatus.CREATED)
            return
        if path == "/api/auth/password":
            user = self.require()
            data = self.read_json()
            auth.change_password(user["id"], data.get("currentPassword"), data.get("newPassword"))
            self.send_json({"ok": True})
            return
        route = re.fullmatch(r"/api/admin/users/([a-f0-9]+)/(approve|reject|reset-password)", path)
        if route:
            actor = self.require("admin")
            user_id, action = route.groups()
            data = self.read_json()
            if action == "approve":
                result = auth.approve(user_id, data.get("permissions", []), actor)
            elif action == "reject":
                auth.reject(user_id)
                result = {"ok": True}
            else:
                auth.reset_password(user_id, data.get("password"))
                result = {"ok": True}
            print(f"[{time.strftime('%H:%M:%S')}] admin {actor['username']}: {action} {user_id}", flush=True)
            self.send_json(result)
            return
        if path == "/api/sites":
            self.require("manage")
            self.send_json(inventory.save_site(self.read_json().get("name")), HTTPStatus.CREATED)
            return
        route = re.fullmatch(r"/api/devices/([a-f0-9]+)/([a-z]+)", path)
        if route:
            self.require("manage")
            device_id, action = route.groups()
            data = self.read_json()
            if action == "move":
                inventory.move_device(device_id, data.get("siteId"))
            elif action == "link":
                inventory.link_devices(device_id, data.get("targetDeviceId"))
            else:
                raise ValueError("지원하지 않는 장비 작업입니다.")
            self.send_json({"ok": True})
            return
        if path == "/api/upload":
            self.require("upload")
            self.handle_upload()
            return
        if path == "/api/export/excel":
            self.require("export")
            self.handle_excel_export()
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def handle_patch(self) -> None:
        self.check_origin()
        path = urlparse(self.path).path
        route = re.fullmatch(r"/api/admin/users/([a-f0-9]+)", path)
        if route:
            actor = self.require("admin")
            result = get_auth().update_user(route.group(1), self.read_json(), actor)
            print(f"[{time.strftime('%H:%M:%S')}] admin {actor['username']}: update {route.group(1)}", flush=True)
            self.send_json(result)
            return
        if path.startswith("/api/sites/"):
            self.require("manage")
            self.send_json(inventory.save_site(self.read_json().get("name"), path.rsplit("/", 1)[-1]))
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def handle_delete(self) -> None:
        self.check_origin()
        path = unquote(urlparse(self.path).path)
        route = re.fullmatch(r"/api/admin/users/([a-f0-9]+)", path)
        if route:
            actor = self.require("admin")
            get_auth().delete_user(route.group(1), actor)
            print(f"[{time.strftime('%H:%M:%S')}] admin {actor['username']}: delete user {route.group(1)}", flush=True)
            self.send_json({"ok": True})
            return
        if path.startswith("/api/reports/"):
            self.require("delete")
            self.delete_report(path.rsplit("/", 1)[-1])
            return
        if path.startswith("/api/sites/"):
            self.require("delete")
            inventory.delete_site(path.rsplit("/", 1)[-1])
            self.send_json({"sites": inventory.sites()})
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def read_json(self) -> dict:
        # Requiring a JSON content type forces a CORS preflight for cross-site
        # scripts, which this server never approves (CSRF defence).
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            raise ValueError("Content-Type: application/json 요청만 허용합니다.")
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= 16384:
            raise ValueError("요청 크기가 올바르지 않습니다.")
        data = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON 객체가 필요합니다.")
        return data

    def handle_upload(self) -> None:
        ensure_dirs()
        content_type = self.headers.get("Content-Type", "")
        if not content_type.lower().startswith("multipart/form-data"):
            raise ValueError("multipart/form-data 업로드만 허용합니다.")
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            raise ValueError("No upload body")
        if length > MAX_UPLOAD_BYTES:
            self.close_connection = True
            raise ValueError(f"한 번에 업로드할 수 있는 용량({format_bytes(MAX_UPLOAD_BYTES)})을 넘었습니다: "
                             f"{format_bytes(length)}. 파일을 나누어 업로드하세요.")
        body = self.rfile.read(length)
        parts = parse_multipart(body, content_type)
        del body
        if not parts:
            raise ValueError("No files uploaded")

        batch = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        upload_root = UPLOADS / batch
        extract_root = EXTRACTED / batch
        upload_root.mkdir(parents=True)
        extract_root.mkdir(parents=True)

        source_names: list[str] = []
        try:
            budget = MAX_EXTRACTED_BYTES
            for filename, data in parts:
                relative = safe_relative_name(filename)
                target = upload_root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                source_names.append(filename)
            parts.clear()
            for target in sorted(upload_root.rglob("*")):
                if target.is_file() and target.suffix.lower() in {".7z", ".zip"}:
                    budget -= extract_archive(target, extract_root / target.stem, budget)

            candidate_folders = discover_asup_folders(extract_root)
            candidate_folders.extend(discover_asup_folders(upload_root))
            if not candidate_folders:
                raise RuntimeError("AutoSupport folder not found. Upload .7z/.zip files or an extracted folder containing system-info.xml.")

            reports = build_chassis_reports(candidate_folders)
            payloads, pruned = inventory.save_reports(reports, None, source_names)
        finally:
            shutil.rmtree(upload_root, ignore_errors=True)
            shutil.rmtree(extract_root, ignore_errors=True)

        payload = inventory.report(payloads[0]["id"] + ".json")
        saved_ids = {item["id"] for item in payloads}
        summaries_by_id = {item["id"]: item for item in inventory.reports() if item["id"] in saved_ids}
        summaries = [summaries_by_id[item["id"]] for item in payloads]
        warnings = [item["routing"]["warning"] for item in payloads if item.get("routing", {}).get("warning")]
        self.send_json({
            "report": payload,
            "summary": summaries[0], "summaries": summaries, "prunedCount": pruned, "warnings": warnings,
            "storage": {"reportsDir": str(REPORTS), "database": str(inventory.database)},
        })

    def handle_excel_export(self) -> None:
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            raise ValueError("Content-Type: application/json 요청만 허용합니다.")
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            raise ValueError("No report data")
        if length > MAX_EXPORT_BYTES:
            self.close_connection = True
            raise ValueError(f"리포트 데이터가 너무 큽니다({format_bytes(length)}, 최대 {format_bytes(MAX_EXPORT_BYTES)}).")
        report = json.loads(self.rfile.read(length).decode("utf-8"))
        data = export_report_xlsx(report)
        cluster = report.get("cluster", {}).get("name") or "autosupport"
        clean_cluster = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(cluster)).strip("_") or "autosupport"
        chassis = re.sub(r"[^A-Za-z0-9_.-]+", "_", report.get("chassisId") or "unknown")
        filename = f"{clean_cluster}-{chassis}-autosupport-report.xlsx"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def list_reports(self) -> list[dict]:
        return inventory.reports()

    def delete_report(self, filename: str) -> None:
        inventory.delete_report(filename)
        self.send_json({"deleted": filename})

    def send_report(self, filename: str) -> None:
        self.send_json(inventory.report(filename))

    def serve_file(self, path: Path, content_type: str | None = None) -> None:
        if not path.exists() or not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        data = path.read_bytes()
        guessed = content_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if guessed.startswith("text/") or path.suffix in {".js", ".css", ".html"}:
            guessed += "; charset=utf-8"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", guessed)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, payload, status: HTTPStatus = HTTPStatus.OK, headers: dict | None = None) -> None:
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args) -> None:
        print("[%s] %s" % (time.strftime("%H:%M:%S"), format % args))


def main() -> None:
    ensure_dirs()
    os.chdir(ROOT)
    server = ThreadingHTTPServer(("0.0.0.0", 8765), Handler)
    print("NetApp AutoSupport Analyzer")
    print("Open: http://127.0.0.1:8765")
    print("Reports folder:", REPORTS)
    print("Stop: press Ctrl+C")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServer stopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    if "--check-runtime" in sys.argv:
        print(f"Runtime OK: {sys.executable}")
    elif "--reset-admin" in sys.argv:
        ensure_dirs()
        get_auth().reset_admin()
        print("admin 계정을 기본 비밀번호(1234qwer)와 전체 권한으로 복구했습니다. 로그인 후 비밀번호를 바꾸세요.")
    else:
        main()
