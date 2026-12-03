"""Recover SNMP configuration evidence from exact retained ASUP exports.

Dry run: python repair_snmp.py
Apply with a database backup: python repair_snmp.py --apply
"""
import argparse
import json
from pathlib import Path

from inventory import Inventory
from repair_ntp import collect_evidence


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--apply", action="store_true")
    args = cli.parse_args()
    root = Path(__file__).parent
    archives = sorted(root.joinpath("uploads").glob("*.7z"))
    evidence = collect_evidence(archives, "snmp")
    result = Inventory(root / "reports").repair_snmp(evidence, apply=args.apply)
    print(json.dumps({"archives": len(archives), **result}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
