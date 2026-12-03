"""Recover NTP evidence from the exact retained ASUP exports.

Dry run: python repair_ntp.py
Apply with a database backup: python repair_ntp.py --apply
"""
import argparse
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from inventory import Inventory
from parser import NTP_TEXT_FILES, NTP_XML_FILES, asup_rows, first, node_identity, parse_ntp_node, parse_snmp_node, text_file


def collect_evidence(archives, protocol="ntp"):
    if protocol not in {"ntp", "snmp"}:
        raise ValueError("지원하지 않는 분석 항목입니다.")
    exe = shutil.which("7z") or shutil.which("7za")
    if not exe:
        raise RuntimeError("ASUP 복원에 필요한 7-Zip 실행 파일을 찾을 수 없습니다.")
    evidence = []
    protocol_files = (*NTP_TEXT_FILES, *NTP_XML_FILES) if protocol == "ntp" else ("OPTIONS.txt", "snmp-config.xml", "X-HEADER-DATA.TXT")
    selected_files = ("system-info.xml", "CLUSTER-INFO.xml", "SYSCONFIG-A.txt", *protocol_files)
    with tempfile.TemporaryDirectory(prefix="asup-ntp-repair-") as directory:
        for index, archive in enumerate(archives):
            folder = Path(directory) / str(index)
            result = subprocess.run([exe, "x", str(archive.resolve()), "-o" + str(folder), "-y", *selected_files],
                                    capture_output=True, text=True, timeout=120)
            if result.returncode:
                raise RuntimeError(f"ASUP 압축 해제 실패: {archive.name}: {result.stderr}")
            info = first(asup_rows(folder, "system-info.xml"))
            identity = node_identity(folder)
            hostname = info.get("system-hostname", "").strip()
            if not hostname or not identity["chassisId"]:
                continue
            evidence.append({"archiveName": archive.name, "chassisId": identity["chassisId"],
                             "hostname": hostname, "serial": info.get("system-serial-number", "").strip(),
                             "sysconfigA": text_file(folder, "SYSCONFIG-A.txt"),
                             protocol: (parse_ntp_node if protocol == "ntp" else parse_snmp_node)(folder, hostname)})
    return evidence


def main():
    root = Path(__file__).parent
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--apply", action="store_true")
    args = cli.parse_args()
    archives = sorted(root.joinpath("uploads").glob("*.7z"))
    evidence = collect_evidence(archives)
    result = Inventory(root / "reports").repair_ntp(evidence, apply=args.apply)
    print(json.dumps({"archives": len(archives), **result}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
