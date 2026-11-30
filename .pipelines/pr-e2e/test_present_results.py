import json
import subprocess
import sys
from pathlib import Path


SCRIPT = Path(__file__).with_name("present_results.py")


def write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def test_report_preserves_run_status_and_missing_evidence(tmp_path):
    build = {
        "id": 133856,
        "sourceVersion": "a" * 40,
        "_links": {"web": {"href": "https://example.test/build/133856"}},
    }
    matrix = {"scenarios": [{"id": name} for name in ("default", "proxy", "otlp", "acns")]}
    timeline = {"records": [
        {"type": "Stage", "name": "Scenario default", "state": "completed", "result": "succeeded"},
        {"type": "Stage", "name": "Scenario proxy", "state": "completed", "result": "failed"},
        {"type": "Stage", "name": "Scenario otlp", "state": "completed", "result": "skipped"},
        {"type": "Stage", "name": "Compare build and baseline vulnerabilities",
         "state": "completed", "result": "failed"},
        {"type": "Stage", "name": "Verify aggregate scenario evidence", "state": "completed", "result": "skipped"},
    ]}
    for name, value in (("build.json", build), ("timeline.json", timeline), ("matrix.json", matrix)):
        write(tmp_path / name, value)
    evidence = tmp_path / "vulnerability-scan-133856-job" / "trivy"
    evidence.mkdir(parents=True)
    write(evidence / "comparison.json", {
        "scope": "Linux/amd64 collector HIGH/CRITICAL/MEDIUM findings with fixes; not full image clearance",
        "verdict": "FINDINGS",
    })
    windows = tmp_path / "vulnerability-windows-133856-job"
    windows.mkdir()
    write(windows / "comparison.json", {
        "scope": "Windows Server 2019/amd64 collector Qualys QIDs; not full image clearance",
        "verdict": "COMPLETE",
    })
    native = windows / "native-advisories"
    native.mkdir()
    write(native / "windows-2019.json", {
        "verdict": "FAIL",
        "coverageGaps": [{"package": "example", "gap": "incomplete"}],
        "confirmed": [{"package": "example", "advisory": "CVE-2026-1234"}],
    })
    output = tmp_path / "summary.md"
    result = subprocess.run([
        sys.executable, str(SCRIPT), "--build", str(tmp_path / "build.json"),
        "--timeline", str(tmp_path / "timeline.json"), "--matrix", str(tmp_path / "matrix.json"),
        "--pr-url", "https://github.com/Azure/prometheus-collector/pull/1824",
        "--pr-head", "b" * 40, "--evidence", str(tmp_path), "--output", str(output),
    ], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    report = output.read_text(encoding="utf-8")
    for expected in (
        "| default | PASSED |", "| proxy | FAILED |", "| otlp | SKIPPED |",
        "| acns | NOT REPORTED |", "Scanner stage: **FAILED**", "| Linux Trivy | FINDINGS |",
        "| Linux Qualys | NOT REPORTED |", "| Windows 2019 Qualys | COMPLETE |",
        "| Windows 2019 | FAIL | 1 | 1 |", "| Linux arm64 | NOT REPORTED | NOT REPORTED | NOT REPORTED |",
        "Aggregate evidence stage: **SKIPPED**",
        "Human approval is required", "this run is not exact-PR-head validation",
        "https://github.com/Azure/prometheus-collector/pull/1824",
    ):
        assert expected in report


def test_duplicate_comparisons_and_invalid_links_are_not_success(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("present_results", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in ("one", "two"):
        folder = tmp_path / f"vulnerability-scan-12-{name}"
        folder.mkdir()
        write(folder / "comparison.json", {"scope": module.SCOPES[0][1], "verdict": "PASS"})
    comparisons, _, errors = module.comparisons(tmp_path, "12")
    assert len(comparisons[module.SCOPES[0][1]]) == 2
    assert not errors
    broken = tmp_path / "vulnerability-scan-12-broken"
    broken.mkdir()
    (broken / "comparison.json").write_text("{", encoding="utf-8")
    report = module.render(
        {"id": 12, "sourceVersion": "a" * 40, "_links": {"web": {"href": "https://example.test/run"}}},
        {"records": []}, {"scenarios": [{"id": "default"}]},
        "https://example.test/pull/1", "a" * 40, tmp_path,
    )
    assert "| Linux Trivy | AMBIGUOUS |" in report
    assert "Unreadable or malformed scan reports: 1." in report
    windows = tmp_path / "vulnerability-windows-12-one" / "native-advisories"
    windows.mkdir(parents=True)
    write(windows / "windows-2019.json", {"verdict": [], "coverageGaps": None, "confirmed": []})
    report = module.render(
        {"id": 12, "sourceVersion": "a" * 40, "_links": {"web": {"href": "https://example.test/run"}}},
        {"records": []}, {"scenarios": [{"id": "default"}]},
        "https://example.test/pull/1", "a" * 40, tmp_path,
    )
    assert "| Windows 2019 | INVALID | NOT REPORTED | 0 |" in report
    try:
        module.https_url("http://example.test/review")
    except ValueError:
        pass
    else:
        raise AssertionError("non-HTTPS review link accepted")
