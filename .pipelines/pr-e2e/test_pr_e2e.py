import base64
import copy
import hashlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, redirect_stdout
from io import StringIO
import json
import os
import signal
from datetime import datetime, timezone
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest import SkipTest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent / "scan"))

import yaml
import scan_qualys
import scan_trivy
from scan_trivy import compare, main, print_comparison, scan_published_image


LINUX_ARCHITECTURE_POLICY = (
    "Linux/amd64 findings apply to Linux/arm64 by policy; "
    "Linux/arm64 was not independently scanned and equivalence is unverified"
)


def test_published_image_scan_retains_the_selected_child(tmp_path):
    images = [
        {"os": "linux", "arch": "amd64", "ref": "repo@sha256:" + "a" * 64},
        {"os": "linux", "arch": "arm64", "ref": "repo@sha256:" + "b" * 64},
    ]
    digest = "sha256:" + "f" * 64
    image = "containerinsightsprod.azurecr.io/public/azuremonitor/containerinsights/cidev/prometheus-collector/images@" + digest
    output = tmp_path / "artifact"
    raw_outputs = []

    def fake_trivy(command, **kwargs):
        if "--version" in command:
            return SimpleNamespace(returncode=0, stdout=json.dumps({
                "Version": "test-version",
                "VulnerabilityDB": {"UpdatedAt": datetime.now(timezone.utc).isoformat()},
            }))
        if "convert" in command:
            return SimpleNamespace(returncode=0)
        assert command[command.index("--scanners") + 1] == "vuln,secret"
        assert "--list-all-pkgs" in command
        assert "--ignore-unfixed" in command
        assert command[command.index("--format") + 1] == "json"
        assert kwargs["env"]["TRIVY_DB_REPOSITORY"] == "mirror"
        assert kwargs["env"]["TRIVY_JAVA_DB_REPOSITORY"] == "java-mirror"
        assert "TRIVY_SECRET_CONFIG" not in kwargs["env"]
        result = Path(command[command.index("--output") + 1])
        assert output not in result.parents
        raw_outputs.append(result)
        result.parent.mkdir(parents=True, exist_ok=True)
        kwargs["stdout"].write("secret match: trivy-secret-value\n")
        result.write_text(json.dumps({
            "Metadata": {
                "RepoDigests": [images[0]["ref"]],
                "ImageConfig": {
                    "os": "linux", "architecture": "amd64",
                    "config": {"Env": ["PASSWORD=trivy-config-secret"]},
                },
                "OS": {"Family": "alpine", "Name": "3.20"},
            },
            "Results": [{
                "Target": images[0]["ref"] + " (alpine 3.20)",
                "Class": "os-pkgs",
                "Type": "alpine",
                "Packages": [],
                "Vulnerabilities": [],
            }, {
                "Target": "secret-file",
                "Class": "secret",
                "Type": "secret",
                "Secrets": [{"Match": "trivy-secret-value",
                             "Code": {"Lines": [{"Content": "password=trivy-secret-value"}]}}],
            }],
        }))
        database = Path(command[command.index("--cache-dir") + 1]) / "db"
        database.mkdir(parents=True)
        (database / "trivy.db").write_bytes(b"database")
        return SimpleNamespace(returncode=0, stdout="")

    with patch("scan_trivy.resolve_tag", return_value=images) as resolve_tag, \
            patch("scan_trivy.subprocess.run", side_effect=fake_trivy) as trivy, \
            patch.dict(os.environ, {
                "TRIVY_DB_REPOSITORY": "mirror",
                "TRIVY_JAVA_DB_REPOSITORY": "java-mirror",
                "TRIVY_SECRET_CONFIG": "ignored",
            }):
        scan_published_image(image, "linux/amd64", output)

    resolve_tag.assert_called_once_with("collector", digest)
    assert trivy.call_count == 3
    assert len(raw_outputs) == 1 and not raw_outputs[0].exists()
    result_path = output / "trivy" / "result.json"
    report_text = result_path.read_text()
    result = json.loads(report_text)
    assert result["Metadata"]["RepoDigests"] == [images[0]["ref"]]
    assert result["Metadata"]["ImageConfig"] == {"os": "linux", "architecture": "amd64"}
    assert all(item.get("Class") != "secret" for item in result["Results"])
    assert "trivy-secret-value" not in report_text
    assert "trivy-config-secret" not in report_text
    assert not (output / "trivy" / "scan.log").exists()
    assert (output / "cache" / "db").is_dir()
    assert not (output / "scan-work").exists()
    metadata = json.loads((output / "trivy" / "metadata.json").read_text())
    assert metadata["requestedRef"] == images[0]["ref"]
    assert metadata["configuration"]["scanners"] == ["vuln", "secret"]
    assert metadata["resultScope"] == "vulnerability-only; secret matches omitted"
    assert metadata["resultSha256"] == hashlib.sha256(result_path.read_bytes()).hexdigest()

    baseline = tmp_path / "baseline"
    shutil.copytree(output, baseline)
    for directory, ref in ((baseline, images[1]["ref"]), (output, images[0]["ref"])):
        result_path = directory / "trivy" / "result.json"
        data = json.loads(result_path.read_text())
        data["Metadata"]["RepoDigests"] = [ref]
        data["ArtifactName"] = ref
        data["Results"][0]["Target"] = ref + " (alpine 3.20)"
        if directory == output:
            data["Results"].append({
                "Target": "secret-file", "Class": "secret", "Type": "secret",
                "Secrets": [{"Match": "trivy-secret-value"}],
            })
        raw = json.dumps(data).encode()
        result_path.write_bytes(raw)
        metadata_path = directory / "trivy" / "metadata.json"
        metadata = json.loads(metadata_path.read_text())
        metadata["requestedRef"] = ref
        metadata["resultSha256"] = hashlib.sha256(raw).hexdigest()
        metadata_path.write_text(json.dumps(metadata))
        if directory == output:
            try:
                scan_trivy.load(directory, datetime.now(timezone.utc))
            except ValueError:
                pass
            else:
                raise AssertionError("Unsanitized secret results were accepted")
            data["Results"] = [item for item in data["Results"] if item.get("Class") != "secret"]
            raw = json.dumps(data).encode()
            result_path.write_bytes(raw)
            metadata["resultSha256"] = hashlib.sha256(raw).hexdigest()
            metadata_path.write_text(json.dumps(metadata))
            data["Metadata"]["ImageConfig"]["config"] = {"Env": ["PASSWORD=trivy-config-secret"]}
            raw = json.dumps(data).encode()
            result_path.write_bytes(raw)
            metadata["resultSha256"] = hashlib.sha256(raw).hexdigest()
            metadata_path.write_text(json.dumps(metadata))
            try:
                scan_trivy.load(directory, datetime.now(timezone.utc))
            except ValueError:
                pass
            else:
                raise AssertionError("Image-config credentials were accepted")
            data["Metadata"]["ImageConfig"].pop("config")
            raw = json.dumps(data).encode()
            result_path.write_bytes(raw)
            metadata["resultSha256"] = hashlib.sha256(raw).hexdigest()
            metadata_path.write_text(json.dumps(metadata))
    comparison = compare(baseline, output)
    assert comparison["verdict"] == "PASS"
    with redirect_stdout(StringIO()) as text:
        assert print_comparison(comparison, tmp_path) == 0
    assert LINUX_ARCHITECTURE_POLICY in text.getvalue()

    baseline_path = baseline / "trivy" / "result.json"
    baseline_data = json.loads(baseline_path.read_text())
    baseline_data["Results"][0]["Vulnerabilities"] = [{
        "VulnerabilityID": "CVE-2026-1000", "PkgName": "example",
        "InstalledVersion": "1", "Severity": "HIGH",
    }]
    candidate_data = json.loads(result_path.read_text())
    candidate_data["Results"] = [{
        "Target": "opt/example", "Class": "lang-pkgs", "Type": "gobinary",
        "Packages": [], "Vulnerabilities": [],
    }]
    for directory, data in ((baseline, baseline_data), (output, candidate_data)):
        raw = json.dumps(data).encode()
        (directory / "trivy" / "result.json").write_bytes(raw)
        metadata_path = directory / "trivy" / "metadata.json"
        metadata = json.loads(metadata_path.read_text())
        metadata["resultSha256"] = hashlib.sha256(raw).hexdigest()
        metadata_path.write_text(json.dumps(metadata))
    try:
        compare(baseline, output)
    except ValueError as error:
        assert "OS package" in str(error)
    else:
        raise AssertionError("A candidate without OS package scan coverage was accepted")


def test_failed_trivy_scan_removes_raw_secret_evidence(tmp_path):
    image = "repo@sha256:" + "a" * 64
    output = tmp_path / "failed-scan"
    raw_outputs = []

    def fake_trivy(command, **kwargs):
        result = Path(command[command.index("--output") + 1])
        assert output not in result.parents
        raw_outputs.append(result)
        result.parent.mkdir(parents=True, exist_ok=True)
        result.write_text(json.dumps({"Results": [{
            "Class": "secret", "Secrets": [{"Match": "trivy-secret-value"}],
        }]}))
        kwargs["stdout"].write("secret match: trivy-secret-value\n")
        return SimpleNamespace(returncode=1, stdout="")

    with patch("scan_trivy.subprocess.run", side_effect=fake_trivy):
        try:
            scan_trivy.scan(image, "linux/amd64", output)
        except ValueError as error:
            assert "Trivy exited 1" in str(error)
        else:
            raise AssertionError("A failed Trivy scan was accepted")

    assert not (output / "trivy" / "result.json").exists()
    assert not (output / "trivy" / "scan.log").exists()
    assert "trivy-secret-value" not in (output / "trivy" / "metadata.json").read_text()
    assert len(raw_outputs) == 1 and not raw_outputs[0].exists()


def test_comparison_cli_uses_producer_scan(tmp_path):
    baseline = "mcr.example/repo@sha256:" + "c" * 64
    producer = tmp_path / "producer"
    output = tmp_path / "comparison"
    result = {"verdict": "PASS"}
    with patch("scan_trivy.run_comparison", return_value=result) as run, \
            patch("scan_trivy.print_comparison", return_value=0) as report:
        assert main(["--baseline-image", baseline, "--producer-scan", str(producer),
                     "--platform", "linux/amd64", "--output", str(output)]) == 0
    run.assert_called_once_with(baseline, "linux/amd64", output.resolve(), producer.resolve())
    report.assert_called_once_with(result, output.resolve())


def test_compare_reports_open_new_and_absent_findings():
    metadata = {
        "version": "0.76.2", "dbUpdatedAt": "2026-01-01T00:00:00+00:00",
        "dbSha256": "a" * 64, "platform": "linux/amd64", "configuration": {},
    }
    data = {"Results": [{
        "Target": "opt/example", "Class": "os-pkgs", "Type": "alpine",
        "Packages": [{"Name": "example"}],
    }]}
    baseline_finding = {
        "lane": "linux/amd64", "scanner": "trivy", "id": "CVE-2026-1000",
        "package": "example", "path": "opt/example", "binaryTarget": None,
        "severity": "HIGH", "fixAvailable": True,
    }
    new_finding = {**baseline_finding, "id": "CVE-2026-1001"}
    baseline = (metadata, data, [baseline_finding])
    candidate = (metadata, data, [baseline_finding, new_finding])
    with patch("scan_trivy.load", side_effect=[baseline, candidate]):
        result = compare(Path("baseline"), Path("candidate"))
    assert result["verdict"] == "FINDINGS"
    assert result["architecturePolicy"] == LINUX_ARCHITECTURE_POLICY
    assert result["supportedCoverage"] == [
        "Trivy vulnerability scan of the ama-metrics collector linux/amd64 child",
    ]
    assert not any("arm64" in coverage.lower() for coverage in result["unsupportedCoverage"])
    assert any("windows" in coverage.lower() for coverage in result["unsupportedCoverage"])
    assert [row["status"] for row in result["baselineFindings"]] == ["OPEN"]
    assert [finding["status"] for finding in result["newFindings"]] == ["NEW"]

    candidate_without_finding = (metadata, {"Results": [{
        "Target": "opt/example", "Class": "os-pkgs", "Type": "alpine", "Packages": [],
    }]}, [])
    with patch("scan_trivy.load", side_effect=[baseline, candidate_without_finding]):
        result = compare(Path("baseline"), Path("candidate"))
    assert result["verdict"] == "PASS"
    assert result["baselineFindings"][0]["status"] == "CLOSED"

    mismatched = ({**metadata, "dbSha256": "b" * 64}, data, [])
    with patch("scan_trivy.load", side_effect=[baseline, mismatched]):
        try:
            compare(Path("baseline"), Path("candidate"))
        except ValueError as error:
            assert "Incomparable" in str(error)
        else:
            raise AssertionError("Mismatched scan databases were accepted")


def test_trivy_comparison_rejects_native_arm64_evidence(tmp_path):
    metadata = {
        "version": "0.76.2", "dbUpdatedAt": "2026-01-01T00:00:00+00:00",
        "dbSha256": "a" * 64, "platform": "linux/arm64", "configuration": {},
    }
    arm_scan = (metadata, {"Results": []}, [])
    with patch("scan_trivy.load", side_effect=[arm_scan, arm_scan]):
        try:
            compare(Path("baseline"), Path("candidate"))
        except ValueError as error:
            assert "linux/amd64" in str(error).lower()
        else:
            raise AssertionError("Native arm64 reports were mislabeled as an amd64 comparison")

    baseline = ("mcr.microsoft.com/azuremonitor/containerinsights/ciprod/"
                "prometheus-collector/images@sha256:" + "a" * 64)
    output = tmp_path / "comparison"
    with patch("scan_trivy.scan") as scan:
        try:
            scan_trivy.run_comparison(baseline, "linux/arm64", output, tmp_path / "producer")
        except ValueError as error:
            assert "amd64" in str(error).lower()
        else:
            raise AssertionError("An arm64 producer scan was requested for comparison")
    scan.assert_not_called()
    assert not output.exists()


def test_comparison_cli_reports_findings_and_blocks_incomplete_evidence(tmp_path):
    args = ["--baseline-image", "baseline", "--producer-scan", str(tmp_path / "producer"),
            "--platform", "linux/amd64", "--output", str(tmp_path / "comparison")]
    for verdict, expected, status in (("FINDINGS", 0, "OPEN"), ("PASS", 0, "CLOSED")):
        result = {
            "verdict": verdict, "scope": "Linux/amd64", "findingPolicy": "test",
            "baseline": {"requestedRef": "baseline"}, "candidate": {"requestedRef": "candidate"},
            "baselineFindings": [{
                "status": status, "finding": {"id": "CVE-2026-1000", "package": "example",
                                              "path": "opt/example", "severity": "HIGH"},
                "candidateFinding": None,
            }],
            "newFindings": [],
        }
        with patch("scan_trivy.run_comparison", return_value=result), \
                redirect_stdout(StringIO()) as output:
            assert main(args) == expected
        assert "SCAN_COMPARISON" in output.getvalue()
        assert verdict in output.getvalue()
        assert status in output.getvalue()

    with patch("scan_trivy.run_comparison") as run:
        run.side_effect = ValueError("scan failed")
        try:
            main(args)
        except ValueError:
            pass
        else:
            raise AssertionError("Scan errors must not be reported as findings")


def test_qualys_compares_complete_reports_without_negative_records(tmp_path):
    root = tmp_path / "qualys-comparison"
    root.mkdir()
    baseline, candidate = root / "baseline", root / "candidate"
    for directory, qids in ((baseline, (101, 102)), (candidate, (102, 103))):
        directory.mkdir()
        (directory / "result.json").write_text("{}")
        (directory / "result.xml").write_text(
            "<HOST><PARTIAL_REPORT_FLAG>false</PARTIAL_REPORT_FLAG><SCA_SCAN_ENABLED>true</SCA_SCAN_ENABLED>"
            "<OS>Linux</OS><VULNSIGS_VERSION>1</VULNSIGS_VERSION><AGENT_MANIFEST_VERSION>1</AGENT_MANIFEST_VERSION>"
            "<REPORT_GENERATED_DATE>now</REPORT_GENERATED_DATE>"
            + "".join(f"<VULN><QID>{qid}</QID><FLAGS>v</FLAGS></VULN>" for qid in qids) + "</HOST>")
    result = scan_qualys.compare(baseline, candidate, "baseline", "candidate")
    assert result["architecturePolicy"] == LINUX_ARCHITECTURE_POLICY
    assert result["scope"].startswith("Linux/amd64")
    assert result["notCovered"] == [scan_qualys.NOT_COVERED_WINDOWS]
    assert {row["qid"]: row["status"] for row in result["qids"]} == {
        "101": "CLOSED", "102": "OPEN", "103": "NEW",
    }
    args = ["scan_qualys.py", "--baseline-image", "baseline", "--producer-scan", str(root),
            "--output", str(tmp_path / "qualys-cli")]
    with patch("sys.argv", args), patch("scan_qualys.run", return_value=result), \
            redirect_stdout(StringIO()) as text:
        assert scan_qualys.main() == 0
    assert LINUX_ARCHITECTURE_POLICY in text.getvalue()
    xml = candidate / "result.xml"
    original = xml.read_text()
    for invalid in (original.replace("<PARTIAL_REPORT_FLAG>false", "<PARTIAL_REPORT_FLAG>true"),
                    original.replace("<VULNSIGS_VERSION>1", "<VULNSIGS_VERSION>2")):
        xml.write_text(invalid)
        try:
            scan_qualys.compare(baseline, candidate, "baseline", "candidate")
        except ValueError:
            pass
        else:
            raise AssertionError("Partial or incomparable Qualys report was accepted")


def test_qualys_passes_token_over_stdin(tmp_path):
    token = "example-oidc-token"
    calls = []
    private_logs = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        if hasattr(kwargs.get("stdout"), "write"):
            private_logs.append(Path(kwargs["stdout"].name))
            kwargs["stdout"].write("private-scanner-output=" + token)
        return SimpleNamespace(returncode=0, stdout="linux/amd64")

    directory = tmp_path / "qualys"
    with patch("scan_qualys.oidc_token", return_value=token), \
            patch("scan_qualys.subprocess.run", side_effect=fake_run), \
            patch("scan_qualys.report") as report:
        scan_qualys.scan("example@sha256:" + "d" * 64, directory, "scan-volume")

    scanner_calls = [(command, kwargs) for command, kwargs in calls if command[:2] == ["docker", "run"]]
    assert len(scanner_calls) == 1
    command, kwargs = scanner_calls[0]
    assert "mcr.microsoft.com/tvm-containers/shavsa/comet:v1-linux-amd64" in command
    assert token not in command and kwargs["input"] == token + "\n"
    assert hasattr(kwargs["stdout"], "write") and kwargs["stderr"] is subprocess.STDOUT
    assert any(command[:3] == ["docker", "image", "rm"] for command, _ in calls)
    assert not (directory / "scan.log").exists()
    assert private_logs and all(not path.exists() and directory not in path.parents for path in private_logs)
    report.assert_called_once_with(directory)


def test_qualys_failure_retains_only_safe_diagnostic_categories(tmp_path):
    token = "private-oidc-token"

    def fake_run(command, **kwargs):
        if command[:2] == ["docker", "run"]:
            kwargs["stdout"].write(f"Unauthorized token {token}\nQScanUtil exited with error 255\n")
            return SimpleNamespace(returncode=255)
        return SimpleNamespace(returncode=0, stdout="linux/amd64")

    evidence = tmp_path / "failed"
    with patch("scan_qualys.oidc_token", return_value=token), \
            patch("scan_qualys.subprocess.run", side_effect=fake_run):
        try:
            scan_qualys.scan("repo@sha256:" + "a" * 64, evidence, "volume")
        except ValueError as error:
            assert "255" in str(error) and "authentication" in str(error)
            assert token not in str(error)
        else:
            raise AssertionError("Scanner error was accepted")
    metadata = json.loads((evidence / "metadata.json").read_text())
    assert metadata["failureSignals"] == ["authentication", "qscanutil"]
    assert token not in json.dumps(metadata)
    assert list(evidence.iterdir()) == [evidence / "metadata.json"]


def test_qualys_distinguishes_findings_from_inner_scan_failure(tmp_path):
    token = "private-oidc-token"
    for name, windows, outer, inner, expected_failure in (
            ("findings", False, 1, 0, False),
            ("linux-error", False, 1, 2, True),
            ("windows-error", True, 0, 3, True)):
        def fake_run(command, **kwargs):
            if command[:2] == ["docker", "run"]:
                kwargs["stdout"].write(f"Qualys scan exit code: {inner}\n")
                return SimpleNamespace(returncode=outer)
            return SimpleNamespace(returncode=0, stdout="windows/amd64" if windows else "linux/amd64")

        evidence = tmp_path / name
        with patch("scan_qualys.oidc_token", return_value=token), \
                patch("scan_qualys.subprocess.run", side_effect=fake_run), \
                patch("scan_qualys.report") as report:
            failure = None
            try:
                scan_qualys.scan("repo@sha256:" + "a" * 64, evidence, "volume", windows=windows)
            except ValueError as error:
                failure = error
            assert (failure is not None) == expected_failure
            if expected_failure:
                assert "Qualys scan" in str(failure) and str(inner) in str(failure)
                report.assert_not_called()
            else:
                report.assert_called_once_with(evidence)
        assert token not in (evidence / "metadata.json").read_text()


