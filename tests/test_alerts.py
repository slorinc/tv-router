import io
import http.server
import json
import pathlib
import runpy
import socket
import sys
import tempfile
import threading
import unittest
import urllib.error
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import alerts
import resources


class AlertTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(alerts.syslog, "syslog")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_sends_same_unicode_message_to_both_destinations(self):
        with tempfile.TemporaryDirectory() as directory:
            discord = pathlib.Path(directory) / "discord"
            discord.write_text("https://discord.com/api/webhooks/123/token-abc\n")
            with mock.patch.object(alerts, "DISCORD_FILE", discord), \
                    mock.patch.dict("os.environ", {"WEBHOOK_URL": "https://example.invalid/webhook",
                                                  "WEBHOOK_EVENT": "event"}, clear=True), \
                    mock.patch.object(alerts, "deliver",
                                      side_effect=lambda name, *args, **kwargs: name == "Discord") as deliver:
                self.assertEqual(alerts.main(["Hello", "🌍"]), 1)
            requests = {call.args[0]: call.args[1] for call in deliver.call_args_list}
            self.assertEqual(set(requests), {"Homey", "Discord"})
            homey, discord_request = requests["Homey"], requests["Discord"]
            self.assertIn("tag=Hello+%F0%9F%8C%8D", homey.full_url)
            self.assertEqual(json.loads(discord_request.data),
                             {"content": "Hello 🌍", "allowed_mentions": {"parse": []}})
            self.assertEqual(discord_request.get_header("User-agent"), "tvrouter-alert/1.0")

    def test_invalid_discord_configuration_does_not_block_homey(self):
        with tempfile.TemporaryDirectory() as directory:
            discord = pathlib.Path(directory) / "discord"
            discord.write_text("https://example.com/secret")
            with mock.patch.object(alerts, "DISCORD_FILE", discord), \
                    mock.patch.dict("os.environ", {"WEBHOOK_URL": "https://example.invalid/webhook"}, clear=True), \
                    mock.patch.object(alerts, "deliver", return_value=True) as deliver:
                self.assertEqual(alerts.main(["test"]), 1)
                self.assertEqual(deliver.call_args.args[0], "Homey")

    def test_independent_deduplication_and_retry_after_failure(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(alerts, "RUN_DIR", pathlib.Path(directory)), \
                mock.patch.object(alerts.time, "sleep"), \
                mock.patch.object(alerts.urllib.request, "build_opener") as build:
            opener = build.return_value
            response = mock.MagicMock()
            response.__enter__.return_value.status = 204
            opener.open.side_effect = [response] + [urllib.error.URLError("offline")] * 6 + [response]
            request = alerts.urllib.request.Request("https://example.com")
            self.assertTrue(alerts.deliver("Homey", request, "hello", 300))
            self.assertTrue(alerts.deliver("Homey", request, "hello", 300))
            self.assertFalse(alerts.deliver("Discord", request, "hello", 300))
            self.assertTrue(alerts.deliver("Discord", request, "hello", 300))
            self.assertEqual(opener.open.call_count, 8)

    def test_delivery_over_http_to_both_destinations(self):
        received = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                received.append(("GET", self.path))
                self.send_response(204)
                self.end_headers()

            def do_POST(self):
                received.append(("POST", json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(204)
                self.end_headers()

            def log_message(self, format, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = pathlib.Path(directory)
                discord = root / "discord"
                base = f"http://127.0.0.1:{server.server_port}"
                discord.write_text(base + "/discord")
                with mock.patch.object(alerts, "DISCORD_FILE", discord), \
                        mock.patch.object(alerts, "RUN_DIR", root / "run"), \
                        mock.patch.object(alerts, "valid_discord_url", return_value=True), \
                        mock.patch.dict("os.environ", {"WEBHOOK_URL": base + "/homey"}, clear=True):
                    self.assertEqual(alerts.main(["message", "🌍"]), 0)
                    self.assertEqual(alerts.main(["message", "🌍"]), 0)
            self.assertEqual(len(received), 2)
            requests = dict(received)
            self.assertIn("tag=message+%F0%9F%8C%8D", requests["GET"])
            self.assertEqual(requests["POST"]["content"], "message 🌍")
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_setup_writes_secret_as_owner_only_and_preserves_existing_on_invalid_input(self):
        with tempfile.TemporaryDirectory() as directory:
            secret = pathlib.Path(directory) / "discord"
            with mock.patch.object(alerts, "DISCORD_FILE", secret), \
                    mock.patch("os.geteuid", return_value=0), \
                    mock.patch("getpass.getpass", return_value="https://discord.com/api/webhooks/123/token"):
                runpy.run_path(str(ROOT / "tvrouter-discord"))
            self.assertEqual(secret.stat().st_mode & 0o777, 0o600)
            with mock.patch.object(alerts, "DISCORD_FILE", secret), \
                    mock.patch("os.geteuid", return_value=0), \
                    mock.patch("getpass.getpass", return_value="not-a-webhook"), \
                    self.assertRaises(SystemExit):
                runpy.run_path(str(ROOT / "tvrouter-discord"))
            self.assertEqual(secret.read_text(), "https://discord.com/api/webhooks/123/token\n")

    def test_test_mode_reports_dns_failure_without_retries_or_locking(self):
        error = urllib.error.URLError(socket.gaierror(-2, "Name not known"))
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(alerts, "RUN_DIR", pathlib.Path(directory)), \
                mock.patch.object(alerts.urllib.request, "build_opener") as build, \
                mock.patch.object(alerts.time, "sleep") as sleep, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
            build.return_value.open.side_effect = error
            request = alerts.urllib.request.Request("https://example.invalid/webhook")
            self.assertFalse(alerts.deliver("Homey", request, "test", 0, attempts=1, verbose=True))
            self.assertIn("Homey: FAILED (DNS lookup failed)", stdout.getvalue())
            self.assertEqual(build.return_value.open.call_count, 1)
            self.assertEqual(list(pathlib.Path(directory).iterdir()), [])
            sleep.assert_not_called()

    def test_discord_does_not_wait_for_homey_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            discord = pathlib.Path(directory) / "discord"
            discord.write_text("https://discord.com/api/webhooks/123/token")
            discord_started = threading.Event()

            def deliver(name, *args, **kwargs):
                if name == "Homey":
                    return discord_started.wait(2)
                discord_started.set()
                return True

            with mock.patch.object(alerts, "DISCORD_FILE", discord), \
                    mock.patch.dict("os.environ", {"WEBHOOK_URL": "https://example.invalid/webhook"}, clear=True), \
                    mock.patch.object(alerts, "deliver", side_effect=deliver):
                self.assertEqual(alerts.main(["test"]), 0)


class ResourceTests(unittest.TestCase):
    def test_threshold_requires_sustained_usage_and_hysteretic_recovery(self):
        threshold = resources.Threshold("CPU", 80)
        self.assertIsNone(threshold.update(80, 0))
        self.assertIsNone(threshold.update(79, 299))
        self.assertIsNone(threshold.update(80, 300))
        self.assertIsNone(threshold.update(80, 599))
        self.assertIn("high CPU", threshold.update(80, 600))
        self.assertIsNone(threshold.update(76, 610))
        self.assertIsNone(threshold.update(75, 620))
        self.assertIsNone(threshold.update(75, 679))
        self.assertIn("recovered", threshold.update(75, 680))
        self.assertIsNone(threshold.update(80, 681))

    def test_memory_uses_available_not_free(self):
        data = "MemTotal: 1000 kB\nMemFree: 10 kB\nMemAvailable: 300 kB\n"
        with mock.patch("builtins.open", return_value=io.StringIO(data)):
            self.assertEqual(resources.memory_usage(), 70)

    def test_cpu_ignores_guest_counters_already_included(self):
        with mock.patch("builtins.open", return_value=io.StringIO(
                "cpu 100 20 30 400 50 6 7 8 9 10\n")):
            self.assertEqual(resources.cpu_times(), (450, 621))


if __name__ == "__main__":
    unittest.main()
