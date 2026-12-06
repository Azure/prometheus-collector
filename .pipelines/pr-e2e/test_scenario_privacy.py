import ast
import json
import os
import runpy
import shutil
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml


RUNNER = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"


def load_runner():
    with patch.dict(sys.modules, {"scan_trivy": SimpleNamespace(resolve_tag=None)}):
        return runpy.run_path(str(RUNNER))


def test_testkube_bootstrap_uses_available_minio_mirror(tmp_path):
    runner = load_runner()
    helm_calls = []

    def az(*args, **_):
        if args[:2] == ("identity", "create"):
            return {"principalId": "p", "name": "tests", "clientId": "c"}
        if args[:3] == ("role", "assignment", "list"):
            return [{"scope": "ws", "principalId": args[4],
                     "roleDefinitionId": runner["RBAC_MONITORING_DATA_READER"]}]
        if args[:2] == ("aks", "show"):
            return {"kubernetesVersion": "1.36.5", "autoUpgradeProfile": {"upgradeChannel": "stable"},
                    "oidcIssuerProfile": {"issuerUrl": "https://issuer"},
                    "securityProfile": {"workloadIdentity": {"enabled": True}}}
        return {}

    def kube(*args, **_):
        if args[:2] == ("get", "deployments"):
            return {"items": [{"metadata": {"name": "testkube-api-server"}}]}
        return "testworkflows\n" if args[0] == "api-resources" else ""

    host = SimpleNamespace(receipt={"resourceGroup": "rg"}, scenario={"clusterFeatures": []},
                           args=SimpleNamespace(evidence=tmp_path), kubeconfig=tmp_path / "kubeconfig",
                           az=az, kube=kube,
                           commands=SimpleNamespace(run=lambda args, **_: helm_calls.append(args)))
    runner["bootstrap_testkube"](
        host, {"workspaceId": "ws", "clusterName": "aks", "queryEndpoint": "endpoint"},
        "chart.tgz", "u", "User")
    helm = helm_calls[0]
    values = dict(helm[i + 1].split("=", 1) for i, value in enumerate(helm[:-1]) if value == "--set-string")
    assert values["testkube-api.minio.image.registry"] == "ciosstestimageacrmirror.azurecr.io"
    assert values["testkube-api.minio.image.repository"] == "thirdparty/testkube/minio"
    assert values["testkube-api.minio.image.digest"] == \
        "sha256:a0a65125d2fca907e213ec2381f43d7ad792f166a2d44050571850f87f0f24fd"


def write_report_pair(path, status, secret, *, complete=True, missing=None):
    path.mkdir(parents=True, exist_ok=True)
    failure = (f'<failure message="{secret}">{secret}</failure>' if status == "failed"
               else "<skipped/>" if status == "skipped" else "")
    junit = (
        f'<testsuite name="example suite" tests="2">'
        f'<testcase name="example">{failure}<system-out>{secret}</system-out></testcase>'
        f'<testcase name="{secret}">{failure}</testcase></testsuite>'
    )
    location = {"FileName": "/src/otelcollector/test/ginkgo-e2e/querymetrics/suite_test.go", "LineNumber": 3}
    specs = [{
        "ContainerHierarchyTexts": ["example group"],
        "LeafNodeType": "It", "LeafNodeText": name, "State": status,
        "LeafNodeLocation": location,
        "Failure": {"Location": location, "Message": secret},
        "CapturedGinkgoWriterOutput": secret, "CapturedStdOutErr": secret,
    } for name in ("example", secret)]
    ginkgo = [{"SuiteDescription": "example suite", "SuiteSucceeded": status != "failed", "SpecReports": specs}]
    if missing != "all" and missing != "junit":
        (path / "junit.xml").write_text(junit if complete else "<testsuite>")
    if missing != "all" and missing != "ginkgo":
        (path / "ginkgo.json").write_text(json.dumps(ginkgo))
    (path / "environment.json").write_text(json.dumps({"env": [{"name": "ARBITRARY", "value": secret}]}))


@pytest.mark.parametrize(("workflow", "second_state", "passes"), [
    ("operator", "passed", True), ("operator", "skipped", False),
    ("operator", None, False), ("other", "skipped", True),
])
def test_operator_hardening_specs_must_run(tmp_path, workflow, second_state, passes):
    names = (
        "serves the target allocator port 8080 only on localhost",
        "keeps the liveness probe endpoint reachable on the pod IP in HTTPS mode",
    )
    specs = [{"LeafNodeType": "It", "LeafNodeText": names[0], "State": "passed"}]
    if second_state:
        specs.append({"LeafNodeType": "It", "LeafNodeText": names[1], "State": second_state})
    reports = tmp_path / "private"
    reports.mkdir()
    (reports / "ginkgo.json").write_text(json.dumps([{
        "SuiteDescription": "Operator", "SuiteSucceeded": True, "SpecReports": specs,
    }]))
    junit = ET.Element("testsuite")
    for spec in specs:
        case = ET.SubElement(junit, "testcase", {"name": spec["LeafNodeText"]})
        if spec["State"] == "skipped":
            ET.SubElement(case, "skipped")
    ET.ElementTree(junit).write(reports / "junit.xml")
    public = load_runner()["public_testkube_reports"]
    with patch.dict(public.__globals__, {"test_report_sources": lambda _: (set(names), set(), {})}):
        if passes:
            assert public(reports, tmp_path / "published", workflow=workflow)
        else:
            with pytest.raises(RuntimeError, match="hardening"):
                public(reports, tmp_path / "published", workflow=workflow)