def test_unmatched_qualys_failure_keeps_only_allowlisted_words(tmp_path):
    token = "eyJhbGciOi.eyJzdWIi.c2lnbmF0dXJl"
    leaks = ["eyJhbGciOi", "https://qualys.example/api?sig=AbC123", "/comet/private", "HfQkZrTbWx", "hunter", "ACMEPASS"]

    def fake_run(command, **kwargs):
        if command[:2] == ["docker", "run"]:
            kwargs["stdout"].write(f"INFO: Starting scan {token}\n"
                                   f"ERROR: request to {leaks[1]} returned 503 for {leaks[2]} key {leaks[3]}\n"
                                   f"password {leaks[4]} secret {leaks[5]}\n")
            return SimpleNamespace(returncode=255)
        return SimpleNamespace(returncode=0, stdout="linux/amd64")

    evidence = tmp_path / "failed"
    with patch("scan_qualys.oidc_token", return_value=token), \
            patch("scan_qualys.subprocess.run", side_effect=fake_run):
        try:
            scan_qualys.scan("repo@sha256:" + "a" * 64, evidence, "volume")
        except ValueError as error:
            assert "source: scanner, 3 output lines" in str(error)
        else:
            raise AssertionError("Scanner error was accepted")
    metadata = json.loads((evidence / "metadata.json").read_text())
    assert metadata["redactedTail"] == ["INFO: Starting scan *", "ERROR: request to * returned 503 for * key *", "* * * *"]
    assert not any(leak in json.dumps(metadata) for leak in [token, *leaks])


def test_aggregate_blocks_missing_coverage_source_images_and_scans(tmp_path):
    runner = runpy.run_path(str(Path(__file__).parents[2] / "otelcollector/test/scenarios/run-scenario.py"))
    aggregate = runner["aggregate"]
    evidence = tmp_path / "evidence"
    scenario = evidence / "scenario-e2e-123-acns-1-1"
    scenario.mkdir(parents=True)
    (evidence / "scenario-e2e-123-acns-cilium-1-1").mkdir()
    sha = "a" * 40
    image = "repo@sha256:" + "b" * 64
    result = {
        "scenario": "acns", "buildId": "123", "sourceSha": sha, "runId": "run",
        "status": "PASS", "settings": {"setting": {"status": "passed"}},
        "suites": {"health": {"status": "passed"}},
        "ingestion": {"status": "fresh", "marker": "run"},
        "resources": {"retained": True},
    }
    for phase in ("before", "after"):
        (scenario / f"images-{phase}.json").write_text(json.dumps([
            {"component": "collector", "os": "linux", "arch": "amd64",
             "image": image, "imageID": "containerd://" + image},
            {"component": "collector", "os": "windows", "arch": "amd64", "kernel": "10.0.20348.1",
             "image": image, "imageID": "containerd://" + image},
        ]))
    (scenario / "images.json").write_text(json.dumps([
        {"name": "collector", "os": "linux", "arch": "amd64", "ref": image, "indexRef": image}
    ]))
    scopes = [
        "Linux/amd64 collector HIGH/CRITICAL/MEDIUM findings with fixes; not full image clearance",
        "Linux/amd64 collector Qualys QIDs; not full image clearance",
        "Windows Server 2019/amd64 collector Qualys QIDs; not full image clearance",
        "Windows Server 2022/amd64 collector Qualys QIDs; not full image clearance",
    ]
    scans = []
    windows2019 = "repo@sha256:" + "e" * 64
    linux_scan = "vulnerability-scan-123-1-1-aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    windows2019_scan = "vulnerability-windows-123-1-1-bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    windows2022_scan = "vulnerability-windows-123-1-1-cccccccc-cccc-cccc-cccc-cccccccccccc"
    attempt_env = {
        "EXPECTED_ATTEMPT_ACNS": "123-acns-1-1",
        "EXPECTED_ATTEMPT_ACNS_CILIUM": "123-acns-cilium-1-1",
        "SCAN_ARTIFACT_LINUX": linux_scan,
        "SCAN_ARTIFACT_WS2019": windows2019_scan,
        "SCAN_ARTIFACT_WS2022": windows2022_scan,
    }
    scan_paths = [
        (linux_scan, "scans/comparison.json"),
        (linux_scan, "qualys/comparison.json"),
        (windows2019_scan, "comparison.json"),
        (windows2022_scan, "comparison.json"),
    ]
    for index, scope in enumerate(scopes):
        artifact, relative = scan_paths[index]
        path = evidence / artifact / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"scope": scope, "verdict": "FINDINGS", "candidate": {
            "image": windows2019 if index == 2 else image}}))
        scans.append(path)
    args = SimpleNamespace(settings_root=Path("."), matrix=Path("."), evidence=evidence,
                           build_id="123", source_sha=sha, output=tmp_path / "report.json",
                           windows_manifest_digest="sha256:" + "d" * 64)
    variants = {"setting": {}}
    rows = lambda names: [{"id": name, "settingsVariants": list(variants), "clusterFeatures": []}
                          for name in names]
    with patch.dict(aggregate.__globals__, {
        "catalog": lambda _: (variants, {}),
        "validate_matrix": lambda *args: {"scenarios": rows(["acns"])},
        "health_suites": lambda: ["health"],
        "resolve_tag": lambda *_: [{"ref": ref, "indexRef": image, "os": "windows", "arch": "amd64"}
                                  for ref in (image, windows2019)],
        "load": lambda path: {} if path == Path(".") else json.loads(path.read_text()),
    }), patch.dict(os.environ, attempt_env), redirect_stdout(StringIO()):
        cases = ({}, {"settings": {}}, {"sourceSha": "c" * 40},
                 {"coverageGaps": {}}, {"ingestion": {"status": "fresh", "marker": "other"}},
                 {"resources": {"retained": False}}, {"suites": {"health": {"status": "failed"}}})
        for index, change in enumerate(cases):
            (scenario / "result.json").write_text(json.dumps(dict(result, **change)))
            args.output = tmp_path / f"report-{index}.json"
            assert aggregate(args) == int(index != 0)
            if index == 0:
                approval = json.loads(args.output.read_text())
                assert approval["linuxArchitecturePolicy"] == LINUX_ARCHITECTURE_POLICY
                assert approval["scanEvidenceGaps"] == []
                assert approval["vulnerabilityFindings"] == scopes
        for index, (setting, labels, key) in enumerate((
                ("alias", ["config-processing-customer-settings-v1"], "aliasIngestion"),
                ("collector-controls", [], "ksmAllowlist"),
                ("windows", [], "nodeConfigMapIngestion"))):
            variants.clear()
            variants[setting] = {"ginkgoLabels": labels}
            amended = dict(result, settings={setting: {"status": "passed"}})
            (scenario / "result.json").write_text(json.dumps(amended))
            args.output = tmp_path / f"missing-dependent-{index}.json"
            assert aggregate(args) == 1
            amended["settings"][setting][key] = {"status": "passed"}
            (scenario / "result.json").write_text(json.dumps(amended))
            args.output = tmp_path / f"passed-dependent-{index}.json"
            assert aggregate(args) == 0
        variants.clear()
        variants["setting"] = {}
        for features in (["ampls"], ["ampls", "http-proxy"]):
            proxy = "http-proxy" in features
            row = dict(rows(["acns"])[0], clusterFeatures=features)
            suites = dict(result["suites"])
            if proxy:
                suites["otlp-processes"] = {"status": "passed"}
            complete = dict(result, suites=suites, ampls={"status": "verified"})
            if proxy:
                complete["meConfiguration"] = {"status": "PASS"}
            cases = [("complete", {}, 0), ("missing-ampls", {"ampls": None}, 1),
                     ("failed-ampls", {"ampls": {"status": "failed"}}, 1)]
            if proxy:
                cases += [("missing-me", {"meConfiguration": None}, 1),
                          ("failed-me", {"meConfiguration": {"status": "FAIL"}}, 1)]
            with patch.dict(aggregate.__globals__, {"validate_matrix": lambda *args: {"scenarios": [row]}}):
                for case, change, expected in cases:
                    (scenario / "result.json").write_text(json.dumps(dict(complete, **change)))
                    args.output = tmp_path / f"ampls-{proxy}-{case}.json"
                    assert aggregate(args) == expected
        (scenario / "result.json").write_text(json.dumps(result))
        second = evidence / "scenario-e2e-123-acns-cilium-1-1"
        (second / "result.json").write_text(json.dumps(dict(result, scenario="acns-cilium")))
        index_ref = "repo@sha256:" + "f" * 64
        other = "repo@sha256:" + "c" * 64
        with patch.dict(aggregate.__globals__, {"validate_matrix": lambda *args: {
                "scenarios": rows(["acns", "acns-cilium"])}}):
            for candidate, runtime in ((other, other), (image, index_ref)):
                (second / "images.json").write_text(json.dumps([
                    {"name": "collector", "os": "linux", "arch": "amd64",
                     "ref": candidate, "indexRef": runtime}
                ]))
                for phase in ("before", "after"):
                    (second / f"images-{phase}.json").write_text(json.dumps([
                        {"component": "collector", "os": "linux", "arch": "amd64",
                         "image": runtime, "imageID": "containerd://" + runtime}
                    ]))
                args.output = tmp_path / f"scenario-{candidate[-1]}.json"
                assert aggregate(args) == int(candidate != image)
            (second / "images-after.json").write_text(json.dumps([
                {"component": "collector", "os": "linux", "arch": "amd64",
                 "image": runtime, "imageID": "containerd://" + runtime}
                for runtime in (index_ref, other)
            ]))
            args.output = tmp_path / "mixed-after.json"
            assert aggregate(args) == 1
        original_scan = scans[0].read_text()
        scans[0].write_text(json.dumps({"scope": scopes[0], "verdict": "FINDINGS",
                                      "candidate": {"image": "repo@sha256:" + "c" * 64}}))
        args.output = tmp_path / "wrong-image.json"
        assert aggregate(args) == 1
        scans[0].write_text(original_scan)
        for index, scan_path in enumerate(scans):
            original = scan_path.read_text()
            scan_path.unlink()
            try:
                args.output = tmp_path / f"missing-scan-{index}.json"
                assert aggregate(args) == 1
                assert json.loads(args.output.read_text())["scanEvidenceGaps"] == [scopes[index]]
            finally:
                scan_path.write_text(original)


def test_aggregate_uses_only_authoritative_attempts(tmp_path):
    runner = runpy.run_path(str(Path(__file__).parents[2] / "otelcollector/test/scenarios/run-scenario.py"))
    aggregate = runner["aggregate"]
    evidence = tmp_path / "evidence"
    current = evidence / "scenario-e2e-123-default-2-1"
    current.mkdir(parents=True)
    stale = evidence / "scenario-e2e-123-default-1-1"
    stale.mkdir()
    image = "repo@sha256:" + "b" * 64
    result = {
        "scenario": "default", "buildId": "123", "sourceSha": "a" * 40, "runId": "run",
        "status": "PASS", "settings": {}, "suites": {"health": {"status": "passed"}},
        "ingestion": {"status": "fresh", "marker": "run"}, "resources": {"retained": True},
    }
    (current / "result.json").write_text(json.dumps(result))
    (stale / "result.json").write_text(json.dumps(dict(result, status="FAIL")))
    (current / "images.json").write_text(json.dumps([
        {"name": "collector", "os": "linux", "arch": "amd64", "ref": image, "indexRef": image}
    ]))
    windows_runtime = {"component": "collector", "os": "windows", "arch": "amd64", "kernel": "10.0.20348.1",
                       "image": image, "imageID": "containerd://" + image}
    for phase in ("before", "after"):
        (current / f"images-{phase}.json").write_text(json.dumps([
            {"component": "collector", "os": "linux", "arch": "amd64",
             "image": image, "imageID": "containerd://" + image}, windows_runtime
        ]))
    linux = "vulnerability-scan-123-1-1-aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    ws19 = "vulnerability-windows-123-1-1-bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    ws22 = "vulnerability-windows-123-1-1-cccccccc-cccc-cccc-cccc-cccccccccccc"
    scans = [
        (linux, "scans/comparison.json", "Linux/amd64 collector HIGH/CRITICAL/MEDIUM findings with fixes; not full image clearance"),
        (linux, "qualys/comparison.json", "Linux/amd64 collector Qualys QIDs; not full image clearance"),
        (ws19, "comparison.json", "Windows Server 2019/amd64 collector Qualys QIDs; not full image clearance"),
        (ws22, "comparison.json", "Windows Server 2022/amd64 collector Qualys QIDs; not full image clearance"),
    ]
    # The WS2022 scan records the per-OS child; the runtime reports its index digest (134459).
    ws22_child = "repo@sha256:" + "e" * 64
    for artifact, relative, scope in scans:
        path = evidence / artifact / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"scope": scope, "verdict": "COMPLETE", "candidate": {
            "image": ws22_child if artifact == ws22 else image}}))
    stale_scan = evidence / "vulnerability-scan-123-1-2-dddddddd-dddd-dddd-dddd-dddddddddddd" / "scans"
    stale_scan.mkdir(parents=True)
    (stale_scan / "comparison.json").write_text(json.dumps({
        "scope": scans[0][2], "verdict": "PASS", "candidate": {"image": image},
    }))
    env = {"EXPECTED_ATTEMPT_DEFAULT": "123-default-2-1", "SCAN_ARTIFACT_LINUX": linux,
           "SCAN_ARTIFACT_WS2019": ws19, "SCAN_ARTIFACT_WS2022": ws22}
    args = SimpleNamespace(settings_root=Path("."), matrix=Path("."), evidence=evidence, build_id="123",
                           source_sha="a" * 40, output=tmp_path / "report.json",
                           windows_manifest_digest="sha256:" + "d" * 64)
    with patch.dict(aggregate.__globals__, {
        "catalog": lambda _: ({}, {}),
        "validate_matrix": lambda *_: {"scenarios": [{"id": "default", "settingsVariants": [], "clusterFeatures": []}]},
        "health_suites": lambda: ["health"],
        "resolve_tag": lambda *_: [{"ref": ref, "indexRef": image, "os": "windows", "arch": "amd64"}
                                  for ref in (image, ws22_child)],
        "load": lambda path: {} if path == Path(".") else json.loads(path.read_text()),
    }), patch.dict(os.environ, env), redirect_stdout(StringIO()):
        assert aggregate(args) == 0
        args.output = tmp_path / "missing-scenario.json"
        with patch.dict(os.environ, {"EXPECTED_ATTEMPT_DEFAULT": "123-default-3-1"}):
            assert aggregate(args) == 1
        args.output = tmp_path / "missing-scan.json"
        with patch.dict(os.environ, {"SCAN_ARTIFACT_LINUX": "vulnerability-scan-123-1-3-eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"}):
            assert aggregate(args) == 1
        args.output = tmp_path / "ws2019-only.json"
        for phase in ("before", "after"):
            path = current / f"images-{phase}.json"
            path.write_text(path.read_text().replace("10.0.20348.1", "10.0.17763.1"))
        assert aggregate(args) == 1
        assert json.loads(args.output.read_text())["scanEvidenceGaps"] == [scans[3][2]]


def test_scenario_resolves_only_the_producer_manifest(tmp_path):
    runner = runpy.run_path(str(Path(__file__).parents[2] / "otelcollector/test/scenarios/run-scenario.py"))
    resolve = runner["resolve_build_images"]
    config = {"tagSources": [{"component": "collector", "environment": "IMAGE_TAG"}]}
    digest = "sha256:" + "a" * 64
    image = {"name": "collector", "indexRef": "repo@" + digest, "ref": "repo@sha256:" + "b" * 64}
    with patch.dict(resolve.__globals__, {"resolve_tag": lambda *_: [image]}):
        for value in ("mutable-tag", "", "sha256:bad"):
            with patch.dict(os.environ, {"IMAGE_TAG": value}):
                try:
                    resolve(SimpleNamespace(evidence=tmp_path), config)
                except ValueError:
                    pass
                else:
                    raise AssertionError("A mutable or malformed producer image was accepted")
        with patch.dict(os.environ, {"IMAGE_TAG": digest}):
            assert resolve(SimpleNamespace(evidence=tmp_path), config)[0]["indexRef"] == image["indexRef"]
        with patch.dict(os.environ, {"IMAGE_TAG": "sha256:" + "c" * 64}):
            try:
                resolve(SimpleNamespace(evidence=tmp_path), config)
            except ValueError:
                pass
            else:
                raise AssertionError("A different resolved producer manifest was accepted")


def test_scenario_budget_starts_before_image_resolution():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    execute = runpy.run_path(str(script))["execute"]
    for existing, expected in ((None, 220), (190, 190)):
        commands = SimpleNamespace(deadline=existing)

        def resolve(*_):
            assert commands.deadline == expected
            raise ValueError("startup checked")

        with patch.dict(execute.__globals__, {"resolve_build_images": resolve}), \
                patch.dict(os.environ, {"BUILD_SOURCEVERSION": "a" * 40}), \
                patch("time.monotonic", return_value=100):
            try:
                execute(SimpleNamespace(max_run_seconds=120), {"clusterFeatures": []}, {}, {}, {}, [], commands)
            except ValueError as error:
                assert str(error) == "startup checked"
            else:
                raise AssertionError("The startup check did not run")


def test_scenario_budget_starts_before_subscription_lookup(tmp_path):
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    main = runpy.run_path(str(script))["main"]
    commands = SimpleNamespace(deadline=None)

    def subscription(*_):
        assert commands.deadline == 220
        raise RuntimeError("startup checked")

    with patch.dict(main.__globals__, {"Commands": lambda _: commands, "active_subscription": subscription}), \
            patch.dict(os.environ, {"ENVIRONMENT_NAME": "Prometheus-Collector-default"}), \
            patch("time.monotonic", return_value=100):
        try:
            main(["run", "--scenario", "default", "--evidence", str(tmp_path), "--max-run-seconds", "120"])
        except RuntimeError as error:
            assert str(error) == "startup checked"
        else:
            raise AssertionError("The startup check did not run")


def test_ca_distrust_wait_and_query_respect_scenario_budget(tmp_path):
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    verify = runpy.run_path(str(script))["verify_ca_recovery"]
    mounts = [{"name": name, "mountPath": "/" + name}
              for name in ("scenario-proxy-ca", "anchors-mariner", "anchors-ubuntu")]
    pod = {"metadata": {"name": "collector", "ownerReferences": [{"kind": "ReplicaSet"}]},
           "spec": {"containers": [{"name": "prometheus-collector"}]}}

    for deadline, expected_sleeps, expected_timeouts, fail_restore, prior_failure in (
            (105, [5], [], False, False), (200, [90, 10], [10], False, False),
            (105, [5], [], True, False), (105, [5], [], False, True)):
        clock, sleeps, timeouts, restores = [100], [], [], []

        def sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds
            assert clock[0] <= deadline, "CA observation wait exceeded scenario deadline"

        def query(_request, *, timeout):
            timeouts.append(timeout)
            assert timeout <= deadline - clock[0], "CA observation query exceeded scenario deadline"
            return nullcontext(StringIO('{"status":"success","data":{"resultType":"vector","result":[]}}'))

        def kube(*args, **_):
            if args[:2] == ("get", "pods"):
                return {"items": [pod]}
            if args[0] == "get":
                return {"spec": {"template": {"spec": {"containers": [
                    {"name": "prometheus-collector", "volumeMounts": copy.deepcopy(mounts)}
                ]}}}}
            if args[0] == "patch":
                patch_data = json.loads(args[args.index("-p") + 1])
                if patch_data[0]["value"] == mounts:
                    restores.append(args[1])
                    if fail_restore and args[1] == "deployment/ama-metrics":
                        raise RuntimeError("simulated CA restoration failure")
            if args[0] == "exec" and "cat" in args:
                return json.dumps({"validateCertificates": 2})
            if args[0] == "exec" and "scenario-ca-probe" in args:
                return "certificate verify failed\nCURL_EXIT_CODE=60"
            return ""

        host = SimpleNamespace(
            args=SimpleNamespace(run_id="123e4567-e89b-12d3-a456-426614174000", evidence=tmp_path),
            commands=SimpleNamespace(deadline=deadline, run=lambda *_args, **_kwargs: "token"), kube=kube,
            cleanup_failed=prior_failure,
        )
        outputs = {"queryEndpoint": "https://query.example", "proxyEndpoint": "http://proxy",
                   "dceMetricsIngestionEndpoint": "https://ingest.example"}
        with patch.dict(verify.__globals__, {"network_probe_monitor": lambda *_: None, "urlopen": query}), \
                patch("time.monotonic", side_effect=lambda: clock[0]), patch("time.sleep", side_effect=sleep):
            try:
                verify(host, outputs)
            except RuntimeError as error:
                expected_error = "Collector CA restoration failed" if fail_restore else "time budget exhausted"
                assert expected_error in str(error)
            else:
                raise AssertionError("CA observations continued after the scenario deadline")
        assert sleeps == expected_sleeps
        assert timeouts == expected_timeouts
        assert len(restores) == 2
        assert host.commands.deadline == deadline
        assert host.cleanup_failed is (fail_restore or prior_failure)


def test_registry_retries_respect_scenario_budget():
    clock = [100]
    timeouts = []
    sleeps = []

    def unavailable(_kind, _reference, *, timeout):
        timeouts.append(timeout)
        raise scan_trivy.HTTPError("https://example.invalid", 503, "unavailable", None, None)

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    with patch("scan_trivy.registry_json", side_effect=unavailable), \
            patch("time.monotonic", side_effect=lambda: clock[0]), patch("time.sleep", side_effect=sleep):
        try:
            scan_trivy.resolve_tag("collector", "sha256:" + "a" * 64, deadline=112)
        except RuntimeError as error:
            assert "budget exhausted" in str(error)
        else:
            raise AssertionError("Image lookup exceeded the scenario budget")
    assert timeouts == [12]
    assert sleeps == [12]


