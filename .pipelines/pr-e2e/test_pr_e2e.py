import hashlib
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest import SkipTest
from unittest.mock import patch

import pytest
import yaml
import scan_qualys
import scan_trivy
from scan_trivy import compare, main, print_comparison, scan_published_image


def test_native_inventory_function_handles_empty_candidate_under_nounset():
    template = yaml.safe_load(
        (Path(__file__).parent / "templates" / "azure-template-e2e-stages.yml").read_text(encoding="utf-8"))
    stage = next(stage for stage in template["stages"] if stage.get("stage") == "VulnerabilityScan")
    step = next(step for step in stage["jobs"][0]["steps"]
                if step.get("displayName") == "Report native advisory coverage for Linux images")
    function = step["bash"].split("scan_native() {", 1)[1].split('candidate_image=', 1)[0]
    script = ('set -u\ninventory=/tmp\nblocked() { printf "%s\\n" "$3"; }\n'
              + 'scan_native() {' + function + '\nscan_native linux/amd64 ""\n')
    result = subprocess.run(["bash", "-s"], input=script.encode(), capture_output=True)
    assert result.returncode != 0
    assert b"candidate image digest unavailable" in result.stdout


def test_native_inventory_command_failure_fails_the_step():
    template = yaml.safe_load(
        (Path(__file__).parent / "templates" / "azure-template-e2e-stages.yml").read_text(encoding="utf-8"))
    stage = next(stage for stage in template["stages"] if stage.get("stage") == "VulnerabilityScan")
    step = next(step for step in stage["jobs"][0]["steps"]
                if step.get("displayName") == "Report native advisory coverage for Linux images")
    function = step["bash"].split("scan_native() {", 1)[1].split('candidate_image=', 1)[0]
    blocked = step["bash"].split("blocked() {", 1)[1].split("scan_native() {", 1)[0]
    for missing_jq in (False, True):
        if not missing_jq and not shutil.which("jq"):
            continue
        script = ('set -u\ninventory=/tmp\nPYTHON=false\nSCAN_TOOLS=/tmp\nPRODUCER_TRIVY_SCAN=/tmp\n'
                  + ('jq() { return 1; }\n' if missing_jq else '')
                  + 'blocked() {' + blocked + '\nscan_native() {' + function
                  + '\nscan_native linux/amd64 image\n')
        result = subprocess.run(["bash", "-s"], input=script.encode(), capture_output=True)
        assert result.returncode != 0
        line = next(line for line in result.stdout.decode().splitlines()
                    if line.startswith("NATIVE_ADVISORY_REPORT "))
        report = json.loads(line.removeprefix("NATIVE_ADVISORY_REPORT "))
        assert report["verdict"] == "BLOCKED"
        if not missing_jq:
            assert report["image"] == "image"
            assert report["platform"] == "linux/amd64"
            assert report["gap"] == "full Trivy package inventory unavailable"


