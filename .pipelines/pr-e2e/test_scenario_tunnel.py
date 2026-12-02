import json
import os
import runpy
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest


RUNNER = Path(__file__).resolve().parents[2] / "otelcollector" / "test" / "scenarios" / "run-scenario.py"


def load_runner():
    with patch.dict(sys.modules, {"scan_trivy": SimpleNamespace(resolve_tag=None)}):
        return runpy.run_path(str(RUNNER))


def shell_result(script, root, session_status, process_name="sshd", user_present=True,
                 socket_status=1, clears_after=0, getent_status=2, expect_failure=False):
    prelude = """
flock() { :; }
id() { [ "$USER_PRESENT" = 1 ]; }
getent() { return "$GETENT_STATUS"; }
useradd() { return 1; }
PGREP_CALLS=0
pgrep() {
  PGREP_CALLS=$((PGREP_CALLS + 1))
  if [ "$CLEARS_AFTER" -gt 0 ] && [ "$PGREP_CALLS" -gt "$CLEARS_AFTER" ]; then return 1; fi
  if [ "$SESSION_STATUS" = 0 ] && [[ " $* " == *" -x sshd "* ]] && [ "$PROCESS_NAME" != sshd ]; then
    return 1
  fi
  return "$SESSION_STATUS"
}
ss() {
  if [ "$SOCKET_STATUS" = 0 ]; then echo "connected port 22"; fi
  if [ "$SOCKET_STATUS" = 2 ]; then return 2; fi
  if [ "$SOCKET_STATUS" = 3 ] && [[ " $* " != *" exclude time-wait "* ]]; then
    echo "TIME-WAIT port 22"
  fi
  return 0
}
sleep() { :; }
install() { mkdir -p "${@: -1}"; }
"""
    script = script.replace("/var/lib/scenario-tunnel", (root / "tunnel").as_posix())
    script = script.replace("/home/scenario-tunnel/.ssh", (root / "ssh").as_posix())
    script = script.replace("/home/scenario-tunnel", (root / "home").as_posix())
    script = script.replace("flush_state 7 8 9", ":").replace("flush_state 7 9", ":")
    result = subprocess.run(
        [shutil.which("bash"), "-c", prelude + script],
        capture_output=True, text=True, env={
            **os.environ, "SESSION_STATUS": str(session_status), "PROCESS_NAME": process_name,
            "USER_PRESENT": str(int(user_present)), "SOCKET_STATUS": str(socket_status),
            "CLEARS_AFTER": str(clears_after), "GETENT_STATUS": str(getent_status),
        },
    )
    if expect_failure:
        assert result.returncode != 0
        return
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    records = [line.removeprefix("SCENARIO_RESULT=") for line in result.stdout.splitlines()
               if line.startswith("SCENARIO_RESULT=")]
    assert len(records) == 1
    return json.loads(records[0])


@pytest.mark.parametrize(("session_status", "process_name", "socket_status"), [
    (0, "sshd", 1), (0, "helper", 1), (2, "sshd", 1), (1, "sshd", 0), (1, "sshd", 2),
])
@pytest.mark.parametrize("same_owner", [False, True])
def test_tunnel_claim_rejects_live_or_uninspectable_session(session_status, process_name, socket_status, same_owner):
    root = Path(".scenario-tunnel-" + uuid.uuid4().hex)
    root.mkdir()
    try:
        tunnel = root / "tunnel"
        tunnel.mkdir()
        runner = load_runner()
        run_id = str(uuid.uuid4())
        if same_owner:
            (tunnel / "lease").write_text(f"{run_id} {int(time.time() + 300)}\n", newline="\n")
        script = runner["tunnel_lease"](run_id, time.time() + 300, tunnel.as_posix())
        script += '\nprintf \'SCENARIO_RESULT={"claimed":true}\\n\'\n'
        result = shell_result(script, root, session_status, process_name, socket_status=socket_status)
        assert result.get("leaseOwner") == "unsettled"
        assert (tunnel / "lease").exists() is same_owner
    finally:
        shutil.rmtree(root)


