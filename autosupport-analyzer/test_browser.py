"""Optional real Firefox UI smoke test, without third-party dependencies.

Run: python test_browser.py. Uses only temporary data and a temporary profile.
"""
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import server
from inventory import Inventory
from test_inventory import write_asup
from test_ntp import write_ntp
from test_snmp import write_snmp


class Marionette:
    def __init__(self, port):
        self.connection = socket.create_connection(("127.0.0.1", port), timeout=15)
        self.connection.settimeout(20)
        self.sequence = 0
        self.receive()
        self.command("WebDriver:NewSession", {"capabilities": {"alwaysMatch": {"acceptInsecureCerts": True}}})

    def receive(self):
        length = b""
        while not length.endswith(b":"):
            char = self.connection.recv(1)
            if not char:
                raise RuntimeError("Firefox disconnected")
            length += char
        remaining = int(length[:-1])
        body = b""
        while remaining:
            chunk = self.connection.recv(remaining)
            if not chunk:
                raise RuntimeError("Firefox disconnected")
            remaining -= len(chunk)
            body += chunk
        return json.loads(body)

    def command(self, name, parameters=None):
        self.sequence += 1
        data = json.dumps([0, self.sequence, name, parameters or {}]).encode()
        self.connection.sendall(str(len(data)).encode() + b":" + data)
        message = self.receive()
        if message[2]:
            raise RuntimeError(message[2])
        return message[3]

    def js(self, script):
        result = self.command("WebDriver:ExecuteScript", {"script": script, "args": [], "newSandbox": False, "sandbox": None})
        return result.get("value") if isinstance(result, dict) and "value" in result else result

    def wait_for(self, expression, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = self.js("return " + expression)
            if result:
                return result
            time.sleep(.1)
        raise AssertionError("UI condition timed out: " + expression + "\n" + str(self.js("return document.body.innerText.slice(0,3000)")))


class BrowserTests(unittest.TestCase):
    def test_customer_and_chassis_workflow(self):
        firefox = shutil.which("firefox")
        if not firefox:
            self.skipTest("Firefox is not installed")
        with tempfile.TemporaryDirectory(prefix="asup-browser-") as directory:
            root = Path(directory)
            store = Inventory(root / "reports")
            store.root.mkdir()
            # Exercise the real migration and render every existing chassis projection,
            # without changing the actual user reports.
            sources = list(server.REPORTS.glob("*.json")) or list((server.REPORTS / "legacy-backup").glob("*.json"))
            for path in sources:
                shutil.copy2(path, store.root / path.name)
            store.ensure()
            print("Legacy migration:", len(sources), "sources ->", len(store.reports()), "chassis snapshots; sites:", store.sites())
            profile = root / "firefox-profile"
            profile.mkdir()
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            profile.joinpath("user.js").write_text(f'user_pref("marionette.port", {port});\nuser_pref("browser.shell.checkDefaultBrowser", false);\n')
            with patch.multiple(server, inventory=store, REPORTS=store.root,
                                UPLOADS=root / "uploads", EXTRACTED=root / "work"):
                httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
                thread = threading.Thread(target=httpd.serve_forever, daemon=True)
                thread.start()
                log = root.joinpath("firefox.log").open("w")
                process = subprocess.Popen([firefox, "--headless", "--no-remote", "--marionette", "--profile", str(profile), "about:blank"],
                                           stdout=log, stderr=log, env={**os.environ, "MOZ_CRASHREPORTER_DISABLE": "1"})
                browser = None
                try:
                    deadline = time.monotonic() + 20
                    while time.monotonic() < deadline:
                        try:
                            browser = Marionette(port)
                            break
                        except OSError:
                            if process.poll() is not None:
                                break
                            time.sleep(.2)
                    if not browser:
                        raise AssertionError(root.joinpath("firefox.log").read_text())
                    browser.command("WebDriver:Navigate", {"url": f"http://127.0.0.1:{httpd.server_port}/"})
                    browser.wait_for("document.querySelectorAll('.device-card').length > 0")
                    browser.wait_for("document.querySelectorAll('.node-card').length > 0")
                    browser.js("window.testErrors = []; window.addEventListener('error', e => window.testErrors.push(e.message)); window.addEventListener('unhandledrejection', e => window.testErrors.push(String(e.reason)));")
                    # 팀 추가 → 팀 아래에 사이트 추가(총 장비 2대) → 이름 수정
                    browser.js("document.querySelector('#createTeamButton').click(); document.querySelector('#teamNameInput').value='브라우저 1팀'; document.querySelector('#teamForm').requestSubmit();")
                    browser.wait_for("document.querySelector('.tree-team strong')?.textContent === '브라우저 1팀'")
                    browser.js("document.querySelector('[data-team-add-site]').click(); document.querySelector('#siteNameInput').value='브라우저 고객사'; document.querySelector('#siteExpectedInput').value='2'; document.querySelector('#siteForm').requestSubmit();")
                    browser.wait_for("document.querySelector('#libraryTitle').textContent === '브라우저 1팀 / 브라우저 고객사'")
                    self.assertEqual(browser.js("return document.querySelectorAll('.device-card').length"), 0)
                    self.assertEqual(browser.js("return document.querySelector('.tree-site.is-selected .tree-ratio').textContent"), "0/2대")
                    browser.js("document.querySelector('#editSiteButton').click(); document.querySelector('#siteNameInput').value='브라우저 고객사 수정'; document.querySelector('#siteForm').requestSubmit();")
                    browser.wait_for("document.querySelector('#libraryTitle').textContent === '브라우저 1팀 / 브라우저 고객사 수정'")
                    customer_site = browser.js("return document.querySelector('.tree-site.is-selected').dataset.site")

                    folders = [write_asup(root / f"fixture-{i}", "BROWSER-CHASSIS", f"SN-{i}", f"node{i}", partner=f"node{1-i}") for i in range(2)]
                    for index, folder in enumerate(folders):
                        write_ntp(folder)
                        write_snmp(folder, enabled="off" if index == 0 else "on")
                    def upload(selected):
                        files = [{"path": f"{folder.name}/{path.name}", "name": path.name, "content": path.read_text()}
                                 for folder in selected for path in folder.iterdir()]
                        script = "const dt = new DataTransfer(); for (const item of " + json.dumps(files) + ") { const f = new File([item.content], item.name); Object.defineProperty(f, 'webkitRelativePath', {value:item.path}); dt.items.add(f); } document.querySelector('#folderInput').files=dt.files; document.querySelector('#uploadForm').requestSubmit();"
                        browser.js(script)
                        browser.wait_for("!document.querySelector('#uploadButton').disabled && document.querySelector('#uploadStatus').textContent.includes('저장 완료')")
                    upload(folders)
                    self.assertEqual(browser.js("return document.querySelector('.tree-site.is-selected').dataset.site"), "unassigned")
                    self.assertIn("미분류 1대", browser.js("return document.querySelector('#uploadStatus').textContent"))
                    browser.js("document.querySelector('.device-move').click(); document.querySelector('#deviceTargetSelect').value=" + json.dumps(customer_site) + "; document.querySelector('#deviceForm').requestSubmit();")
                    browser.wait_for("document.querySelector('#uploadStatus').textContent.includes('이동했습니다')")
                    browser.js("document.querySelector('.tree-site[data-site=\"" + customer_site + "\"]').click()")
                    browser.wait_for("document.querySelector('#deviceIdentityLine').textContent.includes('BROWSER-CHASSIS')")
                    self.assertEqual(browser.js("return document.querySelectorAll('.device-card').length"), 1)
                    self.assertEqual(browser.js("return document.querySelector('.tree-site.is-selected .tree-ratio').textContent"), "1/2대")
                    self.assertEqual(browser.js("return document.querySelectorAll('.node-card').length"), 2)
                    self.assertIn("BROWSER-CHASSIS", browser.js("return document.querySelector('#deviceIdentityLine').textContent"))
                    self.assertIn("10.0.0.10", browser.js("return document.querySelector('#ntpNodeTable').textContent"))
                    self.assertIn("외부 서버 직접 선택", browser.js("return document.querySelector('#ntpNodeTable').textContent"))
                    self.assertIn("8/8회", browser.js("return document.querySelector('#ntpPeerTable').textContent"))
                    self.assertIn("서비스 비활성", browser.js("return document.querySelector('#snmpNodeTable').textContent"))
                    self.assertIn("활성화됨 · 실제 통신 미확인", browser.js("return document.querySelector('#snmpNodeTable').textContent"))
                    self.assertNotIn("FAKE-COMMUNITY-SECRET", browser.js("return document.body.textContent"))
                    path = folders[0] / "system-info.xml"
                    path.write_text(path.read_text().replace("SN-0", "NEW-SERIAL"))
                    browser.js("document.querySelector('.tree-site[data-site=\"unassigned\"]').click()")
                    browser.wait_for("document.querySelector('#libraryTitle').textContent === '미분류'")
                    upload([folders[0]])
                    self.assertEqual(browser.js("return document.querySelector('.tree-site.is-selected').dataset.site"), customer_site)
                    self.assertIn("브라우저 고객사 수정 1대", browser.js("return document.querySelector('#uploadStatus').textContent"))
                    self.assertIn("컨트롤러 교체 추정", browser.js("return document.querySelector('#comparisonTable').textContent"))
                    browser.js("const search=document.querySelector('.table-tools[data-for=\"comparisonTable\"] input'); search.value='없는항목'; search.dispatchEvent(new Event('input', {bubbles:true}));")
                    self.assertIn("검색 결과 없음", browser.js("return document.querySelector('#comparisonTable').textContent"))
                    browser.js("const search=document.querySelector('.table-tools[data-for=\"comparisonTable\"] input'); search.value=''; search.dispatchEvent(new Event('input', {bubbles:true}));")
                    self.assertIn("컨트롤러 교체 추정", browser.js("return document.querySelector('#comparisonTable').textContent"))
                    self.assertIn("이번 업로드에 미포함", browser.js("return document.querySelector('#nodeCards').textContent"))
                    self.assertIn("이전 정보 유지", browser.js("return document.querySelector('#ntpNodeTable').textContent"))
                    self.assertIn("이전 정보 유지", browser.js("return document.querySelector('#snmpNodeTable').textContent"))
                    self.assertFalse(browser.js("return document.querySelector('#previousReportButton').hidden"))
                    browser.js("document.querySelector('#previousReportButton').click()")
                    browser.wait_for("document.querySelector('#comparisonSummary').textContent.includes('이전 이력이 없습니다')")
                    browser.js("document.querySelector('.report-item').click()")
                    browser.wait_for("document.querySelector('#comparisonTable').textContent.includes('컨트롤러 교체 추정')")
                    browser.js("document.querySelector('.device-move').click(); document.querySelector('#deviceTargetSelect').value='unassigned'; document.querySelector('#deviceForm').requestSubmit();")
                    browser.wait_for("document.querySelector('#siteSummary').textContent.startsWith('장비 0/2대')")
                    browser.js("window.confirm=()=>true; document.querySelector('#deleteSiteButton').click()")
                    browser.wait_for("document.querySelector('.tree-site.is-selected').dataset.site === 'unassigned'")
                    browser.js("window.confirm=()=>true; document.querySelector('[data-team-delete]').click()")
                    browser.wait_for("!document.querySelector('.tree-team[data-team]')")
                    browser.wait_for("document.querySelector('#sourceLine').textContent.includes('미분류')")
                    self.assertEqual(browser.js("return window.testErrors"), [])
                    # Optional visual artifact for manual inspection, outside the repo.
                    capture = browser.command("WebDriver:TakeScreenshot", {"full": False})
                    import base64
                    image = capture.get("value", capture) if isinstance(capture, dict) else capture
                    Path("/tmp/asup-inventory-preview.png").write_bytes(base64.b64decode(image))
                    print("Browser workflow passed; screenshot: /tmp/asup-inventory-preview.png")
                finally:
                    if browser:
                        browser.connection.close()
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                    log.close()
                    httpd.shutdown()
                    httpd.server_close()
                    thread.join()


if __name__ == "__main__":
    unittest.main(verbosity=2)