def test_container_log_failure_reports_only_allowlisted_details(tmp_path, capsys, monkeypatch):
    reports = tmp_path / "private"
    reports.mkdir()
    monkeypatch.setenv("SCENARIO_TEST_TOKEN", "environment-secret")
    message = (
        "Expected an error not to occur:\n"
        "Logs for container prometheus-collector in pod ama-metrics-123 contain errors:\n "
        "2026-12-01T20:05:44.123456789Z Error sending metrics: Authorization=Bearer secret-token "
        'api_key="key-value" credentials=SyntheticCredentialValue123 environment-secret '
        'https://user:pass@example.com/path?sig=signed-value '
        '##vso[task.setvariable variable=test]injected\n'
    )
    (reports / "ginkgo.json").write_text(json.dumps([{
        "SuiteDescription": "Container Status Test Suite", "SuiteSucceeded": False,
        "SpecReports": [{
            "ContainerHierarchyTexts": ["The container logs should not contain errors"],
            "LeafNodeType": "It", "LeafNodeText": "when checking the ama-metrics replica pods",
            "State": "failed", "Failure": {
                "Location": {"FileName": "otelcollector/test/ginkgo-e2e/containerstatus/container_status_test.go",
                             "LineNumber": 180},
                "Message": message,
            },
        }],
    }]))
    (reports / "junit.xml").write_text("<testsuite><testcase><failure/></testcase></testsuite>")
    public = load_runner()["public_testkube_reports"]
    assert not public(reports, tmp_path / "published", workflow="containerstatus")
    output = capsys.readouterr().out
    assert "pod=ama-metrics-123" in output and "container=prometheus-collector" in output
    assert "2026-12-01T20:05:44.123456789Z" in output and "category=metrics-send" in output
    for secret in ("secret-token", "key-value", "SyntheticCredentialValue123", "environment-secret",
                   "user:pass", "signed-value"):
        assert secret not in output
    assert "##vso[" not in output


@pytest.mark.parametrize("workflow", ["configprocessingcommon", "configprocessingcommonv2", "configprocessingmipfalse"])
def test_replica_scrape_job_mismatch_is_reported_without_raw_failure(tmp_path, capsys, workflow):
    reports = tmp_path / "private"
    reports.mkdir()
    (reports / "ginkgo.json").write_text(json.dumps([{
        "SuiteDescription": "Config Processing Test Suite", "SuiteSucceeded": False,
        "SpecReports": [{
            "ContainerHierarchyTexts": ["The Prometheus UI API should return some jobs in config"],
            "LeafNodeType": "It", "LeafNodeText": "when called inside ama-metrics replica pod",
            "State": "failed", "Failure": {
                "Location": {"FileName": "otelcollector/test/ginkgo-e2e/configprocessing/config_processing_test.go",
                             "LineNumber": 204},
                "Message": "SCENARIO_REPLICA_JOBS expected=[kube-state-metrics local-csi-driver private-expected] "
                           "actual=[kube-state-metrics private-token]\nunrelated private failure text",
            },
        }],
    }]))
    (reports / "junit.xml").write_text("<testsuite><testcase><failure/></testcase></testsuite>")
    public = load_runner()["public_testkube_reports"]
    assert not public(reports, tmp_path / "published", workflow=workflow)
    output = capsys.readouterr().out
    assert "expected=[kube-state-metrics local-csi-driver]" in output
    assert "actual=[kube-state-metrics]" in output
    assert "expected_unknown=1" in output and "actual_unknown=1" in output
    assert "private-expected" not in output and "private-token" not in output
    assert "unrelated private failure text" not in output
    for path in (tmp_path / "published" / "ginkgo.json", tmp_path / "published" / "junit.xml"):
        published = path.read_text()
        assert "expected=[kube-state-metrics local-csi-driver]" in published
        assert "actual=[kube-state-metrics]" in published
        assert "expected_unknown=1" in published and "actual_unknown=1" in published
        assert "private-expected" not in published and "private-token" not in published
        assert "unrelated private failure text" not in published
    template = yaml.safe_load((RUNNER.parents[3] / ".pipelines" / "pr-e2e" / "templates" /
                               "azure-template-scenario.yml").read_text(encoding="utf-8"))
    stage = next(step for step in template["steps"] if step.get("displayName") == "Stage safe scenario evidence")
    script = stage["bash"].split("<<'PY'\n", 1)[1].split("\nPY", 1)[0]
    subprocess.run([sys.executable, "-c", script, str(tmp_path / "published"), str(tmp_path / "staged")],
                   check=True)
    for path in (tmp_path / "staged" / "ginkgo.json", tmp_path / "staged" / "junit.xml"):
        assert "expected=[kube-state-metrics local-csi-driver]" in path.read_text()
        assert "actual=[kube-state-metrics]" in path.read_text()


