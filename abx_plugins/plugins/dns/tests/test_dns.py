"""
Tests for the DNS plugin.

Tests the real DNS hook with an actual URL to verify
DNS resolution capture.
"""

import json
import shutil
import subprocess
import tempfile
from ipaddress import ip_address, ip_network
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import (
    get_hook_script,
    get_plugin_dir,
    start_process_and_wait_for_file,
)
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    CHROME_NAVIGATE_HOOK,
    chrome_session,
    get_test_env,
)

pytestmark = pytest.mark.usefixtures("ensure_chrome_test_prereqs")


# Get the path to the DNS hook
PLUGIN_DIR = get_plugin_dir(__file__)
DNS_HOOK = get_hook_script(PLUGIN_DIR, "on_Snapshot__*_dns.*")
TEST_URL = "https://archivebox.io/tests/"


def get_system_nameservers():
    """Return the nameservers Node sees for the current runtime."""
    env = get_test_env()
    result = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            "const dns=require('dns'); console.log(JSON.stringify(dns.getServers()))",
        ],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    return json.loads(result.stdout.strip())


class TestDNSPlugin:
    """Test the DNS plugin."""

    def test_dns_hook_exists(self):
        """DNS hook script should exist."""
        assert DNS_HOOK is not None, "DNS hook not found in plugin directory"
        assert DNS_HOOK.exists(), f"Hook not found: {DNS_HOOK}"


