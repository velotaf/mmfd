"""Regression tests for MMFD's configuration endpoints.

These tests only need the standard library. Run them from the repository root
with:

    python -m unittest discover -s tests -v
"""

import atexit
import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# app.py starts two daemon workers at import time. Tests drive the endpoints
# directly, so keep those workers out of the way.
with mock.patch("threading.Thread"):
    import app as dashboard


# The app starts daemon worker threads at import time. Give them one stable
# temp directory for the whole test process so they never point at a deleted
# database while the suite is running.
TEST_DIR = Path(tempfile.mkdtemp(prefix="mmfd-tests-"))
atexit.register(shutil.rmtree, TEST_DIR, ignore_errors=True)


class ConfigEndpointsTests(unittest.TestCase):
    """Exercise config read/write endpoints against isolated temp files."""

    @classmethod
    def setUpClass(cls):
        dashboard.POWER_CONFIG_PATH = str(TEST_DIR / "power_config.json")
        dashboard.POOL_CONFIG_PATH = str(TEST_DIR / "pool_config.json")
        dashboard.INFRA_CONFIG_PATH = str(TEST_DIR / "infrastructure_config.json")
        dashboard.DB = str(TEST_DIR / "mining.db")

        dashboard.init_db()
        dashboard.init_gpu_db()

        cls.client = dashboard.app.test_client()

    @staticmethod
    def write_json(path, payload):
        with open(path, "w") as handle:
            json.dump(payload, handle)

    @staticmethod
    def read_json(path):
        with open(path) as handle:
            return json.load(handle)

    def setUp(self):
        self.write_json(
            dashboard.POWER_CONFIG_PATH,
            {"rate_cad_kwh": 0.09, "cpus": [], "gpus": []}
        )
        self.write_json(
            dashboard.POOL_CONFIG_PATH,
            {"wallet": "", "gpu_workers": []}
        )
        if Path(dashboard.INFRA_CONFIG_PATH).exists():
            Path(dashboard.INFRA_CONFIG_PATH).unlink()

    def add_cpu(self, name="cpu1", watts=100, url="http://127.0.0.1:3333",
                telemetry="http://127.0.0.1:3335"):
        return self.client.post("/api/miner-management", json={
            "action": "add",
            "category": "cpus",
            "name": name,
            "watts": watts,
            "url": url,
            "telemetry": telemetry
        })

    # ------------------------------------------------------------------
    # Pool configuration
    # ------------------------------------------------------------------

    def test_pool_config_survives_save_and_reload(self):
        payload = {"wallet": "44WalletAddress", "gpu_workers": ["rig1", "rig2"]}

        response = self.client.post("/api/pool/config", json=payload)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["success"])

        # The file must remain valid JSON after being written by the app.
        saved = self.read_json(dashboard.POOL_CONFIG_PATH)
        self.assertEqual(saved["wallet"], payload["wallet"])
        self.assertEqual(saved["gpu_workers"], payload["gpu_workers"])
        self.assertTrue(
            Path(dashboard.POOL_CONFIG_PATH).read_text().endswith("\n")
        )

        self.assertEqual(dashboard.load_pool_config(), saved)

        listed = self.client.get("/api/pool/config").get_json()
        self.assertEqual(listed["wallet"], payload["wallet"])
        self.assertEqual(listed["gpu_workers"], payload["gpu_workers"])

    def test_pool_config_rejects_invalid_payloads(self):
        cases = [
            {"wallet": "", "gpu_workers": []},
            {"wallet": "w", "gpu_workers": "not-a-list"},
            {"wallet": "w", "gpu_workers": [123]},
            {"wallet": "w", "gpu_workers": ["x" * 65]}
        ]

        for payload in cases:
            with self.subTest(payload=payload):
                response = self.client.post("/api/pool/config", json=payload)
                self.assertEqual(response.status_code, 400)

    def test_pool_config_backup_keeps_previous_config(self):
        self.client.post("/api/pool/config", json={
            "wallet": "first", "gpu_workers": []
        })
        self.client.post("/api/pool/config", json={
            "wallet": "second", "gpu_workers": []
        })

        backup = self.read_json(dashboard.POOL_CONFIG_PATH + ".bak")
        self.assertEqual(backup["wallet"], "first")

    # ------------------------------------------------------------------
    # Miner management
    # ------------------------------------------------------------------

    def test_add_update_and_delete_miner(self):
        response = self.add_cpu()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.get_json()["cpus"]), 1)

        response = self.client.post("/api/miner-management", json={
            "action": "update",
            "category": "cpus",
            "old_name": "cpu1",
            "name": "cpu1",
            "watts": 150,
            "url": "http://127.0.0.1:3333",
            "telemetry": "http://127.0.0.1:3335"
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["cpus"][0]["watts"], 150)

        response = self.client.post("/api/miner-management", json={
            "action": "delete", "category": "cpus", "old_name": "cpu1"
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["cpus"], [])

    def test_cpu_telemetry_trailing_slash_is_normalized(self):
        response = self.add_cpu(telemetry="http://127.0.0.1:3335/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["cpus"][0]["telemetry"],
            "http://127.0.0.1:3335"
        )

    def test_gpu_miner_requires_matching_telemetry_host(self):
        response = self.client.post("/api/miner-management", json={
            "action": "add",
            "category": "gpus",
            "name": "gpu1",
            "watts": 250,
            "host": "gpu1.local",
            "telemetry": "http://other.local:3335",
            "type": "srbminer"
        })
        self.assertEqual(response.status_code, 400)

        response = self.client.post("/api/miner-management", json={
            "action": "add",
            "category": "gpus",
            "name": "gpu1",
            "watts": 250,
            "host": "gpu1.local",
            "telemetry": "http://gpu1.local:3335",
            "type": "srbminer"
        })
        self.assertEqual(response.status_code, 200)
        miner = response.get_json()["gpus"][0]
        self.assertEqual(miner["url"], "http://gpu1.local:3335/api/status")

    def test_miner_validation_rejects_bad_values(self):
        cases = [
            ("bad name", "cpu 1"),
            ("duplicate", "cpu1"),
            ("reserved", "POOL")
        ]

        self.assertEqual(self.add_cpu().status_code, 200)

        for label, name in cases:
            with self.subTest(label=label):
                response = self.add_cpu(name=name if label != "duplicate" else "cpu1")
                self.assertEqual(response.status_code, 400)

        self.assertEqual(
            self.add_cpu(name="cpu1", telemetry="not-a-url").status_code, 400
        )
        self.assertEqual(
            self.add_cpu(name="cpu2", telemetry="http://host:99999").status_code,
            400
        )

    def test_miner_config_backup_is_not_overwritten(self):
        self.add_cpu("cpu1")
        first_backup = self.read_json(dashboard.POWER_CONFIG_PATH + ".bak")

        self.add_cpu("cpu2")
        second_backup = self.read_json(dashboard.POWER_CONFIG_PATH + ".bak")

        self.assertEqual(first_backup, second_backup)
        self.assertEqual(first_backup["cpus"], [])

    # ------------------------------------------------------------------
    # Power configuration
    # ------------------------------------------------------------------

    def test_power_config_round_trip(self):
        self.add_cpu("cpu1", watts=100)
        self.client.post("/api/miner-management", json={
            "action": "add",
            "category": "gpus",
            "name": "gpu1",
            "watts": 250,
            "host": "gpu1.local",
            "telemetry": "http://gpu1.local:3335",
            "type": "bzminer"
        })

        current = self.client.get("/api/power/config").get_json()
        self.assertEqual(current["electricity_rate"], 0.09)

        response = self.client.post("/api/power/config", json={
            "electricity_rate": 0.15,
            "cpus": [{"name": "cpu1", "watts": 120}],
            "gpus": [{"name": "gpu1", "watts": 300}]
        })
        self.assertEqual(response.status_code, 200)

        updated = self.client.get("/api/power/config").get_json()
        self.assertEqual(updated["electricity_rate"], 0.15)
        self.assertEqual(updated["cpus"], [{"name": "cpu1", "watts": 120}])
        self.assertEqual(updated["gpus"], [{"name": "gpu1", "watts": 300}])

        saved = self.read_json(dashboard.POWER_CONFIG_PATH)
        # URLs and miner types must survive a watts-only edit.
        self.assertEqual(saved["cpus"][0]["url"], "http://127.0.0.1:3333")
        self.assertEqual(saved["gpus"][0]["type"], "bzminer")

    def test_power_config_get_handles_sparse_config(self):
        self.write_json(dashboard.POWER_CONFIG_PATH, {"rate_cad_kwh": 0.12})

        response = self.client.get("/api/power/config")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["cpus"], [])
        self.assertEqual(response.get_json()["gpus"], [])

    # ------------------------------------------------------------------
    # Infrastructure configuration and request validation
    # ------------------------------------------------------------------

    def test_infrastructure_config_round_trip(self):
        payload = {
            "proxy_host": "127.0.0.1",
            "proxy_port": 3333,
            "node_host": "localhost",
            "node_port": 18081
        }

        response = self.client.post("/api/infrastructure/config", json=payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get("/api/infrastructure/config").get_json(),
                         payload)

        invalid = [
            {**payload, "proxy_host": "bad/host"},
            {**payload, "node_port": 70000},
            {**payload, "proxy_port": "abc"}
        ]
        for payload in invalid:
            with self.subTest(payload=payload):
                self.assertEqual(
                    self.client.post("/api/infrastructure/config", json=payload)
                    .status_code,
                    400
                )

    def test_unsupported_currencies_are_rejected(self):
        self.assertEqual(
            self.client.get("/api/profit?currency=XYZ").status_code, 400
        )
        self.assertEqual(
            self.client.get("/api/power?currency=XYZ").status_code, 400
        )


class StatusHistoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        dashboard.DB = str(TEST_DIR / "mining.db")
        dashboard.init_db()
        cls.client = dashboard.app.test_client()

    def test_record_status_only_logs_transitions(self):
        conn = sqlite3.connect(dashboard.DB)
        conn.execute("DELETE FROM status_history")
        conn.commit()
        conn.close()

        dashboard.record_status("TEST", "ONLINE")
        dashboard.record_status("TEST", "ONLINE")
        dashboard.record_status("TEST", "OFFLINE")

        conn = sqlite3.connect(dashboard.DB)
        rows = conn.execute(
            "SELECT status FROM status_history WHERE service = 'TEST' "
            "ORDER BY id ASC"
        ).fetchall()
        conn.close()

        self.assertEqual([row[0] for row in rows], ["ONLINE", "OFFLINE"])


if __name__ == "__main__":
    unittest.main()