@pytest.mark.parametrize(("session_status", "process_name", "socket_status", "user_present",
                          "clears_after", "account_not_created", "released"), [
    (0, "sshd", 1, True, 0, False, False), (0, "helper", 1, True, 0, False, False),
    (1, "sshd", 1, True, 0, False, True), (0, "sshd", 1, True, 1, False, True),
    (1, "sshd", 3, True, 0, False, True), (2, "sshd", 1, True, 0, False, False),
    (1, "sshd", 0, True, 0, False, False), (1, "sshd", 2, True, 0, False, False),
    (1, "sshd", 1, False, 0, False, False), (1, "sshd", 1, False, 0, True, True),
])
def test_tunnel_cleanup_keeps_lease_until_sessions_are_gone(
        session_status, process_name, socket_status, user_present, clears_after, account_not_created, released):
    root = Path(".scenario-tunnel-" + uuid.uuid4().hex)
    root.mkdir()
    try:
        tunnel, ssh = root / "tunnel", root / "ssh"
        tunnel.mkdir()
        ssh.mkdir()
        run_id = str(uuid.uuid4())
        (tunnel / "lease").write_text(f"{run_id} {int(time.time() + 300)}\n", newline="\n")
        if account_not_created:
            (tunnel / "account-not-created").touch()
        (ssh / "authorized_keys").write_text("ephemeral public key\n")
        calls = []

        def az(*args, **_):
            calls.append(args)
            return {"access": "Deny", "priority": 110, "provisioningState": "Succeeded"} if "show" in args else {}

        host = SimpleNamespace(args=SimpleNamespace(evidence=root), receipt={"resourceGroup": "group"}, az=az)
        runner = load_runner()
        close = runner["close_private_api"]
        vm_script = lambda _host, _vm, script: shell_result(
            script, root, session_status, process_name, user_present, socket_status, clears_after)
        with patch.dict(close.__globals__, {"vm_script": vm_script}):
            if released:
                close(host, {"orchestratorVmName": "vm", "orchestratorNsgName": "nsg"}, run_id)
            else:
                with pytest.raises(RuntimeError):
                    close(host, {"orchestratorVmName": "vm", "orchestratorNsgName": "nsg"}, run_id)
        assert any("create" in call for call in calls)
        assert not (ssh / "authorized_keys").exists()
        assert not (tunnel / "pending").exists()
        assert (tunnel / "lease").exists() is (not released)
        proof = root / "private-api-cleanup.json"
        assert proof.exists() is released
        if proof.exists():
            assert json.loads(proof.read_text())["status"] == "PASS"
    finally:
        shutil.rmtree(root)


@pytest.mark.parametrize(("user_present", "socket_status"), [(True, 1), (False, 1), (True, 3)])
def test_available_tunnel_can_be_claimed(user_present, socket_status):
    root = Path(".scenario-tunnel-" + uuid.uuid4().hex)
    root.mkdir()
    try:
        tunnel = root / "tunnel"
        tunnel.mkdir()
        run_id = str(uuid.uuid4())
        script = load_runner()["tunnel_lease"](run_id, time.time() + 300, tunnel.as_posix())
        script += '\nprintf \'SCENARIO_RESULT={"claimed":true}\\n\'\n'
        result = shell_result(script, root, 1, user_present=user_present, socket_status=socket_status)
        assert result["claimed"] is True
        assert (tunnel / "lease").read_text().startswith(run_id + " ")
    finally:
        shutil.rmtree(root)