def test_retained_supported_aks_patch_is_reused(tmp_path):
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    module = runpy.run_path(str(script))
    host = module["Host"].__new__(module["Host"])
    host.args = SimpleNamespace(subscription="subscription", location="westcentralus", evidence=tmp_path)
    host.scenario = {"id": "default", "clusterFeatures": [], "platforms": ["linux"]}
    host.assert_owned = lambda: {"location": "westcentralus"}
    host.verify_deployment = lambda *_: None
    cluster = {
        "id": "/cluster", "location": "westcentralus", "kubernetesVersion": "1.36.2",
        "provisioningState": "Succeeded", "powerState": {"code": "Running"},
        "nodeResourceGroup": "nodes", "identity": {"type": "SystemAssigned"},
        "networkProfile": {"networkPlugin": "azure", "networkPluginMode": "overlay"},
        "agentPoolProfiles": [],
    }
    outputs = {"clusterName": "cluster", "clusterId": "/cluster", "nodeResourceGroupName": "nodes",
               "identityType": "SystemAssigned", "amwManagedResourceGroupName": "managed"}

    def az(*args, **_):
        if args[:2] == ("group", "exists"):
            return "true"
        if args[:2] == ("aks", "list"):
            return [{"id": "/cluster"}]
        if args[:3] == ("deployment", "group", "list"):
            return [
                {"name": "scenario", "properties": {"timestamp": "2026-01-01T00:00:00Z"}},
                {"name": "scenario-" + "a" * 32, "properties": {"timestamp": "2026-02-01T00:00:00Z"}},
            ]
        if args[:3] == ("deployment", "group", "show"):
            assert args[args.index("--name") + 1] == "scenario-" + "a" * 32
            return {"properties": {"outputs": {key: {"value": value} for key, value in outputs.items()}}}
        if args[:2] == ("aks", "show"):
            return cluster
        raise AssertionError(args)

    host.az = az
    supported = {"1.36.2", "1.36.5"}
    with patch.dict(module["Host"].persistent_state.__globals__, {"verify_pool_configuration": lambda *_: None}):
        assert host.persistent_state({"SCENARIO_KUBERNETES_VERSION": "1.36.5"}, [{}], supported) == outputs
        cluster["kubernetesVersion"] = "1.36.1"
        try:
            host.persistent_state({"SCENARIO_KUBERNETES_VERSION": "1.36.5"}, [{}], supported)
        except ValueError:
            pass
        else:
            raise AssertionError("An unsupported retained patch was accepted")

    host.scenario.update(id="operator-secret-watch", clusterFeatures=["secrets-watch-enforcement"])
    cluster["kubernetesVersion"] = "1.36.2"
    with patch.dict(module["Host"].persistent_state.__globals__, {"verify_pool_configuration": lambda *_: None}):
        assert host.persistent_state({"SCENARIO_KUBERNETES_VERSION": "1.37.1"}, [{}]) == outputs
        assert host.current_kubernetes_version == "1.36.2"
        for current, target in (("1.36.2", "1.36.5"), ("1.38.0", "1.37.1"), ("invalid", "1.37.1")):
            cluster["kubernetesVersion"] = current
            try:
                host.persistent_state({"SCENARIO_KUBERNETES_VERSION": target}, [{}])
            except ValueError:
                pass
            else:
                raise AssertionError(f"Invalid retained upgrade {current} -> {target} was accepted")
    host.scenario.update(id="default", clusterFeatures=[])

    versions = {"values": [
        {"isDefault": True, "patchVersions": {"1.36.2": {}, "1.36.5": {}}},
        {"isPreview": True, "patchVersions": {"1.37.1": {}}},
    ]}
    class Retained:
        def __init__(self, *_):
            self.current_kubernetes_version = "1.36.2"

        def persistent_state(self, _env, _pools, eligible):
            assert eligible == supported
            return outputs

    preflight = module["preflight"]
    checks = []
    with patch.dict(preflight.__globals__, {
        "Host": Retained, "compiled_parameters": lambda *_: {"nodePools": [{}]},
        "verify_pool_parameters": lambda _parameters, _scenario, version: checks.append(version),
        "save": lambda *_: None,
    }):
        result = preflight(host.args, host.scenario, SimpleNamespace(run=lambda *_args, **_kwargs: versions))
    assert result["kubernetesVersion"] == "1.36.2"
    assert checks == ["1.36.2"]


def test_deployment_polls_its_own_operation():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    module = runpy.run_path(str(script))
    host = module["Host"].__new__(module["Host"])
    host.commands = SimpleNamespace(deadline=None)
    starts = []
    polls = []

    def az(*args, **kwargs):
        if args[:3] == ("deployment", "group", "create"):
            assert "--no-wait" in args
            name = args[args.index("--name") + 1]
            assert name.startswith("scenario-") and len(name) == len("scenario-") + 32
            starts.append(name)
            return ""
        if args[:3] == ("deployment", "group", "show"):
            name = args[args.index("--name") + 1]
            assert name == starts[-1]
            polls.append(name)
            state = "Running" if len(polls) == 1 else "Succeeded"
            return {"name": name, "properties": {"provisioningState": state, "outputs": {}}}
        raise AssertionError(args)

    host.az = az
    with patch("time.sleep"):
        result = host.az_with_rbac_retry("deployment", "group", "create", "--resource-group", "group",
                                         "--name", "scenario", "--parameters", "scenario.bicepparam",
                                         json_output=True, private=True)
    assert result["properties"]["provisioningState"] == "Succeeded"
    assert len(starts) == 1 and len(polls) == 2


def test_rbac_bootstrap_tracks_latest_scenario_deployment():
    powershell = shutil.which("pwsh") or shutil.which("powershell")
    if not powershell:
        raise SkipTest("PowerShell is required to exercise the bootstrap script")
    script = (Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" /
              "run-scenario.py").read_text(encoding="utf-8")
    start = script.index("  $deployments = @(Read-Az")
    probe = script[start:script.index("  Start-Sleep -Seconds 10", start)]

    def deployment(name, timestamp, state):
        return {"name": name, "properties": {"timestamp": timestamp, "provisioningState": state}}

    def check(history):
        payload = json.dumps(history).replace("'", "''")
        command = f"""
$ErrorActionPreference = 'Stop'
$parent = 'test'
$started = [DateTimeOffset]::Parse('2026-01-02T00:00:00Z')
$waitingForDeploymentUntil = [DateTimeOffset]::UtcNow.AddSeconds(-1)
function Read-Az([string[]] $arguments) {{ return (ConvertFrom-Json '{payload}') }}
try {{
{probe}
  Write-Output 'running'
}} catch {{
  Write-Output $_.Exception.Message
  exit 1
}}
"""
        result = subprocess.run([powershell, "-NoProfile", "-NonInteractive", "-Command", command],
                                capture_output=True, text=True, timeout=30)
        return result.returncode, result.stdout.strip()

    older = deployment("scenario", "2026-01-01T00:00:00Z", "Succeeded")
    failed_retry = deployment("scenario-" + "a" * 32, "2026-01-02T01:00:00Z", "Failed")
    current = deployment("scenario-" + "b" * 32, "2026-01-02T02:00:00Z", "Running")
    bootstrap = deployment("scenario-proxy-bootstrap-" + "c" * 32, "2026-01-02T03:00:00Z", "Succeeded")
    assert check([current, bootstrap, older, failed_retry]) == (0, "running")
    current["properties"]["provisioningState"] = "Failed"
    assert check([older, current, failed_retry]) == (
        1, "Scenario deployment ended before both sibling grants were confirmed")
    assert check([older, bootstrap]) == (1, "Scenario deployment did not start after bootstrap")


def test_aks_upgrade_waits_for_requested_version():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    upgrade = runpy.run_path(str(script))["upgrade_retained_secret_watch"]
    calls = []
    states = iter([
        {"kubernetesVersion": "1.36.1", "currentKubernetesVersion": "1.36.1",
         "provisioningState": "Succeeded", "powerState": {"code": "Running"},
         "agentPoolProfiles": [{"currentOrchestratorVersion": "1.36.1", "provisioningState": "Succeeded"}]},
        {"kubernetesVersion": "1.37.1", "currentKubernetesVersion": "1.36.1",
         "provisioningState": "Updating", "powerState": {"code": "Running"},
         "agentPoolProfiles": [{"currentOrchestratorVersion": "1.36.1", "provisioningState": "Updating"}]},
        {"kubernetesVersion": "1.37.1", "currentKubernetesVersion": "1.37.1",
         "provisioningState": "Succeeded", "powerState": {"code": "Running"},
         "agentPoolProfiles": [{"currentOrchestratorVersion": "1.36.1", "provisioningState": "Updating"}]},
        {"kubernetesVersion": "1.37.1", "currentKubernetesVersion": "1.37.1",
         "provisioningState": "Succeeded", "powerState": {"code": "Running"},
         "agentPoolProfiles": [{"currentOrchestratorVersion": "1.37.1", "provisioningState": "Succeeded"}]},
    ])

    def az(*args, **_):
        calls.append(args)
        if args[:2] == ("aks", "upgrade"):
            assert "--no-wait" in args
            return ""
        if args[:2] == ("aks", "show"):
            return next(states)
        raise AssertionError(args)

    host = SimpleNamespace(
        scenario={"id": "operator-secret-watch", "clusterFeatures": ["secrets-watch-enforcement"]},
        receipt={"resourceGroup": "group"}, current_kubernetes_version="1.36.1",
        commands=SimpleNamespace(deadline=None), az=az)
    plan = {"action": "aks-upgrade-in-place", "from": "1.36.1", "to": "1.37.1"}
    with patch("time.sleep"):
        upgrade(host, {"clusterName": "cluster"}, plan)
    assert host.current_kubernetes_version == "1.37.1"
    assert sum(call[:2] == ("aks", "upgrade") for call in calls) == 1
    assert sum(call[:2] == ("aks", "show") for call in calls) == 4


def test_proxy_update_waits_for_new_exclusions(tmp_path):
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    configure = runpy.run_path(str(script))["configure_ampls_cluster_proxy"]
    endpoint = "http://10.226.0.4:3128"
    outputs = {"clusterName": "cluster", "proxyEndpoint": endpoint,
               "dceConfigurationEndpoint": "https://config.handler.control.monitor.azure.com",
               "dceMetricsIngestionEndpoint": "https://ingest.monitor.azure.com",
               "queryEndpoint": "https://query.prometheus.monitor.azure.com"}
    before = {"httpProxy": endpoint, "httpsProxy": endpoint, "noProxy": []}
    after = {**before, "noProxy": ["handler.control.monitor.azure.com", ".handler.control.monitor.azure.com",
                                  "config.handler.control.monitor.azure.com", "ingest.monitor.azure.com",
                                  "query.prometheus.monitor.azure.com"]}
    states = iter([
        {"httpProxyConfig": before, "provisioningState": "Succeeded"},
        {"httpProxyConfig": before, "provisioningState": "Succeeded"},
        {"httpProxyConfig": after, "provisioningState": "Updating"},
        {"httpProxyConfig": after, "provisioningState": "Succeeded"},
    ])
    calls = []

    def az(*args, **_):
        calls.append(args)
        if args[:2] == ("aks", "show"):
            return next(states)
        if args[:2] == ("aks", "update"):
            assert "--no-wait" in args
            return ""
        raise AssertionError(args)

    host = SimpleNamespace(args=SimpleNamespace(evidence=tmp_path), receipt={"resourceGroup": "group"},
                           commands=SimpleNamespace(deadline=None), az=az)
    with patch("time.sleep"):
        configure(host, outputs)
    assert outputs["proxyNoProxy"] == after["noProxy"]
    assert sum(call[:2] == ("aks", "update") for call in calls) == 1
    assert sum(call[:2] == ("aks", "show") for call in calls) == 4