def test_acns_failure_reports_only_controlled_expected_actual_diagnostic(tmp_path, capsys):
    reports = tmp_path / "private"
    reports.mkdir()
    (reports / "ginkgo.json").write_text(json.dumps([{
        "SuiteDescription": "Query Metrics Test Suite", "SuiteSucceeded": False,
        "SpecReports": [{
            "ContainerHierarchyTexts": ["ingests managed ACNS node and pod metrics after controlled DNS and forward traffic"],
            "LeafNodeType": "It", "LeafNodeText": "managed Cilium",
            "State": "failed", "Failure": {
                "Location": {"FileName": "otelcollector/test/ginkgo-e2e/querymetrics/query_metrics_test.go",
                             "LineNumber": 350},
                "Message": "SCENARIO_ACNS expected=reference_service_ready actual=connection_refused\n"
                           "unrelated private failure text",
            },
        }],
    }]))
    (reports / "junit.xml").write_text("<testsuite><testcase><failure/></testcase></testsuite>")
    public = load_runner()["public_testkube_reports"]
    assert not public(reports, tmp_path / "published", workflow="querymetrics")
    output = capsys.readouterr().out
    assert "expected=reference_service_ready actual=connection_refused" in output
    assert "unrelated private failure text" not in output
    for path in (tmp_path / "published" / "ginkgo.json", tmp_path / "published" / "junit.xml"):
        published = path.read_text()
        assert "expected=reference_service_ready actual=connection_refused" in published
        assert "unrelated private failure text" not in published


@pytest.mark.parametrize(("error", "category"), [
    ("context deadline exceeded", "deadline"),
    ("dial tcp: lookup example.invalid: no such host", "dns"),
    ("server returned HTTP status 429 Too Many Requests", "throttled"),
    ("client_error: client error: 429", "throttled"),
    ("proxyconnect tcp: 407 Proxy Authentication Required", "proxy-auth"),
    ("proxyconnect tcp: Proxy Authentication Required", "proxy-auth"),
    ("proxyconnect tcp: 502 Bad Gateway", "bad-gateway"),
    ("proxyconnect tcp: Bad Gateway", "bad-gateway"),
    ("server_error: server error: 502", "bad-gateway"),
    ("x509: certificate signed by unknown authority", "tls"),
    ("dial tcp: connect: connection refused", "connection-refused"),
    ("unexpected response", "other"),
])
def test_query_failure_reports_category_without_raw_error(tmp_path, capsys, error, category):
    reports = tmp_path / "private"
    reports.mkdir()
    (reports / "ginkgo.json").write_text(json.dumps([{
        "SuiteDescription": "Query Metrics Test Suite", "SuiteSucceeded": False,
        "SpecReports": [{
            "LeafNodeType": "It", "LeafNodeText": "default job 'cadvisor'",
            "State": "failed", "Failure": {
                "Location": {"FileName": "otelcollector/test/ginkgo-e2e/querymetrics/query_metrics_test.go",
                             "LineNumber": 630},
                "Message": f"Failed to run query: {error} private-token",
            },
        }],
    }]))
    (reports / "junit.xml").write_text("<testsuite><testcase><failure/></testcase></testsuite>")
    public = load_runner()["public_testkube_reports"]
    assert not public(reports, tmp_path / "published", workflow="querymetrics")
    for text in (capsys.readouterr().out,
                 (tmp_path / "published" / "ginkgo.json").read_text(),
                 (tmp_path / "published" / "junit.xml").read_text()):
        assert f"Query error: {category}" in text
        assert "private-token" not in text
        assert error not in text