def test_repeated_cleanup_preserves_run_bound_proof():
    root = Path(".scenario-tunnel-" + uuid.uuid4().hex)
    root.mkdir()
    try:
        tunnel, ssh = root / "tunnel", root / "ssh"
        tunnel.mkdir()
        ssh.mkdir()
        run_id = str(uuid.uuid4())
        (tunnel / "lease").write_text(f"{run_id} {int(time.time() + 300)}\n", newline="\n")
        (ssh / "authorized_keys").write_text("ephemeral public key\n")
        host = SimpleNamespace(
            args=SimpleNamespace(evidence=root), receipt={"resourceGroup": "group"},
            az=lambda *args, **_: {"access": "Deny", "priority": 110, "provisioningState": "Succeeded"}
            if "show" in args else {},
        )
        close = load_runner()["close_private_api"]
        outputs = {"orchestratorVmName": "vm", "orchestratorNsgName": "nsg"}
        vm_script = lambda _host, _vm, script: shell_result(script, root, 1)
        with patch.dict(close.__globals__, {"vm_script": vm_script}):
            close(host, outputs, run_id)
            proof_path = root / "private-api-cleanup.json"
            original = json.loads(proof_path.read_text())
            close(host, outputs, run_id)
        assert original["status"] == "PASS"
        assert original["runId"] == run_id
        assert json.loads(proof_path.read_text()) == original
    finally:
        shutil.rmtree(root)


def test_refused_claim_does_not_close_existing_tunnel():
    root = Path(".scenario-tunnel-" + uuid.uuid4().hex)
    root.mkdir()
    try:
        kubeconfig = root / "kubeconfig"
        kubeconfig.write_text("clusters:\n- cluster:\n    server: https://fixture.azmk8s.io\n")
        closes = []

        def generate_key(command, **_):
            Path(command[-1] + ".pub").write_text("ssh-ed25519 fake\n")

        cluster = {"apiServerAccessProfile": {
            "enablePrivateCluster": True, "enablePrivateClusterPublicFqdn": False,
        }, "privateFqdn": "fixture.azmk8s.io"}
        host = SimpleNamespace(
            args=SimpleNamespace(run_id=str(uuid.uuid4()), max_run_seconds=300, evidence=root),
            scenario={"clusterFeatures": ["private-api"]}, kubeconfig=kubeconfig,
            receipt={"resourceGroup": "group"}, az=lambda *_, **__: cluster,
            commands=SimpleNamespace(run=generate_key, deadline=None),
        )
        private_api = load_runner()["private_api"]
        overrides = {
            "tempfile": SimpleNamespace(TemporaryDirectory=lambda **_: nullcontext(str(root))),
            "vm_script": lambda *_: {"leaseOwner": "unsettled", "leaseUntil": 0},
            "close_private_api": lambda *_: closes.append(True),
        }
        with patch("shutil.which", return_value="ssh"), patch.dict(private_api.__wrapped__.__globals__, overrides):
            with pytest.raises(RuntimeError, match="unsettled"):
                with private_api(host, {
                    "clusterName": "cluster", "orchestratorVmName": "vm",
                    "orchestratorNsgName": "nsg", "orchestratorPublicIp": "192.0.2.1",
                }):
                    pass
        assert not closes
        assert not (root / "private-api-lease.json").exists()
    finally:
        shutil.rmtree(root)


def test_cleanup_fence_blocks_late_private_tunnel_claim(tmp_path, monkeypatch):
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / ".scenario-closed").touch()
    monkeypatch.setenv("SCENARIO_TOOLS", str(tools))
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    kubeconfig = tmp_path / "kubeconfig"
    kubeconfig.write_text("clusters:\n- cluster:\n    server: https://fixture.azmk8s.io\n")
    run_id = str(uuid.uuid4())
    cluster = {"apiServerAccessProfile": {
        "enablePrivateCluster": True, "enablePrivateClusterPublicFqdn": False,
    }, "privateFqdn": "fixture.azmk8s.io"}
    calls = []

    def generate_key(command, **_):
        Path(command[-1] + ".pub").write_text("ssh-ed25519 AAAA\n")

    host = SimpleNamespace(
        args=SimpleNamespace(run_id=run_id, max_run_seconds=300, evidence=evidence),
        scenario={"clusterFeatures": ["private-api"]}, kubeconfig=kubeconfig,
        receipt={"resourceGroup": "group"}, az=lambda *_, **__: cluster,
        commands=SimpleNamespace(run=generate_key, deadline=None),
    )
    private_api = load_runner()["private_api"]
    overrides = {
        "tempfile": SimpleNamespace(TemporaryDirectory=lambda **_: nullcontext(str(tmp_path))),
        "vm_script": lambda *_: calls.append(True) or {"leaseOwner": "revoked", "leaseUntil": 0},
    }
    with patch("shutil.which", return_value="ssh"), patch.dict(private_api.__wrapped__.__globals__, overrides):
        with pytest.raises(RuntimeError, match="cleanup already started"):
            with private_api(host, {
                "clusterName": "cluster", "orchestratorVmName": "vm",
                "orchestratorNsgName": "nsg", "orchestratorPublicIp": "192.0.2.1",
            }):
                pass
    assert not calls
    assert json.loads((evidence / "private-api-lease.json").read_text())["runId"] == run_id


