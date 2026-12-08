"""Customer sites, chassis identities and transactional JSON snapshot history."""
from __future__ import annotations

import copy
import hashlib
import json
import re
import shutil
import sqlite3
import threading
import uuid
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from parser import build_report, chassis_id_from_text, node_identity, summarize_ntp_nodes, summarize_snmp_nodes, valid_chassis_id


UNASSIGNED = "unassigned"
HISTORY_LIMIT = 11  # Current snapshot plus ten previous snapshots.
NODE_TABLES = ("networkPorts", "fcpAdapters", "aggregates", "spareDisks", "eventLogs",
               "sysconfigA", "sysconfigCa", "sysconfigSlots", "licenses")


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="microseconds")


def report_groups(report: dict) -> list[dict]:
    """Split existing reports using evidence embedded in each controller's raw output."""
    groups = defaultdict(list)
    raw = {item.get("node"): item.get("output", "") for item in report.get("sysconfigA", [])}
    for original in report.get("nodes", []):
        node = copy.deepcopy(original)
        node["chassisId"] = valid_chassis_id(node.get("chassisId")) or chassis_id_from_text(
            node.get("sysconfigA") or raw.get(node.get("hostname"), ""))
        # Missing identities must never coalesce based on a name, model, or missing value.
        key = node["chassisId"] or "unknown-" + uuid.uuid4().hex
        groups[key].append(node)
    if not groups:
        groups["unknown-" + uuid.uuid4().hex] = []
    return [project_report(report, nodes) for nodes in groups.values()]


def project_report(report: dict, nodes: list[dict]) -> dict:
    result = copy.deepcopy(report)
    result["nodes"] = nodes
    names = {node.get("hostname") for node in nodes}
    for key in NODE_TABLES:
        result[key] = [row for row in report.get(key, [])
                       if row.get("node") in names or (key == "licenses" and row.get("node") == "Cluster")]
    management = result.get("cluster", {}).get("management", {})
    management["nodes"] = [row for row in management.get("nodes", []) if row.get("node") in names]
    if "autosupport" in result:
        result["autosupport"]["nodes"] = [row for row in result["autosupport"].get("nodes", [])
                                           if row.get("node") in names]
    result["chassisId"] = next((node["chassisId"] for node in nodes if node.get("chassisId")), "")
    refresh_protocols(result)
    result["scopeNote"] = "컨트롤러는 선택한 샤시 기준입니다. 디스크·볼륨·SVM·복제 등은 ASUP에 포함된 클러스터 범위 정보입니다."
    return result


def refresh_ntp(report: dict) -> None:
    report["ntp"] = summarize_ntp_nodes(report.get("nodes", []), report.get("ntp"))
    report.setdefault("cluster", {})["ntp"] = copy.deepcopy(report["ntp"])


def refresh_snmp(report: dict) -> None:
    report["snmp"] = summarize_snmp_nodes(report.get("nodes", []))


def refresh_protocols(report: dict) -> None:
    refresh_ntp(report)
    refresh_snmp(report)


def build_chassis_reports(folders: list[Path]) -> list[dict]:
    groups = defaultdict(list)
    seen = set()
    for folder in folders:
        identity = node_identity(folder)
        # Reject duplicate exports of one controller in the same batch instead of silently
        # treating two collection dates as two distinct controllers.
        marker = identity["nodeUuid"] or str(folder)
        if marker in seen:
            raise ValueError("같은 노드의 ASUP가 여러 개 선택되었습니다. 노드별로 하나의 수집본만 업로드하세요.")
        seen.add(marker)
        key = identity["chassisId"] or "unknown-" + uuid.uuid4().hex
        groups[key].append(folder)
    reports = []
    for group in groups.values():
        report = build_report(group)
        uuids = {node.get("clusterUuid") for node in report["nodes"] if node.get("clusterUuid")}
        if len(uuids) > 1:
            raise ValueError("동일 샤시에 서로 다른 Cluster UUID의 수집본이 섞여 있습니다. 수집 시점을 확인하세요.")
        report["clusterMembers"] = node_identity(group[0])["clusterMembers"]
        reports.append(project_report(report, report["nodes"]))
    return reports


def match_node(node: dict, candidates: list[dict]) -> dict | None:
    for field in ("nodeUuid", "serial", "hostname"):
        value = node.get(field)
        if value and value != "-":
            matches = [old for old in candidates if old.get(field) == value]
            if len(matches) == 1:
                return matches[0]
    return None