def test_windows_native_command_failure_fails_the_step(tmp_path):
    powershell = shutil.which("pwsh") or shutil.which("powershell")
    if not powershell:
        raise SkipTest("PowerShell is required for the Windows step")
    template = yaml.safe_load(
        (Path(__file__).parent / "templates" / "azure-template-e2e-stages.yml").read_text(encoding="utf-8"))
    stage = next(stage for stage in template["stages"] if stage.get("stage") == "VulnerabilityScan")
    job = next(job for job in stage["jobs"] if job.get("job") == "WindowsQualys")
    step = next(step for step in job["steps"]
                if step.get("displayName") == "Report native advisory coverage for Windows images")
    setup = """
function python {
    if ($args[0] -eq '-c' -or $args[0] -eq '-') {
        $global:LASTEXITCODE = [int]($env:FAIL_STEP -eq 'resolve')
        if ($global:LASTEXITCODE -eq 0) { 'example@sha256:abc' }
    } else {
        $global:LASTEXITCODE = [int]($env:FAIL_STEP -eq 'report')
        if ($global:LASTEXITCODE -eq 0) {
            $index = [array]::IndexOf($args, '--output')
            if ($index -lt 0) { $global:LASTEXITCODE = 1; return }
            Set-Content -LiteralPath $args[$index + 1] -Value '{}'
        }
    }
}
function docker {
    $global:LASTEXITCODE = [int]($env:FAIL_STEP -eq $args[0])
    if ($args[0] -eq 'image') { 'sha256:abc' }
}
"""
    for failure in ("resolve", "pull", "report", ""):
        publication = tmp_path / (failure or "success")
        result = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", setup + step["powershell"]],
            env={**os.environ, "FAIL_STEP": failure, "WINDOWS_MANIFEST_DIGEST": "digest",
                 "WINDOWS_RELEASE": "2019", "BUILD_SOURCESDIRECTORY": "sources",
                 "SCAN_PUBLICATION": str(publication)},
            capture_output=True, text=True,
        )
        assert (result.returncode != 0) == bool(failure), result.stdout + result.stderr
        if failure == "report":
            line = next(line for line in result.stdout.splitlines()
                        if line.startswith("NATIVE_ADVISORY_REPORT "))
            report = json.loads(line.removeprefix("NATIVE_ADVISORY_REPORT "))
            assert report["verdict"] == "BLOCKED"
            assert report["image"] == "example@sha256:abc"
            assert report["platform"] == "windows/amd64"
            assert report["gap"] == "native advisory reporter invocation failed"
        if not failure:
            assert (publication / "native-advisories" / "windows-2019.json").is_file()


def test_windows_native_resolver_runs_in_windows_powershell(tmp_path):
    powershell = shutil.which("powershell.exe")
    if not powershell:
        raise SkipTest("Windows PowerShell is required")
    template = yaml.safe_load(
        (Path(__file__).parent / "templates" / "azure-template-e2e-stages.yml").read_text(encoding="utf-8"))
    stage = next(stage for stage in template["stages"] if stage.get("stage") == "VulnerabilityScan")
    job = next(job for job in stage["jobs"] if job.get("job") == "WindowsQualys")
    step = next(step for step in job["steps"]
                if step.get("displayName") == "Report native advisory coverage for Windows images")
    scan = tmp_path / "sources" / ".pipelines" / "pr-e2e" / "scan"
    scan.mkdir(parents=True)
    (scan / "scan_trivy.py").write_text(
        "def resolve_tag(kind, digest):\n"
        "    assert kind == 'collector' and digest == 'manifest'\n"
        "    return [{'os': 'windows', 'arch': 'amd64', 'osVersion': '10.0.' + build + '.1', "
        "'ref': 'child-' + release} for release, build in [('2019', '17763'), ('2022', '20348')]]\n")
    (scan / "native_advisories.py").write_text(
        "import json, pathlib, sys\n"
        "pathlib.Path(sys.argv[sys.argv.index('--output') + 1]).write_text("
        "json.dumps({'image': sys.argv[sys.argv.index('--image') + 1]}))\n")
    docker = """
function docker {
    $global:LASTEXITCODE = 0
    if ($args[0] -eq 'image') { 'sha256:abc' }
}
"""
    for release in ("2019", "2022"):
        publication = tmp_path / release
        result = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", docker + step["powershell"]],
            env={**os.environ, "WINDOWS_MANIFEST_DIGEST": "manifest",
                 "WINDOWS_RELEASE": release, "BUILD_SOURCESDIRECTORY": str(tmp_path / "sources"),
                 "SCAN_PUBLICATION": str(publication)},
            capture_output=True, text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        report = json.loads((publication / "native-advisories" / f"windows-{release}.json").read_text())
        assert report["image"] == f"child-{release}"


def test_published_image_scan_retains_the_selected_child(tmp_path):
    images = [
        {"os": "linux", "arch": "amd64", "ref": "repo@sha256:" + "a" * 64},
        {"os": "linux", "arch": "arm64", "ref": "repo@sha256:" + "b" * 64},
    ]
    image = "containerinsightsprod.azurecr.io/public/azuremonitor/containerinsights/cidev/prometheus-collector/images:tag"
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

    resolve_tag.assert_called_once_with("collector", "tag")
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
    assert compare(baseline, output)["verdict"] == "PASS"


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