@pytest.mark.parametrize(("metric", "allowed"), [
    ("request_processing_seconds_count", True),
    ("networkobservability_forward_bytes", True),
    ("node_network_receive_bytes_total", True),
    ("windows_cpu_time_total", True),
    ("up", True),
    ("otlpapp.intgauge", True),
    ("otlpapp.intcounter.total", True),
    ("unpublished_secret_value", False),
])
def test_missing_metric_diagnostic_only_publishes_known_metric(tmp_path, capsys, metric, allowed):
    reports = tmp_path / "private"
    reports.mkdir()
    (reports / "ginkgo.json").write_text(json.dumps([{
        "SuiteDescription": "Query Metrics Test Suite", "SuiteSucceeded": False,
        "SpecReports": [{
            "ContainerHierarchyTexts": ["Query Metrics Test Suite"],
            "LeafNodeType": "It", "LeafNodeText": "prometheus-reference-app",
            "State": "failed", "Failure": {
                "Location": {"FileName": "otelcollector/test/ginkgo-e2e/querymetrics/query_metrics_test.go",
                             "LineNumber": 592},
                "Message": f"Metric {metric} is missing"
                           f"{' for node node-2' if metric == 'windows_cpu_time_total' else ''}"
                           "\nunrelated private failure text",
            },
        }],
    }]))
    (reports / "junit.xml").write_text("<testsuite><testcase><failure/></testcase></testsuite>")
    public = load_runner()["public_testkube_reports"]
    assert not public(reports, tmp_path / "published", workflow="querymetrics")
    output = capsys.readouterr().out
    for path in (tmp_path / "published" / "ginkgo.json", tmp_path / "published" / "junit.xml"):
        published = path.read_text()
        assert ("Missing metric: " + metric in published) is allowed
        assert "unrelated private failure text" not in published
    assert ("Missing metric: " + metric in output) is allowed
    assert "unpublished_secret_value" not in output


def test_image_audit_keeps_derived_evidence_without_logging_pod_environment():
    runner = load_runner()
    digest = "a" * 64
    image = "example/image@sha256:" + digest
    secret = "scenario-test-secret"
    nodes = {"items": [{
        "metadata": {"name": "node"},
        "status": {"nodeInfo": {"operatingSystem": "linux", "architecture": "amd64", "kernelVersion": "6.8"}},
    }]}
    pods = {"items": [{
        "metadata": {"name": "collector"},
        "spec": {"nodeName": "node", "containers": [{
            "name": "prometheus-collector", "image": image,
            "env": [{"name": "PASSWORD", "value": secret}],
        }]},
        "status": {"containerStatuses": [{
            "name": "prometheus-collector", "ready": True, "imageID": "containerd://sha256:" + digest,
        }]},
    }]}

    def run(command, **_):
        if "nodes" in command:
            stdout = json.dumps(nodes)
        elif "pods" in command:
            stdout = json.dumps(pods)
        else:
            stdout = "safe command output"
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    logs = []

    class Log:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def write(self, value):
            logs.append(value)

    commands = runner["Commands"].__new__(runner["Commands"])
    commands.evidence = Path("unused-evidence")
    commands.stages = []
    commands.deadline = None
    host = runner["Host"](SimpleNamespace(evidence=commands.evidence, kubectl="kubectl", run_id="test-run"), {}, commands)
    config = {
        "containerRoles": {"prometheus-collector": "collector"},
        "requiredOnEveryNode": {"linux": ["collector"]},
        "requiredInCluster": ["collector"],
    }
    images = [{"name": "collector", "os": "linux", "arch": "amd64", "ref": image}]
    with patch("shutil.which", return_value="kubectl"), patch("subprocess.run", side_effect=run), \
            patch.object(Path, "open", return_value=Log()), \
            patch.dict(runner["Commands"].run.__globals__, {"save": lambda *_: None}):
        evidence = runner["audit_images"](host, images, config)
        commands.run(["kubectl", "version"])

    assert evidence[0]["pod"] == "collector" and evidence[0]["image"] == image
    assert secret not in json.dumps(evidence)
    assert secret not in "".join(logs)
    assert "safe command output" in "".join(logs)


def test_image_audit_waits_for_terminating_collector():
    audit = load_runner()["audit_images"]
    new_image = "registry/collector@sha256:" + "a" * 64
    old_image = "registry/collector@sha256:" + "b" * 64
    nodes = [{"metadata": {"name": "node"}, "status": {"nodeInfo": {
        "operatingSystem": "linux", "architecture": "amd64", "kernelVersion": "6.8"}}}]

    def pod(name, image, terminating=False):
        metadata = {"name": name}
        if terminating:
            metadata["deletionTimestamp"] = "2026-12-01T00:00:00Z"
        return {"metadata": metadata, "spec": {"nodeName": "node", "containers": [
            {"name": "prometheus-collector", "image": image}]},
            "status": {"containerStatuses": [{"name": "prometheus-collector", "ready": not terminating,
                                               "imageID": "containerd://" + image.split("@")[1]}]}}

    class Host:
        def __init__(self, retained=False):
            self.reads, self.retained = 0, retained
            self.commands = SimpleNamespace(deadline=None)

        def kube(self, *args, **_kwargs):
            if args[1] == "nodes":
                return {"items": nodes}
            self.reads += 1
            old = [pod("old", old_image, terminating=True)] if self.retained or self.reads == 1 else []
            return {"items": [pod("new", new_image)] + old}

    config = {"containerRoles": {"prometheus-collector": "collector"},
              "requiredOnEveryNode": {"linux": ["collector"]}, "requiredInCluster": ["collector"]}
    images = [{"name": "collector", "os": "linux", "arch": "amd64", "ref": new_image}]
    host = Host()
    with patch.object(audit.__globals__["time"], "sleep"):
        assert audit(host, images, config)[0]["pod"] == "new"
    assert host.reads == 2
    with patch.object(audit.__globals__["time"], "monotonic", side_effect=[0, 61]):
        with pytest.raises(RuntimeError, match="old"):
            audit(Host(retained=True), images, config)


