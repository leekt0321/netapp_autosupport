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

from inventory import Inventory, build_chassis_reports
from excel_export import export_report_xlsx


ROOT = Path(__file__).resolve().parent
UPLOADS = ROOT / "uploads"
EXTRACTED = ROOT / "work" / "extracted"
REPORTS = ROOT / "reports"
STATIC_FILES = {"", "index.html", "app.js", "styles.css", "report-data.js"}
MAX_UPLOAD_BYTES = 4 * 1024 * 1024 * 1024
inventory = Inventory(REPORTS)


def ensure_dirs() -> None:
    UPLOADS.mkdir(exist_ok=True)
    EXTRACTED.mkdir(parents=True, exist_ok=True)
    REPORTS.mkdir(exist_ok=True)
    inventory.ensure()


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


def extract_archive(path: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    suffix = path.suffix.lower()
    if suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            archive.extractall(destination)
        return
    if suffix == ".7z":
        exe = find_7za()
        if not exe:
            raise RuntimeError("7z/7za executable not found. Install 7-Zip or upload an extracted AutoSupport folder.")
        command = [exe, "x", str(path), f"-o{destination}", "-y"]
        result = subprocess.run(command, capture_output=True, text=True, timeout=600)
        if result.returncode != 0:
            raise RuntimeError(result.stderr or result.stdout or "7z extraction failed")
        return
    raise RuntimeError(f"Unsupported archive type: {path.name}")


def discover_asup_folders(root: Path) -> list[Path]:
    folders = []
    for path in root.rglob("system-info.xml"):
        folder = path.parent
        if (folder / "CLUSTER-INFO.xml").exists():
            folders.append(folder)
    return sorted(set(folders), key=lambda item: str(item).lower())


class Handler(SimpleHTTPRequestHandler):
    server_version = "NetAppASUPAnalyzer/0.4"

    def do_GET(self) -> None:
        try:
            self.handle_get()
        except ValueError as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def handle_get(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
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
            self.serve_file(ROOT / (name or "index.html"))
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        try:
            if path.startswith("/api/reports/"):
                self.delete_report(path.rsplit("/", 1)[-1])
                return
            if path.startswith("/api/sites/"):
                inventory.delete_site(path.rsplit("/", 1)[-1])
                self.send_json({"sites": inventory.sites()})
                return
            self.send_error(HTTPStatus.NOT_FOUND)
        except ValueError as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= 16384:
            raise ValueError("요청 크기가 올바르지 않습니다.")
        data = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON 객체가 필요합니다.")
        return data

    def do_PATCH(self) -> None:
        path = urlparse(self.path).path
        try:
            if path.startswith("/api/sites/"):
                result = inventory.save_site(self.read_json().get("name"), path.rsplit("/", 1)[-1])
                self.send_json(result)
                return
            self.send_error(HTTPStatus.NOT_FOUND)
        except (ValueError, TypeError) as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            if path == "/api/sites":
                self.send_json(inventory.save_site(self.read_json().get("name")), HTTPStatus.CREATED)
                return
            route = re.fullmatch(r"/api/devices/([a-f0-9]+)/([a-z]+)", path)
            if route:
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
                self.handle_upload()
                return
            if path == "/api/export/excel":
                self.handle_excel_export()
                return
            self.send_error(HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def handle_upload(self) -> None:
        ensure_dirs()
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            raise ValueError("No upload body")
        if length > MAX_UPLOAD_BYTES:
            raise ValueError("Upload is too large")
        content_type = self.headers.get("Content-Type", "")
        body = self.rfile.read(length)
        parts = parse_multipart(body, content_type)
        if not parts:
            raise ValueError("No files uploaded")

        batch = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        upload_root = UPLOADS / batch
        extract_root = EXTRACTED / batch
        upload_root.mkdir(parents=True)
        extract_root.mkdir(parents=True)

        source_names: list[str] = []
        try:
            for filename, data in parts:
                relative = safe_relative_name(filename)
                target = upload_root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                source_names.append(filename)
                if target.suffix.lower() in {".7z", ".zip"}:
                    extract_archive(target, extract_root / target.stem)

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
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            raise ValueError("No report data")
        if length > MAX_UPLOAD_BYTES:
            raise ValueError("Report data is too large")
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
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, payload, status: HTTPStatus = HTTPStatus.OK) -> None:
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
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
    else:
        main()