def test_compare_reports_findings_but_blocks_incomplete_coverage():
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
    assert [row["status"] for row in result["baselineFindings"]] == ["OPEN"]
    assert [finding["status"] for finding in result["newFindings"]] == ["NEW"]

    incomplete_candidate = (metadata, {"Results": [{
        "Target": "opt/example", "Class": "os-pkgs", "Type": "alpine", "Packages": [],
    }]}, [])
    with patch("scan_trivy.load", side_effect=[baseline, incomplete_candidate]):
        result = compare(Path("baseline"), Path("candidate"))
    assert result["verdict"] == "BLOCKED"
    assert result["unresolvedFindings"][0]["status"] == "NOT_REPORTED"


def test_comparison_cli_reports_findings_and_blocks_incomplete_evidence(tmp_path):
    args = ["--baseline-image", "baseline", "--producer-scan", str(tmp_path / "producer"),
            "--platform", "linux/amd64", "--output", str(tmp_path / "comparison")]
    for verdict, expected, status in (("FINDINGS", 0, "OPEN"), ("BLOCKED", 2, "NOT_REPORTED")):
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
    assert "--min-severity-results 11 " in command[command.index("-c") + 1]
    assert token not in command and kwargs["input"] == token + "\n"
    assert hasattr(kwargs["stdout"], "write") and kwargs["stderr"] is subprocess.STDOUT
    assert any(command[:3] == ["docker", "image", "rm"] for command, _ in calls)
    assert not (directory / "scan.log").exists()
    assert private_logs and all(not path.exists() and directory not in path.parents for path in private_logs)
    report.assert_called_once_with(directory)


def test_qualys_failure_retains_only_safe_diagnostic_categories(tmp_path, capsys):
    token = "private-oidc-token"

    def fake_run(command, **kwargs):
        if command[:2] == ["docker", "run"]:
            kwargs["stdout"].write(
                f"Unauthorized token {token} eyJa.b.c\nQScanUtil exited with error 255\n"
                "password=arbitrary-secret\n")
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
    captured = capsys.readouterr()
    printed = captured.out + captured.err
    assert token not in printed and "eyJa" not in printed and "arbitrary-secret" not in printed
    assert list(evidence.iterdir()) == [evidence / "metadata.json"]