def test_emergency_revocation_works_while_runner_lock_is_held(tmp_path):
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    run_id = str(uuid.uuid4())
    (evidence / "ownership.json").write_text(json.dumps({"scenario": "proxy"}))
    (evidence / "deployment.json").write_text("{}")
    (evidence / "private-api-lease.json").write_text(json.dumps({"runId": run_id}))
    calls = []

    class Host:
        def __init__(self, *_):
            self.receipt = None

        def assert_owned(self):
            calls.append("owned")

        def protect_private_host(self):
            raise AssertionError("Emergency revocation must not change the retained host")

    runner = load_runner()
    main = runner["main"]
    with runner["execution_lock"](evidence), patch.dict(main.__globals__, {
        "Host": Host, "active_subscription": lambda *_: "subscription",
        "close_private_api": lambda _host, _outputs, owner: calls.append(owner),
    }):
        assert main(["close-private-api", "--scenario", "proxy", "--subscription", "subscription",
                     "--evidence", str(evidence), "--fence-live-runner"]) == 0
    assert calls == ["owned", run_id]


@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize(("deny_fails", "stop_fails"), [(False, False), (True, False), (True, True)])
def test_emergency_revocation_stops_sessions_and_fences_pending_allow(tmp_path, pending, deny_fails, stop_fails):
    tunnel, ssh = tmp_path / "tunnel", tmp_path / "ssh"
    tunnel.mkdir()
    ssh.mkdir()
    run_id = str(uuid.uuid4())
    (tunnel / "lease").write_text(f"{run_id} {int(time.time() + 300)}\n", newline="\n")
    (ssh / "authorized_keys").write_text("ephemeral public key\n")
    if pending:
        (tunnel / "pending").write_text("in-flight-allow\n")
    killed = tmp_path / "killed"
    rules = {}

    def az(*args, **_):
        name = args[args.index("--name") + 1]
        if "create" in args:
            if deny_fails:
                raise RuntimeError("NSG unavailable")
            rules[name] = {"access": args[args.index("--access") + 1],
                           "priority": int(args[args.index("--priority") + 1]),
                           "provisioningState": "Succeeded"}
            return {}
        return rules[name]

    def vm_script(_host, _vm, script):
        if "pids=$(pgrep" in script:
            assert deny_fails or (rules and min(rules.values(), key=lambda rule: rule["priority"])["access"] == "Deny")
            if stop_fails:
                raise RuntimeError("session stop unavailable")
        prelude = (
            f"pgrep() {{ if [ -e '{killed.as_posix()}' ]; then return 1; else echo 4242; fi; }}\n"
            f"kill() {{ echo \"$*\" > '{killed.as_posix()}'; }}\n"
        )
        return shell_result(prelude + script, tmp_path, 1)

    host = SimpleNamespace(args=SimpleNamespace(evidence=tmp_path), receipt={"resourceGroup": "group"}, az=az)
    close = load_runner()["close_private_api"]
    outputs = {"orchestratorVmName": "vm", "orchestratorNsgName": "nsg"}
    with patch.dict(close.__globals__, {"vm_script": vm_script}):
        if deny_fails:
            message = "NSG unavailable.*session stop unavailable" if stop_fails else "NSG unavailable"
            with pytest.raises(RuntimeError, match=message):
                close(host, outputs, run_id)
        elif pending:
            with pytest.raises(RuntimeError, match="unsettled"):
                close(host, outputs, run_id)
        else:
            close(host, outputs, run_id)
    if not stop_fails:
        assert killed.read_text().strip() == "-TERM 4242"
    assert not (ssh / "authorized_keys").exists()
    assert (tunnel / "lease").exists() is (pending or deny_fails)
    if deny_fails:
        assert (tunnel / "pending").exists()
        assert not (tmp_path / "private-api-cleanup.json").exists()
    elif pending:
        assert (tunnel / "pending").exists() and (tunnel / "uncertain").exists()
        rules["ActivePipelineTunnel"] = {"access": "Allow", "priority": 110}
        assert min(rules.values(), key=lambda rule: rule["priority"])["access"] == "Deny"
        assert not (tmp_path / "private-api-cleanup.json").exists()


