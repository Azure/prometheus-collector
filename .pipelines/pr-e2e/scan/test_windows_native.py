import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import native_advisories as native
import windows_native as windows


IMAGE = "registry.example/image@sha256:" + "1" * 64
LOCAL = "sha256:" + "2" * 64


class WindowsNativeTest(unittest.TestCase):
    def test_scans_real_lock_and_dll_versions_without_confirming_associations(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in windows.FILES:
                (root / name).write_bytes(name.encode())
            (root / "agent-lock").write_text(json.dumps({"dependencies": {
                "net8.0": {"Example.Package": {"type": "Direct", "resolved": "1.2.3"}}}}))
            responses = [json.dumps({"results": [{"vulns": [{"id": "GHSA-abcd-efgh-1234"}]}]}).encode(),
                         json.dumps({"aliases": ["CVE-2025-1234"]}).encode()]
            report = windows.evaluate(
                IMAGE, root, lambda url, body=None: responses.pop(0),
                lambda vendor, product, version: ["CVE-2026-27171"] if product == "zlib" else [],
                file_version=lambda path: "1.3.1")
            self.assertEqual(report["verdict"], "BLOCKED")
            for package in report["packages"].values():
                self.assertEqual(package["needsNewVersion"], "unknown")
                self.assertEqual(package["verdict"], "BLOCKED")
                self.assertTrue(all(row["classification"] == "POTENTIAL_ASSOCIATION"
                                    for row in package["candidates"]))
            self.assertEqual(report["packages"]["metricsextension"]["candidates"][0]["advisory"],
                             "CVE-2026-27171")
            self.assertEqual(report["packages"]["monitoring-agent"]["candidates"][0]["advisory"],
                             "CVE-2025-1234")

    def test_digest_binding_and_failures_are_explicit(self):
        def fake_command(*args):
            if args[:3] == ("docker", "manifest", "inspect"):
                return json.dumps({"config": {"digest": LOCAL}})
            if args[:3] == ("docker", "image", "inspect"):
                return json.dumps([{"Id": LOCAL, "Os": "windows", "Architecture": "amd64"}])
            if args[:2] == ("docker", "create"):
                return "a" * 64
            if args[:2] == ("docker", "inspect"):
                return json.dumps([{"Image": LOCAL}])
            return ""
        with tempfile.TemporaryDirectory() as temporary, patch.object(windows, "command", side_effect=fake_command) as call:
            windows.image_files(IMAGE, LOCAL, Path(temporary))
            call.assert_any_call("docker", "create", "--isolation=hyperv", LOCAL)
            self.assertEqual(sum(call.args[:2] == ("docker", "cp") for call in call.call_args_list),
                             len(windows.FILES))
        def mismatched_manifest(*args):
            if args[:3] == ("docker", "manifest", "inspect"):
                return json.dumps({"config": {"digest": "sha256:" + "3" * 64}})
            return fake_command(*args)
        with tempfile.TemporaryDirectory() as temporary, patch.object(
                windows, "command", side_effect=mismatched_manifest):
            with self.assertRaisesRegex(ValueError, "does not match"):
                windows.image_files(IMAGE, LOCAL, Path(temporary))
        console = io.StringIO()
        with patch.object(windows, "image_files", side_effect=subprocess.CalledProcessError(1, "docker")), \
                redirect_stdout(console):
            report = native.emit(IMAGE, "windows/amd64", None, LOCAL)
        self.assertEqual(report["verdict"], "BLOCKED")
        self.assertIn("Windows image inventory unavailable", report["gap"])
        self.assertEqual(set(report["packages"]), {"metricsextension", "monitoring-agent"})
        self.assertIn("NATIVE_ADVISORY_REPORT ", console.getvalue())

    def test_incomplete_or_failed_inventory_is_not_clearance(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in windows.FILES:
                (root / name).write_bytes(name.encode())
            (root / "agent-lock").write_text('{"dependencies":{"net8.0":{"Package":{"type":"Direct"}}}}')
            report = windows.evaluate(IMAGE, root, lambda *args: b"{}",
                                      lambda *args: [], file_version=lambda path: "1.0.0")
            self.assertEqual(report["verdict"], "BLOCKED")
            self.assertIn("Missing NuGet version",
                          report["packages"]["monitoring-agent"]["queryErrors"][0])
            (root / "agent-lock").write_text('{"dependencies":{"net8.0":{"Package":{"resolved":"1.0"}}}}')
            report = windows.evaluate(IMAGE, root, lambda *args: b'{"results":[]}',
                                      lambda *args: [], file_version=lambda path: "1.0.0")
            self.assertEqual(report["verdict"], "BLOCKED")
            self.assertIn("Invalid OSV batch response",
                          report["packages"]["monitoring-agent"]["queryErrors"][0])


if __name__ == "__main__":
    unittest.main()