def test_sensitive_scenario_reads_are_private():
    tree = ast.parse(RUNNER.read_text(encoding="utf-8"))
    kinds = {"pod", "pods", "po", "deployment", "deployments", "deploy",
             "daemonset", "daemonsets", "ds", "replicaset", "replicasets", "rs", "nodes"}
    unsafe = []
    for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
        if not isinstance(call.func, ast.Attribute) or not call.args:
            continue
        args = call.args
        sensitive = False
        if call.func.attr == "kube" and isinstance(args[0], ast.Constant):
            operation = args[0].value
            if operation == "get" and any(isinstance(arg, ast.Constant) and arg.value == "json" for arg in args):
                resource = args[1]
                sensitive = not isinstance(resource, ast.Constant) or any(
                    part.split("/", 1)[0] in kinds for part in str(resource.value).split(",")
                )
            elif operation == "exec":
                sensitive = any(
                    isinstance(arg, ast.Constant) and "$HTTP_PROXY" in str(arg.value)
                    or isinstance(arg, ast.Name) and arg.id == "config_path"
                    for arg in args
                )
        elif call.func.attr == "run" and isinstance(args[0], (ast.List, ast.Tuple)):
            constants = {arg.value for arg in args[0].elts if isinstance(arg, ast.Constant)}
            sensitive = ({"testkube", "testworkflowexecution", "get", "json"} <= constants
                         or {"testkube", "testworkflowexecution", "abort"} <= constants)
        if sensitive and not any(
            keyword.arg == "private" and isinstance(keyword.value, ast.Constant) and keyword.value.value is True
            for keyword in call.keywords
        ):
            unsafe.append(call.lineno)
    assert not unsafe, f"Secret-bearing scenario reads can be logged at lines: {unsafe}"