def test_initial_deny_timeout_keeps_tunnel_lease(tmp_path):
    tunnel, ssh, evidence = tmp_path / "tunnel", tmp_path / "ssh", tmp_path / "evidence"
    tunnel.mkdir()
    ssh.mkdir()
    evidence.mkdir()
    run_id = str(uuid.uuid4())
    kubeconfig = tmp_path / "kubeconfig"
    kubeconfig.write_text("clusters:\n- cluster:\n    server: https://fixture.azmk8s.io\n")
    cluster = {"apiServerAccessProfile": {
        "enablePrivateCluster": True, "enablePrivateClusterPublicFqdn": False,
    }, "privateFqdn": "fixture.azmk8s.io"}
    calls = []

    def az(*args, **_):
        if args[:2] == ("aks", "show"):
            return cluster
        name = args[args.index("--name") + 1]
        if "create" in args:
            calls.append(name)
            if calls == ["ActivePipelineTunnel"]:
                raise RuntimeError("initial deny timed out")
            return {}
        return {"access": "Deny", "priority": 100 if name == "EmergencyPipelineDeny" else 110,
                "provisioningState": "Succeeded"}

    def vm_script(_host, _vm, script):
        if '"privateIp"' in script:
            (tunnel / "lease").write_text(f"{run_id} {int(time.time() + 300)}\n", newline="\n")
            (ssh / "authorized_keys").write_text("ephemeral public key\n")
            return {"privateIp": "10.1.0.4", "hostKey": "ssh-ed25519 AAAA"}
        return shell_result(script, tmp_path, 1)

    def generate_key(command, **_):
        Path(command[-1] + ".pub").write_text("ssh-ed25519 AAAA\n")

    host = SimpleNamespace(
        args=SimpleNamespace(run_id=run_id, max_run_seconds=300, evidence=evidence),
        scenario={"clusterFeatures": ["private-api"]}, kubeconfig=kubeconfig,
        receipt={"resourceGroup": "group"}, az=az,
        commands=SimpleNamespace(run=generate_key, deadline=None),
    )
    private_api = load_runner()["private_api"]
    overrides = {"tempfile": SimpleNamespace(TemporaryDirectory=lambda **_: nullcontext(str(tmp_path))),
                 "vm_script": vm_script}
    real_which = shutil.which
    with patch("shutil.which", side_effect=lambda name: "ssh" if name in ("ssh", "ssh-keygen")
               else real_which(name)), patch.dict(private_api.__wrapped__.__globals__, overrides):
        with pytest.raises(RuntimeError, match="unsettled"):
            with private_api(host, {
                "clusterName": "cluster", "orchestratorVmName": "vm",
                "orchestratorNsgName": "nsg", "orchestratorPublicIp": "192.0.2.1",
            }):
                pass
    assert calls == ["ActivePipelineTunnel", "EmergencyPipelineDeny"]
    assert (tunnel / "lease").exists() and (tunnel / "pending").exists()
    assert (tunnel / "uncertain").exists()
    assert not (evidence / "private-api-cleanup.json").exists()