def test_unmatched_qualys_failure_keeps_only_allowlisted_words(tmp_path):
    token = "eyJhbGciOi.eyJzdWIi.c2lnbmF0dXJl"
    leaks = ["eyJhbGciOi", "https://qualys.example/api?sig=AbC123", "/comet/private", "HfQkZrTbWx", "hunter", "ACMEPASS"]

    def fake_run(command, **kwargs):
        if command[:2] == ["docker", "run"]:
            kwargs["stdout"].write(f"INFO: Starting scan {token}\n"
                                   f"ERROR: request to {leaks[1]} returned 503 for {leaks[2]} key {leaks[3]}\n"
                                   f"password {leaks[4]} secret {leaks[5]}\n"
                                   "Error: unexpected value while parsing the json report at line 1 column 134\n")
            return SimpleNamespace(returncode=255)
        return SimpleNamespace(returncode=0, stdout="linux/amd64")

    evidence = tmp_path / "failed"
    with patch("scan_qualys.oidc_token", return_value=token), \
            patch("scan_qualys.subprocess.run", side_effect=fake_run):
        try:
            scan_qualys.scan("repo@sha256:" + "a" * 64, evidence, "volume")
        except ValueError as error:
            assert "source: scanner, 4 output lines" in str(error)
        else:
            raise AssertionError("Scanner error was accepted")
    metadata = json.loads((evidence / "metadata.json").read_text())
    assert metadata["redactedTail"] == ["INFO: Starting scan *", "ERROR: request to * returned 503 for * key *", "* * * *",
                                        "Error: unexpected value while parsing the json report at line 1 column 134"]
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
    arm_image = "repo@sha256:" + "f" * 64
    index_image = "repo@sha256:" + "c" * 64
    windows2022 = "repo@sha256:" + "9" * 64
    windows_index = "repo@sha256:" + "8" * 64
    (scenario / "images.json").write_text(json.dumps([
        {"name": "collector", "os": "linux", "arch": "amd64", "ref": image, "indexRef": index_image},
        {"name": "collector", "os": "linux", "arch": "arm64", "ref": arm_image, "indexRef": index_image},
        {"name": "collector", "os": "windows", "arch": "amd64", "ref": windows2022,
         "indexRef": windows_index, "osVersion": "10.0.20348.123"}
    ]))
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
            {"component": "collector", "os": "linux", "arch": "arm64",
             "image": arm_image, "imageID": "containerd://" + arm_image},
            {"component": "collector", "os": "windows", "arch": "amd64",
             "kernel": "10.0.20348.456", "image": windows2022, "imageID": "containerd://" + windows2022},
        ]))
    scopes = [
        "Linux/amd64 collector HIGH/CRITICAL/MEDIUM findings with fixes; not full image clearance",
        "Linux/amd64 collector Qualys QIDs; not full image clearance",
        "Windows Server 2019/amd64 collector Qualys QIDs; not full image clearance",
        "Windows Server 2022/amd64 collector Qualys QIDs; not full image clearance",
    ]
    scans = []
    windows2019 = "repo@sha256:" + "e" * 64
    for index, scope in enumerate(scopes):
        scan = evidence / f"vulnerability-{index}"
        scan.mkdir()
        path = scan / "comparison.json"
        path.write_text(json.dumps({"scope": scope, "verdict": "FINDINGS", "candidate": {
            "image": windows2019 if index == 2 else windows2022 if index == 3 else image}}))
        scans.append(path)
    native = evidence / "vulnerability-0" / "native-advisories"
    native.mkdir()
    native_report = {"image": image, "platform": "linux/amd64", "verdict": "FAIL",
                     "coverage": "Not exhaustive", "coverageGaps": [{"package": "metricsext2", "gap": "incomplete"}],
                     "confirmed": [
                         {"package": "metricsext2", "component": "zlib", "advisory": "CVE-2026-27171"}]}
    (native / "linux-amd64.json").write_text(json.dumps(native_report))
    for name, platform, native_image in (("linux-arm64.json", "linux/arm64", arm_image),
                                         ("windows-2019.json", "windows/amd64", windows2019),
                                         ("windows-2022.json", "windows/amd64", windows2022)):
        (native / name).write_text(json.dumps(
            {"image": native_image, "platform": platform, "verdict": "BLOCKED",
             "coverage": "Not exhaustive", "coverageGaps": [], "confirmed": []}))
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
        "resolve_tag": lambda *_: [{"ref": ref, "os": "windows", "arch": "amd64"}
                                  for ref in (windows2022, windows2019)],
        "load": lambda path: {} if path == Path(".") else json.loads(path.read_text()),
    }), redirect_stdout(StringIO()):
        cases = ({}, {"settings": {}}, {"sourceSha": "c" * 40},
                 {"coverageGaps": {}}, {"ingestion": {"status": "fresh", "marker": "other"}},
                 {"resources": {"retained": False}}, {"suites": {"health": {"status": "failed"}}})
        for index, change in enumerate(cases):
            (scenario / "result.json").write_text(json.dumps(dict(result, **change)))
            args.output = tmp_path / f"report-{index}.json"
            assert aggregate(args) == int(index != 0)
        first = json.loads((tmp_path / "report-0.json").read_text())
        assert native_report in first["nativeAdvisories"]
        assert "Native advisory findings (supplementary; not exhaustive)" in first["vulnerabilityFindings"]
        (scenario / "result.json").write_text(json.dumps(result))
        for phase in ("before", "after"):
            path = scenario / f"images-{phase}.json"
            runtime = json.loads(path.read_text())
            for row in runtime:
                if row["os"] == "linux":
                    row["imageID"] = "containerd://" + index_image
                else:
                    row["imageID"] = "containerd://" + windows_index
            path.write_text(json.dumps(runtime))
        args.output = tmp_path / "index-runtime.json"
        assert aggregate(args) == 0
        path = scenario / "images-after.json"
        runtime = json.loads(path.read_text())
        runtime[-1]["kernel"] = "10.0.17763.456"
        path.write_text(json.dumps(runtime))
        path = scenario / "images-before.json"
        before_runtime = json.loads(path.read_text())
        before_runtime[-1]["kernel"] = "10.0.17763.456"
        path.write_text(json.dumps(before_runtime))
        args.output = tmp_path / "wrong-windows-runtime.json"
        assert aggregate(args) == 1
        for phase in ("before", "after"):
            path = scenario / f"images-{phase}.json"
            runtime = json.loads(path.read_text())
            for row in runtime:
                row["imageID"] = "containerd://" + row["image"]
                if row["os"] == "windows":
                    row["kernel"] = "10.0.20348.456"
            path.write_text(json.dumps(runtime))
        for name, wrong_image in (("linux-amd64.json", windows2019), ("linux-arm64.json", image),
                                  ("windows-2019.json", image),
                                  ("windows-2022.json", windows2019)):
            path = native / name
            contents = path.read_text()
            path.write_text(json.dumps({**json.loads(contents), "image": wrong_image}))
            args.output = tmp_path / f"wrong-native-{name}"
            assert aggregate(args) == 1
            path.write_text(contents)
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
        (scenario / "result.json").write_text(json.dumps(result))
        missing_native = native / "windows-2022.json"
        contents = missing_native.read_text()
        missing_native.unlink()
        args.output = tmp_path / "missing-native.json"
        assert aggregate(args) == 1
        assert "Missing or duplicate native advisory report: windows-2022.json" in json.loads(
            args.output.read_text())["scanEvidenceGaps"]
        missing_native.write_text(contents)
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
        scans[0].write_text(json.dumps({"scope": scopes[0], "verdict": "FINDINGS",
                                      "candidate": {"image": "repo@sha256:" + "c" * 64}}))
        args.output = tmp_path / "wrong-image.json"
        assert aggregate(args) == 1
        scans[0].unlink()
        args.output = tmp_path / "missing-scan.json"
        assert aggregate(args) == 1
        assert json.loads(args.output.read_text())["scanEvidenceGaps"]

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
    assert "--min-severity-results 11 " in command[command.index("-Command") + 1]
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