def carry_forward(report: dict, previous: dict | None, timestamp: str) -> dict:
    result = copy.deepcopy(report)
    uploaded = result.get("nodes", [])
    for node in uploaded:
        node["lastSeenAt"] = timestamp
        node["carriedForward"] = False
    result["updatedNodes"] = [node.get("hostname", "-") for node in uploaded]
    if not previous:
        refresh_protocols(result)
        return result
    remaining = list(previous.get("nodes", []))
    for node in uploaded:
        matched = match_node(node, remaining)
        if matched is not None:
            remaining.remove(matched)
    carried_names = set()
    for old in remaining:
        old = copy.deepcopy(old)
        old["carriedForward"] = True
        old.setdefault("lastSeenAt", previous.get("savedAt", previous.get("generatedAt", "-")))
        result["nodes"].append(old)
        carried_names.add(old.get("hostname"))
    if carried_names:
        for key in NODE_TABLES:
            # Current cluster-wide tables can already contain the unuploaded node.
            # Use its last collected rows consistently, with the node marked as carried.
            fresh = [row for row in result.get(key, []) if row.get("node") not in carried_names]
            fresh.extend(copy.deepcopy(row) for row in previous.get(key, []) if row.get("node") in carried_names)
            result[key] = fresh
        mgmt = result.setdefault("cluster", {}).setdefault("management", {})
        mgmt["nodes"] = [row for row in mgmt.get("nodes", []) if row.get("node") not in carried_names]
        mgmt["nodes"].extend(copy.deepcopy(row) for row in previous.get("cluster", {}).get("management", {}).get("nodes", [])
                             if row.get("node") in carried_names)
    result["carriedNodes"] = sorted(carried_names)
    refresh_protocols(result)
    return result


def comparison(current: dict, previous: dict | None) -> dict:
    if not previous:
        return {"previousFile": None, "changes": [], "message": "비교할 이전 이력이 없습니다."}
    changes = []

    def add(section, item, before, after, kind="변경"):
        if before != after:
            changes.append({"section": section, "item": item, "before": before,
                            "after": after, "kind": kind})

    for key, label in (("name", "클러스터 이름"), ("uuid", "Cluster UUID"), ("ontap", "ONTAP")):
        add("클러스터", label, previous.get("cluster", {}).get(key, "-"), current.get("cluster", {}).get(key, "-"))
    add("장비", "Chassis ID", previous.get("chassisId", "-"), current.get("chassisId", "-"))
    for field, label in (("servers", "설정 서버"), ("timezone", "Timezone")):
        old = previous.get("ntp", {}).get(field, "-")
        add("NTP", label, old, current.get("ntp", {}).get(field, "-"), "수집 보완" if old in {None, "", "-"} else "변경")
    remaining = list(previous.get("nodes", []))
    for node in current.get("nodes", []):
        old = match_node(node, remaining)
        if old is None:
            add("컨트롤러", node.get("hostname", "-"), "없음", node.get("serial", "-"), "추가 / 식별 확인")
            continue
        remaining.remove(old)
        if node.get("snmp"):
            for key, label in (("serviceEnabled", "서비스 활성"), ("trapsEnabled", "트랩 활성 설정"),
                               ("communityCount", "Community 수"), ("trapHosts", "트랩 대상")):
                before = old.get("snmp", {}).get(key)
                add("SNMP", f"{old.get('hostname', '-')} / {label}", before,
                    node["snmp"].get(key), "수집 보완" if before is None else "변경")
        for key, label in (("hostname", "hostname"), ("serial", "시리얼"), ("systemId", "System ID"),
                           ("model", "모델"), ("ontap", "ONTAP"), ("spIp", "SP IP"), ("spFirmware", "SP 펌웨어")):
            add("컨트롤러", f"{old.get('hostname', '-')} / {label}", old.get(key, "-"), node.get(key, "-"),
                "컨트롤러 교체 추정" if key == "serial" else "변경")

    keys = {
        "networkPorts": ("node", "port"), "networkInterfaces": ("vserver", "lif"),
        "aggregates": ("node", "name"), "volumes": ("vserver", "volume"),
        "luns": ("vserver", "path"), "igroups": ("vserver", "igroup"),
        "shelves": ("serial",), "licenses": ("node", "package"),
        "cifsShares": ("vserver", "share"), "nfsExportRules": ("vserver", "policy", "ruleIndex"),
    }
    volatile = {"used", "available", "usedPercent", "inodePercent", "allocatedVolume", "allocatedLun", "lifCount", "source"}
    for section, fields in keys.items():
        def index(rows):
            return {tuple(str(row.get(k, "-")) for k in fields):
                    {k: v for k, v in row.items() if k not in volatile} for row in rows}
        old_rows, new_rows = index(previous.get(section, [])), index(current.get(section, []))
        for identity in sorted(old_rows.keys() | new_rows.keys()):
            old, new = old_rows.get(identity), new_rows.get(identity)
            add(section, " / ".join(identity), old or "없음", new or "없음",
                "추가" if old is None else "제거" if new is None else "변경")
    return {"previousFile": previous["id"] + ".json", "changes": changes,
            "message": f"직전 이력 대비 {len(changes)}개 변경"}