def test_revoked_tunnel_cannot_readmit_agent(tmp_path, monkeypatch):
    monkeypatch.delenv("SCENARIO_TOOLS", raising=False)
    tunnel = tmp_path / "tunnel"
    tunnel.mkdir()
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    kubeconfig = tmp_path / "kubeconfig"
    kubeconfig.write_text("clusters:\n- cluster:\n    server: https://fixture.azmk8s.io\n")
    run_id = str(uuid.uuid4())
    cluster = {"apiServerAccessProfile": {
        "enablePrivateCluster": True, "enablePrivateClusterPublicFqdn": False,
    }, "privateFqdn": "fixture.azmk8s.io"}
    calls = []

    def generate_key(command, **_):
        Path(command[-1] + ".pub").write_text("ssh-ed25519 AAAA\n")

    def az(*args, **_):
        if args[:2] == ("aks", "show"):
            return cluster
        raise AssertionError("A revoked tunnel attempted to change the NSG")

    def vm_script(_host, _vm, script):
        calls.append(script)
        if len(calls) == 1:
            (tunnel / "lease").write_text(f"{run_id} {int(time.time() + 300)}\n", newline="\n")
            (tunnel / "revoked").write_text(run_id + "\n", newline="\n")
            return {"privateIp": "10.1.0.4", "hostKey": "ssh-ed25519 AAAA"}
        return shell_result(script, tmp_path, 1)

    def deny_only(_host, _nsg, access, *_args, **_kwargs):
        assert access == "Deny", "A revoked tunnel attempted to allow ingress"

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read(self, _):
            return b"8.8.8.8"

    host = SimpleNamespace(
        args=SimpleNamespace(run_id=run_id, max_run_seconds=300, evidence=evidence),
        scenario={"clusterFeatures": ["private-api"]}, kubeconfig=kubeconfig,
        receipt={"resourceGroup": "group"}, az=az,
        commands=SimpleNamespace(run=generate_key, deadline=None),
    )
    private_api = load_runner()["private_api"]
    overrides = {
        "tempfile": SimpleNamespace(TemporaryDirectory=lambda **_: nullcontext(str(tmp_path))),
        "vm_script": vm_script, "close_private_api": lambda *_: None,
        "set_private_api_rule": deny_only,
        "build_opener": lambda *_: SimpleNamespace(open=lambda *_, **__: Response()),
    }
    real_which = shutil.which
    with patch("shutil.which", side_effect=lambda name: "ssh" if name in ("ssh", "ssh-keygen")
               else real_which(name)), patch.dict(private_api.__wrapped__.__globals__, overrides):
        with pytest.raises(RuntimeError, match="cannot reserve"):
            with private_api(host, {
                "clusterName": "cluster", "orchestratorVmName": "vm",
                "orchestratorNsgName": "nsg", "orchestratorPublicIp": "192.0.2.1",
            }):
                pass
    assert len(calls) == 2


