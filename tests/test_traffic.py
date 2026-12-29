import io
import json
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import core
import net


class TrafficTests(unittest.TestCase):
    def test_tv_counters_use_download_and_upload_directions(self):
        counters = {"tx_bytes": "900", "rx_bytes": "300"}
        with mock.patch("builtins.open", side_effect=lambda path: io.StringIO(
                counters[pathlib.Path(path).name])):
            self.assertEqual(net.tv_stats(), {"rx": 900, "tx": 300})

    def test_unreadable_or_invalid_tv_counters_are_logged(self):
        for failure in ("missing", "invalid"):
            with self.subTest(failure=failure):
                counter = mock.mock_open(read_data="invalid")
                if failure == "missing":
                    counter.side_effect = FileNotFoundError("tv0 is missing")
                with mock.patch("builtins.open", counter), \
                        self.assertLogs(net.log, level="WARNING"):
                    self.assertIsNone(net.tv_stats())

    def test_status_uses_tv_counters_in_each_direct_routing_phase(self):
        for phase in ("direct", "fallback", "connecting"):
            with self.subTest(phase=phase), \
                    mock.patch.object(core, "_read_json", return_value=None), \
                    mock.patch.object(net, "lan_link_up", return_value=True), \
                    mock.patch.object(net, "wg_stats", return_value={
                        "rx": 50, "tx": 60, "latest_handshake": 0}), \
                    mock.patch.object(net, "tv_stats", return_value={"rx": 900, "tx": 300}):
                router = core.Router()
                router.phase = phase
                status = router.status()
                self.assertEqual((status["rx"], status["tx"]), (900, 300))
                self.assertTrue(status["traffic_available"])

    def test_connected_status_preserves_wireguard_counters(self):
        with mock.patch.object(core, "_read_json", return_value=None), \
                mock.patch.object(net, "lan_link_up", return_value=True), \
                mock.patch.object(net, "wg_stats", return_value={
                    "rx": 50, "tx": 60, "latest_handshake": 0}), \
                mock.patch.object(net, "tv_stats") as tv_stats:
            router = core.Router()
            router.phase = "connected"
            status = router.status()
        self.assertEqual((status["rx"], status["tx"]), (50, 60))
        self.assertTrue(status["traffic_available"])
        tv_stats.assert_not_called()

    def test_missing_counters_are_not_reported_as_measured_zero(self):
        with mock.patch.object(core, "_read_json", return_value=None), \
                mock.patch.object(net, "lan_link_up", return_value=False), \
                mock.patch.object(net, "wg_stats", return_value=None), \
                mock.patch.object(net, "tv_stats", return_value=None):
            status = core.Router().status()
        self.assertFalse(status["traffic_available"])

    def test_bypass_counters_are_read_in_tv_directions(self):
        data = {"nftables": [
            {"metainfo": {}},
            {"counter": {"name": "bypass_rx", "bytes": 200}},
            {"counter": {"name": "bypass_tx", "bytes": 50}},
        ]}
        with mock.patch.object(net, "run", return_value=json.dumps(data)):
            self.assertEqual(net.bypass_stats(), {"rx": 200, "tx": 50})

    def test_missing_bypass_counters_are_logged(self):
        with mock.patch.object(net, "run", return_value='{"nftables": []}'), \
                self.assertLogs(net.log, level="WARNING"):
            self.assertIsNone(net.bypass_stats())

    def test_bypass_totals_are_relative_to_current_vpn_connection(self):
        with mock.patch.object(core, "_read_json", return_value=None), \
                mock.patch.object(net, "lan_link_up", return_value=True), \
                mock.patch.object(net, "wg_stats", return_value={
                    "rx": 50, "tx": 60, "latest_handshake": 0}), \
                mock.patch.object(net, "bypass_stats", return_value={"rx": 1200, "tx": 450}):
            router = core.Router()
            router.phase = "connected"
            router.bypass_baseline = {"rx": 1000, "tx": 400}
            self.assertEqual(router.status()["bypass"], {"rx": 200, "tx": 50})
            router.phase = "direct"
            with mock.patch.object(net, "tv_stats", return_value={"rx": 1, "tx": 1}):
                self.assertIsNone(router.status()["bypass"])

    def test_reset_bypass_counters_remain_unavailable_until_reconnect(self):
        with mock.patch.object(core, "_read_json", return_value=None), \
                mock.patch.object(net, "lan_link_up", return_value=True), \
                mock.patch.object(net, "wg_stats", return_value=None), \
                mock.patch.object(net, "bypass_stats", return_value={"rx": 50, "tx": 40}), \
                self.assertLogs(core.log, level="WARNING"):
            router = core.Router()
            router.phase = "connected"
            router.bypass_baseline = {"rx": 100, "tx": 100}
            self.assertIsNone(router.status()["bypass"])
            self.assertIsNone(router.bypass_baseline)


if __name__ == "__main__":
    unittest.main()