class Inventory:
    def __init__(self, reports_dir: Path):
        self.root = reports_dir
        self.database = reports_dir / "inventory.sqlite3"
        self.lock = threading.RLock()
        self.initialized = False
        self.summary_cache = {}  # snapshot id -> 통합 플랫폼용 요약 (스냅샷 내용은 바뀌지 않음)

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.database, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def ensure(self):
        with self.lock:
            if self.initialized:
                return
            self.root.mkdir(parents=True, exist_ok=True)
            with self.transaction() as db:
                db.execute("CREATE TABLE IF NOT EXISTS sites (id TEXT PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE, created_at TEXT NOT NULL)")
                db.execute("CREATE TABLE IF NOT EXISTS devices (id TEXT PRIMARY KEY, site_id TEXT NOT NULL REFERENCES sites(id), created_at TEXT NOT NULL)")
                db.execute("CREATE TABLE IF NOT EXISTS identities (site_id TEXT NOT NULL REFERENCES sites(id), chassis_id TEXT NOT NULL, device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE, PRIMARY KEY(site_id,chassis_id))")
                db.execute("CREATE TABLE IF NOT EXISTS snapshots (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, device_id TEXT NOT NULL REFERENCES devices(id), created_at TEXT NOT NULL, payload TEXT NOT NULL)")
                db.execute("CREATE INDEX IF NOT EXISTS snapshots_device ON snapshots(device_id,created_at,seq)")
                db.execute("CREATE TABLE IF NOT EXISTS imports (filename TEXT PRIMARY KEY, digest TEXT NOT NULL)")
                db.execute("INSERT OR IGNORE INTO sites(id,name,created_at) VALUES (?,?,?)", (UNASSIGNED, "미분류", now()))
                # 팀 → 사이트 트리, 사이트별 총 장비 대수, 통합 플랫폼 설정
                db.execute("CREATE TABLE IF NOT EXISTS teams (id TEXT PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE, created_at TEXT NOT NULL)")
                columns = {row[1] for row in db.execute("PRAGMA table_info(sites)")}
                if "team_id" not in columns:
                    db.execute("ALTER TABLE sites ADD COLUMN team_id TEXT REFERENCES teams(id)")
                if "expected_devices" not in columns:
                    db.execute("ALTER TABLE sites ADD COLUMN expected_devices INTEGER")
                db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            self._migrate_legacy()
            self.initialized = True

    def _migrate_legacy(self):
        # Import all chassis projections atomically per source. Originals are archived
        # only after commit, so a failed import or restart cannot lose a report.
        for path in sorted(self.root.glob("*.json")):
            content = path.read_bytes()
            digest = hashlib.sha256(content).hexdigest()
            try:
                original = json.loads(content)
            except (ValueError, UnicodeError):
                continue  # Leave malformed legacy files untouched for recovery.
            with self.transaction() as db:
                imported = db.execute("SELECT digest FROM imports WHERE filename=?", (path.name,)).fetchone()
                if imported and imported[0] != digest:
                    raise ValueError(f"이전 가져오기 후 원본 리포트가 변경되었습니다: {path.name}")
                if not imported:
                    for report in report_groups(original):
                        report["legacySource"] = path.name
                        report["legacyImported"] = True
                        stamp = original.get("savedAt") or original.get("generatedAt") or now()
                        payload = self._insert(db, report, UNASSIGNED, original.get("sourceNames", []), stamp)
                        self._prune(db, payload["deviceId"])
                    db.execute("INSERT INTO imports VALUES (?,?)", (path.name, digest))
            backup = self.root / "legacy-backup" / path.name
            backup.parent.mkdir(exist_ok=True)
            if backup.exists():
                if hashlib.sha256(backup.read_bytes()).hexdigest() != digest:
                    raise ValueError(f"기존 백업과 내용이 다릅니다: {path.name}")
                path.unlink()
            else:
                shutil.move(str(path), str(backup))

    @staticmethod
    def _site(db, site_id):
        site = db.execute("SELECT * FROM sites WHERE id=?", (site_id,)).fetchone()
        if not site:
            raise ValueError("사이트를 찾을 수 없습니다.")
        return site

    @staticmethod
    def _device(db, device_id):
        device = db.execute("SELECT * FROM devices WHERE id=?", (device_id,)).fetchone()
        if not device:
            raise ValueError("장비를 찾을 수 없습니다.")
        return device

    @staticmethod
    def _name(name):
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
            raise ValueError("사이트 이름을 1~100자로 입력하세요.")
        return name.strip()

    @staticmethod
    def _team(db, team_id):
        team = db.execute("SELECT * FROM teams WHERE id=?", (team_id,)).fetchone()
        if not team:
            raise ValueError("팀을 찾을 수 없습니다.")
        return team

    @staticmethod
    def _expected(value):
        """사이트의 총 장비 대수. 비워 두면 미지정(None)."""
        if value in (None, ""):
            return None
        if isinstance(value, bool):
            raise ValueError("총 장비 대수는 0~9999 사이의 숫자로 입력하세요.")
        try:
            number = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("총 장비 대수는 0~9999 사이의 숫자로 입력하세요.") from exc
        if isinstance(value, float) and value != number or not 0 <= number <= 9999:
            raise ValueError("총 장비 대수는 0~9999 사이의 숫자로 입력하세요.")
        return number

    def sites(self):
        self.ensure()
        with self.lock, self.transaction() as db:
            return [dict(row) for row in db.execute(
                "SELECT s.id,s.name,s.team_id AS teamId,t.name AS teamName,s.expected_devices AS expectedDevices,"
                "COUNT(DISTINCT d.id) AS devices,COUNT(r.id) AS reports FROM sites s "
                "LEFT JOIN teams t ON t.id=s.team_id "
                "LEFT JOIN devices d ON d.site_id=s.id LEFT JOIN snapshots r ON r.device_id=d.id "
                "GROUP BY s.id ORDER BY s.id != ?,s.name", (UNASSIGNED,))]

    _KEEP = object()

    def save_site(self, name=None, site_id=None, team_id=_KEEP, expected_devices=_KEEP):
        """사이트 추가/수정. 수정 시 넘기지 않은 항목(name=None, _KEEP)은 그대로 둔다."""
        self.ensure()
        if name is not None or not site_id:
            name = self._name(name)
        with self.lock, self.transaction() as db:
            if team_id is not self._KEEP:
                team_id = team_id or None
                if team_id:
                    self._team(db, team_id)
            if expected_devices is not self._KEEP:
                expected_devices = self._expected(expected_devices)
            try:
                if site_id:
                    self._site(db, site_id)
                    if site_id == UNASSIGNED and (name is not None or team_id is not self._KEEP):
                        raise ValueError("미분류 사이트의 이름과 팀은 변경할 수 없습니다.")
                    if name is not None:
                        db.execute("UPDATE sites SET name=? WHERE id=?", (name, site_id))
                    if team_id is not self._KEEP:
                        db.execute("UPDATE sites SET team_id=? WHERE id=?", (team_id, site_id))
                    if expected_devices is not self._KEEP:
                        db.execute("UPDATE sites SET expected_devices=? WHERE id=?", (expected_devices, site_id))
                else:
                    site_id = uuid.uuid4().hex
                    db.execute("INSERT INTO sites(id,name,created_at,team_id,expected_devices) VALUES (?,?,?,?,?)",
                               (site_id, name, now(), None if team_id is self._KEEP else team_id,
                                None if expected_devices is self._KEEP else expected_devices))
            except sqlite3.IntegrityError as exc:
                raise ValueError("같은 이름의 사이트가 이미 있습니다.") from exc
            row = db.execute("SELECT name,team_id,expected_devices FROM sites WHERE id=?", (site_id,)).fetchone()
        return {"id": site_id, "name": row["name"], "teamId": row["team_id"], "expectedDevices": row["expected_devices"]}

    # ── 팀 ──
    def teams(self):
        self.ensure()
        with self.lock, self.transaction() as db:
            return [dict(row) for row in db.execute(
                "SELECT t.id,t.name,COUNT(s.id) AS sites FROM teams t LEFT JOIN sites s ON s.team_id=t.id "
                "GROUP BY t.id ORDER BY t.name")]

    def save_team(self, name, team_id=None):
        self.ensure()
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 50:
            raise ValueError("팀 이름을 1~50자로 입력하세요.")
        name = name.strip()
        with self.lock, self.transaction() as db:
            try:
                if team_id:
                    self._team(db, team_id)
                    db.execute("UPDATE teams SET name=? WHERE id=?", (name, team_id))
                else:
                    team_id = uuid.uuid4().hex
                    db.execute("INSERT INTO teams VALUES (?,?,?)", (team_id, name, now()))
            except sqlite3.IntegrityError as exc:
                raise ValueError("같은 이름의 팀이 이미 있습니다.") from exc
        return {"id": team_id, "name": name}

    def delete_team(self, team_id):
        self.ensure()
        with self.lock, self.transaction() as db:
            self._team(db, team_id)
            if db.execute("SELECT 1 FROM sites WHERE team_id=?", (team_id,)).fetchone():
                raise ValueError("사이트가 있는 팀입니다. 사이트를 다른 팀으로 옮기거나 삭제한 후 삭제하세요.")
            db.execute("DELETE FROM teams WHERE id=?", (team_id,))

    def delete_site(self, site_id):
        self.ensure()
        with self.lock, self.transaction() as db:
            self._site(db, site_id)
            if site_id == UNASSIGNED:
                raise ValueError("미분류 사이트는 삭제할 수 없습니다.")
            if db.execute("SELECT 1 FROM devices WHERE site_id=?", (site_id,)).fetchone():
                raise ValueError("장비가 있는 사이트입니다. 장비를 다른 사이트로 이동하거나 이력을 정리한 후 삭제하세요.")
            db.execute("DELETE FROM sites WHERE id=?", (site_id,))

    def _latest(self, db, device_id):
        row = db.execute("SELECT payload FROM snapshots WHERE device_id=? ORDER BY created_at DESC,seq DESC LIMIT 1", (device_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def _insert(self, db, report, site_id, source_names, timestamp, carry=True):
        chassis = valid_chassis_id(report.get("chassisId"))
        identity = db.execute("SELECT device_id FROM identities WHERE site_id=? AND chassis_id=?", (site_id, chassis)).fetchone() if chassis else None
        device_id = identity[0] if identity else uuid.uuid4().hex
        if not identity:
            db.execute("INSERT INTO devices VALUES (?,?,?)", (device_id, site_id, timestamp))
            if chassis:
                db.execute("INSERT INTO identities VALUES (?,?,?)", (site_id, chassis, device_id))
        previous = self._latest(db, device_id) if carry else None
        payload = carry_forward(report, previous, timestamp)
        payload.update({"id": uuid.uuid4().hex, "deviceId": device_id, "siteId": site_id,
                        "chassisId": chassis, "savedAt": timestamp, "sourceNames": source_names,
                        "sourceFolders": source_names, "storageMode": "json-in-sqlite", "schemaVersion": 1})
        db.execute("INSERT INTO snapshots(id,device_id,created_at,payload) VALUES (?,?,?,?)",
                   (payload["id"], device_id, timestamp, json.dumps(payload, ensure_ascii=False)))
        return payload

    def save_reports(self, reports, site_id, source_names):
        """None selects automatic upload routing; explicit sites are for imports/setup."""
        self.ensure()
        if not reports:
            raise ValueError("저장할 분석 결과가 없습니다.")
        with self.lock, self.transaction() as db:
            if site_id is not None:
                self._site(db, site_id)
            stamp = now()
            payloads = []
            for report in reports:
                target = site_id
                if target is None:
                    target, routing = self._upload_site(db, report.get("chassisId"))
                    report = {**report, "routing": routing}
                payloads.append(self._insert(db, report, target, source_names, stamp))
            pruned = 0
            for device_id in {payload["deviceId"] for payload in payloads}:
                pruned += self._prune(db, device_id)
        return payloads, pruned

    @staticmethod
    def _upload_site(db, chassis_id):
        chassis = valid_chassis_id(chassis_id)
        matches = list(db.execute(
            "SELECT s.id,s.name FROM identities i JOIN sites s ON s.id=i.site_id "
            "WHERE i.chassis_id=? AND s.id<>? ORDER BY s.name", (chassis, UNASSIGNED))) if chassis else []
        if len(matches) == 1:
            return matches[0]["id"], {"mode": "automatic", "reason": "matched"}
        reason = "ambiguous" if len(matches) > 1 else "unregistered" if chassis else "missing"
        routing = {"mode": "automatic", "reason": reason}
        if len(matches) > 1:
            routing["warning"] = f"Chassis ID {chassis}가 여러 사이트({', '.join(row['name'] for row in matches)})에 있어 미분류로 저장했습니다. 소속 사이트를 확인하세요."
        return UNASSIGNED, routing

    @staticmethod
    def _prune(db, device_id):
        cursor = db.execute("DELETE FROM snapshots WHERE device_id=? AND id NOT IN "
                            "(SELECT id FROM snapshots WHERE device_id=? ORDER BY created_at DESC,seq DESC LIMIT ?)",
                            (device_id, device_id, HISTORY_LIMIT))
        return cursor.rowcount

    def _summary(self, db, row):
        data = json.loads(row["payload"])
        device = self._device(db, row["device_id"])
        return {"file": data["id"] + ".json", "id": data["id"], "deviceId": row["device_id"],
                "siteId": device["site_id"], "chassisId": data.get("chassisId", ""),
                "siteName": self._site(db, device["site_id"])["name"],
                "cluster": data.get("cluster", {}).get("name", "-"),
                "clusterUuid": data.get("cluster", {}).get("uuid", ""),
                "savedAt": row["created_at"], "generatedAt": data.get("generatedAt", "-"),
                "nodes": len(data.get("nodes", [])),
                "hostnames": [n.get("hostname", "-") for n in data.get("nodes", [])],
                "volumes": len(data.get("volumes", [])), "disks": data.get("disks", {}).get("total", 0),
                "carriedNodes": [n.get("hostname", "-") for n in data.get("nodes", []) if n.get("carriedForward")],
                "identityMissing": not bool(data.get("chassisId")), "legacyImported": bool(data.get("legacyImported"))}

    def reports(self, site_id=None):
        self.ensure()
        with self.lock, self.transaction() as db:
            query = "SELECT r.* FROM snapshots r JOIN devices d ON r.device_id=d.id"
            args = ()
            if site_id is not None:
                self._site(db, site_id)
                query += " WHERE d.site_id=?"
                args = (site_id,)
            return [self._summary(db, row) for row in db.execute(query + " ORDER BY r.created_at DESC,r.seq DESC", args)]

    def report(self, filename):
        self.ensure()
        snapshot_id = filename.removesuffix(".json")
        with self.lock, self.transaction() as db:
            row = db.execute("SELECT * FROM snapshots WHERE id=?", (snapshot_id,)).fetchone()
            if not row:
                raise ValueError("리포트를 찾을 수 없습니다.")
            result = json.loads(row["payload"])
            refresh_protocols(result)
            device = self._device(db, row["device_id"])
            result["deviceId"] = device["id"]
            result["siteId"] = device["site_id"]
            result["siteName"] = self._site(db, device["site_id"])["name"]
            result["chassisAliases"] = [r[0] for r in db.execute("SELECT chassis_id FROM identities WHERE device_id=? ORDER BY chassis_id", (device["id"],))]
            older = db.execute("SELECT payload FROM snapshots WHERE device_id=? AND "
                               "(created_at<? OR (created_at=? AND seq<?)) ORDER BY created_at DESC,seq DESC LIMIT 1",
                               (device["id"], row["created_at"], row["created_at"], row["seq"])).fetchone()
            result["comparison"] = comparison(result, json.loads(older[0]) if older else None)
            return result

    def repair_ntp(self, evidence: list[dict], apply=False) -> dict:
        return self._repair_protocol(evidence, "ntp", apply)

    def repair_snmp(self, evidence: list[dict], apply=False) -> dict:
        return self._repair_protocol(evidence, "snmp", apply)

    def _repair_protocol(self, evidence: list[dict], protocol: str, apply=False) -> dict:
        """Repair only snapshots tied to the exact archive and controller output.

        Never use today's settings to fill a different historical collection.
        Existing IDs, ownership and timestamps are unchanged; keep a DB backup.
        """
        self.ensure()
        with self.lock:
            backup = None
            if apply:
                folder = self.root / "maintenance-backup"
                folder.mkdir(exist_ok=True)
                backup = folder / (protocol + "-before-" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8] + ".sqlite3")
                source = sqlite3.connect(self.database)
                destination = sqlite3.connect(backup)
                try:
                    source.backup(destination)
                finally:
                    destination.close()
                    source.close()
            updated, nodes_updated = 0, 0
            with self.transaction() as db:
                for row in db.execute("SELECT id,payload FROM snapshots").fetchall():
                    payload = json.loads(row["payload"])
                    archives = {Path(str(name).replace("\\", "/")).name for name in payload.get("sourceNames", [])}
                    count = 0
                    for node in payload.get("nodes", []):
                        matches = [item for item in evidence if item["archiveName"] in archives
                                   and item["chassisId"] == valid_chassis_id(payload.get("chassisId"))
                                   and item["serial"] == node.get("serial") and item["hostname"] == node.get("hostname")
                                   and item["sysconfigA"].strip() == node.get("sysconfigA", "").strip()]
                        if len(matches) == 1 and node.get(protocol) != matches[0][protocol]:
                            node[protocol] = copy.deepcopy(matches[0][protocol])
                            count += 1
                    if count:
                        if protocol == "ntp":
                            refresh_ntp(payload)
                        else:
                            refresh_snmp(payload)
                        if apply:
                            db.execute("UPDATE snapshots SET payload=? WHERE id=?", (json.dumps(payload, ensure_ascii=False), row["id"]))
                            self.summary_cache.pop(row["id"], None)
                        updated += 1
                        nodes_updated += count
            return {"snapshots": updated, "nodes": nodes_updated, "backup": str(backup) if backup else None, "applied": apply}

    def delete_report(self, filename):
        self.ensure()
        with self.lock, self.transaction() as db:
            row = db.execute("SELECT device_id FROM snapshots WHERE id=?", (filename.removesuffix(".json"),)).fetchone()
            if not row:
                raise ValueError("리포트를 찾을 수 없습니다.")
            db.execute("DELETE FROM snapshots WHERE id=?", (filename.removesuffix(".json"),))
            if not db.execute("SELECT 1 FROM snapshots WHERE device_id=?", (row[0],)).fetchone():
                db.execute("DELETE FROM devices WHERE id=?", (row[0],))

    def move_device(self, device_id, site_id):
        self.ensure()
        with self.lock, self.transaction() as db:
            device = self._device(db, device_id)
            self._site(db, site_id)
            if device["site_id"] == site_id:
                return
            aliases = [row[0] for row in db.execute("SELECT chassis_id FROM identities WHERE device_id=?", (device_id,))]
            if any(db.execute("SELECT 1 FROM identities WHERE site_id=? AND chassis_id=?", (site_id, alias)).fetchone() for alias in aliases):
                raise ValueError("대상 사이트에 같은 Chassis ID의 장비가 있습니다. ‘기존 장비와 이력 연결’에서 대상 사이트의 장비를 선택하세요.")
            db.execute("UPDATE devices SET site_id=? WHERE id=?", (site_id, device_id))
            db.execute("UPDATE identities SET site_id=? WHERE device_id=?", (site_id, device_id))

    def link_devices(self, source_id, target_id):
        """Explicit user action for chassis replacements and unresolved identities."""
        self.ensure()
        with self.lock, self.transaction() as db:
            source, target = self._device(db, source_id), self._device(db, target_id)
            if source_id == target_id:
                raise ValueError("서로 다른 장비를 선택하세요.")
            aliases = [row[0] for row in db.execute("SELECT chassis_id FROM identities WHERE device_id=?", (source_id,))]
            for alias in aliases:
                existing = db.execute("SELECT device_id FROM identities WHERE site_id=? AND chassis_id=?", (target["site_id"], alias)).fetchone()
                if existing and existing[0] not in {source_id, target_id}:
                    raise ValueError("연결 대상 사이트에 동일 식별자를 가진 다른 장비가 있습니다.")
            # The known target gives unidentified snapshots a future identity, while
            # chassis replacement aliases continue to point to the same device.
            db.execute("UPDATE snapshots SET device_id=? WHERE device_id=?", (target_id, source_id))
            db.execute("DELETE FROM identities WHERE device_id=?", (source_id,))
            for alias in aliases:
                db.execute("INSERT OR IGNORE INTO identities VALUES (?,?,?)", (target["site_id"], alias, target_id))
            db.execute("DELETE FROM devices WHERE id=?", (source_id,))
            self._prune(db, target_id)
        return target_id

    # ── 통합 플랫폼용 (대시보드 · 버전 기준 · 전역 검색) ──
    SETTING_KEYS = {"ontapBaseline", "spFirmwareBaseline"}

    def settings(self):
        self.ensure()
        with self.lock, self.transaction() as db:
            stored = {row["key"]: row["value"] for row in db.execute("SELECT key,value FROM settings")}
        return {key: stored.get(key, "") for key in sorted(self.SETTING_KEYS)}

    def save_settings(self, data):
        self.ensure()
        if not isinstance(data, dict):
            raise ValueError("설정 형식이 올바르지 않습니다.")
        values = {}
        for key in self.SETTING_KEYS & data.keys():
            value = data[key]
            value = "" if value is None else str(value).strip()
            if value and not VERSION_INPUT_RE.fullmatch(value):
                raise ValueError("버전은 9.13.1P5 또는 13.13 같은 형식으로 입력하세요.")
            values[key] = value
        with self.lock, self.transaction() as db:
            for key, value in values.items():
                db.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
        return self.settings()

    def _latest_summaries(self, db):
        """장비별 최신 스냅샷 요약. 스냅샷은 불변이라 id 기준으로 캐시한다."""
        rows = db.execute(
            "SELECT d.id AS device_id,d.site_id,r.id AS snapshot_id,r.created_at FROM devices d "
            "JOIN snapshots r ON r.seq=(SELECT seq FROM snapshots WHERE device_id=d.id ORDER BY created_at DESC,seq DESC LIMIT 1)").fetchall()
        result = []
        for row in rows:
            summary = self.summary_cache.get(row["snapshot_id"])
            if summary is None:
                payload = json.loads(db.execute("SELECT payload FROM snapshots WHERE id=?", (row["snapshot_id"],)).fetchone()[0])
                summary = platform_summary(payload)
                self.summary_cache[row["snapshot_id"]] = summary
            result.append((row, summary))
        live = {row["snapshot_id"] for row, _ in result}
        for stale in set(self.summary_cache) - live:
            self.summary_cache.pop(stale, None)
        return result

    def overview(self):
        self.ensure()
        settings = self.settings()
        ontap_base = version_key(settings["ontapBaseline"]) if settings["ontapBaseline"] else None
        sp_base = version_key(settings["spFirmwareBaseline"]) if settings["spFirmwareBaseline"] else None
        with self.lock, self.transaction() as db:
            teams = [dict(row) for row in db.execute("SELECT id,name FROM teams ORDER BY name")]
            sites = {row["id"]: {"id": row["id"], "name": row["name"], "teamId": row["team_id"],
                                 "expectedDevices": row["expected_devices"], "devices": []}
                     for row in db.execute("SELECT id,name,team_id,expected_devices FROM sites ORDER BY id != ?,name", (UNASSIGNED,))}
            for row, summary in self._latest_summaries(db):
                device = {key: value for key, value in summary.items() if key != "terms"}
                device.update({"deviceId": row["device_id"], "reportFile": row["snapshot_id"] + ".json",
                               "savedAt": row["created_at"]})
                device["ontapBelow"] = bool(ontap_base and device["ontap"] != "-" and version_key(device["ontap"]) < ontap_base)
                for node in device["nodes"]:
                    node["spBelow"] = bool(sp_base and node["spFirmware"] not in ("", "-") and version_key(node["spFirmware"]) < sp_base)
                device["spBelow"] = any(node["spBelow"] for node in device["nodes"])
                sites[row["site_id"]]["devices"].append(device)
        for site in sites.values():
            site["devices"].sort(key=lambda item: (item["cluster"], item["chassisId"]))
            site["uploadedDevices"] = len(site["devices"])
        return {"generatedAt": now(), "settings": settings, "teams": teams, "sites": list(sites.values())}

    def search(self, query, limit=50):
        self.ensure()
        query = (query or "").strip().lower()
        if len(query) < 2:
            raise ValueError("검색어를 2자 이상 입력하세요.")
        with self.lock, self.transaction() as db:
            site_rows = {row["id"]: row for row in db.execute(
                "SELECT s.id,s.name,t.name AS team FROM sites s LEFT JOIN teams t ON t.id=s.team_id")}
            results = []
            for row, summary in self._latest_summaries(db):
                matches = [{"field": label, "value": value} for label, value in summary["terms"] if query in value.lower()]
                if not matches:
                    continue
                site = site_rows[row["site_id"]]
                results.append({"deviceId": row["device_id"], "reportFile": row["snapshot_id"] + ".json",
                                "siteId": site["id"], "siteName": site["name"], "teamName": site["team"] or "",
                                "cluster": summary["cluster"], "chassisId": summary["chassisId"],
                                "models": summary["models"], "matchCount": len(matches), "matches": matches[:6]})
        results.sort(key=lambda item: (item["teamName"], item["siteName"], item["cluster"]))
        return {"query": query, "total": len(results), "results": results[:limit]}


VERSION_INPUT_RE = re.compile(r"\d+(\.\d+){0,3}([A-Za-z]{1,3}\d{0,3})?")
VERSION_RE = re.compile(r"(\d+(?:\.\d+){0,3})\s*([A-Za-z]{1,3})?\s*(\d{0,3})")


def ontap_short(value) -> str:
    """'NetApp Release 9.17.1P12: Fri Oct ...' -> '9.17.1P12'."""
    match = re.search(r"(\d+\.\d+(?:\.\d+)?(?:[A-Za-z]+\d*)?)", str(value or ""))
    return match.group(1) if match else "-"


def version_key(value) -> tuple:
    """버전 비교 키. 9.13.1 < 9.13.1P1 < 9.13.1P10 < 9.14.0, RC/X 등은 같은 번호의 정식판보다 낮게 본다."""
    match = VERSION_RE.search(str(value or ""))
    if not match:
        return ((0,), 0, 0)
    numbers = tuple(int(part) for part in match.group(1).split("."))
    numbers += (0,) * (4 - len(numbers))
    suffix, serial = (match.group(2) or "").upper(), int(match.group(3) or 0)
    rank = 0 if not suffix else 1 if suffix == "P" else -1
    return (numbers, rank, serial)


def platform_summary(payload: dict) -> dict:
    nodes = []
    for node in payload.get("nodes", []):
        nodes.append({"hostname": node.get("hostname", "-"), "serial": node.get("serial", "-"),
                      "model": node.get("model", "-"), "ontap": ontap_short(node.get("ontap")),
                      "spFirmware": str(node.get("spFirmware") or "-"), "spType": node.get("spType") or "SP",
                      "carried": bool(node.get("carriedForward"))})
    cluster = payload.get("cluster", {})
    ontap = ontap_short(cluster.get("ontap"))
    if ontap == "-":
        ontap = next((node["ontap"] for node in nodes if node["ontap"] != "-"), "-")
    collected = [node.get("ntp", {}).get("collectedAt") for node in payload.get("nodes", [])
                 if not node.get("carriedForward")]
    collected = sorted(value for value in collected if value)
    models = sorted({node["model"] for node in nodes if node["model"] not in ("", "-")})

    terms = []

    def term(label, value):
        value = str(value or "").strip()
        if value and value != "-" and (label, value) not in terms:
            terms.append((label, value))

    term("클러스터", cluster.get("name"))
    term("Chassis ID", payload.get("chassisId"))
    term("Cluster UUID", cluster.get("uuid"))
    for node in payload.get("nodes", []):
        term("hostname", node.get("hostname"))
        term("시리얼", node.get("serial"))
        term("System ID", node.get("systemId"))
        term("모델", node.get("model"))
        term("SP IP", node.get("spIp"))
    management = cluster.get("management", {})
    for row in management.get("cluster", []) + management.get("nodes", []):
        term("관리 IP", row.get("ip"))
    for row in payload.get("networkInterfaces", []):
        term("LIF IP", row.get("address"))
        term("SVM", row.get("vserver"))
    for row in payload.get("volumes", []):
        term("볼륨", f"{row.get('vserver', '-')}:{row.get('volume', '-')}")
    return {"cluster": cluster.get("name", "-") or "-", "chassisId": payload.get("chassisId", ""),
            "ontap": ontap, "models": models, "nodes": nodes,
            "collectedAt": collected[-1] if collected else "", "generatedAt": payload.get("generatedAt", ""),
            "terms": terms}
