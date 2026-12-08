"""팀 → 사이트 구조, 총 장비 대수, 통합 플랫폼용 요약·검색·버전 기준 테스트."""
import tempfile
import unittest
from pathlib import Path

from inventory import Inventory, ontap_short, version_key
from test_inventory import sample


class TeamAndPlatformTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="asup-platform-")
        self.store = Inventory(Path(self.temp.name) / "reports")
        self.store.ensure()

    def tearDown(self):
        self.temp.cleanup()

    def test_team_tree_and_expected_devices(self):
        team = self.store.save_team("1팀")["id"]
        site = self.store.save_site("CJ", team_id=team, expected_devices=3)["id"]
        self.store.save_reports([sample(chassis="C1", serial="S1", hostname="n1")], site, [])
        row = next(item for item in self.store.sites() if item["id"] == site)
        self.assertEqual((row["teamName"], row["expectedDevices"], row["devices"]), ("1팀", 3, 1))
        # 이름만 바꿔도 팀과 총 대수는 유지되고, 총 대수만 비울 수도 있다
        self.store.save_site("CJ 제일제당", site)
        self.store.save_site(site_id=site, expected_devices=None)
        row = next(item for item in self.store.sites() if item["id"] == site)
        self.assertEqual((row["name"], row["teamId"], row["expectedDevices"]), ("CJ 제일제당", team, None))
        with self.assertRaises(ValueError):
            self.store.save_site(site_id=site, expected_devices=-1)
        with self.assertRaises(ValueError):
            self.store.save_site(site_id=site, team_id="missing")
        with self.assertRaises(ValueError):
            self.store.save_team("1팀")
        with self.assertRaises(ValueError):
            self.store.delete_team(team)  # 사이트가 남아 있으면 삭제 거부
        self.store.save_site(site_id=site, team_id=None)
        self.store.delete_team(team)
        self.assertEqual(self.store.teams(), [])

    def test_unassigned_site_keeps_name_and_team(self):
        team = self.store.save_team("1팀")["id"]
        with self.assertRaises(ValueError):
            self.store.save_site(site_id="unassigned", team_id=team)
        self.store.save_site(site_id="unassigned", expected_devices=2)

    def test_version_ordering(self):
        self.assertEqual(ontap_short("NetApp Release 9.17.1P12: Fri Oct 30 2026"), "9.17.1P12")
        ordered = ["9.13.1RC1", "9.13.1", "9.13.1P1", "9.13.1P10", "9.14.0"]
        self.assertEqual(sorted(ordered, key=version_key), ordered)
        self.assertLess(version_key("13.11P1"), version_key("13.13"))

    def test_overview_baseline_and_search(self):
        team = self.store.save_team("2팀")["id"]
        site = self.store.save_site("하나카드", team_id=team, expected_devices=3)["id"]
        self.store.save_reports([sample(chassis="C1", serial="SER-111", hostname="hana-01")], site, [])
        self.store.save_settings({"ontapBaseline": "99.1", "spFirmwareBaseline": ""})
        overview = self.store.overview()
        entry = next(item for item in overview["sites"] if item["id"] == site)
        self.assertEqual((entry["uploadedDevices"], entry["expectedDevices"], entry["teamId"]), (1, 3, team))
        device = entry["devices"][0]
        self.assertTrue(device["ontapBelow"])
        self.assertFalse(device["spBelow"])
        self.assertNotIn("terms", device)
        self.store.save_settings({"ontapBaseline": ""})
        self.assertFalse(self.store.overview()["sites"][1]["devices"][0]["ontapBelow"])
        with self.assertRaises(ValueError):
            self.store.save_settings({"ontapBaseline": "최신"})
        found = self.store.search("ser-111")
        self.assertEqual(found["total"], 1)
        self.assertEqual((found["results"][0]["teamName"], found["results"][0]["siteName"]), ("2팀", "하나카드"))
        self.assertEqual(self.store.search("vol1")["total"], 1)
        with self.assertRaises(ValueError):
            self.store.search("a")


if __name__ == "__main__":
    unittest.main()