def test_private_api_starts_socket_activated_ssh_before_validation():
    root = Path(".scenario-tunnel-" + uuid.uuid4().hex)
    root.mkdir()
    try:
        (root / "tunnel").mkdir()
        (root / "sshd-config").mkdir()
        (root / "host.pub").write_text("ssh-ed25519 AAAA\n")
        kubeconfig = root / "kubeconfig"
        kubeconfig.write_text("clusters:\n- cluster:\n    server: https://fixture.azmk8s.io\n")
        cluster = {"apiServerAccessProfile": {
            "enablePrivateCluster": True, "enablePrivateClusterPublicFqdn": False,
        }, "privateFqdn": "fixture.azmk8s.io"}

        def generate_key(command, **_):
            Path(command[-1] + ".pub").write_text("ssh-ed25519 fake\n")

        host = SimpleNamespace(
            args=SimpleNamespace(run_id=str(uuid.uuid4()), max_run_seconds=300, evidence=root),
            scenario={"clusterFeatures": ["private-api"]}, kubeconfig=kubeconfig,
            receipt={"resourceGroup": "group"}, az=lambda *_, **__: cluster,
            commands=SimpleNamespace(run=generate_key, deadline=None),
        )
        setup = []
        private_api = load_runner()["private_api"]
        overrides = {
            "tempfile": SimpleNamespace(TemporaryDirectory=lambda **_: nullcontext(str(root))),
            "vm_script": lambda _host, _vm, script: setup.append(script) or {
                "leaseOwner": "unsettled", "leaseUntil": 0,
            },
        }
        with patch("shutil.which", return_value="ssh"), patch.dict(private_api.__wrapped__.__globals__, overrides):
            with pytest.raises(RuntimeError, match="unsettled"):
                with private_api(host, {
                    "clusterName": "cluster", "orchestratorVmName": "vm",
                    "orchestratorNsgName": "nsg", "orchestratorPublicIp": "192.0.2.1",
                }):
                    pass
        runtime = root / "run" / "sshd"
        service = root / "ssh-active"
        script = setup[0].replace("/run/sshd", runtime.as_posix())
        script = script.replace("/etc/ssh/sshd_config.d", (root / "sshd-config").as_posix())
        script = script.replace("/etc/ssh/ssh_host_ed25519_key.pub", (root / "host.pub").as_posix())
        prelude = """
systemctl() {
  case "$1" in
    start) mkdir -p '@RUNTIME@'; touch '@SERVICE@';;
    reload) test -f '@SERVICE@';;
    *) return 1;;
  esac
}
sshd() {
  test -d '@RUNTIME@' || { echo 'Missing privilege separation directory' >&2; return 1; }
  if [ "$1" = -T ]; then
    printf 'allowtcpforwarding local\\nclientaliveinterval 15\\nclientalivecountmax 3\\n'
  fi
}
getent() { echo '10.0.0.4 STREAM fixture'; }
chown() { :; }
""".replace("@RUNTIME@", runtime.as_posix()).replace("@SERVICE@", service.as_posix())
        assert not runtime.exists()
        result = shell_result(prelude + script, root, 1)
        assert result["privateIp"] == "10.0.0.4"
        assert service.exists()
    finally:
        shutil.rmtree(root)


@pytest.mark.parametrize(("getent_status", "released"), [(2, True), (1, False)])
def test_failed_account_creation_releases_only_after_proving_absence(getent_status, released):
    root = Path(".scenario-tunnel-" + uuid.uuid4().hex)
    root.mkdir()
    try:
        (root / "tunnel").mkdir()
        (root / "ssh").mkdir()
        kubeconfig = root / "kubeconfig"
        kubeconfig.write_text("clusters:\n- cluster:\n    server: https://fixture.azmk8s.io\n")
        cluster = {"apiServerAccessProfile": {
            "enablePrivateCluster": True, "enablePrivateClusterPublicFqdn": False,
        }, "privateFqdn": "fixture.azmk8s.io"}

        def az(*args, **_):
            if args[:2] == ("aks", "show"):
                return cluster
            return {"access": "Deny", "priority": 110, "provisioningState": "Succeeded"} if "show" in args else {}

        def generate_key(command, **_):
            Path(command[-1] + ".pub").write_text("ssh-ed25519 fake\n")

        host = SimpleNamespace(
            args=SimpleNamespace(run_id=str(uuid.uuid4()), max_run_seconds=300, evidence=root),
            scenario={"clusterFeatures": ["private-api"]}, kubeconfig=kubeconfig,
            receipt={"resourceGroup": "group"}, az=az,
            commands=SimpleNamespace(run=generate_key, deadline=None),
        )
        private_api = load_runner()["private_api"]

        def vm_script(_host, _vm, script):
            setup = "useradd --create-home" in script
            result = shell_result(script, root, 1, user_present=False, getent_status=getent_status,
                                  expect_failure=setup)
            if setup:
                raise RuntimeError("account creation failed")
            return result

        overrides = {
            "tempfile": SimpleNamespace(TemporaryDirectory=lambda **_: nullcontext(str(root))),
            "vm_script": vm_script,
        }
        bash = shutil.which("bash")
        with patch("shutil.which", side_effect=lambda name: bash if name == "bash" else "ssh"), \
                patch.dict(private_api.__wrapped__.__globals__, overrides):
            with pytest.raises(RuntimeError):
                with private_api(host, {
                    "clusterName": "cluster", "orchestratorVmName": "vm",
                    "orchestratorNsgName": "nsg", "orchestratorPublicIp": "192.0.2.1",
                }):
                    pass
        assert (root / "tunnel" / "lease").exists() is (not released)
        assert (root / "private-api-cleanup.json").exists() is released
    finally:
        shutil.rmtree(root)


