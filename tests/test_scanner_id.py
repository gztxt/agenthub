"""扫描卡 ID 可读化与旧行清理（2026-12-15，判例 agent-knowledge/902 同轮）。"""
import sys
import unittest

sys.path.insert(0, __file__.rsplit("/tests/", 1)[0] + "/src")

import scanner  # noqa: E402


class TestScanId(unittest.TestCase):
    def test_slug_readable_and_deterministic(self):
        a = scanner._scan_id("xerj-docs", "cmd --port 9300", 9300)
        b = scanner._scan_id("xerj-docs", "cmd --port 9300", 9300)
        self.assertEqual(a, b)
        self.assertTrue(a.startswith("scan-xerj-docs-"), a)
        self.assertRegex(a, r"^scan-[a-z0-9-]+-[0-9a-f]{6}$")

    def test_port_changes_suffix(self):
        a = scanner._scan_id("pi-web-relay", "socat", 8084)
        b = scanner._scan_id("pi-web-relay", "socat", 9999)
        self.assertNotEqual(a, b)

    def test_stale_prune_by_command(self):
        rows = [
            {"id": "scan-oldhash01", "source": "scan:systemd", "command": "CMD", "name": "X", "port": 9300},
            {"id": "scan-other", "source": "scan:systemd", "command": "OTHER", "name": "Y", "port": 8084},
            {"id": "scan-cli1", "source": "scan:cli", "command": "CMD", "name": "X", "port": 9300},
        ]
        cand = {"id": "scan-xerj-docs-abc123", "source": "scan:systemd", "command": "CMD", "name": "X", "port": 9300}
        self.assertEqual(scanner._stale_scan_ids(cand, rows), ["scan-oldhash01"])

    def test_stale_prune_docker_by_name_port(self):
        rows = [
            {"id": "scan-old", "source": "scan:docker", "command": None, "name": "web", "port": 9000},
            {"id": "scan-keep", "source": "scan:docker", "command": None, "name": "web", "port": 9001},
        ]
        cand = {"id": "scan-web-def456", "source": "scan:docker", "command": None, "name": "web", "port": 9000}
        self.assertEqual(scanner._stale_scan_ids(cand, rows), ["scan-old"])


if __name__ == "__main__":
    unittest.main()
