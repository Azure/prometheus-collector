import ast
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import runpy

import pytest
import yaml


RUNNER = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"


def load_runner():
    with patch.dict(sys.modules, {"scan_trivy": SimpleNamespace(resolve_tag=None)}):
        return runpy.run_path(str(RUNNER))


def write_ginkgo(reports, specs, succeeded=True):
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "ginkgo.json").write_text(json.dumps([{
        "SuiteDescription": "suite", "SuiteSucceeded": succeeded, "SpecReports": specs}]))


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
    write_ginkgo(tmp_path / "private", specs)
    public = load_runner()["public_testkube_reports"]
    if passes:
        assert public(tmp_path / "private", tmp_path / "published", workflow=workflow)
    else:
        with pytest.raises(RuntimeError, match="hardening"):
            public(tmp_path / "private", tmp_path / "published", workflow=workflow)


def test_failure_messages_are_redacted_before_publication(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("SCENARIO_TEST_TOKEN", "environment-secret")
    message = ("Error sending metrics: Authorization=Bearer secret-token api_key=\"key-value\" "
               "environment-secret https://user:pass@example.com/path?sig=signed-value "
               "##vso[task.setvariable variable=test]injected")
    write_ginkgo(tmp_path / "private", [{"LeafNodeType": "It", "LeafNodeText": "logs", "State": "failed",
                                          "Failure": {"Message": message},
                                          "CapturedGinkgoWriterOutput": "raw-writer-output"}], False)
    public = load_runner()["public_testkube_reports"]
    assert not public(tmp_path / "private", tmp_path / "published", workflow="containerstatus")
    published = capsys.readouterr().out + "".join(
        path.read_text() for path in (tmp_path / "published").iterdir())
    assert "Error sending metrics" in published
    for secret in ("secret-token", "key-value", "environment-secret", "user:pass", "signed-value",
                   "raw-writer-output", "##vso["):
        assert secret not in published


def test_staged_artifact_publishes_only_allowlisted_evidence(tmp_path):
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("bash unavailable")
    template = RUNNER.parents[3] / ".pipelines/pr-e2e/templates/azure-template-scenario.yml"
    script = next(step["bash"] for step in yaml.safe_load(template.read_text(encoding="utf-8"))["steps"]
                  if step.get("displayName") == "Stage safe scenario evidence")
    evidence, published = tmp_path / "evidence", tmp_path / "published"
    kept = {"result.json", "images-before.json", "v1/selection.json",
            "v1/cp/testkube-executions/ConfigTests/w/id/artifacts/junit.xml"}
    for name in kept | {"deployment.json", "ampls.json", "ownership.json", "commands.json", "preflight.json"}:
        (evidence / name).parent.mkdir(parents=True, exist_ok=True)
        (evidence / name).write_text("{}")
    subprocess.run([bash, "-c", script], check=True, timeout=60, env={
        **os.environ, "SCENARIO_EVIDENCE": evidence.as_posix(), "SCENARIO_PUBLICATION": published.as_posix()})
    assert {path.relative_to(published).as_posix() for path in published.rglob("*") if path.is_file()} == kept


def test_published_result_keeps_only_gate_fields_of_proofs():
    outcome = {"status": "PASS", "runId": "r", "error": "token=abc",
               "resources": {"retained": True, "subscriptionId": "sub", "resourceIds": ["/subscriptions/sub/x"]},
               "ampls": {"status": "verified", "hosts": ["h.privatelink"], "dcrImmutableId": "dcr-1"},
               "ingestion": {"status": "fresh", "marker": "r", "endpoint": "https://q"}}
    public = load_runner()["public_result"](outcome)
    assert public["resources"] == {"retained": True} and public["ampls"] == {"status": "verified"}
    assert public["ingestion"] == {"status": "fresh", "marker": "r"} and public["runId"] == "r"
    assert "abc" not in json.dumps(public)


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