def test_connect_retry_keeps_every_observed_agent_egress_address():
    root = Path(".scenario-tunnel-" + uuid.uuid4().hex)
    root.mkdir()
    try:
        kubeconfig = root / "kubeconfig"
        kubeconfig.write_text("clusters:\n- cluster:\n    server: https://fixture.azmk8s.io\n")
        cluster = {"apiServerAccessProfile": {
            "enablePrivateCluster": True, "enablePrivateClusterPublicFqdn": False,
        }, "privateFqdn": "fixture.azmk8s.io"}
        rules = []
        current_rule = {}

        def az(*args, **_):
            if args[:2] == ("aks", "show"):
                return cluster
            if args[:4] == ("network", "nsg", "rule", "create"):
                access = args[args.index("--access") + 1]
                current_rule.update(access=access, priority=int(args[args.index("--priority") + 1]),
                                    provisioningState="Succeeded")
                if access == "Allow":
                    start = args.index("--source-address-prefixes") + 1
                    rules.append(list(args[start:args.index("--source-port-ranges")]))
                return {}
            return current_rule

        def generate_key(command, **_):
            Path(command[-1] + ".pub").write_text("ssh-ed25519 fake\n")

        # NAT egress reports one address during the first admission, then two more.
        egress = iter(["4.150.36.49"] * 4 + ["4.150.36.51", "4.150.36.49", "4.150.36.48", "4.150.36.49"])
        opener = SimpleNamespace(open=lambda *_, **__: nullcontext(
            SimpleNamespace(read=lambda _size: next(egress).encode("ascii"))))

        class Ssh:
            started = 0

            def __init__(self, _command, stdout, stderr):
                Ssh.started += 1
                self.code = 255 if Ssh.started == 1 else None
                if self.code:
                    stdout.write("ssh: connect to host 192.0.2.1 port 22: Connection timed out\n")
                    stdout.flush()

            def poll(self):
                return self.code

            def terminate(self):
                pass

            def wait(self, timeout):
                return 0

        def vm_script(_host, _vm, script):
            if '"reserved"' in script:
                return {"reserved": True}
            if '"completed"' in script:
                return {"completed": True}
            return {"privateIp": "10.0.0.4", "hostKey": "ssh-ed25519 AAAA"}

        host = SimpleNamespace(
            args=SimpleNamespace(run_id=str(uuid.uuid4()), max_run_seconds=300, evidence=root),
            scenario={"clusterFeatures": ["private-api"]}, kubeconfig=kubeconfig,
            receipt={"resourceGroup": "group"}, az=az, kube=lambda *_: "ok",
            commands=SimpleNamespace(run=generate_key, deadline=None),
        )
        private_api = load_runner()["private_api"]
        overrides = {
            "tempfile": SimpleNamespace(TemporaryDirectory=lambda **_: nullcontext(str(root))),
            "vm_script": vm_script, "build_opener": lambda *_: opener,
            "subprocess": SimpleNamespace(Popen=Ssh, TimeoutExpired=subprocess.TimeoutExpired),
            "close_private_api": lambda *_: None,
        }
        with patch("shutil.which", return_value="ssh"), patch.dict(private_api.__wrapped__.__globals__, overrides):
            with private_api(host, {
                "clusterName": "cluster", "orchestratorVmName": "vm",
                "orchestratorNsgName": "nsg", "orchestratorPublicIp": "192.0.2.1",
            }):
                pass
        assert Ssh.started == 2
        assert current_rule["priority"] == 110
        assert rules == [["4.150.36.49/32"], ["4.150.36.49/32", "4.150.36.51/32", "4.150.36.48/32"]]
        proof = json.loads((root / "private-api.json").read_text())
        assert proof["agentPrefixes"] == rules[-1]
    finally:
        shutil.rmtree(root)