def test_qualys_missing_candidate_qid_policy():
    metadata = {"VULNSIGS_VERSION": "sig", "AGENT_MANIFEST_VERSION": "manifest"}
    baseline = (metadata, {"1", "2"}, set(), {"1", "2"})
    candidate = (metadata, set(), {"2"}, set())
    with patch("scan_qualys.report", side_effect=[baseline, candidate]):
        windows = scan_qualys.compare(Path("baseline"), Path("candidate"), "before", "after", "2019")
    assert windows["verdict"] == "COMPLETE"
    assert windows["qids"] == [
        {"qid": "1", "status": "CLOSED", "closureEvidence": "assumed superseded; not reported"},
        {"qid": "2", "status": "CLOSED"},
    ]
    assert "assumed superseded" in windows["policy"]

    with patch("scan_qualys.report", side_effect=[baseline, candidate]):
        linux = scan_qualys.compare(Path("baseline"), Path("candidate"), "before", "after")
    assert linux["verdict"] == "BLOCKED"
    assert linux["qids"][0]["status"] == "NOT_REPORTED"

    with patch("scan_qualys.report", side_effect=[candidate, baseline]):
        windows = scan_qualys.compare(Path("baseline"), Path("candidate"), "before", "after", "2022")
    assert windows["verdict"] == "BLOCKED"
    assert windows["qids"][0]["status"] == "BASELINE_NOT_REPORTED"


