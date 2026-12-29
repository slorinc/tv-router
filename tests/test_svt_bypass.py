import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import net


class SVTBypassTests(unittest.TestCase):
    def test_svt_dns_uses_home_resolver_even_with_vpn_dns(self):
        with tempfile.TemporaryDirectory() as directory:
            dns_file = pathlib.Path(directory) / "servers.conf"
            with mock.patch.object(net, "RUN_DIR", directory), \
                    mock.patch.object(net, "DNS_FILE", str(dns_file)), \
                    mock.patch.object(net, "direct_dns_servers", return_value=["192.168.50.1"]), \
                    mock.patch.object(net, "run") as run:
                net.set_tv_dns(["10.0.0.243"])
                lines = dns_file.read_text().splitlines()
                self.assertEqual(lines[0], "server=10.0.0.243")
                self.assertEqual(lines[1], f"server=/{'/'.join(net.SVT_DOMAINS)}/192.168.50.1@{net.WAN_IF}")
                run.assert_called_once_with("systemctl", "kill", "-s", "HUP", "dnsmasq", check=False)

    def test_dnsmasq_set_and_direct_dns_cover_same_domains(self):
        config = (ROOT / "system" / "dnsmasq-tvrouter.conf").read_text().splitlines()
        nftset = next(line for line in config if line.startswith("nftset="))
        self.assertEqual(nftset.split("/")[1:-1], list(net.SVT_DOMAINS))

    def test_policy_rule_rejects_priority_conflict(self):
        with mock.patch.object(net.os, "makedirs"), \
                mock.patch.object(net, "run", return_value="990: from all lookup 123\n"):
            with self.assertRaisesRegex(RuntimeError, "already in use"):
                net.ensure_policy_rule()

    def test_policy_rule_is_installed_before_vpn_rule(self):
        with mock.patch.object(net.os, "makedirs"), \
                mock.patch.object(net, "run", return_value="") as run:
            net.ensure_policy_rule()
        run.assert_any_call("ip", "-4", "rule", "add", "priority", net.SVT_RULE_PRIO,
                            "from", net.TV_NET, "iif", net.LAN_IF, "fwmark",
                            net.SVT_MARK, "lookup", "main")
        self.assertLess(int(net.SVT_RULE_PRIO), int(net.TV_RULE_PRIO))


if __name__ == "__main__":
    unittest.main()