class TestDNSWithChrome:
    """Integration tests for DNS plugin with Chrome."""

    def setup_method(self, _method=None):
        """Set up test environment."""
        self.temp_dir = Path(tempfile.mkdtemp())

    def teardown_method(self, _method=None):
        """Clean up."""
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @pytest.mark.parametrize("missing_helper", [False, True])
    def test_dns_records_captured(self, require_chrome_runtime, missing_helper):
        """DNS hook should capture DNS records from a real URL."""
        test_url = TEST_URL
        snapshot_id = "test-dns-snapshot"
        assert DNS_HOOK is not None, "DNS hook not found in plugin directory"
        hook = DNS_HOOK
        if missing_helper:
            # Exercise a partial plugin installation without changing the source
            # tree. Chrome and the listener must work even if diagnostics fail.
            plugins = self.temp_dir / "plugins"
            hook = plugins / "dns" / DNS_HOOK.relative_to(PLUGIN_DIR)
            hook.parent.mkdir(parents=True)
            for name in ("base", "chrome"):
                (plugins / name).symlink_to(
                    PLUGIN_DIR.parent / name,
                    target_is_directory=True,
                )
            for name in ("config.json", "records.js"):
                shutil.copy2(PLUGIN_DIR / name, plugins / "dns" / name)
            shutil.copy2(DNS_HOOK, hook)

        with chrome_session(
            self.temp_dir,
            crawl_id="test-dns-crawl",
            snapshot_id=snapshot_id,
            test_url=test_url,
            navigate=False,
            timeout=30,
        ) as (_process, _pid, snapshot_chrome_dir, env):
            dns_dir = snapshot_chrome_dir.parent / "dns"
            dns_dir.mkdir(exist_ok=True)

            dns_output = dns_dir / "dns.jsonl"
            result = start_process_and_wait_for_file(
                [
                    str(hook),
                    f"--url={test_url}",
                    f"--snapshot-id={snapshot_id}",
                ],
                dns_output,
                cwd=dns_dir,
                env=env,
            )

            nav_result = subprocess.run(
                [
                    str(CHROME_NAVIGATE_HOOK),
                    f"--url={test_url}",
                    f"--snapshot-id={snapshot_id}",
                ],
                cwd=str(snapshot_chrome_dir),
                capture_output=True,
                text=True,
                timeout=120,
                env=env,
            )
            assert nav_result.returncode == 0, f"Navigation failed: {nav_result.stderr}"

            result.terminate()
            stdout, stderr = result.communicate(timeout=30)

            assert result.returncode == 0, stderr
            assert "Traceback" not in stderr

            assert dns_output.exists(), "dns.jsonl not created"
            content = dns_output.read_text().strip()
            assert content, f"DNS output unexpectedly empty for {test_url}"

            records = []
            for line in content.split("\n"):
                line = line.strip()
                if not line:
                    continue
                records.append(json.loads(line))

            assert records, "No DNS records parsed"
            has_ip_record = any(r.get("hostname") and r.get("ip") for r in records)
            assert has_ip_record, f"No DNS record with hostname + ip: {records}"
            expected_nameservers = get_system_nameservers()
            assert all("nameservers" in record for record in records), records
            assert all(isinstance(record["nameservers"], list) for record in records), (
                records
            )
            assert all(
                record["nameservers"] == expected_nameservers for record in records
            ), records

            archive_result = None
            for line in stdout.split("\n"):
                line = line.strip()
                if not line.startswith("{"):
                    continue
                record = json.loads(line)
                if record.get("type") == "ArchiveResult":
                    archive_result = record
                    break

            assert archive_result is not None, "Missing ArchiveResult from DNS hook"
            assert archive_result.get("status") == "succeeded"

            expected_ip = None
            for record in records:
                if record.get("hostname") == "archivebox.io" and record.get("ip"):
                    expected_ip = record["ip"]
                    break
            expected_ip = expected_ip or next(
                (record.get("ip") for record in records if record.get("ip")),
                None,
            )
            assert archive_result.get("output_str") == expected_ip

            if missing_helper:
                assert all(row["type"] != "RESOLVERS" for row in records)
                return

            # Resolver observations describe this capture, never extra answers
            # for the page or a replacement for the target IP in ArchiveResult.
            metadata = [row for row in records if row["type"] == "RESOLVERS"]
            assert len(metadata) == 1
            assert not metadata[0].get("ip") and not metadata[0].get("hostname")
            assert metadata[0]["ts"]
            resolvers = metadata[0]["resolvers"]
            assert [r["server"] for r in resolvers] == expected_nameservers
            for resolver in resolvers:
                assert resolver["scope"]
                assert resolver.get("error") or resolver["query"] in {
                    "whoami.akamai.net",
                    "o-o.myaddr.l.google.com",
                }
                if resolver["server"] == "127.0.0.11":
                    assert resolver["service"] == "Docker embedded DNS"
                    assert resolver["scope"] == "Loopback"
                # A forwarder may block these diagnostics or use multiple
                # services. Every reported match must retain its DNS evidence.
                assert isinstance(resolver["diagnostics"], list)
                for match in resolver["diagnostics"]:
                    assert (
                        match["query"]
                        == {
                            "Cloudflare 1.1.1.1": "is-cf.help.every1dns.net",
                            "Google Public DNS": "test.dns.google.com",
                            "Quad9": "proto.on.quad9.net",
                            "OpenDNS": "debug.opendns.com",
                            "Control D": "verify.controld.com",
                        }[match["service"]]
                    )
                    assert match["answer"]
                    if match["service"] == "OpenDNS":
                        assert match["answer"].startswith("server ")
                    if match["service"] == "Cloudflare 1.1.1.1":
                        assert match["answer"] == "target.every1dns.net"
                        for marker in match.get("protocols", []):
                            assert marker["protocol"] in {"doh", "dot"}
                            assert (
                                marker["query"]
                                == f"is-{marker['protocol']}.help.every1dns.net"
                            )
                            assert marker["answer"] == match["answer"]
                    if match["service"] == "Quad9":
                        assert match["protocols"][0]["protocol"] == match["answer"]
                if egress := resolver.get("egress"):
                    address = ip_address(egress["ip"])
                    for route in egress.get("routes", []):
                        assert address in ip_network(route["prefix"])
                        assert route["asn"] > 0
                        assert route["source"] == "asn.cymru.com"

            if expected_nameservers and any(
                r.get("hostname") == "archivebox.io" and r.get("ip") for r in records
            ):
                check = metadata[0]["dnssec"]
                assert check["hostname"] == "archivebox.io"
                assert check["server"] == expected_nameservers[0]
                assert check["type"] in {"A", "AAAA"}
                assert check["ts"]
                assert check["status"] in {
                    "validated",
                    "unsigned",
                    "unverified",
                    "unavailable",
                    "incomplete",
                }
                if check["status"] == "validated":
                    assert check["addresses"]
                    assert "RRSIG" in check["answer"]
                    assert "; fully validated" in check["answer"]

            domains = metadata[0]["domains"]
            hosts = [domain["hostname"] for domain in domains]
            assert len(hosts) == len(set(hosts))
            assert "archivebox.io" in hosts
            primary = next(d for d in domains if d["hostname"] == "archivebox.io")
            assert primary["ts"]
            assert primary["zone"] == "archivebox.io"
            zone = metadata[0]["zones"]["archivebox.io"]
            assert {"NS", "SOA"} <= {row["type"] for row in zone["records"]}
            for domain in domains:
                for row in domain["records"]:
                    assert row["name"] and row["value"]
            if metadata[0].get("dnssec", {}).get("status") == "validated":
                trace = metadata[0]["dnssec"]["trace"]
                assert "DNSKEY" in trace and "RRSIG" in trace and "DS" in trace


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