def test_windows_qualys_only_assumes_truly_absent_qids(tmp_path):
    baseline, candidate = tmp_path / "baseline", tmp_path / "candidate"
    for directory, vulns in (
            (baseline, [("1", "v"), ("2", "v"), ("3", "v")]),
            (candidate, [("2", "u"), ("3", "n")])):
        directory.mkdir()
        entries = "".join(f"<VULN><QID>{qid}</QID><FLAGS>{flag}</FLAGS></VULN>" for qid, flag in vulns)
        (directory / "result.xml").write_text(
            "<HOST><PARTIAL_REPORT_FLAG>false</PARTIAL_REPORT_FLAG><SCA_SCAN_ENABLED>true</SCA_SCAN_ENABLED>"
            "<OS>Windows</OS><VULNSIGS_VERSION>sig</VULNSIGS_VERSION>"
            "<AGENT_MANIFEST_VERSION>manifest</AGENT_MANIFEST_VERSION><REPORT_GENERATED_DATE>now</REPORT_GENERATED_DATE>"
            f"{entries}</HOST>", encoding="utf-8")
        (directory / "result.json").write_text("{}", encoding="utf-8")
    result = scan_qualys.compare(baseline, candidate, "before", "after", "2019")
    assert result["verdict"] == "BLOCKED"
    assert result["qids"] == [
        {"qid": "1", "status": "CLOSED", "closureEvidence": "assumed superseded; not reported"},
        {"qid": "2", "status": "NOT_REPORTED"},
        {"qid": "3", "status": "NOT_REPORTED"},
    ]
    report = candidate / "result.xml"
    report.write_text(report.read_text().replace("</HOST>", "<VULNS_NOT_FOUND><Q>2</Q></VULNS_NOT_FOUND></HOST>"))
    with pytest.raises(ValueError, match="both.*reported.*not found"):
        scan_qualys.compare(baseline, candidate, "before", "after", "2019")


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

    linux_args = ["scan_qualys.py", "--baseline-image", "baseline", "--producer-scan", str(tmp_path),
                  "--output", str(tmp_path / "linux")]
    result = {"verdict": "BLOCKED", "scope": "Linux/amd64", "notCovered": [],
              "qids": [{"qid": "2", "status": "NOT_REPORTED"}]}
    with patch("sys.argv", linux_args), patch("scan_qualys.run", return_value=result), \
            redirect_stdout(StringIO()) as text:
        assert scan_qualys.main() == 2
    assert '"status": "NOT_REPORTED"' in text.getvalue()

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
    assert 'GOTOOLCHAIN="$(go env GOVERSION)"' not in step["shell"]
    assert "selected" in step["shell"] and "--junit-report=/data/reports/junit.xml" in step["shell"]
    assert spec["steps"][-1]["condition"] == "always" and "artifacts" in spec["steps"][-1]
    query_source = (testkube / "testkube-test-crs.yaml").read_text(encoding="utf-8")
    query = render(query_source, "querymetrics", sha, image, "managed-acns", {"EXPECTED_CLUSTER": "cluster"})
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


def test_retained_ampls_fixture_is_not_reinitialized():
    script = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"
    initialize = runpy.run_path(str(script))["initialize_ampls"]
    outputs = {key: "/" + key for key in ("clusterId", "dceId", "dcrId", "ruleAssociationId",
                                          "configurationAssociationId")}
    for reused, enabled, expected in ((True, False, 0), (True, True, 0), (False, False, 3),
                                      (False, True, 4)):
        calls = []
        initialize(SimpleNamespace(reused=reused, az=lambda *args: calls.append(args)), outputs, enabled)
        assert len(calls) == expected
        assert (enabled and not reused) == any(
            "metrics.enabled=false" in call[-1] for call in calls)


def test_error_config_variants_apply_node_error_configmaps():
    settings = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "settings"
    variants, _ = runpy.run_path(str(settings.parent / "run-scenario.py"))["catalog"](settings)
    for variant in variants.values():
        if "config-processing-common-with-error-config-maps" in variant["ginkgoLabels"]:
            names = {Path(path).name for path in variant["configmaps"]}
            assert "ama-metrics-prometheus-config-node-configmap-errors.yaml" in names, variant["id"]
            if "windows" in variant["platforms"]:
                assert "ama-metrics-prometheus-config-node-windows-configmap-errors.yaml" in names, variant["id"]