@pytest.mark.parametrize("mode", [
    "passed", "failed", "settled", "download-fails", "passed-download-fails", "write-fails", "write-recovers",
    "missing-reports", "missing-junit", "missing-ginkgo", "existing-empty", "empty-reports",
    "invalid-junit", "invalid-ginkgo", "invalid-state", "report-mismatch", "split-reports",
    "junit-status-mismatch", "skipped-only", "suite-failed",
])
def test_publication_keeps_test_results_without_raw_execution_environment(mode):
    root = Path(".scenario-privacy-" + uuid.uuid4().hex)
    root.mkdir()
    try:
        repo = root / "repo"
        templates = repo / "otelcollector" / "test" / "testkube"
        templates.mkdir(parents=True)
        (templates / "testkube-test-crs.yaml").write_text("kind: TestWorkflow\n")
        source = repo / "otelcollector" / "test" / "ginkgo-e2e" / "querymetrics" / "suite_test.go"
        source.parent.mkdir(parents=True)
        source.write_text('package querymetrics\nDescribe("example group", func() {\nIt("example", func() {})\n})\n')
        destination = root / "evidence" / "case"
        secret = "scenario-execution-secret"
        environment = [{"name": "ARBITRARY", "value": secret}]
        status = "passed" if mode in {
            "passed", "passed-download-fails", "missing-reports", "missing-junit", "missing-ginkgo",
            "existing-empty", "empty-reports", "invalid-junit", "invalid-ginkgo", "invalid-state", "report-mismatch",
            "split-reports", "junit-status-mismatch", "skipped-only", "suite-failed",
        } else "failed"
        execution = {
            "id": "execution-id",
            "workflow": {"name": "common", "spec": {"container": {"env": environment}}},
            "resolvedWorkflow": {"spec": {"container": {"env": environment}}},
            "result": {
                "status": status,
                "statusDetails": {"type": "init-failure", "reason": "unschedulable",
                                  "message": secret, "user": secret},
                "initialization": {"status": "failed", "errorReason": "unschedulable",
                                   "errorMessage": secret},
                "steps": {"step-id": {"status": "failed", "errorReason": "exit-code",
                                      "exitCode": 17, "attempts": 2, "errorMessage": secret},
                          secret: {"status": secret, "errorReason": secret}},
            },
        }
        def write_artifacts(path, complete=True):
            missing = {
                "missing-reports": "all", "missing-junit": "junit", "missing-ginkgo": "ginkgo",
                "existing-empty": "all",
            }.get(mode)
            report_status = "skipped" if mode == "skipped-only" else status
            write_report_pair(path, report_status, secret, complete=complete, missing=missing)
            if mode == "invalid-junit":
                (path / "junit.xml").write_text("<testsuite>")
            if mode == "invalid-ginkgo":
                (path / "ginkgo.json").write_text("{")
            if mode == "empty-reports":
                (path / "junit.xml").write_text("<testsuite/>")
                (path / "ginkgo.json").write_text(json.dumps([{"SuiteSucceeded": True, "SpecReports": []}]))
            if mode == "split-reports":
                (path / "nested").mkdir()
                (path / "ginkgo.json").rename(path / "nested" / "ginkgo.json")
            if mode == "junit-status-mismatch":
                junit_path = path / "junit.xml"
                junit_path.write_text(junit_path.read_text().replace('name="example"', 'name="example" status="failed"'))
            if mode in {"invalid-state", "report-mismatch", "suite-failed"}:
                report = json.loads((path / "ginkgo.json").read_text())
                if mode == "invalid-state":
                    report[0]["SpecReports"][0]["State"] = [secret]
                elif mode == "report-mismatch":
                    report[0]["SpecReports"][0]["State"] = "failed"
                else:
                    report[0]["SuiteSucceeded"] = False
                (path / "ginkgo.json").write_text(json.dumps(report))

        class Commands:
            deadline = None

            def __init__(self):
                self.private_downloads = []

            def run(self, command, **kwargs):
                if command[0] == "bash":
                    case = Path(command[-1]) / "execution-id"
                    write_artifacts(case / "artifacts", complete=mode not in {
                        "settled", "download-fails", "passed-download-fails",
                    })
                    (case / "submission.json").write_text(json.dumps({
                        "id": "execution-id", "workflow": {"spec": {"container": {"env": environment}}},
                    }))
                    if mode in {"settled", "download-fails", "passed-download-fails"}:
                        raise RuntimeError("interrupted launcher")
                    (case / "execution.json").write_text(json.dumps(execution))
                    if mode == "existing-empty":
                        public = destination / "testkube-executions" / "ConfigTests" / "common" / "execution-id"
                        (public / "artifacts").mkdir(parents=True)
                        (public / "submission.json").write_text(json.dumps({"id": "execution-id"}))
                        result = runner["public_testkube_result"](execution["result"])
                        (public / "execution.json").write_text(json.dumps({
                            "id": "execution-id", "workflow": {"name": "common"}, "result": result,
                        }))
                        (public / "record.json").write_text(json.dumps({
                            "workflow": "common", "execution_id": "execution-id", "status": "passed",
                            "artifact_dir": str((public / "artifacts").resolve()),
                        }))
                    return ""
                if "download" in command:
                    self.private_downloads.append(kwargs.get("private"))
                    write_artifacts(Path(command[command.index("--download-dir") + 1]),
                                    complete=mode not in {"download-fails", "passed-download-fails"})
                    if mode in {"download-fails", "passed-download-fails", "write-fails"}:
                        raise RuntimeError("artifact recovery failed")
                    return ""
                if "get" in command:
                    return execution
                return ""

        args = SimpleNamespace(
            source_sha="a" * 40, kubectl="kubectl", run_id=str(uuid.uuid4()), evidence=root / "evidence",
        )
        host = SimpleNamespace(
            args=args, scenario={"platforms": ["linux"]}, query_endpoint="https://example",
            query_client_id="client", cluster_name="cluster",
            kubeconfig=root / "evidence-private" / "kubeconfig",
            commands=Commands(), kube=lambda *_, **__: "",
        )
        runner = load_runner()
        run_suite = runner["run_suite"]
        globals_override = {"REPO": repo.resolve(), "render_workflow": lambda *_: {"kind": "TestWorkflow"}}
        image = "example/runner@sha256:" + "b" * 64

        real_write = Path.write_text
        write_attempts = []

        def partial_write(path, text, *args, **kwargs):
            if (path.name == "junit.xml" and path.parent.name == "artifacts"
                    and path.parent.parent.name.startswith(("publication-", "report-"))):
                if mode == "write-recovers" and write_attempts:
                    return real_write(path, text, *args, **kwargs)
                write_attempts.append(True)
                real_write(path, "incomplete")
                raise OSError("artifact write failed: " + secret)
            return real_write(path, text, *args, **kwargs)

        write_failure = (patch.object(Path, "write_text", new=partial_write)
                         if mode in {"write-fails", "write-recovers"} else nullcontext())
        with patch.dict(run_suite.__globals__, globals_override), \
                patch.dict(os.environ, {"TEST_RUNNER_IMAGE": image}), write_failure:
            if mode == "passed":
                assert run_suite(host, "querymetrics", destination, "", workflow="common")["status"] == "passed"
            else:
                with pytest.raises(RuntimeError) as raised:
                    run_suite(host, "querymetrics", destination, "", workflow="common")
                if mode == "missing-reports":
                    assert "Expected one JUnit report" in str(raised.value)
                assert secret not in str(raised.value)
        assert not host.workflow_unsettled
        assert host.commands.private_downloads == ([True] if mode in
                                                   {"settled", "download-fails", "passed-download-fails",
                                                    "write-fails", "write-recovers",
                                                    "missing-reports", "missing-junit", "missing-ginkgo",
                                                    "existing-empty", "empty-reports", "invalid-junit", "invalid-ginkgo",
                                                    "invalid-state", "report-mismatch", "split-reports",
                                                    "junit-status-mismatch"} else [])

        private_case = (root / "evidence-private" / "case" / "testkube-executions" /
                        "ConfigTests" / "common" / "execution-id")
        assert not private_case.is_relative_to(args.evidence)
        raw_execution = private_case / "execution.json"
        if mode == "passed":
            assert raw_execution.is_file()
        assert all(secret not in path.read_text() for path in args.evidence.rglob("*.json"))
        if raw_execution.exists():
            assert secret in raw_execution.read_text()
        case = destination / "testkube-executions" / "ConfigTests" / "common" / "execution-id"
        published_execution = json.loads((case / "execution.json").read_text())
        assert published_execution["result"]["status"] == status
        assert published_execution["result"]["statusDetails"]["reason"] == "unschedulable"
        assert published_execution["result"]["initialization"]["errorReason"] == "unschedulable"
        assert published_execution["result"]["steps"][0]["exitCode"] == 17
        assert published_execution["result"]["steps"][1]["errorReason"] == "other"
        if mode in {"download-fails", "passed-download-fails", "write-fails",
                    "missing-reports", "missing-junit", "missing-ginkgo", "existing-empty", "empty-reports",
                    "invalid-junit", "invalid-ginkgo", "invalid-state", "report-mismatch",
                    "split-reports", "junit-status-mismatch"}:
            assert not (case / "artifacts").exists()
            summary = json.loads((destination / "testkube-results-ConfigTests.json").read_text())
            assert summary["status"] == "failed" and summary["artifact_status"] == "unavailable"
        else:
            report = ET.parse(case / "artifacts" / "junit.xml").getroot()
            cases = list(report.iter("testcase"))
            assert len(cases) == (3 if mode == "suite-failed" else 2) and "example" in cases[0].get("name", "")
            assert int(report.get("tests")) == len(cases)
            assert secret not in cases[1].get("name", "")
            assert all((item.find("failure") is not None) == (status == "failed") for item in cases[:2])
            specs = json.loads((case / "artifacts" / "ginkgo.json").read_text())[0]["SpecReports"]
            report_status = "skipped" if mode == "skipped-only" else status
            assert [item["State"] for item in specs] == [report_status, report_status]
            assert specs[0]["LeafNodeText"] == "example" and specs[1]["LeafNodeText"] != secret
            if status == "failed":
                assert specs[0]["Failure"]["Location"]["LineNumber"] == 3
            if mode in {"skipped-only", "suite-failed"}:
                summary = json.loads((destination / "testkube-results-ConfigTests.json").read_text())
                assert summary["status"] == "failed" and summary["artifact_status"] == "available"
                if mode == "suite-failed":
                    assert cases[-1].find("failure") is not None
        contents = "".join(path.read_text(encoding="utf-8") for path in destination.rglob("*") if path.is_file())
        assert secret not in contents
    finally:
        shutil.rmtree(root)