def test_timed_out_resource_update_polls_without_resubmitting():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    module = runpy.run_path(str(script))
    calls = []
    states = iter([
        {"properties": {"provisioningState": "Succeeded", "settings": {"enabled": True}}},
        {"properties": {"provisioningState": "Succeeded", "settings": {"enabled": True}}},
        {"properties": {"provisioningState": "Updating", "settings": {"enabled": False}}},
        {"properties": {"provisioningState": "Succeeded", "settings": {"enabled": False}}},
    ])

    def az(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("resource", "show"):
            return next(states)
        if args[:2] == ("resource", "update"):
            assert kwargs["timeout_seconds"] == 120
            raise module["CommandTimeout"]("simulated timed-out submission")
        raise AssertionError(args)

    host = SimpleNamespace(az=az, commands=SimpleNamespace(deadline=None))
    with patch("time.sleep"):
        module["update_resource"](host, "/resource", "2024-10-01", "settings.enabled", False)
    assert sum(call[:2] == ("resource", "update") for call in calls) == 1
    assert sum(call[:2] == ("resource", "show") for call in calls) == 4


def test_annotation_negative_controls_expose_metrics():
    fixture = (Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" /
               "settings" / "shared" / "annotation-targets.yaml")
    documents = [document for document in yaml.safe_load_all(fixture.read_text()) if document]
    namespaces = {doc["metadata"]["name"] for doc in documents if doc["kind"] == "Namespace"}
    pods = {(doc["metadata"]["namespace"], doc["metadata"]["name"]): doc
            for doc in documents if doc["kind"] == "Pod"}
    assert "ama-settings-included-similar" in namespaces
    for namespace, name, annotated in (
        ("ama-settings-included", "unannotated-target", False),
        ("ama-settings-included-similar", "annotation-target", True),
    ):
        pod = pods[(namespace, name)]
        annotations = pod["metadata"].get("annotations", {})
        assert ("prometheus.io/scrape" in annotations) is annotated
        if annotated:
            assert annotations["prometheus.io/scrape"] == "true"
        container = pod["spec"]["containers"][0]
        assert container["readinessProbe"]["httpGet"] == {"path": "/metrics", "port": "metrics"}
        assert "weather_temperature" in " ".join(container["args"])


def test_linux_qualys_removes_containers_holding_scan_volume_after_failure(tmp_path):
    baseline = "mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-collector/images@sha256:" + "a" * 64
    candidate = "mcr.microsoft.com/azuremonitor/containerinsights/cidev/prometheus-collector/images@sha256:" + "b" * 64
    producer_scan = tmp_path / "producer"
    trivy = producer_scan / "trivy"
    trivy.mkdir(parents=True)
    (trivy / "metadata.json").write_text(json.dumps({
        "platform": "linux/amd64", "requestedRef": candidate,
    }))
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if command[:3] == ["docker", "ps", "--all"]:
            return SimpleNamespace(returncode=0, stdout="attached-container\n")
        return SimpleNamespace(returncode=0, stdout="")

    with patch("scan_qualys.subprocess.run", side_effect=fake_run), \
            patch("scan_qualys.scan", side_effect=ValueError("CoMET failed with exit code 255")):
        try:
            scan_qualys.run(baseline, producer_scan, tmp_path / "qualys")
        except ValueError as error:
            assert "exit code 255" in str(error)
        else:
            raise AssertionError("CoMET execution failure was accepted")

    container_cleanup = calls.index(["docker", "rm", "--force", "attached-container"])
    volume_cleanup = next(index for index, command in enumerate(calls)
                          if command[:3] == ["docker", "volume", "rm"])
    volume = calls[1][3]
    assert calls[container_cleanup - 1] == [
        "docker", "ps", "--all", "--quiet", "--filter", f"volume={volume}",
    ]
    assert container_cleanup < volume_cleanup


def test_linux_qualys_rejects_non_amd64_producer(tmp_path):
    baseline = ("mcr.microsoft.com/azuremonitor/containerinsights/ciprod/"
                "prometheus-collector/images@sha256:" + "a" * 64)
    candidate = ("mcr.microsoft.com/azuremonitor/containerinsights/cidev/"
                 "prometheus-collector/images@sha256:" + "b" * 64)
    producer = tmp_path / "producer" / "trivy"
    producer.mkdir(parents=True)
    (producer / "metadata.json").write_text(json.dumps({
        "platform": "linux/arm64", "requestedRef": candidate,
    }))
    with patch("scan_qualys.subprocess.run", side_effect=AssertionError(
            "CoMET invoked with non-amd64 evidence")) as docker, patch("scan_qualys.scan") as scan:
        try:
            scan_qualys.run(baseline, producer.parent, tmp_path / "qualys")
        except ValueError as error:
            assert "Linux/amd64" in str(error)
        else:
            raise AssertionError("Linux CoMET accepted arm64 producer evidence")
    docker.assert_not_called()
    scan.assert_not_called()


def test_windows_qualys_scanner_uses_process_isolation_without_capturing_output(tmp_path):
    token = "example-oidc-token"
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        if hasattr(kwargs.get("stdout"), "write"):
            kwargs["stdout"].write("private-scanner-output=" + token)
        if command[:3] == ["docker", "image", "inspect"]:
            return SimpleNamespace(returncode=0, stdout="windows/amd64")
        if command[:2] == ["docker", "run"]:
            return SimpleNamespace(returncode=1, stdout="token=" + token)
        return SimpleNamespace(returncode=0, stdout="")

    directory = tmp_path / "windows"
    with patch("scan_qualys.oidc_token", return_value=token), \
            patch("scan_qualys.subprocess.run", side_effect=fake_run), \
            patch("scan_qualys.report") as report:
        scan_qualys.scan("example@sha256:" + "d" * 64, directory, "scan-volume", windows=True)
    command, kwargs = next((command, kwargs) for command, kwargs in calls if command[:2] == ["docker", "run"])
    assert command[command.index("--isolation") + 1] == "process"
    assert "qualys_binaries_volume:C:\\qualys_binaries" in command
    assert "scan-volume:C:\\internal" in command
    assert "mcr.microsoft.com/tvm-containers/shavsa/comet:v1-windows-amd64" in command
    assert token not in command and kwargs["input"] == token + "\n"
    assert hasattr(kwargs["stdout"], "write") and kwargs["stderr"] is subprocess.STDOUT
    assert not (directory / "scan.log").exists()
    report.assert_called_once_with(directory)

    directory = tmp_path / "failed-windows"
    with patch("scan_qualys.oidc_token", return_value=token), \
            patch("scan_qualys.subprocess.run", side_effect=lambda command, **kwargs:
                  SimpleNamespace(returncode=254 if command[:2] == ["docker", "run"] else 0,
                                  stdout="windows/amd64")), \
            patch("scan_qualys.report") as report:
        try:
            scan_qualys.scan("example@sha256:" + "d" * 64, directory, "scan-volume", windows=True)
        except ValueError as error:
            assert "exit code 254" in str(error)
        else:
            raise AssertionError("Windows CoMET execution failure was accepted")
    report.assert_not_called()


def test_windows_qualys_compares_matching_image_children(tmp_path):
    repository = "mcr.microsoft.com/azuremonitor/containerinsights"
    baseline = repository + "/ciprod/prometheus-collector/images@sha256:" + "a" * 64
    manifest = "sha256:" + "f" * 64
    candidates = [
        {"os": "windows", "arch": "amd64", "osVersion": f"10.0.{build}.123",
         "ref": repository + "/cidev/prometheus-collector/images@sha256:" + digest * 64}
        for build, digest in (("17763", "b"), ("20348", "c"))
    ]
    calls = []
    owner = ""

    def fake_run(command, **kwargs):
        nonlocal owner
        calls.append(command)
        if "--label" in command:
            owner = command[command.index("--label") + 1].split("=", 1)[1]
        return SimpleNamespace(stdout=owner if command[:3] == ["docker", "volume", "inspect"] else "")

    def fake_scan(image, directory, volume, windows):
        assert windows and volume == owner
        directory.mkdir()
        release = "2019" if image == candidates[0]["ref"] else "2022"
        if image == baseline:
            release = directory.parent.name
        extra = "<VULN><QID>2</QID><FLAGS>v</FLAGS></VULN>" if image != baseline else ""
        absent = "" if image != baseline else "<Q>2</Q>"
        (directory / "result.xml").write_text(
            "<HOST><PARTIAL_REPORT_FLAG>false</PARTIAL_REPORT_FLAG><SCA_SCAN_ENABLED>true</SCA_SCAN_ENABLED>"
            f"<OS>Windows Server {release}</OS><VULNSIGS_VERSION>sig</VULNSIGS_VERSION>"
            "<AGENT_MANIFEST_VERSION>manifest</AGENT_MANIFEST_VERSION>"
            "<REPORT_GENERATED_DATE>now</REPORT_GENERATED_DATE><VULN><QID>1</QID><FLAGS>v</FLAGS></VULN>"
            f"{extra}<VULNS_NOT_FOUND>{absent}</VULNS_NOT_FOUND></HOST>", encoding="utf-8")
        (directory / "result.json").write_text("{}", encoding="utf-8")

    with patch("scan_qualys.resolve_tag", return_value=candidates) as resolve, \
            patch("scan_qualys.subprocess.run", side_effect=fake_run), \
            patch("scan_qualys.scan", side_effect=fake_scan) as scan:
        for release, candidate in zip(("2019", "2022"), candidates):
            directory = tmp_path / release
            directory.mkdir()
            result = scan_qualys.run_windows(baseline, manifest, release, directory)
            assert result["candidate"]["image"] == candidate["ref"]
            assert result["verdict"] == "FINDINGS"
            assert result["qids"] == [{"qid": "1", "status": "OPEN"}, {"qid": "2", "status": "NEW"}]
            assert result["scanner"] == scan_qualys.WINDOWS_SCANNER
            assert "architecturePolicy" not in result
            assert json.loads((directory / "comparison.json").read_text()) == result
        assert scan.call_count == 4
        assert all(call.args == ("collector", manifest) for call in resolve.call_args_list)
    assert sum(command[:4] == ["docker", "volume", "rm", "qualys_binaries_volume"] for command in calls) == 2


def test_windows_qualys_requires_immutable_manifest(tmp_path):
    digest = "sha256:" + "f" * 64
    with patch("scan_trivy.registry_json", return_value=({"manifests": []}, digest)) as registry:
        assert scan_trivy.resolve_tag("collector", digest) == []
        registry.assert_called_once_with("manifests", digest)
    with patch("scan_qualys.resolve_tag") as resolve:
        try:
            scan_qualys.run_windows("baseline", "mutable-tag", "2019", tmp_path)
        except ValueError as error:
            assert "digest" in str(error)
        else:
            raise AssertionError("A mutable Windows candidate tag was accepted")
        resolve.assert_not_called()


def test_windows_qualys_does_not_remove_existing_scanner_volume(tmp_path):
    candidate = {"os": "windows", "arch": "amd64", "osVersion": "10.0.17763.123",
                 "ref": "mcr.microsoft.com/azuremonitor/containerinsights/cidev/prometheus-collector/images@sha256:" + "b" * 64}
    baseline = "mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-collector/images@sha256:" + "a" * 64
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(stdout="qualys_binaries_volume\n" if command[:3] == ["docker", "volume", "ls"] else "")

    with patch("scan_qualys.resolve_tag", return_value=[candidate]), \
            patch("scan_qualys.subprocess.run", side_effect=fake_run):
        try:
            scan_qualys.run_windows(baseline, "sha256:" + "f" * 64, "2019", tmp_path)
        except ValueError as error:
            assert "already exists" in str(error)
        else:
            raise AssertionError("An existing scanner volume was reused")
    assert not any(command[:4] == ["docker", "volume", "rm", "qualys_binaries_volume"] for command in calls)
    assert any(command[:3] == ["docker", "volume", "rm"] for command in calls)


def test_windows_qualys_removes_containers_holding_scan_volume_after_failure(tmp_path, capsys):
    baseline = "mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-collector/images@sha256:" + "a" * 64
    candidate = {"os": "windows", "arch": "amd64", "osVersion": "10.0.20348.123",
                 "ref": "mcr.microsoft.com/azuremonitor/containerinsights/cidev/prometheus-collector/images@sha256:" + "b" * 64}
    calls = []
    owner = ""
    attached = set()

    def fake_run(command, **kwargs):
        nonlocal owner
        calls.append(command)
        if "--label" in command:
            owner = command[command.index("--label") + 1].split("=", 1)[1]
        if command[:3] == ["docker", "volume", "inspect"]:
            return SimpleNamespace(stdout=owner)
        if command[:3] == ["docker", "ps", "--all"]:
            assert command[-1] == f"volume={owner}"
            return SimpleNamespace(stdout="\n".join(sorted(attached)))
        if command[:3] == ["docker", "rm", "--force"]:
            if fail_removal and command[3] == "failed-one":
                raise subprocess.CalledProcessError(1, command)
            attached.remove(command[3])
        if command[:3] == ["docker", "volume", "rm"] and attached:
            raise subprocess.CalledProcessError(1, command)
        return SimpleNamespace(stdout="")

    for fail_removal in (False, True):
        calls.clear()
        attached.update(("failed-one", "failed-two"))
        with patch("scan_qualys.resolve_tag", return_value=[candidate]), \
                patch("scan_qualys.subprocess.run", side_effect=fake_run), \
                patch("scan_qualys.scan", side_effect=ValueError("Qualys scan failed with exit code(s): 125")):
            try:
                scan_qualys.run_windows(baseline, "sha256:" + "f" * 64, "2022", tmp_path)
            except ValueError as error:
                assert "Qualys scan failed" in str(error) and "125" in str(error)
            else:
                raise AssertionError("CoMET execution failure was accepted")

        assert attached == ({"failed-one"} if fail_removal else set())
        first_volume_cleanup = next(i for i, command in enumerate(calls) if command[:3] == ["docker", "volume", "rm"])
        assert all(calls.index(["docker", "rm", "--force", name]) < first_volume_cleanup
                   for name in ("failed-one", "failed-two"))
        assert len([command for command in calls if command[:3] == ["docker", "volume", "rm"]]) == 2
        if fail_removal:
            assert "cleanup" in capsys.readouterr().err.lower()


def test_windows_cleanup_failure_inside_caller_exception_is_not_accepted(tmp_path):
    baseline = "mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-collector/images@sha256:" + "a" * 64
    candidate = {"os": "windows", "arch": "amd64", "osVersion": "10.0.20348.123",
                 "ref": "mcr.microsoft.com/azuremonitor/containerinsights/cidev/prometheus-collector/images@sha256:" + "b" * 64}
    owner = ""

    def fake_run(command, **kwargs):
        nonlocal owner
        if "--label" in command:
            owner = command[command.index("--label") + 1].split("=", 1)[1]
        if command[:4] == ["docker", "volume", "rm", "qualys_binaries_volume"]:
            raise subprocess.CalledProcessError(1, command)
        return SimpleNamespace(stdout=owner if command[:3] == ["docker", "volume", "inspect"] else "")

    result = {name: {"report": {"OS": "Windows Server 2022"}} for name in ("baseline", "candidate")}
    with patch("scan_qualys.resolve_tag", return_value=[candidate]), \
            patch("scan_qualys.subprocess.run", side_effect=fake_run), \
            patch("scan_qualys.scan"), patch("scan_qualys.compare", return_value=result):
        try:
            raise RuntimeError("unrelated caller error")
        except RuntimeError:
            try:
                scan_qualys.run_windows(baseline, "sha256:" + "f" * 64, "2022", tmp_path)
            except ExceptionGroup as error:
                assert "cleanup failed" in str(error)
            else:
                raise AssertionError("Cleanup failure was accepted")


def test_windows_qualys_cli_reports_findings_and_blocks_errors(tmp_path):
    for verdict, expected in (("FINDINGS", 0), ("BLOCKED", 2)):
        output = tmp_path / verdict
        args = ["scan_qualys.py", "--baseline-image", "baseline", "--windows-manifest-digest", "sha256:" + "f" * 64,
                "--windows-release", "2019", "--output", str(output)]
        result = {"verdict": verdict, "scope": "Windows Server 2019/amd64", "notCovered": [],
                  "qids": [{"qid": "1", "status": "OPEN"}]}
        with patch("sys.argv", args), patch("scan_qualys.run_windows", return_value=result), \
                redirect_stdout(StringIO()) as text:
            assert scan_qualys.main() == expected
        assert '"qid": "1"' in text.getvalue()
        assert output.is_dir()

    args[-1] = str(tmp_path / "error")
    with patch("sys.argv", args), patch("scan_qualys.run_windows", side_effect=ValueError("scanner failed")):
        try:
            scan_qualys.main()
        except ValueError as error:
            assert str(error) == "scanner failed"
        else:
            raise AssertionError("Windows scanner error was masked")


def test_comparison_logging_uses_public_fields(tmp_path):
    result = {
        "verdict": "FINDINGS", "scope": "test", "findingPolicy": "test",
        "baseline": {"requestedRef": "baseline"},
        "candidate": {"requestedRef": "candidate"},
        "baselineFindings": [{"status": "OPEN", "finding": {"path": "opt/example",
                                                            "package": "example-package",
                                                            "accessToken": "not-published"},
                              "candidateFinding": None}],
        "newFindings": [],
    }
    output = StringIO()
    with redirect_stdout(output):
        assert print_comparison(result, tmp_path) == 0
    assert '"path": "opt/example"' in output.getvalue()
    assert '"package": "example-package"' in output.getvalue()
    assert "accessToken" not in output.getvalue()
    assert "not-published" not in output.getvalue()


def test_candidate_workflow_rendering():
    testkube = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "testkube"
    render = runpy.run_path(str(testkube.parent / "scenarios" / "run-scenario.py"))["render_workflow"]
    source = (testkube / "config-processing-test-crs" /
              "testkube-config-test-default-targets-on-crs.yaml").read_text(encoding="utf-8")
    sha = "a" * 40
    image = "mcr.example/runner@sha256:" + "b" * 64
    result = render(source, "configprocessingcommon", sha, image, "selected", {"EXPECTED_CLUSTER": "cluster"})
    spec = result["spec"]
    step = spec["steps"][0]
    assert spec["content"]["git"]["revision"] == sha
    assert step["container"]["image"] == image
    assert {"name": "EXPECTED_CLUSTER", "value": "cluster"} in step["container"]["env"]
    assert {"name": "GOTOOLCHAIN", "value": "local"} in step["container"]["env"]
    assert {"name": "GOMODCACHE", "value": "/ama-e2e-gocache/mod"} in step["container"]["env"]
    assert {"name": "ama-e2e-gocache", "mountPath": "/ama-e2e-gocache"} in step["container"]["volumeMounts"]
    assert spec["pod"]["volumes"] == [{"name": "ama-e2e-gocache", "hostPath": {
        "path": "/var/lib/ama-e2e-gocache", "type": "DirectoryOrCreate"}}]
    assert 'GOTOOLCHAIN="$(go env GOVERSION)"' not in step["shell"]
    assert "selected" in step["shell"] and "--junit-report=/data/reports/junit.xml" in step["shell"]
    assert "--fail-fast" not in step["shell"]
    assert spec["steps"][-1]["condition"] == "always" and "artifacts" in spec["steps"][-1]
    query_source = (testkube / "testkube-test-crs.yaml").read_text(encoding="utf-8")
    query = render(query_source, "querymetrics", sha, image, "managed-acns", {"EXPECTED_CLUSTER": "cluster"})
    assert "--fail-fast" in query["spec"]["steps"][0]["shell"]
    query_env = query["spec"]["steps"][0]["container"]["env"]
    for name, field in (("SCENARIO_POD_NAME", "metadata.name"), ("SCENARIO_POD_NAMESPACE", "metadata.namespace"),
                        ("SCENARIO_POD_UID", "metadata.uid")):
        assert {"name": name, "valueFrom": {"fieldRef": {"fieldPath": field}}} in query_env
    assert {"name": "SCENARIO_PROBE_IMAGE", "value": image} in query_env
    try:
        render(source, "missing-workflow", sha, image)
    except ValueError:
        pass
    else:
        raise AssertionError("A missing TestWorkflow was accepted")


def test_settings_shard_excludes_only_variants_run_elsewhere():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    module = runpy.run_path(str(script))
    variants, _ = module["catalog"](script.parent / "settings")
    matrix = json.loads((script.parent / "matrix.json").read_text())
    rows = {row["id"]: row for row in matrix["scenarios"]}
    module["validate_matrix"](matrix, variants)
    default = module["scenario_settings"](rows["default"], variants)
    assert set(rows["default"]["excludeSettingsVariants"]).isdisjoint(default)
    assert set(rows["default"]["excludeSettingsVariants"]) <= set(rows["acns"]["settingsVariants"])
    rows["acns"]["settingsVariants"] = []
    try:
        module["validate_matrix"](matrix, variants)
    except ValueError as failure:
        assert "runs in no other scenario" in str(failure)
    else:
        raise AssertionError("A sharded settings variant was dropped from every scenario")


def test_mip_false_settings_selects_configprocessing_workflow():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    select = runpy.run_path(str(script))["settings_workflow"]
    template = "testkube-config-test-mip-false-crs.yaml"
    assert select({"id": "mip-false", "workflow": template}) == (template, "configprocessingmipfalse")


def test_controlplane_istio_fixture_is_scoped_and_restored(tmp_path):
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    slot = runpy.run_path(str(script))["settings_slot"]
    token = "mcp-metrics-ama-metrics-token"
    mount = "/var/run/secrets/ama-metrics"
    endpoint = "MESH_MEMBER_METRICS_FQDN"
    initial = {
        "ama-metrics": {
            "metadata": {"name": "ama-metrics", "resourceVersion": "1"},
            "spec": {"template": {"spec": {
                "volumes": [{"name": token, "secret": {"secretName": "existing"}}],
                "containers": [{"name": "prometheus-collector",
                                "env": [{"name": endpoint, "value": "https://existing.invalid"}],
                                "volumeMounts": [{"name": token, "mountPath": mount}]}],
            }}},
        },
        "ama-metrics-operator-targets": {
            "metadata": {"name": "ama-metrics-operator-targets", "resourceVersion": "1"},
            "spec": {"template": {"spec": {
                "volumes": [],
                "containers": [{"name": "targetallocator", "volumeMounts": []},
                               {"name": "config-reader", "env": [], "volumeMounts": []}],
            }}},
        },
    }
    variant = {"id": "controlplane-istio", "configmaps": [], "customResources": [],
               "ginkgoLabels": ["config-processing-controlplane-istio-enabled"]}
    lifecycle = {"resetConfigMaps": [], "settingsConfigMap": "settings", "namespace": "kube-system"}

    for mode in ("success", "workflow-fails", "setup-fails", "unsettled", "external-change"):
        deployments = copy.deepcopy(initial)
        calls = []
        failed_setup = False

        def kube(*args, **kwargs):
            nonlocal failed_setup
            calls.append(args)
            if args[:2] == ("get", "deployment"):
                return copy.deepcopy(deployments[args[2]])
            if args[:3] == ("replace", "-f", "-"):
                document = json.loads(kwargs["data"])
                name = document["metadata"]["name"]
                if mode == "setup-fails" and name == "ama-metrics" and not failed_setup:
                    failed_setup = True
                    raise RuntimeError("simulated deployment update failure")
                deployments[name] = document
                return ""
            if args[:2] == ("rollout", "status"):
                return ""
            raise AssertionError(f"Unexpected Kubernetes operation: {args}")

        host = SimpleNamespace(
            args=SimpleNamespace(run_id="123e4567-e89b-12d3-a456-426614174000", evidence=tmp_path),
            scenario={"clusterFeatures": [], "platforms": ["linux", "windows"]},
            commands=SimpleNamespace(deadline=None), kube=kube,
        )

        def run_suite(*args, **kwargs):
            rs = deployments["ama-metrics"]["spec"]["template"]["spec"]
            ta = deployments["ama-metrics-operator-targets"]["spec"]["template"]["spec"]
            assert all(any(v["name"] == token and "projected" in v for v in spec["volumes"]) for spec in (rs, ta))
            for spec, names in ((rs, ("prometheus-collector",)), (ta, ("targetallocator", "config-reader"))):
                for container in spec["containers"]:
                    if container["name"] in names:
                        assert any(v["mountPath"] == mount and v["name"] == token for v in container["volumeMounts"])
                    if container["name"] in ("prometheus-collector", "config-reader"):
                        assert any(v["name"] == endpoint and v["value"] == "https://fake-istiod.example.com"
                                   for v in container["env"])
            rs["containers"][0]["env"].append({"name": "UNRELATED", "value": "keep"})
            if mode == "unsettled":
                host.workflow_unsettled = True
                raise RuntimeError("simulated unsettled workflow")
            if mode == "workflow-fails":
                raise RuntimeError("simulated workflow failure")
            if mode == "external-change":
                next(v for v in rs["containers"][0]["env"] if v["name"] == endpoint)["value"] = \
                    "https://controller-updated.invalid"
            return {"status": "passed"}

        overrides = {"save": lambda *_: None, "settings_workflow": lambda _: ("file", "workflow"),
                     "label_filter": lambda *_: "selected", "snapshot": lambda *_: {},
                     "restore": lambda *_: None, "restart_collectors": lambda *_: None, "run_suite": run_suite}
        with patch.dict(slot.__globals__, overrides):
            try:
                slot(host, variant, lifecycle)
            except RuntimeError as error:
                assert mode != "success", str(error)
                expected = {
                    "workflow-fails": "simulated workflow failure",
                    "setup-fails": "simulated deployment update failure",
                    "unsettled": "execution not confirmed stopped",
                    "external-change": "changed unexpectedly",
                }
                assert expected[mode] in str(error)
            else:
                assert mode == "success"
        if mode in ("unsettled", "external-change"):
            assert host.cleanup_failed is True
            assert deployments["ama-metrics"] != initial["ama-metrics"]
        else:
            if mode != "setup-fails":
                env = deployments["ama-metrics"]["spec"]["template"]["spec"]["containers"][0]["env"]
                assert env.pop() == {"name": "UNRELATED", "value": "keep"}
            assert deployments == initial
            assert host.cleanup_failed is False
            assert any(call[:2] == ("rollout", "status") for call in calls)


def test_health_monitor_target_marker_preserves_reference_rules_and_ingestion():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    mark = runpy.run_path(str(script))["mark_health_monitors"]
    source = script.parent.parent / "test-cluster-yamls" / "customresources" / "prometheus-reference-app.yaml"
    monitors = list(yaml.safe_load_all(source.read_text(encoding="utf-8")))
    expected = copy.deepcopy(monitors)
    marker = "123E4567-E89B-12D3-A456-426614174000"
    canonical = "123e4567-e89b-12d3-a456-426614174000"
    kinds = set()
    for monitor in expected:
        kind = monitor["kind"]
        kinds.add(kind)
        field = "endpoints" if kind == "ServiceMonitor" else "podMetricsEndpoints"
        for endpoint in monitor["spec"][field]:
            rules = endpoint["metricRelabelings"]
            keep = [rule for rule in rules if rule.get("action") == "keep"
                    and rule.get("sourceLabels") == ["__name__"] and rule.get("regex") == "up"]
            assert len(keep) == 1
            keep[0]["regex"] = "up|myapp_temperature"
            rules.append({"action": "replace", "targetLabel": "scenario_run", "replacement": marker})
            if kind == "ServiceMonitor":
                endpoint.setdefault("relabelings", []).append({
                    "action": "replace", "targetLabel": "scenario_run", "replacement": canonical,
                })
    assert kinds == {"PodMonitor", "ServiceMonitor"}
    assert mark(monitors, marker) is monitors
    assert monitors == expected, "Reference target relabel or ingestion rules changed"

    invalid = list(yaml.safe_load_all(source.read_text(encoding="utf-8")))
    before = copy.deepcopy(invalid)
    try:
        mark(invalid, "not-a-uuid")
    except ValueError:
        pass
    else:
        raise AssertionError("An invalid run UUID was accepted")
    assert invalid == before


def test_reference_app_starts_python_before_go():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    apply = runpy.run_path(str(script))["apply_reference_app"]
    calls = []
    apply(SimpleNamespace(kube=lambda *args, **kwargs: calls.append((args, kwargs))))
    assert len(calls) == 2 and calls[0][0] == ("apply", "-f", "-")
    assert calls[1][0] == ("rollout", "status", "deployment/prometheus-reference-app", "--timeout=10m")

    documents = list(yaml.safe_load_all(calls[0][1]["data"]))
    source = script.parents[3] / "internal" / "referenceapp" / "prometheus-reference-app.yaml"
    expected = list(yaml.safe_load_all(source.read_text(encoding="utf-8")))
    pod = expected[0]["spec"]["template"]["spec"]
    python = next(container for container in pod["containers"]
                  if container["name"] == "prometheus-reference-app-python")
    pod["containers"].remove(python)
    python["restartPolicy"] = "Always"
    python["startupProbe"] = {
        "tcpSocket": {"port": python["ports"][0]["containerPort"]},
        "periodSeconds": 1,
        "failureThreshold": 60,
    }
    pod.setdefault("initContainers", []).append(python)
    assert documents == expected


def test_windows_reference_app_does_not_run_performance_load():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    apply = runpy.run_path(str(script))["apply_reference_app"]
    calls = []
    apply(SimpleNamespace(kube=lambda *args, **kwargs: calls.append((args, kwargs))), windows=True)
    assert len(calls) == 2 and calls[0][0] == ("apply", "-f", "-")
    assert calls[1][0] == ("rollout", "status", "deployment/win-prometheus-reference-app", "--timeout=10m")
    documents = list(yaml.safe_load_all(calls[0][1]["data"]))
    source = script.parents[3] / "internal" / "referenceapp" / "win-prometheus-reference-app.yaml"
    expected = list(yaml.safe_load_all(source.read_text(encoding="utf-8")))
    env = expected[0]["spec"]["template"]["spec"]["containers"][0]["env"]
    next(variable for variable in env if variable["name"] == "RUN_PERF_TEST")["value"] = "false"
    assert documents == expected


def test_retina_health_checks_run_only_on_retina_scenario():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    label_filter = runpy.run_path(str(script))["label_filter"]
    matrix = json.loads((script.parent / "matrix.json").read_text(encoding="utf-8"))
    for scenario in matrix["scenarios"]:
        denied = label_filter(scenario)
        assert ("retina" not in denied) == (scenario["id"] == "acns")


def test_restart_collectors_waits_for_allocator():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    restart = runpy.run_path(str(script))["restart_collectors"]
    calls = []
    probes = []
    allocator = "deployment/ama-metrics-operator-targets"
    commands = SimpleNamespace(deadline=None)
    inventories = [0]

    def pod(name, running=True):
        return {"metadata": {"name": name, "uid": name},
                "status": {"containerStatuses": [{
                    "name": "prometheus-collector", "containerID": name, "ready": running,
                    "state": {"running": {}} if running else {"terminated": {}},
                }]}}

    def kube(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("rollout", "restart") and args[2] != allocator:
            assert probes == [allocator]
        if args[:2] == ("get", "pods"):
            inventories[0] += 1
            second = "collector-b" if inventories[0] <= 3 else "collector-c"
            return {"items": [pod("collector-a"), pod(second, running=inventories[0] != 3),
                              {"metadata": {"name": "old-collector", "deletionTimestamp": "now"}}]}
        if args[0] == "exec":
            assert calls[:2] == [
                ("rollout", "restart", allocator, "-n", "kube-system"),
                ("rollout", "status", allocator, "-n", "kube-system", "--timeout=15m"),
            ]
            assert commands.deadline is not None
            probes.append(args[1])
            if args[1] == allocator:
                assert ":8080/metrics" in args[-1] and "/health-ta" not in args[-1]
                assert "inotifyoutput" in args[-1]
                assert "/scrape_configs" in args[-1]
            else:
                assert any(call[:3] == ("rollout", "status", "deployment/ama-metrics")
                           for call in calls)
                assert "/scrape_configs" in args[-1]
                assert "/etc/operator-targets/client/certs/client.crt" in args[-1]
                if args[1] == "collector-b" and probes.count("collector-b") == 1:
                    raise RuntimeError("Collector has stale credentials")

    with patch("time.sleep"):
        restart(SimpleNamespace(kube=kube, commands=commands, scenario={"platforms": ["linux", "windows"]}))
    assert commands.deadline is None
    assert "collector-c" in probes
    assert {call[2] for call in calls if call[:2] == ("rollout", "restart")} == {
        allocator, "deployment/ama-metrics", "daemonset/ama-metrics-node",
        "daemonset/ama-metrics-win-node",
    }


def test_restart_collectors_aborts_if_allocator_unavailable():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    restart = runpy.run_path(str(script))["restart_collectors"]
    for mode, outer_deadline in (("unavailable", 1000), ("budget-exhausted", 1000),
                                 ("command-timeout", 1000),
                                 ("late-allocator", 1000),
                                 ("late-collector", 1000), ("no-collectors", 1000),
                                 ("unavailable", 7)):
        calls = []
        clock = [0]
        commands = SimpleNamespace(deadline=outer_deadline)

        def kube(*args, **kwargs):
            calls.append(args)
            if args[0] == "exec":
                assert commands.deadline == min(300, outer_deadline)
                if (mode == "late-allocator" and args[1].startswith("deployment/")) or (
                        mode == "late-collector" and args[1] == "collector"):
                    clock[0] = 301
                elif mode == "unavailable":
                    raise RuntimeError("Allocator not ready")
                elif mode in ("budget-exhausted", "command-timeout"):
                    if clock[0]:
                        raise RuntimeError("Execution time budget exhausted; only cleanup may continue"
                                           if mode == "budget-exhausted" else "Command timed out: kubectl exec")
                    raise RuntimeError("certificate verification failed")
            if args[:2] == ("get", "pods"):
                return {"items": [] if mode == "no-collectors" else [
                    {"metadata": {"name": "collector", "uid": "collector"},
                     "status": {"containerStatuses": [{
                         "name": "prometheus-collector", "containerID": "collector",
                         "ready": True, "state": {"running": {}},
                     }]}}
                ]}

        with patch("time.sleep", side_effect=lambda _: clock.__setitem__(0, 301)), \
                patch("time.monotonic", side_effect=lambda: clock[0]):
            try:
                restart(SimpleNamespace(kube=kube, commands=commands, scenario={"platforms": ["linux"]}))
            except RuntimeError as error:
                assert "allocator" in str(error).lower()
                if mode in ("budget-exhausted", "command-timeout"):
                    assert "certificate verification failed" in str(error)
            else:
                raise AssertionError("An unavailable or late allocator was accepted")
        assert commands.deadline == outer_deadline
        collectors_restarted = any(call[:2] == ("rollout", "restart") and
                                   call[2] != "deployment/ama-metrics-operator-targets" for call in calls)
        assert collectors_restarted == (mode in ("late-collector", "no-collectors"))


def test_retained_ampls_fixture_is_not_reinitialized():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    initialize = runpy.run_path(str(script))["initialize_ampls"]
    outputs = {key: "/" + key for key in ("clusterId", "dceId", "dcrId", "ruleAssociationId",
                                          "configurationAssociationId")}
    for reused, enabled, expected in ((True, False, 0), (True, True, 0), (False, False, 3),
                                      (False, True, 4)):
        calls = []
        update = lambda _host, resource, _version, path, desired: calls.append((resource, path, desired))
        with patch.dict(initialize.__globals__, {"update_resource": update}):
            initialize(SimpleNamespace(reused=reused, az=lambda *args: calls.append(args)), outputs, enabled)
        assert len(calls) == expected
        assert (enabled and not reused) == any(
            call == (outputs["clusterId"], "azureMonitorProfile.metrics.enabled", False) for call in calls)


def test_ingestion_uses_network_probe_job_when_present():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    verify = runpy.run_path(str(script))["verify_ingestion"]
    for has_probe in (True, False):
        requests = []

        def kube(*args, **kwargs):
            requests.append(args)
            if has_probe and 'job="scenario-network-probe-owned"' in str(args) and len(requests) == 1:
                return {"status": "success", "data": {"resultType": "vector", "result": []}}
            return {"status": "success", "data": {"resultType": "vector",
                    "result": [{"value": [100, "100"]}]}}

        host = SimpleNamespace(
            commands=SimpleNamespace(run=lambda *args, **kwargs: "token", deadline=None),
            args=SimpleNamespace(run_id="123e4567-e89b-12d3-a456-426614174000", evidence=Path("unused")),
            kube=kube, created_network_probe_monitor=has_probe, network_probe_name="scenario-network-probe-owned",
        )
        with patch.dict(verify.__globals__, {"save": lambda *_: None}), \
                patch("time.time", return_value=200), patch("time.sleep"), redirect_stdout(StringIO()):
            result = verify(host, {"queryEndpoint": "https://example.test"}, 90)
        assert ('job="scenario-network-probe-owned"' in result["query"]) == has_probe
        assert len(requests) == (2 if has_probe else 1)
        assert "query=" + result["query"] in requests[0]


def test_reused_ampls_runs_private_and_me_proofs():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    execute = runpy.run_path(str(script))["execute"]
    actions = []

    class FakeHost:
        def __init__(self, args, scenario, commands):
            self.args, self.scenario, self.commands = args, scenario, commands
            self.receipt, self.kubeconfig = {"resourceGroup": "group"}, Path("unused")
            self.reused, self.cleanup_failed = True, False

        def provision(self, *_):
            return {"clusterName": "cluster"}

        def assert_owned(self):
            pass

        def protect_private_host(self):
            pass

        def retain(self):
            return {"retained": True}

        def az(self, *_args, **_kwargs):
            return {"kubernetesVersion": "1.30.0", "azureMonitorProfile": {"metrics": {"enabled": False}}}

        def kube(self, *args, **_kwargs):
            actions.append(args)
            if args[:2] == ("get", "secret/aad-msi-auth-token"):
                return "secret/aad-msi-auth-token"
            return {"items": []} if _kwargs.get("json_output") else ""

    args = SimpleNamespace(evidence=Path("unused"), run_id="123e4567-e89b-12d3-a456-426614174000",
                           max_run_seconds=300)
    lifecycle = {"resetConfigMaps": [], "settingsConfigMap": "settings", "namespace": "kube-system"}
    commands = SimpleNamespace(deadline=None, run=lambda *_args, **_kwargs: None)
    noop = lambda *_args, **_kwargs: None
    for features, managed_enabled in (
            (["ampls"], False), (["ampls", "http-proxy", "private-api"], False),
            (["http-proxy", "private-api"], False), (["http-proxy", "private-api", "custom-ca"], False),
            (["http-proxy", "private-api"], True)):
        proof = Mock(return_value={"status": "verified"})
        me = Mock(return_value={"status": "PASS", "collectors": [{"pod": "old-collector"}]})
        proxy = Mock(return_value={"status": "PASS"})
        ingestion = Mock(return_value={"status": "fresh"})
        clock = [100]
        restore = Mock()
        verify_ksm = Mock()
        def verify_disablement(_host, _cluster, predicate, _description):
            assert not predicate({})
            assert not predicate({"azureMonitorProfile": {"metrics": {"enabled": True}}})
            assert predicate({"azureMonitorProfile": {"metrics": {"enabled": False}}})

        wait_for_aks = Mock(side_effect=verify_disablement)
        scenario = {"id": "test", "clusterFeatures": features, "platforms": ["linux"], "settingsVariants": []}
        overrides = {name: noop for name in (
            "save", "acquire_workflow_hold", "release_workflow_hold", "configure_ampls_cluster_proxy",
            "verify_secret_watch_version", "cleanup_reference_apps", "apply_reference_app",
            "restart_collectors", "network_probe_monitor")}
        overrides.update({
            "Host": FakeHost, "resolve_build_images": lambda *_: [], "scenario_settings": lambda *_: [],
            "label_filter": lambda *_: "",
            "preflight": lambda *_: {"existing": True, "expectedPools": [], "kubernetesVersion": "1.30.0"},
            "image_mapping": lambda *_: ([], {}), "prepare_testkube": lambda *_: (None, None, None),
            "deployment_env": lambda *_args, **_kwargs: {}, "verify_private_api": lambda *_: None,
            "bootstrap_testkube": lambda *_args, **_kwargs: {
                "agentPoolProfiles": [], "azureMonitorProfile": {"metrics": {"enabled": managed_enabled}}},
            "verify_pool_inventory": lambda *_: [], "snapshot": lambda *_: {},
            "wait_for_aks": wait_for_aks,
            "render_chart": lambda *_args, **_kwargs: Path("chart"), "enable_otlp_settings": lambda *_: "",
            "audit_images": lambda *_: [], "verify_ampls": proof, "verify_me_configuration": me,
            "verify_proxy": proxy, "restore": restore, "verify_ksm_settings": verify_ksm,
            "mark_health_monitors": lambda monitors, *_: monitors,
            "run_suite": lambda *_: (clock.__setitem__(0, 200) or {"status": "passed"}),
            "network_probe_monitor": lambda *_: clock.__setitem__(0, 300),
            "verify_ingestion": ingestion,
            "verify_ca_recovery": noop,
        })
        with patch.dict(execute.__globals__, overrides), \
                patch.dict(os.environ, {"BUILD_SOURCEVERSION": "a" * 40, "BUILD_BUILDID": "123"}), \
                patch("time.time", side_effect=lambda: clock[0]), \
                redirect_stdout(StringIO()):
            result = execute(args, scenario, {}, lifecycle, {"containerRoles": {}}, ["containerstatus"], commands)
        assert result["status"] == "PASS"
        verify_ksm.assert_called_once_with(restore.call_args.args[0], None)
        assert wait_for_aks.call_count == int(managed_enabled)
        if "ampls" in features:
            proof.assert_called_once()
            assert result["ampls"] == proof.return_value
        if "ampls" in features and "http-proxy" in features:
            assert me.call_count == 2 and me.call_args.args[2] > 0
            assert proxy.call_args.kwargs["ampls_proof"] == proof.return_value
            assert any(call[:2] == ("wait", "--for=delete") for call in actions)
            assert restore.call_args.kwargs == {
                "preserve_settings": True, "settings_identity": ("ConfigMap", "settings", "kube-system")}
        elif "http-proxy" in features:
            assert proxy.call_args.args[2] == (200 if "custom-ca" in features else 100)
            assert ingestion.call_args.args[2] == 200


def test_network_probe_monitor_cleans_only_legacy_and_run_owned_resources():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    module = runpy.run_path(str(script))
    run_id = "133337-ampls-proxy-1-1"

    class FakeHost:
        def __init__(self, *existing):
            self.args = SimpleNamespace(run_id=run_id)
            self.scenario = {"platforms": [], "clusterFeatures": ["ampls"]}
            self.network_probe_name = "scenario-network-probe-" + hashlib.sha256(
                run_id.encode("utf-8")).hexdigest()[:16]
            self.created_network_probe_monitor = False
            self.existing = set(existing)
            self.monitor = None
            self.calls = []

        def assert_owned(self):
            pass

        def kube(self, *args, data=None, **kwargs):
            self.calls.append((args, data))
            if args[0] == "get":
                if "--ignore-not-found" in args:
                    name = args[2]
                    if name not in self.existing:
                        return ""
                    if args[-1] == "name":
                        return f"servicemonitor.azmonitoring.coreos.com/{name}"
                    return json.dumps(self.monitor)
                return copy.deepcopy(self.monitor)
            if args[0] in {"create", "apply"}:
                self.monitor = yaml.safe_load(data)
                self.monitor["metadata"].update(uid="own-uid", resourceVersion="1")
                self.existing.add(self.network_probe_name)
                return copy.deepcopy(self.monitor) if kwargs.get("json_output") else ""
            if args[0] == "delete" and "servicemonitors.azmonitoring.coreos.com" in args:
                self.existing.discard(args[2])
            return ""

    legacy = FakeHost("scenario-network-probe", "unrelated-monitor")
    module["network_probe_monitor"](legacy, run_id)
    assert legacy.network_probe_name in legacy.existing
    module["cleanup_reference_apps"](legacy)
    assert legacy.existing == {"unrelated-monitor"}
    legacy_deletes = [args for args, _ in legacy.calls
                      if args[:2] == ("delete", "servicemonitors.azmonitoring.coreos.com")]
    assert {args[2] for args in legacy_deletes} == {"scenario-network-probe", legacy.network_probe_name}

    occupied = FakeHost("scenario-network-probe-" + hashlib.sha256(
        run_id.encode("utf-8")).hexdigest()[:16])
    try:
        module["network_probe_monitor"](occupied, run_id)
    except RuntimeError as error:
        assert "refusing to overwrite" in str(error)
    else:
        raise AssertionError("An existing run-specific monitor was overwritten")
    module["cleanup_reference_apps"](occupied)
    assert not any(args[:2] == ("delete", "servicemonitors.azmonitoring.coreos.com")
                   and args[2] == occupied.network_probe_name
                   for args, _ in occupied.calls)

    owned = FakeHost()
    module["network_probe_monitor"](owned, run_id)
    assert owned.monitor["metadata"]["name"] == owned.network_probe_name
    assert {"action": "replace", "targetLabel": "job", "replacement": owned.network_probe_name} in \
        owned.monitor["spec"]["endpoints"][0].get("relabelings", []), "New probe lacks its own target job"
    assert {"action": "replace", "targetLabel": "scenario_run", "replacement": run_id} in \
        owned.monitor["spec"]["endpoints"][0]["metricRelabelings"]
    assert owned.created_network_probe_monitor
    module["cleanup_reference_apps"](owned)
    monitor_deletes = [args for args, _ in owned.calls
                       if args[:2] == ("delete", "servicemonitors.azmonitoring.coreos.com")
                       and args[2] == owned.network_probe_name]
    assert len(monitor_deletes) == 1 and monitor_deletes[0][2] == owned.network_probe_name
    assert not owned.created_network_probe_monitor


def test_run_scoped_namespaces_preserve_unowned_fixtures(tmp_path):
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    module = runpy.run_path(str(script))
    fixture = tmp_path / "scoped-fixture.yaml"
    fixture.write_text("""\
apiVersion: v1
kind: ConfigMap
metadata: {name: settings, namespace: kube-system}
data:
  namespaces: "^ama-settings-included$ ama-settings-auth"
  target: ama-settings-auth-target
---
apiVersion: v1
kind: Namespace
metadata: {name: ama-settings-included}
---
apiVersion: v1
kind: Namespace
metadata: {name: ama-settings-auth}
---
apiVersion: v1
kind: Pod
metadata: {name: fixture, namespace: ama-settings-included}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: {name: ama-settings-runner, namespace: default}
rules: []
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata: {name: ama-settings-runner, namespace: default}
subjects: []
roleRef: {apiGroup: rbac.authorization.k8s.io, kind: Role, name: ama-settings-runner}
""")
    lifecycle = {"resetConfigMaps": ["settings"], "settingsConfigMap": "settings", "namespace": "kube-system"}
    variant = {"id": "isolation", "configmaps": [fixture], "customResources": [],
               "ginkgoLabels": []}
    legacy = ("Namespace", "ama-settings-included", "default")
    legacy_role = ("Role", "ama-settings-runner", "default")
    resources = {legacy: {"apiVersion": "v1", "kind": "Namespace",
                          "metadata": {"name": legacy[1], "uid": "unrelated"}},
                 legacy_role: {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role",
                               "metadata": {"name": legacy_role[1], "namespace": "default", "uid": "unrelated"}}}

    class FakeHost:
        def __init__(self, run_id):
            self.args = SimpleNamespace(run_id=run_id, evidence=Path("unused-evidence"))
            self.scenario = {"ginkgoLabels": [], "clusterFeatures": [], "platforms": ["linux"]}
            self.commands = SimpleNamespace(deadline=None)

        def kube(self, *args, data=None, json_output=False, **kwargs):
            if args[0] == "get":
                kind, name = args[1:3]
                namespace = args[args.index("-n") + 1] if "-n" in args else "default"
                resource = resources.get((kind, name, namespace))
                return copy.deepcopy(resource) if json_output else json.dumps(resource) if resource else ""
            if args[0] == "apply":
                for document in yaml.safe_load_all(data):
                    metadata = document["metadata"]
                    resources[(document["kind"], metadata["name"], metadata.get("namespace", "default"))] = document
                return ""
            if args[0] == "delete":
                kind, name = args[1:3]
                kind = {"configmap": "ConfigMap"}.get(kind, kind)
                namespace = args[args.index("-n") + 1]
                resources.pop((kind, name, namespace), None)
                return ""
            raise AssertionError(f"Unexpected fixture operation: {args}")

    slot = module["settings_slot"]
    observed = []

    def run_suite(host, *_args, **_kwargs):
        suffix = host.args.run_id.replace("-", "")
        included = "ama-settings-included-" + suffix
        auth = "ama-settings-auth-" + suffix
        role = "ama-settings-runner-" + suffix
        assert ("Pod", "fixture", included) in resources
        assert ("Role", role, "default") in resources
        assert resources[("RoleBinding", role, "default")]["roleRef"]["name"] == role
        assert resources[("ConfigMap", "settings", "kube-system")]["data"] == {
            "namespaces": f"^{included}$ {auth}", "target": "ama-settings-auth-target"}
        observed.append(included)
        return {"status": "passed"}

    overrides = {"save": lambda *_: None, "settings_workflow": lambda _: ("file", "workflow"),
                 "label_filter": lambda *_: "selected", "restart_collectors": lambda *_: None,
                 "run_suite": run_suite}
    with patch.dict(slot.__globals__, overrides):
        for run_id in ("123e4567-e89b-12d3-a456-426614174000", "123e4567-e89b-12d3-a456-426614174001"):
            host = FakeHost(run_id)
            assert slot(host, variant, lifecycle)["status"] == "passed"
            assert host.cleanup_failed is False
            assert resources[legacy]["metadata"]["uid"] == "unrelated"
            assert resources[legacy_role]["metadata"]["uid"] == "unrelated"
        assert len(set(observed)) == 2


def test_settings_restored_after_terminal_workflow_or_failed_write(tmp_path):
    module = runpy.run_path(str(Path(__file__).resolve().parents[2] /
                                "otelcollector" / "test" / "scenarios" / "run-scenario.py"))
    identity = ("ConfigMap", "settings", "kube-system")
    original = {"apiVersion": "v1", "kind": identity[0],
                "metadata": {"name": identity[1], "namespace": identity[2],
                             "uid": "original", "resourceVersion": "1"},
                "data": {"config": "original"}}
    fixture = tmp_path / "settings.yaml"
    fixture.write_text(yaml.safe_dump({
        **original, "data": {"config": "fixture", "ksm-config": "resources:\n  pods: {}"}}))
    lifecycle = {"resetConfigMaps": [identity[1]], "settingsConfigMap": identity[1], "namespace": identity[2]}
    variant = {"id": "transition", "configmaps": [fixture], "customResources": [],
               "ginkgoLabels": []}

    class FakeHost:
        def __init__(self):
            self.current = copy.deepcopy(original)
            self.args = SimpleNamespace(run_id="123e4567-e89b-12d3-a456-426614174000", evidence=tmp_path)
            self.scenario = {"clusterFeatures": [], "platforms": ["linux"]}
            self.commands = SimpleNamespace(deadline=None)
            self.rollouts = []

        def kube(self, *args, data=None, json_output=False, **_):
            if args[0] == "get":
                return copy.deepcopy(self.current) if json_output else json.dumps(self.current) if self.current else ""
            if args[0] == "delete":
                self.current = None
                return ""
            if args[0] in ("apply", "create", "replace"):
                self.current = yaml.safe_load(data)
                self.current["metadata"].update(uid="current", resourceVersion="2")
                if mode == "write-response-lost" and args[0] in ("apply", "create"):
                    raise RuntimeError("fixture write response lost")
                return copy.deepcopy(self.current) if json_output else json.dumps(self.current)
            raise AssertionError(f"Unexpected Kubernetes operation: {args}")

    def run_suite(host, *_args, **_kwargs):
        host.current["data"]["config"] = "workflow-updated"
        host.current["metadata"]["resourceVersion"] = "3"
        return {"status": "passed"}

    def verify_ksm(host, baseline):
        assert module["clean_resource"](host.current) == module["clean_resource"](baseline)
        host.rollouts.append(("verified",))
        if mode == "verify-failure":
            raise RuntimeError("KSM verification failed")

    slot = module["settings_slot"]
    with patch.dict(slot.__globals__, {
        "save": lambda *_: None, "settings_workflow": lambda _: ("file", "workflow"),
        "label_filter": lambda *_: "selected", "restart_collectors": lambda *_: None,
        "run_suite": run_suite, "verify_ksm_settings": verify_ksm,
    }):
        for mode in ("workflow-mutation", "write-response-lost", "verify-failure"):
            host = FakeHost()
            if mode in ("write-response-lost", "verify-failure"):
                try:
                    slot(host, variant, lifecycle)
                except RuntimeError as failure:
                    assert {"write-response-lost": "fixture write response lost",
                            "verify-failure": "KSM verification failed"}[mode] in str(failure)
                else:
                    raise AssertionError("A failed fixture operation was accepted")
            else:
                assert slot(host, variant, lifecycle)["status"] == "passed"
            assert module["clean_resource"](host.current) == module["clean_resource"](original)
            assert host.rollouts == [("verified",)]
            assert host.cleanup_failed is (mode == "verify-failure")


def test_ksm_restoration_verifies_effective_config():
    module = runpy.run_path(str(Path(__file__).resolve().parents[2] /
                                "otelcollector" / "test" / "scenarios" / "run-scenario.py"))
    pod = {"metadata": {"name": "ksm-pod"},
           "status": {"containerStatuses": [{"name": "ama-metrics-ksm", "ready": True}]}}
    labels = '{filename="/etc/config/settings/ksm-config",type="config"}'
    config = "resources:\n  pods: {}"
    expected_hash = 97548868298624
    build = 'kube_state_metrics_build_info{version="test"} 1\n'
    success = (build + f"kube_state_metrics_config_hash{labels} {expected_hash}\n"
               f"kube_state_metrics_last_config_reload_successful{labels} 1\n")

    class FakeHost:
        def __init__(self, metrics, logs=""):
            self.metrics, self.logs, self.rollouts, self.reads = metrics, logs, [], 0

        def kube(self, *args, **_kwargs):
            if args[:2] == ("get", "pods"):
                return {"items": [copy.deepcopy(pod)]}
            if args[:2] == ("get", "--raw"):
                result = self.metrics[min(self.reads, len(self.metrics) - 1)]
                self.reads += 1
                return result
            if args[0] == "logs":
                return self.logs
            if args[0] == "rollout":
                self.rollouts.append(args[1])
                return ""
            raise AssertionError(args)

    verify = module["verify_ksm_settings"]
    missing = "stat /etc/config/settings/ksm-config: no such file or directory"
    with patch.object(time, "sleep"):
        for baseline in ({"data": {"ksm-config": config}},
                         {"binaryData": {"ksm-config": base64.b64encode(config.encode()).decode()}}):
            host = FakeHost([success])
            verify(host, baseline)
            assert host.reads == 2 and not host.rollouts
        host = FakeHost([build], missing)
        verify(host, None)
        assert host.reads == 2 and not host.rollouts
        stale = success.replace(str(expected_hash), "42")
        host = FakeHost([stale] * 8 + [build], missing)
        verify(host, None)
        assert host.reads == 10 and host.rollouts == ["restart", "status"]
        host = FakeHost([stale] * 8 + [success])
        verify(host, {"data": {"ksm-config": config}})
        assert host.reads == 10 and host.rollouts == ["restart", "status"]
        host = FakeHost([stale])
        try:
            verify(host, {"data": {"ksm-config": config}})
        except RuntimeError:
            pass
        else:
            raise AssertionError("Stale KSM configuration was accepted")
        assert host.rollouts == ["restart", "status"]


def test_workflow_hold_and_unsettled_cleanup_fail_closed():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    module = runpy.run_path(str(script))
    previous_run = "123e4567-e89b-12d3-a456-426614174000"
    hold = {"metadata": {"uid": "hold-uid", "resourceVersion": "1"}, "data": {"runId": previous_run}}

    class LockedHost:
        def __init__(self, run_id, listings=()):
            self.args = SimpleNamespace(run_id=run_id, kubectl="kubectl", tools_bin=None)
            self.kubeconfig = Path("unused-kubeconfig")
            self.calls = []
            self.commands_run = []
            self.listings = list(listings)
            self.commands = SimpleNamespace(run=self.run)

        def run(self, command, **kwargs):
            self.commands_run.append(command[2:4])
            if command[2] == "get":
                return self.listings.pop(0)
            assert command[2] == "abort", f"Unexpected TestKube command: {command}"
            return ""

        def kube(self, *args, **kwargs):
            self.calls.append(args)
            if args[0] == "delete":
                return ""
            if args[0] == "get" and args[1] in ("namespace", "crd"):
                return args[2]
            assert args[1:3] == ("configmap", "ama-e2e-workflow-hold"), f"Unexpected hold operation: {args}"
            if args[0] == "get":
                return copy.deepcopy(hold) if kwargs.get("json_output") else json.dumps(hold)
            assert args[0] == "patch", f"Unexpected hold mutation: {args}"
            operations = json.loads(args[args.index("-p") + 1])
            assert operations[:3] == [
                {"op": "test", "path": "/metadata/uid", "value": hold["metadata"]["uid"]},
                {"op": "test", "path": "/metadata/resourceVersion", "value": hold["metadata"]["resourceVersion"]},
                {"op": "test", "path": "/data/runId", "value": hold["data"]["runId"]},
            ], "Unexpected hold mutation: precondition mismatch"
            assert len(operations) == 4 and operations[3]["op"] == "replace" and operations[3]["path"] == "/data/runId"
            hold["data"]["runId"] = operations[3]["value"]
            hold["metadata"]["resourceVersion"] = str(int(hold["metadata"]["resourceVersion"]) + 1)
            return ""

    clock = [0]
    module["abort_orphaned_executions"].__globals__["time"] = SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    running = [{"id": "orphan", "workflow": {"name": "querymetrics"}, "result": {"status": "running"}}]
    for listings in ([{"results": []}], [running] * 40):
        host = LockedHost("123e4567-e89b-12d3-a456-426614174001", listings)
        try:
            module["acquire_workflow_hold"](host)
        except RuntimeError as error:
            assert "stale hold" in str(error) or "still running" in str(error)
        else:
            raise AssertionError("A stale hold was taken over without confirming TestKube executions stopped")
        assert not any(call[0] in ("delete", "patch") for call in host.calls)
        assert hold["data"]["runId"] == previous_run

    next_run = "123e4567-e89b-12d3-a456-426614174001"
    aborted = [dict(running[0], result={"status": "aborted"})]
    host = LockedHost(next_run, [running, aborted])
    module["acquire_workflow_hold"](host)
    assert host.commands_run == [["get", "testworkflowexecution"], ["abort", "testworkflowexecution"],
                                 ["get", "testworkflowexecution"]]
    deleted = [call for call in host.calls if call[0] == "delete"]
    assert deleted[0][1] == "namespace" and deleted[0][2].endswith("-" + previous_run.replace("-", ""))
    assert deleted[1][:3] == ("delete", "role,rolebinding", "ama-settings-runner-" + previous_run.replace("-", ""))
    assert len(deleted) == 4
    assert hold["data"]["runId"] == next_run

    module["release_workflow_hold"](LockedHost(next_run))
    assert hold["data"]["runId"] == ""
    module["acquire_workflow_hold"](LockedHost(previous_run))
    assert hold["data"]["runId"] == previous_run

    calls = []

    def kube(*args, **kwargs):
        calls.append(args)
        if args[0] == "get" or (
                args[:3] == ("delete", "configmap", "settings") and not getattr(host, "workflow_unsettled", False)):
            return ""
        raise AssertionError(f"Unexpected unsettled-workflow mutation: {args}")

    host = SimpleNamespace(
        args=SimpleNamespace(run_id=previous_run, evidence=Path("unused-evidence")),
        scenario={"clusterFeatures": ["ampls"], "platforms": ["linux"]},
        commands=SimpleNamespace(deadline=77), kube=kube,
    )
    variant = {"id": "unsettled", "configmaps": [], "customResources": [],
               "ginkgoLabels": ["config-processing-scenario-deny-fs-access"]}
    lifecycle = {"resetConfigMaps": ["settings"], "settingsConfigMap": "settings", "namespace": "kube-system"}

    def run_unsettled(*args, **kwargs):
        host.workflow_unsettled = True
        raise RuntimeError("simulated workflow failure")

    def forbidden_restore(*args, **kwargs):
        raise AssertionError("Restoration attempted while workflow is unsettled")

    slot = module["settings_slot"]
    with patch.dict(slot.__globals__, {"save": lambda *_: None, "settings_workflow": lambda _: ("file", "workflow"),
                                      "label_filter": lambda *_: "selected", "restart_collectors": lambda *_: None,
                                      "run_suite": run_unsettled, "restore": forbidden_restore}):
        try:
            slot(host, variant, lifecycle)
        except RuntimeError as error:
            assert "simulated workflow failure" in str(error)
            assert "execution not confirmed stopped" in str(error)
        else:
            raise AssertionError("An unsettled workflow was treated as safe to restore")
    assert host.cleanup_failed is True
    assert host.commands.deadline == 77
    assert [call[:3] for call in calls if call[0] == "delete"] == [("delete", "configmap", "settings")]


def test_run_suite_failed_settlement_remains_unsettled():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    suite = runpy.run_path(str(script))["run_suite"]
    source = script.parent.parent / "testkube" / "testkube-test-crs.yaml"
    with TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        workflow_dir = root / "otelcollector" / "test" / "testkube"
        workflow_dir.mkdir(parents=True)
        evidence = root / "evidence"

        def kube(*args, **kwargs):
            assert args[0] in {"get", "apply"}, f"Unexpected workflow operation: {args}"
            return ""

        def fail_launcher(command, **kwargs):
            assert command[0] == "bash" and "--run-existing" in command
            assert kwargs.get("timeout_seconds", 7200) > 3 * 3600
            raise RuntimeError("simulated launcher failure")

        host = SimpleNamespace(
            args=SimpleNamespace(evidence=evidence, source_sha="a" * 40, kubectl="kubectl",
                                 run_id="123e4567-e89b-12d3-a456-426614174000"),
            scenario={"platforms": ["linux"]}, query_endpoint="https://example.invalid",
            query_client_id="client", cluster_name="cluster", kubeconfig=root / "kubeconfig",
            commands=SimpleNamespace(run=fail_launcher, deadline=None), kube=kube,
        )
        def fail_publication(*args, **kwargs):
            raise RuntimeError("simulated publication failure")

        for settled in (False, True):
            overrides = {"REPO": root, "resource_path": lambda *_: source,
                         "render_workflow": lambda *_: {"kind": "TestWorkflow"},
                         "settle_workflow": lambda *_: settled, "publish_testkube_evidence": fail_publication}
            with patch.dict(suite.__globals__, overrides), \
                    patch.dict(os.environ, {"TEST_RUNNER_IMAGE": "example/runner@sha256:" + "b" * 64}):
                try:
                    suite(host, "querymetrics", evidence / f"case-{settled}", "selected")
                except RuntimeError as error:
                    secondary = "simulated publication failure" if settled else "not confirmed stopped"
                    assert secondary in str(error), f"Cleanup failure was lost: {error}"
                    assert "simulated launcher failure" in str(error), f"Original failure was lost: {error}"
                else:
                    raise AssertionError("A failed workflow was accepted")
            assert host.workflow_unsettled is not settled
            marker = evidence.with_name(evidence.name + "-private") / "workflow-unsettled"
            assert marker.exists() is not settled, "unsettled workflow recovery evidence was not retained"
        assert not list(workflow_dir.glob("scenario-*.yaml"))


def test_acns_probe_cleanup_is_required_before_restoration():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    module = runpy.run_path(str(script))
    run_id = "123e4567-e89b-12d3-a456-426614174000"
    for state in ("absent", "terminating", "lingering"):
        calls = []
        pod_checks = 0
        clock = [0.0]

        def kube(*args, **kwargs):
            nonlocal pod_checks
            calls.append(args)
            if args[0] == "delete":
                assert "--cascade=foreground" in args and "--wait=true" in args
                assert f"ama-metrics.azure.com/scenario-run={run_id},ama-metrics.azure.com/acns-probe=dns" in args
                return ""
            if args[:2] == ("get", "jobs"):
                return {"items": []}
            if args[:2] == ("get", "pods"):
                pod_checks += 1
                return {"items": [{}] if state == "lingering" or
                        (state == "terminating" and pod_checks == 1) else []}
            raise AssertionError(args)

        host = SimpleNamespace(args=SimpleNamespace(run_id=run_id), kube=kube,
                               commands=SimpleNamespace(deadline=123))
        with patch("time.monotonic", side_effect=lambda: clock[0]), \
                patch("time.sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)):
            try:
                module["cleanup_acns_probes"](host)
            except RuntimeError as error:
                assert state == "lingering" and "not confirmed" in str(error)
            else:
                assert state != "lingering"
        if state == "terminating":
            assert pod_checks >= 2
        assert host.commands.deadline == 123
        assert calls[0][0:2] == ("delete", "jobs")

    suite = module["run_suite"]
    source = script.parent.parent / "testkube" / "testkube-test-crs.yaml"
    with TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        (root / "otelcollector" / "test" / "testkube").mkdir(parents=True)
        evidence = root / "evidence"
        host = SimpleNamespace(
            args=SimpleNamespace(evidence=evidence, source_sha="a" * 40, kubectl="kubectl", run_id=run_id),
            scenario={"platforms": ["linux"], "clusterFeatures": ["managed-acns"]},
            query_endpoint="https://example.invalid", query_client_id="client", cluster_name="cluster",
            kubeconfig=root / "kubeconfig", kube=lambda *_args, **_kwargs: "",
            commands=SimpleNamespace(run=Mock(side_effect=RuntimeError("launcher failed")), deadline=None),
        )
        for index, failure in enumerate((RuntimeError("probe termination not confirmed"), KeyboardInterrupt())):
            cleanup = Mock(side_effect=failure)
            with patch.dict(suite.__globals__, {
                "REPO": root, "resource_path": lambda *_: source,
                "render_workflow": lambda *_: {"kind": "TestWorkflow"},
                "settle_workflow": lambda *_: True, "cleanup_acns_probes": cleanup,
            }), patch.dict(os.environ, {"TEST_RUNNER_IMAGE": "example/runner@sha256:" + "b" * 64}):
                try:
                    suite(host, "querymetrics", evidence / f"case-{index}", "selected")
                except RuntimeError as error:
                    assert isinstance(failure, RuntimeError)
                    assert "launcher failed" in str(error) and "probe termination not confirmed" in str(error)
                except KeyboardInterrupt:
                    assert isinstance(failure, KeyboardInterrupt)
                else:
                    raise AssertionError("Unconfirmed ACNS cleanup was accepted")
            cleanup.assert_called_once_with(host)
            assert host.workflow_unsettled is True


def test_long_workflow_budget_respects_scenario_deadline(tmp_path):
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    commands = runpy.run_path(str(script))["Commands"](tmp_path)
    response = SimpleNamespace(returncode=0, stdout="", stderr="")
    with patch("shutil.which", return_value="bash"), patch("time.monotonic", return_value=0), \
            patch("subprocess.run", return_value=response) as run:
        commands.run(["bash", "runner"], private=True, timeout_seconds=12600)
        assert run.call_args.kwargs["timeout"] > 3 * 3600
        commands.deadline = 300
        commands.run(["bash", "runner"], private=True, timeout_seconds=12600)
        assert run.call_args.kwargs["timeout"] == 300


def test_settlement_retries_abort_until_execution_is_terminal():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    module = runpy.run_path(str(script))
    for final_status, eventually_terminal in (("aborted", True), ("running", False),
                                               ("skipped", False), ("timeout", False)):
        with TemporaryDirectory() as directory:
            evidence = Path(directory).resolve() / "evidence"
            destination = evidence / "case"
            destination.mkdir(parents=True)
            (destination / "testkube-submission-started").touch()
            case = module["private_evidence_root"](destination, evidence) / "testkube-executions" / \
                "ConfigTests" / "querymetrics" / "execution-id"
            case.mkdir(parents=True)
            (case / "submission.json").write_text(json.dumps({"id": "execution-id"}))
            commands = SimpleNamespace(deadline=1000000000)
            aborts = []

            def run(command, **kwargs):
                assert kwargs["private"] is True and commands.deadline == 15
                if "abort" in command:
                    aborts.append(command)
                    if len(aborts) == 1:
                        raise RuntimeError("connection refused")
                    return ""
                return {"id": "execution-id", "workflow": {"name": "querymetrics"},
                        "result": {"status": final_status if len(aborts) > 1 else "running"}}

            commands.run = run
            host = SimpleNamespace(args=SimpleNamespace(evidence=evidence, kubectl="kubectl"), commands=commands)
            with patch("time.sleep"), patch("time.monotonic", return_value=0):
                assert module["settle_workflow"](host, destination, "querymetrics", {}) is eventually_terminal
            assert len(aborts) >= 2
            assert commands.deadline == 1000000000
            assert (case / "execution.json").exists() is eventually_terminal


def test_testkube_private_failure_reports_only_safe_connection_reason(tmp_path):
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    commands = runpy.run_path(str(script))["Commands"](tmp_path)
    secret = "unpublished-secret-value"
    for diagnostic, expected in (("The connection to the server was refused", "connection refused"),
                                 ("x509: certificate signed by unknown authority", "TLS failure"),
                                 ("unrecognized error", "output redacted")):
        response = SimpleNamespace(returncode=1, stdout="", stderr=f"{diagnostic}: {secret}")
        with patch("shutil.which", return_value="kubectl"), patch("subprocess.run", return_value=response):
            try:
                commands.run(["kubectl", "testkube", "get", "execution"], private=True)
            except RuntimeError as error:
                assert expected in str(error)
                assert secret not in str(error)
            else:
                raise AssertionError("A failed private command was accepted")
    response = SimpleNamespace(returncode=1, stdout="", stderr=f"TestKube status unavailable: {secret}")
    with patch("shutil.which", return_value="bash"), patch("subprocess.run", return_value=response):
        try:
            commands.run(["bash", "runner", "--run-existing"], private=True)
        except RuntimeError as error:
            assert "TestKube status unavailable" in str(error) and secret not in str(error)
        else:
            raise AssertionError("An unavailable TestKube status was accepted")
    assert secret not in (tmp_path / "commands.json").read_text()


def test_az_account_failure_reports_safe_auth_code(tmp_path):
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    commands = runpy.run_path(str(script))["Commands"](tmp_path)
    secret = "unpublished-secret-value"
    for diagnostic, expected in (("AADSTS700024", "AADSTS700024"),
                                 ("other failure", "output redacted")):
        response = SimpleNamespace(returncode=1, stdout="", stderr=f"{diagnostic}: {secret}")
        with patch("shutil.which", return_value="az"), patch("subprocess.run", return_value=response):
            try:
                commands.run(["az", "account", "get-access-token"], private=True)
            except RuntimeError as error:
                assert expected in str(error)
                assert secret not in str(error)
            else:
                raise AssertionError("A failed private command was accepted")
    assert secret not in (tmp_path / "commands.json").read_text()


def test_scenario_azure_cli_refresh_serialization(tmp_path):
    if os.name == "nt":
        raise SkipTest("AzureCLI scenario jobs run on Linux")
    template = yaml.safe_load((Path(__file__).parent / "templates" /
                               "azure-template-scenario.yml").read_text(encoding="utf-8"))
    runner = next(step for step in template["steps"] if step.get("displayName") ==
                  "Run authenticated scenario through existing TestKube harness")
    assert runner["inputs"]["keepAzSessionActive"] is True
    script = runner["inputs"]["inlineScript"]
    assert 'az --scenario-start "$subscription"' in script
    assert "az --scenario-stop" in script

    tools = tmp_path / "tools"
    tools.mkdir()
    wrapper = tools / "az"
    shutil.copyfile(Path(__file__).parent / "az-serialized.sh", wrapper)
    wrapper.chmod(0o755)
    real = tmp_path / "real-az"
    real.write_text(
        "#!/usr/bin/env python3\n"
        "import os, pathlib, sys, time\n"
        "p = pathlib.Path(os.environ['FAKE_DIR'])\n"
        "profile = pathlib.Path(os.environ['AZURE_CONFIG_DIR'])\n"
        "args = sys.argv[1:]\n"
        "def log(value):\n"
        "    with (p / 'log').open('a') as f: f.write(value + '\\n')\n"
        "def wait(name):\n"
        "    while not (p / name).exists(): time.sleep(0.02)\n"
        "if args[0] == 'group':\n"
        "    log('group-start:' + (profile / 'state').read_text())\n"
        "    wait('group-release'); log('group-end:' + (profile / 'state').read_text())\n"
        "elif args[0] == 'login':\n"
        "    log('login-start'); wait('login-release')\n"
        "    if (p / 'fail-login').exists(): sys.exit(1)\n"
        "    (profile / 'state').write_text('fresh')\n"
        "    log('login-end')\n"
        "elif args[:2] == ['account', 'set']:\n"
        "    log('set:' + args[3])\n"
        "elif args[:2] == ['account', 'show']:\n"
        "    if os.environ.get('AZURE_CORE_COLLECT_TELEMETRY') != 'false':\n"
        "        log('background-telemetry-enabled')\n"
        "    log('show:' + (profile / 'state').read_text()); print('test-subscription')\n",
        encoding="utf-8",
    )
    real.chmod(0o755)
    (tools / "az.real").write_text(str(real), encoding="utf-8")
    profile = tmp_path / ".azclitask-test"
    profile.mkdir()
    (profile / "state").write_text("initial")
    env = {**os.environ, "PATH": str(tools) + os.pathsep + os.environ["PATH"],
           "AGENT_TEMPDIRECTORY": str(tmp_path), "AZURE_CONFIG_DIR": str(profile),
           "SCENARIO_AZ_ISOLATE": "true", "FAKE_DIR": str(tmp_path),
           "AZURE_CORE_COLLECT_TELEMETRY": "true"}
    log = tmp_path / "log"
    assertion = "header." + base64.urlsafe_b64encode(json.dumps(
        {"exp": int(time.time()) + 600}).encode()).decode().rstrip("=") + ".signature"
    login_args = [str(wrapper), "login", "--federated-token", assertion]

    def events():
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    def wait_for(predicate):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        raise AssertionError(f"Timed out waiting for Azure CLI event: {events()}")

    (tmp_path / "login-release").touch()
    subprocess.run(login_args, env=env, check=True)
    (tmp_path / "login-release").unlink()
    (profile / "state").write_text("initial")
    log.unlink()
    subprocess.run([str(wrapper), "--scenario-start", "test-subscription"], env=env, check=True)
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    commands = runpy.run_path(str(script))["Commands"]
    login = None
    with patch.dict(os.environ, {"PATH": env["PATH"]}), ThreadPoolExecutor(max_workers=2) as pool:
        group = pool.submit(commands(tmp_path / "group-evidence").run,
                            ["az", "group", "list"], env=env)
        try:
            wait_for(lambda: "group-start:initial" in events())
            login = subprocess.Popen(login_args, env=env)
            wait_for(lambda: "login-start" in events())
            show = pool.submit(commands(tmp_path / "show-evidence").run,
                               ["az", "account", "show"], env=env)
            time.sleep(0.3)
            assert not any(event.startswith("show:") for event in events()), \
                "Azure CLI copied the profile before refresh selected the subscription"
            (tmp_path / "login-release").touch()
            assert login.wait(timeout=10) == 0
            assert show.result(timeout=10).strip() == "test-subscription"
            assert not group.done(), "refresh waited for a long Azure CLI command"
            (tmp_path / "group-release").touch()
            group.result(timeout=10)
        finally:
            (tmp_path / "group-release").touch()
            (tmp_path / "login-release").touch()
            if login and login.poll() is None:
                login.terminate()
                login.wait(timeout=10)
    assert "background-telemetry-enabled" not in events(), "Azure CLI enabled a detached profile writer"
    assert events() == ["group-start:initial", "login-start", "login-end",
                        "set:test-subscription", "show:fresh", "group-end:initial"]
    assert not list(tmp_path.glob(".az-command-*")), "Azure CLI command profiles were not removed"

    (tmp_path / "group-release").unlink()
    with patch.dict(os.environ, {"PATH": env["PATH"]}):
        try:
            commands(tmp_path / "timeout-evidence").run(
                ["az", "group", "list"], env=env, timeout_seconds=0.8)
        except RuntimeError as error:
            assert "timed out" in str(error)
        else:
            raise AssertionError("A timed-out Azure CLI command was accepted")
    assert not list(tmp_path.glob(".az-command-*")), "a timed-out command retained its profile"

    (tmp_path / "fail-login").touch()
    assert subprocess.run(login_args, env=env, capture_output=True).returncode != 0
    before = events()
    assert subprocess.run([str(wrapper), "account", "show"], env=env,
                          capture_output=True).returncode != 0, "failed refresh was ignored"
    assert events() == before
    (tmp_path / "fail-login").unlink()
    subprocess.run(login_args, env=env, check=True)
    (tools / ".az-expiry-.azclitask-test").write_text(str(int(time.time()) - 1))
    stale = subprocess.run([str(wrapper), "account", "show"], env=env, capture_output=True, text=True)
    assert stale.returncode != 0 and "refresh" in stale.stderr.lower(), \
        "a missed OIDC-token refresh was ignored"
    assert subprocess.run([str(wrapper), "--scenario-stop"], env=env,
                          capture_output=True).returncode != 0, "a stale session passed on exit"
    before = events()
    assert subprocess.run(login_args, env=env,
                          capture_output=True).returncode != 0, "closed profile allowed a late login"
    assert subprocess.run([str(wrapper), "account", "set", "--subscription", "other"],
                          env=env, capture_output=True).returncode != 0
    assert events() == before
    missing_profile = dict(env)
    missing_profile.pop("AZURE_CONFIG_DIR")
    assert subprocess.run(login_args, env=missing_profile, capture_output=True).returncode != 0
    fresh_profile = tmp_path / ".azclitask-cleanup"
    fresh_profile.mkdir()
    subprocess.run(login_args, env={**env, "AZURE_CONFIG_DIR": str(fresh_profile)}, check=True)


def test_scenario_azure_cli_refresh_stops_on_exit_and_cancel(tmp_path):
    if os.name == "nt":
        raise SkipTest("AzureCLI scenario jobs run on Linux")
    template = yaml.safe_load((Path(__file__).parent / "templates" /
                               "azure-template-scenario.yml").read_text(encoding="utf-8"))
    runner = next(step for step in template["steps"] if step.get("displayName") ==
                  "Run authenticated scenario through existing TestKube harness")
    tools = tmp_path / "tools"
    tools.mkdir()
    wrapper = tools / "az"
    shutil.copyfile(Path(__file__).parent / "az-serialized.sh", wrapper)
    wrapper.chmod(0o755)
    real = tmp_path / "real-az"
    real.write_text("#!/usr/bin/env bash\n"
                    "if [[ ${1-} == account && ${2-} == show ]]; then echo test-subscription; fi\n",
                    encoding="utf-8")
    real.chmod(0o755)
    (tools / "az.real").write_text(str(real), encoding="utf-8")
    assertion = "header." + base64.urlsafe_b64encode(json.dumps(
        {"exp": int(time.time()) + 600}).encode()).decode().rstrip("=") + ".signature"
    fake_python = tmp_path / "python"
    fake_python.write_text("#!/usr/bin/env bash\n"
                           "if [[ ${1-} == -c ]]; then echo test-run; exit; fi\n"
                           "trap 'sleep 2; [[ -e \"$PRIVATE_ROOT/kubeconfig\" ]] || "
                           "touch \"$CLEANUP_RACED\"; touch \"$RUNNER_STOPPED\"; exit 143' TERM\n"
                           "touch \"$RUNNER_READY\"\n"
                           "if [[ ${CANCEL_RUN:-} == yes ]]; then while true; do sleep 0.1; done; fi\n",
                           encoding="utf-8")
    fake_python.chmod(0o755)
    script = tmp_path / "scenario.sh"
    script.write_text(runner["inputs"]["inlineScript"], encoding="utf-8")
    for cancel in (False, True):
        profile = tmp_path / (".azclitask-cancel" if cancel else ".azclitask-normal")
        profile.mkdir()
        ready = tmp_path / ("ready-cancel" if cancel else "ready-normal")
        stopped = tmp_path / "runner-stopped"
        raced = tmp_path / "cleanup-raced"
        evidence = tmp_path / ("evidence-cancel" if cancel else "evidence-normal")
        evidence.mkdir()
        (evidence / "ownership.json").touch()
        private_root = Path(str(evidence) + "-private")
        private_root.mkdir()
        (private_root / "kubeconfig").touch()
        env = {**os.environ, "PATH": str(tools) + os.pathsep + os.environ["PATH"],
               "AGENT_TEMPDIRECTORY": str(tmp_path), "AZURE_CONFIG_DIR": str(profile),
               "SCENARIO_TOOLS": str(tools), "SCENARIO_EVIDENCE": str(evidence),
               "SCENARIO": "acns", "PYTHON": str(fake_python),
               "BUILD_SOURCESDIRECTORY": str(tmp_path), "RUNNER_READY": str(ready),
               "RUNNER_STOPPED": str(stopped), "CLEANUP_RACED": str(raced),
               "PRIVATE_ROOT": str(private_root), "CANCEL_RUN": "yes" if cancel else "no"}
        subprocess.run([str(wrapper), "login", "--federated-token", assertion], env=env, check=True)
        command = ([sys.executable, "-c",
                    "import subprocess,sys,time; subprocess.Popen(['bash', sys.argv[1]]); time.sleep(60)",
                    str(script)] if cancel else ["bash", str(script)])
        process = subprocess.Popen(command, env=env, start_new_session=True,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert ready.exists(), process.stderr.read() if process.poll() is not None else "runner did not start"
            if cancel:
                process.terminate()
                assert process.wait(timeout=10) != 0
                cleanup_profile = tmp_path / ".azclitask-cleanup"
                cleanup_profile.mkdir()
                cleanup_env = {**env, "AZURE_CONFIG_DIR": str(cleanup_profile)}
                first = template["steps"].index(runner) + 1
                publication = next(step for step in template["steps"] if step.get("displayName") ==
                                   "Stage safe scenario evidence")
                last = template["steps"].index(publication)
                cleanup_results = []
                for step in template["steps"][first:last]:
                    if "bash" in step:
                        script = step["bash"]
                    else:
                        continue
                    cleanup_results.append(subprocess.run(
                        ["bash", "-c", script], env=cleanup_env, capture_output=True, timeout=15))
                deadline = time.monotonic() + 10
                closed = tools / f".az-stopped-{profile.name}"
                while time.monotonic() < deadline and not (stopped.exists() and closed.exists()):
                    time.sleep(0.02)
                assert stopped.exists() and closed.exists(), \
                    "cancelling the task parent left the scenario runner or refresh active"
                assert not raced.exists(), "private kubeconfig was removed while the runner was still stopping"
                assert all(result.returncode == 0 for result in cleanup_results)
            else:
                assert process.wait(timeout=10) == 0
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=10)
        assert subprocess.run([str(wrapper), "login"], env=env,
                              capture_output=True).returncode != 0, "scenario exit left refresh active"

    gate = next(step for step in template["steps"] if step.get("displayName") ==
                "Wait for scenario runner to stop")
    failure_tools = tmp_path / "failure-tools"
    failure_tools.mkdir()
    failing_flock = failure_tools / "flock"
    failing_flock.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
    failing_flock.chmod(0o755)
    (tools / ".scenario-closed").unlink(missing_ok=True)
    blocked = subprocess.run(
        ["bash", "-c", gate["bash"]],
        env={**env, "PATH": str(failure_tools) + os.pathsep + env["PATH"]},
        capture_output=True, text=True, timeout=10,
    )
    assert blocked.returncode != 0 and "retaining private files" in blocked.stderr
    assert "variable=scenarioCleanupReady]true" not in blocked.stdout
    assert (tools / ".scenario-closed").exists()
    for name in ("Always remove private scenario kubeconfig", "Always remove private scenario evidence"):
        step = next(step for step in template["steps"] if step.get("displayName") == name)
        assert "variables.scenarioCleanupReady" in step["condition"]

    unsettled_evidence = tmp_path / "unsettled-evidence"
    unsettled_root = Path(str(unsettled_evidence) + "-private")
    unsettled_root.mkdir()
    (unsettled_root / "workflow-unsettled").touch()
    (unsettled_root / "kubeconfig").touch()
    for name in ("Always remove private scenario kubeconfig", "Always remove private scenario evidence"):
        step = next(step for step in template["steps"] if step.get("displayName") == name)
        subprocess.run(["bash", "-c", step["bash"]],
                       env={**env, "SCENARIO_EVIDENCE": str(unsettled_evidence)}, check=True)
    assert (unsettled_root / "kubeconfig").exists(), "unsettled workflow recovery evidence was deleted"

    late_tools = tmp_path / "late-tools"
    late_tools.mkdir()
    shutil.copyfile(wrapper, late_tools / "az")
    (late_tools / "az").chmod(0o755)
    (late_tools / "az.real").write_text(str(real), encoding="utf-8")
    late_profile = tmp_path / ".azclitask-late"
    late_profile.mkdir()
    late_ready = tmp_path / "late-ready"
    late_evidence = tmp_path / "late-evidence"
    late_evidence.mkdir()
    late_env = {**env, "SCENARIO_TOOLS": str(late_tools), "SCENARIO_EVIDENCE": str(late_evidence),
                "AZURE_CONFIG_DIR": str(late_profile), "RUNNER_READY": str(late_ready),
                "CANCEL_RUN": "no", "PATH": str(late_tools) + os.pathsep + os.environ["PATH"]}
    subprocess.run([str(late_tools / "az"), "login", "--federated-token", assertion],
                   env=late_env, check=True)
    assert subprocess.run(["bash", "-c", gate["bash"]], env=late_env,
                          capture_output=True, timeout=10).returncode == 0
    late = subprocess.run(["bash", "-c", runner["inputs"]["inlineScript"]],
                          env=late_env, capture_output=True, timeout=10)
    failures = []
    if late.returncode == 0 or late_ready.exists():
        failures.append("cleanup allowed a late runner to start")

    fake_python.write_text(
        "#!/usr/bin/env python3\n"
        "import os, pathlib, signal, sys, time\n"
        "if sys.argv[1] == '-c': print('test-run'); sys.exit()\n"
        "def stop(*_):\n"
        "    print('settling TestKube after interruption', flush=True)\n"
        "    pathlib.Path(os.environ['RUNNER_STOPPED']).touch()\n"
        "    sys.exit()\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "pathlib.Path(os.environ['RUNNER_READY']).touch()\n"
        "while True: time.sleep(0.1)\n", encoding="utf-8")
    (tools / ".scenario-closed").unlink(missing_ok=True)
    output_profile = tmp_path / ".azclitask-output"
    output_profile.mkdir()
    output_ready = tmp_path / "output-ready"
    output_stopped = tmp_path / "output-stopped"
    output_evidence = tmp_path / "output-evidence"
    output_evidence.mkdir()
    output_env = {**env, "AZURE_CONFIG_DIR": str(output_profile), "SCENARIO_EVIDENCE": str(output_evidence),
                  "RUNNER_READY": str(output_ready), "RUNNER_STOPPED": str(output_stopped)}
    subprocess.run([str(wrapper), "login", "--federated-token", assertion], env=output_env, check=True)
    parent = subprocess.Popen(
        [sys.executable, "-c",
         "import subprocess,sys,time; subprocess.Popen(['bash', sys.argv[1]]); time.sleep(60)",
         str(tmp_path / "scenario.sh")],
        env=output_env, start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 10
        while not output_ready.exists() and parent.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert output_ready.exists(), "runner did not start"
        parent.stdout.close()
        parent.terminate()
        parent.wait(timeout=10)
        deadline = time.monotonic() + 10
        while not output_stopped.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        if not output_stopped.exists():
            failures.append("closed task output interrupted TestKube settlement")
    finally:
        try:
            os.killpg(parent.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        parent.wait(timeout=10)
    assert not failures, "; ".join(failures)


def test_execute_unsettled_workflow_keeps_hold_and_skips_restoration():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    execute = runpy.run_path(str(script))["execute"]
    actions = []
    hold = {"active": False}
    settlement_failed = {"value": False}

    class FakeHost:
        def __init__(self, args, scenario, commands):
            self.args, self.scenario, self.commands = args, scenario, commands
            self.receipt = {"resourceGroup": "group"}
            self.reused = True
            self.kubeconfig = Path("unused-kubeconfig")
            self.cleanup_failed = False

        def provision(self, *args):
            return {"clusterName": "cluster"}

        def assert_owned(self):
            pass

        def az(self, *args, **kwargs):
            if settlement_failed["value"]:
                raise AssertionError(f"Unexpected Azure operation after unsettled workflow: {args}")
            if args[:2] == ("aks", "show"):
                return {"kubernetesVersion": "1.30.0", "azureMonitorProfile": {"metrics": {"enabled": False}}}
            return {}

        def kube(self, *args, **kwargs):
            if settlement_failed["value"] and args[0] != "get":
                raise AssertionError(f"Unexpected fixture mutation after unsettled workflow: {args}")
            return {"items": []} if args[:2] == ("get", "nodes") else ""

        def retain(self):
            actions.append("retain")
            return {"retained": True}

    def acquire(_host):
        hold["active"] = True
        actions.append("acquire")

    def release(_host):
        hold["active"] = False
        actions.append("release")

    def unsettled(host, *args, **kwargs):
        settlement_failed["value"] = True
        host.workflow_unsettled = True
        raise RuntimeError("simulated health workflow failure")

    def cleanup_reference(host):
        assert not settlement_failed["value"], "Reference cleanup began after unsettled workflow"
        actions.append("reference-cleanup")

    def command(*args, **kwargs):
        if settlement_failed["value"]:
            raise AssertionError(f"Unexpected command after unsettled workflow: {args}")
        return ""

    args = SimpleNamespace(evidence=Path("unused-evidence"), run_id="123e4567-e89b-12d3-a456-426614174000",
                           max_run_seconds=300)
    scenario = {"id": "test", "clusterFeatures": [], "platforms": ["linux"], "ginkgoLabels": [],
                "settingsVariants": []}
    lifecycle = {"resetConfigMaps": ["settings"], "settingsConfigMap": "settings", "namespace": "kube-system"}
    commands = SimpleNamespace(deadline=None, run=command)
    overrides = {
        "Host": FakeHost, "save": lambda *_: None, "resolve_build_images": lambda *_: [],
        "label_filter": lambda *_: "selected",
        "preflight": lambda *_: {"existing": True, "expectedPools": [], "kubernetesVersion": "1.30.0"},
        "image_mapping": lambda *_: ([], {}), "prepare_testkube": lambda *_: (None, None, None),
        "deployment_env": lambda *_args, **_kwargs: {}, "acquire_workflow_hold": acquire,
        "release_workflow_hold": release,
        "bootstrap_testkube": lambda *_args, **_kwargs: {"agentPoolProfiles": []},
        "verify_pool_inventory": lambda *_: [], "verify_secret_watch_version": lambda *_: None,
        "snapshot": lambda *_: {"baseline": "synthetic"}, "restore": lambda *_args, **_kwargs: actions.append("restore"),
        "render_chart": lambda *_args, **_kwargs: Path("chart"),
        "cleanup_reference_apps": cleanup_reference,
        "audit_images": lambda *_: [], "restart_collectors": lambda *_: None, "run_suite": unsettled,
    }
    with patch.dict(execute.__globals__, overrides), \
            patch.dict(os.environ, {"BUILD_SOURCEVERSION": "a" * 40, "BUILD_BUILDID": "123"}):
        try:
            execute(args, scenario, {}, lifecycle, {"containerRoles": {}}, ["querymetrics"], commands)
        except RuntimeError as error:
            assert "execution not confirmed stopped" in str(error), f"Unsettled execution guard was bypassed: {error}"
            assert "simulated health workflow failure" in str(error), f"Original failure was lost: {error}"
        else:
            raise AssertionError("An unsettled health workflow was accepted")
    assert hold["active"], "Unsettled execution released its fixture hold"
    assert actions.count("reference-cleanup") == 1
    assert "restore" not in actions and "release" not in actions


def test_scenario_package_feed_auth_precedes_pip_install():
    template = Path(__file__).parent / "templates" / "azure-template-scenario.yml"
    steps = yaml.safe_load(template.read_text(encoding="utf-8"))["steps"]
    auth_index = next(index for index, step in enumerate(steps)
                      if step.get("task") == "PipAuthenticate@1")
    auth = steps[auth_index]
    assert auth["inputs"]["artifactFeeds"] == "github-private"
    assert auth["inputs"]["onlyAddExtraIndex"] is False
    install_index = next(index for index, step in enumerate(steps)
                         if " -m pip install" in step.get("bash", ""))
    assert auth_index < install_index


def test_sre_branch_names_cannot_enable_shared_deployments():
    pipeline = yaml.safe_load((Path(__file__).parent.parent / "azure-pipeline-build.yml").read_text(
        encoding="utf-8"))
    assert pipeline["variables"]["IS_MAIN_BRANCH"] == "$[eq(variables['Build.SourceBranch'], 'refs/heads/main')]"
    assert pipeline["variables"]["IS_OTEL_UPGRADE_BRANCH"] == (
        "$[startsWith(variables['Build.SourceBranch'], 'refs/heads/bot/otelcollector-upgrade-')]")


def test_isolated_scenario_selection_keeps_full_matrix_validation():
    pipeline = yaml.safe_load((Path(__file__).parent.parent / "azure-pipeline-build.yml").read_text(
        encoding="utf-8"))
    assert next(p for p in pipeline["parameters"] if p["name"] == "proxyOnly")["default"] is False
    assert next(p for p in pipeline["parameters"] if p["name"] == "defaultOnly")["default"] is False
    template_call = next(stage for stage in pipeline["extends"]["parameters"]["stages"]
                         if stage.get("template") == "/.pipelines/pr-e2e/templates/azure-template-e2e-stages.yml@self")
    assert template_call["parameters"]["proxyOnly"] == "${{ parameters.proxyOnly }}"
    assert template_call["parameters"]["defaultOnly"] == "${{ parameters.defaultOnly }}"
    stages = (Path(__file__).parent / "templates" / "azure-template-e2e-stages.yml").read_text(encoding="utf-8")
    assert stages.count("each scenario in split(iif(parameters.proxyOnly, 'proxy', "
                        "iif(parameters.defaultOnly, 'default,acns', parameters.scenarios)), ',')") == 3
    assert "scenarios: ${{ parameters.scenarios }}" in stages


def test_sre_image_tags_follow_normal_pipeline_rules():
    if os.name == "nt":
        raise SkipTest("The image-tag step runs on Linux")
    pipeline = yaml.safe_load((Path(__file__).parent.parent / "azure-pipeline-build.yml").read_text(
        encoding="utf-8"))
    build = next(stage for stage in pipeline["extends"]["parameters"]["stages"] if stage.get("stage") == "Build")
    job = next(item for item in build["jobs"] if item.get("job") == "Image_Tags_and_Ev2_Artifacts")
    script = next(step["bash"] for step in job["steps"] if step.get("name") == "setup")
    script = script[script.index("SEMVER=$VERSION"):script.index("LINUX_IMAGE_TAG=$SEMVER")]
    for key, value in {"Build.BuildId": "123", "System.StageAttempt": "1"}.items():
        script = script.replace(f"$({key})", value)
    tags = []
    for sre in ("True", "False"):
        command = script.replace("$(IS_SRE_BRANCH)", sre) + '\nprintf "%s" "$SEMVER"'
        tags.append(subprocess.run(["bash", "-c", command], check=True, capture_output=True, text=True,
                                   env={**os.environ, "VERSION": "1.0", "BRANCH_NAME": "sre-example",
                                        "DATE": "date", "COMMIT_SHA": "abcdef12"}).stdout)
    assert tags[0] == tags[1], "SRE builds use a special image-tag format"


def test_windows_push_and_manifest_recovery(tmp_path):
    if os.name != "nt":
        raise SkipTest("Windows PowerShell 5 is required")
    powershell = shutil.which("powershell.exe")
    assert powershell
    digest = "sha256:" + "a" * 64
    log = tmp_path / "docker.log"
    (tmp_path / "docker.cmd").write_text(
        '@echo off\n'
        'if "%1"=="login" exit /b 0\n'
        'echo %* >> "%DOCKER_LOG%"\n'
        'if "%1"=="push" (\n'
        '  echo transient-warning 1>&2\n'
        f'  if not "%DOCKER_NO_DIGEST%"=="1" echo image: digest: {digest} size: 1\n'
        '  exit /b %DOCKER_EXIT_CODE%\n'
        ')\n'
        f'if "%1 %2"=="manifest push" echo {digest}\n'
        'exit /b 0\n'
    )
    env = {**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
           "DOCKER_LOG": str(log)}
    pipeline = yaml.safe_load((Path(__file__).parent.parent / "azure-pipeline-build.yml").read_text(encoding="utf-8"))
    build = next(stage for stage in pipeline["extends"]["parameters"]["stages"] if stage.get("stage") == "Build")
    variables = {
        "ACR_USERNAME": "test", "ACR_PASSWORD": "test",
        "WINDOWS_FULL_IMAGE_NAME": "registry.example/repo:candidate",
        "WINDOWS_2019_BASE_IMAGE_VERSION": "ltsc2019",
        "WINDOWS_2022_BASE_IMAGE_VERSION": "ltsc2022",
    }

    def run(script, values, exit_code=0, no_digest=False):
        for key, value in {**variables, **values}.items():
            script = script.replace(f"$({key})", value)
        return subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", script],
            env={**env, "DOCKER_EXIT_CODE": str(exit_code), "DOCKER_NO_DIGEST": str(int(no_digest))},
            capture_output=True, text=True, timeout=30,
        )

    for version in ("2019", "2022"):
        job = next(item for item in build["jobs"] if item.get("job") == f"Windows{version}_Prometheus_Collector")
        script = next(step["powershell"] for step in job["steps"] if step.get("name") == f"pushWindows{version}")
        for code in (0, 1):
            result = run(script, {"IS_SRE_BRANCH": "True"}, code)
            assert result.returncode == code, result.stdout + result.stderr
            assert ("variable=imageDigest" in result.stdout) == (code == 0)
        assert run(script, {"IS_SRE_BRANCH": "False"}, no_digest=True).returncode == 0
        assert run(script, {"IS_SRE_BRANCH": "True"}, no_digest=True).returncode != 0

    job = next(item for item in build["jobs"] if item.get("job") == "WindowsMultiArch_Prometheus_Collector")
    script = next(step["powershell"] for step in job["steps"] if step.get("name") == "sreWindowsManifest")
    script = script[script.index("docker login"):]
    for sre in (False, True):
        log.unlink(missing_ok=True)
        values = {
            "IS_SRE_BRANCH": str(sre),
            "WINDOWS_2019_IMAGE_DIGEST": digest if sre else "",
            "WINDOWS_2022_IMAGE_DIGEST": digest if sre else "",
        }
        result = run(script, values)
        assert result.returncode == 0, result.stdout + result.stderr
        create = next(line for line in log.read_text().splitlines() if line.startswith("manifest create"))
        if sre:
            assert create.count("registry.example/repo@" + digest) == 2
        else:
            assert "registry.example/repo:candidate-ltsc2019" in create
            assert "registry.example/repo:candidate-ltsc2022" in create
    values["WINDOWS_2019_IMAGE_DIGEST"] = ""
    assert run(script, values).returncode != 0


def test_pipeline_evidence_jobs_use_build_jobs():
    template = Path(__file__).parent / "templates" / "azure-template-e2e-stages.yml"
    stages = yaml.safe_load(template.read_text(encoding="utf-8"))["stages"]
    scan = next(stage for stage in stages if stage.get("stage") == "VulnerabilityScan")
    trivy = next(step for step in scan["jobs"][0]["steps"]
                 if step.get("displayName") == "Compare build and baseline with a shared Trivy DB")
    assert "--report-findings-only" not in trivy["bash"] and not trivy.get("continueOnError")
    windows = next(job for job in scan["jobs"] if job.get("job") == "WindowsQualys")
    assert set(windows["strategy"]["matrix"]) == {"WS2019", "WS2022"}
    assert windows["pool"]["os"] == "windows"
    assert windows["templateContext"]["outputs"][0]["condition"] == "always()"
    assert "WindowsMultiArch_Prometheus_Collector.outputs['sreWindowsManifest.digest']" in windows["variables"]["WINDOWS_MANIFEST_DIGEST"]
    pipeline = yaml.safe_load((Path(__file__).parent.parent / "azure-pipeline-build.yml").read_text(encoding="utf-8"))
    build = next(stage for stage in pipeline["extends"]["parameters"]["stages"] if stage.get("stage") == "Build")
    producer = next(job for job in build["jobs"] if job.get("job") == "WindowsMultiArch_Prometheus_Collector")
    push = next(step for step in producer["steps"] if step.get("name") == "sreWindowsManifest")
    assert "$digest = docker manifest push" in push["powershell"]
    assert "docker manifest create $(WINDOWS_FULL_IMAGE_NAME) `" in push["powershell"]
    assert '"$imageRepository@$windows2019Digest" "$imageRepository@$windows2022Digest"' in push["powershell"]
    assert "$(WINDOWS_FULL_IMAGE_NAME)-$(WINDOWS_2019_BASE_IMAGE_VERSION)" in push["powershell"]
    assert "$(WINDOWS_FULL_IMAGE_NAME)-$(WINDOWS_2022_BASE_IMAGE_VERSION)" in push["powershell"]
    create = push["powershell"].index("docker manifest create")
    assert "if ($LASTEXITCODE -ne 0)" in push["powershell"][create:push["powershell"].index("$digest =")]
    assert "variable=digest;isOutput=true]$digest" in push["powershell"]
    pushes = {
        job["job"]: next(step for step in job["steps"] if step.get("name") == step_name)
        for job, step_name in (
            (next(job for job in build["jobs"] if job.get("job") == "Windows2019_Prometheus_Collector"),
             "pushWindows2019"),
            (next(job for job in build["jobs"] if job.get("job") == "Windows2022_Prometheus_Collector"),
             "pushWindows2022"),
        )
    }
    for job_name, step in pushes.items():
        assert "docker push " in step["powershell"]
        assert "variable=imageDigest;isOutput=true]$imageDigest" in step["powershell"]
        assert f"dependencies.{job_name}.outputs" in producer["variables"][
            f"WINDOWS_{'2019' if '2019' in job_name else '2022'}_IMAGE_DIGEST"
        ]
    scenarios = next(value[0] for stage in stages for key, value in stage.items()
                     if key.startswith("${{ each scenario"))
    scenario_stages = next(stage for stage in stages
                           if any(key.startswith("${{ each scenario") for key in stage))
    scenario_stage = next(iter(scenario_stages.values()))[0]
    assert scenario_stage["dependsOn"] == ["Build", "TestRunnerImage"]
    lock, scenario = scenarios["jobs"]
    for job in (scan["jobs"][0], scenario):
        assert job["templateContext"]["outputs"]
        assert job["templateContext"].get("type", "buildJob") in ("buildJob", "agentJob")
    assert scenarios["lockBehavior"] == "sequential"
    assert lock["templateContext"] == {"type": "releaseJob", "isProduction": False}
    assert lock["environment"] == "Prometheus-Collector-${{ scenario }}"
    assert scenario["dependsOn"] == lock["deployment"]
    private_pool = scenario["pool"]["${{ if or(eq(scenario, 'proxy'), eq(scenario, 'proxy-custom-ca'), eq(scenario, 'ampls-proxy')) }}"]
    for name in ("proxy", "proxy-custom-ca", "ampls-proxy"):
        assert private_pool["name"].replace("${{ scenario }}", name) == f"ama-e2e-private-{name}"
    assert private_pool["image"] == "ci-1es-managed-ubuntu-2204"
    assert scenario["pool"]["${{ else }}"]["name"] == "Azure-Pipelines-CI-Test-EO"
    handoff = lock["strategy"]["runOnce"]["deploy"]["steps"][0]
    assert handoff["name"] == "lockedEnvironment"
    assert '[[ "$ENVIRONMENT_NAME" == "Prometheus-Collector-${{ scenario }}" ]]' in handoff["bash"]
    assert "variable=environmentName;isOutput=true]$ENVIRONMENT_NAME" in handoff["bash"]
    assert scenario["variables"]["scenarioEnvironment"] == (
        "$[ dependencies.LockScenarioEnvironment.outputs"
        "['LockScenarioEnvironment.lockedEnvironment.environmentName'] ]"
    )
    steps = yaml.safe_load((Path(__file__).parent / "templates" /
                            "azure-template-scenario.yml").read_text(encoding="utf-8"))["steps"]
    runner = next(step for step in steps if step.get("displayName") ==
                  "Run authenticated scenario through existing TestKube harness")
    assert runner["env"]["ENVIRONMENT_NAME"] == "$(scenarioEnvironment)"
    approval = next(stage for stage in stages if stage.get("stage") == "ScenarioApproval")
    assert approval["condition"] == "and(succeeded(), eq(variables.IS_SRE_BRANCH, true))"
    assert "VulnerabilityScan" in approval["dependsOn"]
    assert any(isinstance(dependency, dict) and next(iter(dependency)).startswith("${{ each scenario")
               for dependency in approval["dependsOn"])


def test_scanner_stage_uses_one_linux_amd64_scan_and_keeps_windows():
    template = Path(__file__).parent / "templates" / "azure-template-e2e-stages.yml"
    stages = yaml.safe_load(template.read_text(encoding="utf-8"))["stages"]
    stage = next(stage for stage in stages if stage.get("stage") == "VulnerabilityScan")
    assert {job["job"] for job in stage["jobs"]} == {"Scan", "WindowsQualys"}
    linux = next(job for job in stage["jobs"] if job["job"] == "Scan")
    assert linux["templateContext"]["inputs"] == [{
        "input": "pipelineArtifact",
        "artifactName": "$(producerTrivyArtifact)",
        "targetPath": "$(producerTrivyScan)",
    }]
    assert "Linux_Prometheus_Collector.outputs['sreTrivy.artifactName']" in linux["variables"]["producerTrivyArtifact"]
    trivy = next(step for step in linux["steps"]
                 if step.get("displayName") == "Compare build and baseline with a shared Trivy DB")
    qualys = next(step for step in linux["steps"]
                  if step.get("displayName") == "Compare build and baseline Qualys QIDs")
    assert trivy["bash"].count("--platform linux/amd64") == 1
    assert "linux/arm64" not in "\n".join(step.get("bash", "") for step in linux["steps"])
    assert '--producer-scan "$PRODUCER_TRIVY_SCAN"' in trivy["bash"]
    assert '--producer-scan "$PRODUCER_TRIVY_SCAN"' in qualys["bash"]

    windows = next(job for job in stage["jobs"] if job["job"] == "WindowsQualys")
    assert set(windows["strategy"]["matrix"]) == {"WS2019", "WS2022"}
    assert windows["strategy"]["matrix"]["WS2019"]["windowsRelease"] == "2019"
    assert windows["strategy"]["matrix"]["WS2022"]["windowsRelease"] == "2022"
    assert windows["pool"]["os"] == "windows"
    assert "WindowsMultiArch_Prometheus_Collector.outputs['sreWindowsManifest.digest']" in windows["variables"]["WINDOWS_MANIFEST_DIGEST"]
    windows_step = next(step for step in windows["steps"]
                        if step.get("displayName") == "Scan baseline and build images with Windows CoMET")
    assert "--windows-manifest-digest" in windows_step["powershell"]
    assert "--windows-release" in windows_step["powershell"]
    approval = next(stage for stage in stages if stage.get("stage") == "ScenarioApproval")
    aggregate = approval["jobs"][0]
    assert {name for name in aggregate["variables"] if name.startswith("SCAN_ARTIFACT_")} == {
        "SCAN_ARTIFACT_LINUX", "SCAN_ARTIFACT_WS2019", "SCAN_ARTIFACT_WS2022",
    }

    pipeline = yaml.safe_load((Path(__file__).parent.parent / "azure-pipeline-build.yml").read_text(encoding="utf-8"))
    build = next(stage for stage in pipeline["extends"]["parameters"]["stages"] if stage.get("stage") == "Build")
    producer = next(job for job in build["jobs"] if job.get("job") == "Linux_Prometheus_Collector")
    producer_scan = next(step for step in producer["steps"] if step.get("name") == "sreTrivy")
    assert producer_scan["bash"].count("--published-image") == 1
    assert producer_scan["bash"].count("--platform linux/amd64") == 1
    assert "--platform linux/arm64" not in producer_scan["bash"]


def test_scenario_arm64_build_image_requirement_is_retained():
    runner = runpy.run_path(str(Path(__file__).parents[2] / "otelcollector/test/scenarios/run-scenario.py"))
    manifest = "repo@sha256:" + "f" * 64
    images = [
        {"name": "collector", "os": "linux", "arch": arch,
         "ref": "repo@sha256:" + digest * 64, "manifestRef": manifest}
        for arch, digest in (("amd64", "a"), ("arm64", "b"))
    ]
    config = {"requiredByPlatform": {"linux": ["collector"]}}
    _, mapping = runner["image_mapping"](images, ["linux"], ["arm64"], [], config)
    assert mapping == {("collector", "linux"): manifest}
    try:
        runner["image_mapping"](images[:1], ["linux"], ["arm64"], [], config)
    except ValueError as error:
        assert "Missing build image collector/linux/arm64" in str(error)
    else:
        raise AssertionError("The arm64 runtime image requirement was removed")


def test_scenario_run_requires_its_own_environment(tmp_path):
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    for environment, expected in (
        ("Prometheus-Collector-default", "badly formed hexadecimal UUID string"),
        ("Prometheus-Collector-acns", "deployment environment"),
        ("Prometheus-Collector", "deployment environment"),
    ):
        result = subprocess.run(
            [sys.executable, str(script), "run", "--scenario", "default",
             "--run-id", "invalid", "--evidence", str(tmp_path)],
            env={**os.environ, "ENVIRONMENT_NAME": environment},
            text=True, capture_output=True,
        )
        assert result.returncode != 0
        assert expected in result.stderr


def test_scenario_publication_uses_private_evidence_boundary():
    stages_path = Path(__file__).parent / "templates" / "azure-template-e2e-stages.yml"
    stages = yaml.safe_load(stages_path.read_text(encoding="utf-8"))["stages"]
    scenario = next(value[0] for stage in stages for key, value in stage.items()
                    if key.startswith("${{ each scenario"))
    scenario_job = next(job for job in scenario["jobs"] if job.get("job") == "ScenarioTestkube")
    assert scenario_job["templateContext"]["outputs"][0]["targetPath"] == "$(scenarioPublication)"

    template = Path(__file__).parent / "templates" / "azure-template-scenario.yml"
    steps = yaml.safe_load(template.read_text(encoding="utf-8"))["steps"]
    cleanup = next(step for step in steps if step.get("displayName") == "Always remove private scenario evidence")
    assert 'rm -rf -- "$SCENARIO_EVIDENCE-private"' in cleanup["bash"]
    publish_results = next(step for step in steps if step.get("displayName") == "Always publish TestKube JUnit")
    assert publish_results["inputs"]["searchFolder"] == "$(scenarioPublication)"
    publication = next(step for step in steps if step.get("displayName") == "Stage safe scenario evidence")
    assert publication["condition"] == "always()"
    assert publication["env"]["SCENARIO_PUBLICATION"] == "$(scenarioPublication)"
    script = publication["bash"].split("<<'PY'\n", 1)[1].split("\nPY", 1)[0]
    with TemporaryDirectory() as directory:
        source = Path(directory) / "evidence"
        target = Path(directory) / "publication"
        (source / "chart-source").mkdir(parents=True)
        (source / "rendered-chart" / "files").mkdir(parents=True)
        (source / "testkube").mkdir()
        (source / "chart-source" / "values.yaml").write_text("password: scenario-secret\n")
        (source / "rendered-chart" / "files" / "manifests.yaml").write_text("token: scenario-secret\n")
        (source / "commands.log").write_text("Authorization: Bearer scenario-secret\n")
        (source / "commands.json").write_text(json.dumps({"command": ["--password", "scenario-secret"]}))
        (source / "environment.json").write_text(json.dumps({"env": [{"name": "TOKEN", "value": "scenario-secret"}]}))
        (source / "bootstrap.ps1").write_text("$token = 'scenario-secret'\n")
        (source / "result.json").write_text(json.dumps({
            "status": "PASS", "password": "scenario-secret",
            "message": "Authorization: Bearer scenario-secret",
        }))
        (source / "testkube" / "junit.xml").write_text(
            '<testsuite><system-out>password=scenario-secret</system-out></testsuite>'
        )
        subprocess.run([sys.executable, "-c", script, str(source), str(target)], check=True)
        result = json.loads((target / "result.json").read_text(encoding="utf-8"))
        assert result["status"] == "PASS"
        assert result["password"] == "[REDACTED]"
        assert "scenario-secret" not in json.dumps(result)
        assert "[REDACTED]" in (target / "testkube" / "junit.xml").read_text(encoding="utf-8")
        published = [path.relative_to(target).as_posix() for path in target.rglob("*") if path.is_file()]
        assert sorted(published) == ["result.json", "testkube/junit.xml"]


if __name__ == "__main__":
    for test in (
        test_published_image_scan_retains_the_selected_child,
        test_failed_trivy_scan_removes_raw_secret_evidence,
        test_comparison_cli_uses_producer_scan,
        test_trivy_comparison_rejects_native_arm64_evidence,
        test_qualys_compares_complete_reports_without_negative_records,
        test_comparison_cli_reports_findings_and_blocks_incomplete_evidence,
        test_qualys_passes_token_over_stdin,
        test_qualys_failure_retains_only_safe_diagnostic_categories,
        test_qualys_distinguishes_findings_from_inner_scan_failure,
        test_unmatched_qualys_failure_keeps_only_allowlisted_words,
        test_long_workflow_budget_respects_scenario_deadline,
        test_testkube_private_failure_reports_only_safe_connection_reason,
        test_az_account_failure_reports_safe_auth_code,
        test_aggregate_blocks_missing_coverage_source_images_and_scans,
        test_aggregate_uses_only_authoritative_attempts,
        test_scenario_resolves_only_the_producer_manifest,
        test_retained_supported_aks_patch_is_reused,
        test_proxy_update_waits_for_new_exclusions,
        test_linux_qualys_removes_containers_holding_scan_volume_after_failure,
        test_linux_qualys_rejects_non_amd64_producer,
        test_windows_qualys_scanner_uses_process_isolation_without_capturing_output,
        test_windows_qualys_compares_matching_image_children,
        test_windows_qualys_requires_immutable_manifest,
        test_windows_qualys_does_not_remove_existing_scanner_volume,
        test_windows_qualys_cli_reports_findings_and_blocks_errors,
        test_comparison_logging_uses_public_fields,
        test_run_scoped_namespaces_preserve_unowned_fixtures,
        test_settings_restored_after_terminal_workflow_or_failed_write,
        test_scenario_run_requires_its_own_environment,
        test_scenario_budget_starts_before_subscription_lookup,
        test_ca_distrust_wait_and_query_respect_scenario_budget,
        test_controlplane_istio_fixture_is_scoped_and_restored,
    ):
        with TemporaryDirectory() as directory:
            test(Path(directory))
    for test in (
        test_scenario_budget_starts_before_image_resolution,
        test_deployment_polls_its_own_operation,
        test_aks_upgrade_waits_for_requested_version,
        test_timed_out_resource_update_polls_without_resubmitting,
        test_registry_retries_respect_scenario_budget,
        test_annotation_negative_controls_expose_metrics,
        test_compare_reports_open_new_and_absent_findings,
        test_candidate_workflow_rendering,
        test_mip_false_settings_selects_configprocessing_workflow,
        test_health_monitor_target_marker_preserves_reference_rules_and_ingestion,
        test_reference_app_starts_python_before_go,
        test_windows_reference_app_does_not_run_performance_load,
        test_retina_health_checks_run_only_on_retina_scenario,
        test_restart_collectors_waits_for_allocator,
        test_restart_collectors_aborts_if_allocator_unavailable,
        test_retained_ampls_fixture_is_not_reinitialized,
        test_ingestion_uses_network_probe_job_when_present,
        test_reused_ampls_runs_private_and_me_proofs,
        test_network_probe_monitor_cleans_only_legacy_and_run_owned_resources,
        test_workflow_hold_and_unsettled_cleanup_fail_closed,
        test_run_suite_failed_settlement_remains_unsettled,
        test_acns_probe_cleanup_is_required_before_restoration,
        test_settlement_retries_abort_until_execution_is_terminal,
        test_execute_unsettled_workflow_keeps_hold_and_skips_restoration,
        test_scenario_package_feed_auth_precedes_pip_install,
        test_pipeline_evidence_jobs_use_build_jobs,
        test_scanner_stage_uses_one_linux_amd64_scan_and_keeps_windows,
        test_scenario_arm64_build_image_requirement_is_retained,
        test_scenario_publication_uses_private_evidence_boundary,
    ):
        test()
    if shutil.which("pwsh") or shutil.which("powershell"):
        test_rbac_bootstrap_tracks_latest_scenario_deployment()
    if os.name == "nt":
        with TemporaryDirectory() as directory:
            test_windows_push_and_manifest_recovery(Path(directory))
    else:
        for test in (test_scenario_azure_cli_refresh_serialization,
                     test_scenario_azure_cli_refresh_stops_on_exit_and_cancel):
            with TemporaryDirectory() as directory:
                test(Path(directory))
        test_sre_image_tags_follow_normal_pipeline_rules()