def test_network_probe_monitor_isolated_from_preexisting_resources():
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
                    return (f"servicemonitor.azmonitoring.coreos.com/{name}"
                            if name in self.existing else "")
                return {"spec": self.monitor["spec"]}
            if args[0] in {"create", "apply"}:
                self.monitor = yaml.safe_load(data)
                self.existing.add(self.network_probe_name)
            elif args[0] == "delete" and "servicemonitors.azmonitoring.coreos.com" in args:
                self.existing.discard(args[2])
            return ""

    legacy = FakeHost("scenario-network-probe")
    module["network_probe_monitor"](legacy, run_id)
    assert legacy.network_probe_name in legacy.existing
    module["cleanup_reference_apps"](legacy)
    assert legacy.existing == {"scenario-network-probe"}
    legacy_deletes = [args for args, _ in legacy.calls
                      if args[0] == "delete" and "servicemonitors.azmonitoring.coreos.com" in args]
    assert len(legacy_deletes) == 1 and legacy.network_probe_name in legacy_deletes[0]

    occupied = FakeHost("scenario-network-probe-" + hashlib.sha256(
        run_id.encode("utf-8")).hexdigest()[:16])
    try:
        module["network_probe_monitor"](occupied, run_id)
    except RuntimeError as error:
        assert "refusing to overwrite" in str(error)
    else:
        raise AssertionError("An existing run-specific monitor was overwritten")
    module["cleanup_reference_apps"](occupied)
    assert not any(args[0] == "delete" and "servicemonitors.azmonitoring.coreos.com" in args
                   for args, _ in occupied.calls)

    owned = FakeHost()
    module["network_probe_monitor"](owned, run_id)
    assert owned.monitor["metadata"]["name"] == owned.network_probe_name
    assert {"action": "replace", "targetLabel": "job", "replacement": owned.network_probe_name} in \
        owned.monitor["spec"]["endpoints"][0]["relabelings"]
    assert owned.created_network_probe_monitor
    module["cleanup_reference_apps"](owned)
    monitor_deletes = [args for args, _ in owned.calls
                       if args[0] == "delete" and "servicemonitors.azmonitoring.coreos.com" in args]
    assert len(monitor_deletes) == 1 and owned.network_probe_name in monitor_deletes[0]
    assert not owned.created_network_probe_monitor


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
    assert "$(WINDOWS_FULL_IMAGE_NAME)-$(WINDOWS_2019_BASE_IMAGE_VERSION)" not in push["powershell"]
    assert "$(WINDOWS_FULL_IMAGE_NAME)-$(WINDOWS_2022_BASE_IMAGE_VERSION)" not in push["powershell"]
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
        assert "$pushOutput = docker push " in step["powershell"]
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
    # Scenarios outlive the 10-minute pipeline OIDC assertion (AADSTS700024 in 133930 acns-cilium).
    assert runner["inputs"]["keepAzSessionActive"] is True
    approval = next(stage for stage in stages if stage.get("stage") == "ScenarioApproval")
    assert approval["condition"] == "and(succeeded(), eq(variables.IS_SRE_BRANCH, true))"
    assert "VulnerabilityScan" in approval["dependsOn"]
    assert any(isinstance(dependency, dict) and next(iter(dependency)).startswith("${{ each scenario")
               for dependency in approval["dependsOn"])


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
    with TemporaryDirectory() as directory:
        tmp_path = Path(directory)
        test_published_image_scan_retains_the_selected_child(tmp_path)
        test_comparison_cli_uses_producer_scan(tmp_path)
        test_compare_reports_findings_but_blocks_incomplete_coverage()
        test_comparison_cli_reports_findings_and_blocks_incomplete_evidence(tmp_path)
        test_qualys_passes_token_over_stdin(tmp_path)
        test_linux_qualys_removes_containers_holding_scan_volume_after_failure(tmp_path)
        test_windows_qualys_scanner_uses_process_isolation_without_capturing_output(tmp_path)
        test_windows_qualys_compares_matching_image_children(tmp_path)
        test_windows_qualys_requires_immutable_manifest(tmp_path)
        test_windows_qualys_does_not_remove_existing_scanner_volume(tmp_path)
        test_windows_qualys_cli_reports_findings_and_blocks_errors(tmp_path)
        test_comparison_logging_uses_public_fields(tmp_path)
        test_candidate_workflow_rendering()
        test_retained_ampls_fixture_is_not_reinitialized()
        test_error_config_variants_apply_node_error_configmaps()
        test_network_probe_monitor_isolated_from_preexisting_resources()
        test_scenario_package_feed_auth_precedes_pip_install()
        test_pipeline_evidence_jobs_use_build_jobs()
        test_scenario_publication_uses_private_evidence_boundary()
