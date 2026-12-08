import base64
import copy
import hashlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
import json
import os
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
from scan_trivy import compare


LINUX_ARCHITECTURE_POLICY = (
    "Linux/amd64 findings apply to Linux/arm64 by policy; "
    "Linux/arm64 was not independently scanned and equivalence is unverified"
)


def test_compare_reports_open_new_and_absent_findings():
    metadata = {
        "version": "0.76.2", "dbUpdatedAt": "2026-01-01T00:00:00+00:00",
        "platform": "linux/amd64",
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

    mismatched = ({**metadata, "dbUpdatedAt": "2026-01-02T00:00:00+00:00"}, data, [])
    with patch("scan_trivy.load", side_effect=[baseline, mismatched]):
        try:
            compare(Path("baseline"), Path("candidate"))
        except ValueError as error:
            assert "Incomparable" in str(error)
        else:
            raise AssertionError("Mismatched scan databases were accepted")


def test_qualys_compares_complete_reports_without_negative_records(tmp_path):
    root = tmp_path / "qualys-comparison"
    root.mkdir()
    baseline, candidate = root / "baseline", root / "candidate"
    for directory, qids in ((baseline, (101, 102)), (candidate, (102, 103))):
        directory.mkdir()
        (directory / "result.json").write_text(json.dumps({"vulnerabilities": [] if directory == candidate else [
            {"id": "102", "severity": 7.8}]}))
        (directory / "result.xml").write_text(
            "<HOST><PARTIAL_REPORT_FLAG>false</PARTIAL_REPORT_FLAG><SCA_SCAN_ENABLED>true</SCA_SCAN_ENABLED>"
            "<OS>Linux</OS><VULNSIGS_VERSION>1</VULNSIGS_VERSION><AGENT_MANIFEST_VERSION>1</AGENT_MANIFEST_VERSION>"
            "<REPORT_GENERATED_DATE>now</REPORT_GENERATED_DATE>"
            + "".join(f"<VULN><QID>{qid}</QID><FLAGS>v</FLAGS><RESULT>evidence</RESULT></VULN>" for qid in qids)
            + "<VULN><QID>104</QID><FLAGS>n</FLAGS></VULN></HOST>")
    result = scan_qualys.compare(baseline, candidate, "baseline", "candidate")
    # XML findings fill the JSON evidence, keeping existing JSON enrichment.
    findings = {entry["id"]: entry for entry in json.loads((baseline / "result.json").read_text())["vulnerabilities"]}
    assert findings.keys() == {"101", "102"}
    assert findings["101"]["resultRawString"] == "evidence" and findings["102"]["severity"] == 7.8
    assert result["architecturePolicy"] == LINUX_ARCHITECTURE_POLICY
    assert result["scope"].startswith("Linux/amd64")
    assert result["notCovered"] == [scan_qualys.NOT_COVERED_WINDOWS]
    assert {row["qid"]: row["status"] for row in result["qids"]} == {
        "101": "CLOSED", "102": "OPEN", "103": "NEW",
    }
    args = ["scan_qualys.py", "--baseline-image", "baseline", "--candidate-manifest-digest", "sha256:" + "d" * 64,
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
                 {"ingestion": {"status": "fresh", "marker": "other"}},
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
            "verify_ca_validation": noop,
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


def test_scenario_azure_cli_refresh_serialization(tmp_path):
    if os.name == "nt":
        raise SkipTest("AzureCLI scenario jobs run on Linux")
    template = yaml.safe_load((Path(__file__).parent / "templates" /
                               "azure-template-scenario.yml").read_text(encoding="utf-8"))
    runner = next(step for step in template["steps"] if step.get("displayName") ==
                  "Run authenticated scenario through existing TestKube harness")
    assert runner["inputs"]["keepAzSessionActive"] is True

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
            assert [event for event in events() if event.startswith("show:")] == ["show:initial"], \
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
    assert events() == ["group-start:initial", "show:initial", "login-start", "login-end",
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
    (tmp_path / "fail-login").unlink()
    missing_profile = dict(env)
    missing_profile.pop("AZURE_CONFIG_DIR")
    assert subprocess.run(login_args, env=missing_profile, capture_output=True).returncode != 0
    fresh_profile = tmp_path / ".azclitask-cleanup"
    fresh_profile.mkdir()
    subprocess.run(login_args, env={**env, "AZURE_CONFIG_DIR": str(fresh_profile)}, check=True)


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