def test_summary_write_failure_is_atomic_and_publication_can_be_reconciled():
    root = Path(".scenario-privacy-" + uuid.uuid4().hex)
    root.mkdir()
    try:
        destination = root / "case"
        destination.mkdir()
        private_base = destination.with_name(destination.name + "-private")
        case = private_base / "testkube-executions" / "ConfigTests" / "common" / "execution-id"
        (case / "artifacts").mkdir(parents=True)
        (case / "submission.json").write_text(json.dumps({"id": "execution-id"}))
        (case / "execution.json").write_text(json.dumps({
            "id": "execution-id", "workflow": {"name": "common"}, "result": {"status": "failed"},
        }))
        write_report_pair(case / "artifacts", "failed", "summary-private-secret")
        summary = destination / "testkube-results-ConfigTests.json"
        original = {"status": "running", "executions": []}
        summary.write_text(json.dumps(original))
        publish = load_runner()["publish_testkube_evidence"]
        save = publish.__globals__["save"]
        failed = []

        def fail_summary_once(path, value):
            if "testkube-results-ConfigTests.json" in path.name and not failed:
                failed.append(True)
                path.write_text("partial")
                raise OSError("injected summary write failure")
            return save(path, value)

        with patch.dict(publish.__globals__, {"save": fail_summary_once}):
            with pytest.raises(OSError):
                publish(destination, "common")
            assert json.loads(summary.read_text()) == original
            publish(destination, "common")
        result = json.loads(summary.read_text())
        assert result["status"] == "failed"
        assert result["executions"][0]["execution_id"] == "execution-id"
        assert len(list(ET.parse(destination / "testkube-executions" / "ConfigTests" / "common"
                                 / "execution-id" / "artifacts" / "junit.xml").getroot().iter("testcase"))) == 2
    finally:
        shutil.rmtree(root)


def test_failed_partial_report_removal_never_publishes_partial_data():
    root = Path(".scenario-privacy-" + uuid.uuid4().hex)
    root.mkdir()
    try:
        destination = root / "case"
        destination.mkdir()
        private_base = destination.with_name(destination.name + "-private")
        case = private_base / "testkube-executions" / "ConfigTests" / "common" / "execution-id"
        (case / "artifacts").mkdir(parents=True)
        (case / "submission.json").write_text(json.dumps({"id": "execution-id"}))
        (case / "execution.json").write_text(json.dumps({
            "id": "execution-id", "workflow": {"name": "common"}, "result": {"status": "passed"},
        }))
        write_report_pair(case / "artifacts", "passed", "report-private-secret")
        (destination / "testkube-results-ConfigTests.json").write_text('{"status":"running","executions":[]}')
        publish = load_runner()["publish_testkube_evidence"]
        real_rmtree = shutil.rmtree
        real_write = Path.write_text

        def partial_write(path, text, *args, **kwargs):
            if path.name == "junit.xml" and path.is_relative_to(case) and path.parent != case / "artifacts":
                real_write(path, "partial-secret")
                raise OSError("write failed")
            return real_write(path, text, *args, **kwargs)

        def fail_partial_removal(path, *args, **kwargs):
            path = Path(path)
            if path.is_relative_to(case) and path != case:
                raise OSError("cannot remove partial report")
            return real_rmtree(path, *args, **kwargs)

        with patch.object(Path, "write_text", new=partial_write), \
                patch.object(shutil, "rmtree", side_effect=fail_partial_removal):
            with pytest.raises((OSError, RuntimeError)):
                publish(destination, "common")
        public = destination / "testkube-executions" / "ConfigTests" / "common" / "execution-id"
        assert json.loads((public / "execution.json").read_text())["result"]["status"] == "passed"
        assert not (public / "artifacts").exists()
        summary = json.loads((destination / "testkube-results-ConfigTests.json").read_text())
        assert summary["status"] == "failed" and summary["artifact_status"] == "unavailable"
        contents = "".join(path.read_text(encoding="utf-8") for path in destination.rglob("*") if path.is_file())
        assert "partial-secret" not in contents and "report-private-secret" not in contents
    finally:
        shutil.rmtree(root)


@pytest.mark.parametrize("scope,linked", [
    ("case", ("submission.json",)), ("case", ("execution.json",)),
    ("case", ("artifacts", "junit.xml")),     ("destination", ("testkube-executions",)),
    ("destination", ("testkube-executions", "ConfigTests", "common")),
])
def test_linked_execution_evidence_cannot_be_published_or_used_to_abort(scope, linked):
    root = Path(".scenario-privacy-" + uuid.uuid4().hex)
    root.mkdir()
    try:
        destination = root / "case"
        destination.mkdir()
        private_base = destination.with_name(destination.name + "-private")
        case = private_base / "testkube-executions" / "ConfigTests" / "common" / "execution-id"
        (case / "artifacts").mkdir(parents=True)
        (case / "submission.json").write_text(json.dumps({"id": "execution-id"}))
        (case / "execution.json").write_text(json.dumps({
            "id": "execution-id", "workflow": {"name": "common"}, "result": {"status": "failed"},
        }))
        (case / "artifacts" / "junit.xml").write_text("<testsuite/>")
        (destination / "testkube-submission-started").touch()
        (destination / "testkube-results-ConfigTests.json").write_text('{"executions":[]}')
        calls = []
        host = SimpleNamespace(
            args=SimpleNamespace(kubectl="kubectl", evidence=destination),
            commands=SimpleNamespace(deadline=None, run=lambda *args, **kwargs: calls.append(args)),
        )
        runner = load_runner()
        original_is_symlink = Path.is_symlink
        link_path = (case if scope == "case" else private_base).joinpath(*linked)
        is_symlink = lambda path: path == link_path or original_is_symlink(path)
        with patch.object(Path, "is_symlink", is_symlink):
            if scope == "case" and linked[0] == "artifacts":
                with pytest.raises(ValueError, match="links"):
                    runner["publish_testkube_evidence"](destination, "common")
            else:
                assert not runner["settle_workflow"](host, destination, "common", {})
                if scope == "destination":
                    with pytest.raises(ValueError, match="links"):
                        runner["publish_testkube_evidence"](destination, "common")
        assert not calls
        assert not (destination / "testkube-executions").exists()
    finally:
        shutil.rmtree(root)


def test_cancel_during_cleanup_raises_only_after_restore():
    runner = load_runner()
    restored = []
    with pytest.raises(RuntimeError, match="signal 15"):
        with runner["defer_interrupt"]():
            runner["interrupted"](15, None)
            restored.append("configmaps")
    assert restored == ["configmaps"]
    with pytest.raises(RuntimeError, match="signal 15"):
        runner["interrupted"](15, None)
