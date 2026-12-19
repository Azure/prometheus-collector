"""Tests for agent/terminal_allowlist.py, the release train's PreToolUse terminal hook."""
import importlib.util
import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

HOOK = Path(__file__).resolve().parents[1] / "agent" / "terminal_allowlist.py"
_spec = importlib.util.spec_from_file_location("terminal_allowlist", HOOK)
hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook)

ENGINE_CHECK = (
    "test -f /root/sreagent/terminalRoot/codeRefs/prometheus-collector/tools/release-train/conductor.py"
    " && echo engine=clone || { rm -rf ~/release-train/src && git clone -q --filter=blob:none --depth 1"
    " --sparse https://github.com/Azure/prometheus-collector.git ~/release-train/src"
    " && git -C ~/release-train/src sparse-checkout set tools/release-train .github/skills"
    " && echo engine=fallback; }")
ENGINE_TICK = (
    "E=/root/sreagent/terminalRoot/codeRefs/prometheus-collector/tools/release-train/conductor.py;"
    " test -f \"$E\" || E=~/release-train/src/tools/release-train/conductor.py;"
    " timeout 1500 python3 -B \"$E\" tick --json 2>/dev/null; echo \"exit=$?\"")
REPO = "https://github.com/Azure/prometheus-collector.git /tmp/pc"
BLOCKED = ("kubectl helm gh wget ssh scp nc socat sudo apt apt-get pip pip3 npm docker bash sh env exec eval"
           " nohup setsid trap crontab at ln chmod chown dd kill ldd").split()


def run_main(stdin_bytes):
    out = io.StringIO()
    with mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin_bytes), encoding="utf-8")), \
            mock.patch.object(sys, "stdout", out):
        hook.main()
    return out.getvalue()


def main_rule(payload):
    """The rule main() denies with ("" when allowed), from a payload str or object."""
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    line = run_main(raw.encode("utf-8"))
    out = json.loads(line)
    if out == {"ok": True}:
        return ""
    return out["reason"].split(": ", 1)[1].split(".", 1)[0]


class TerminalAllowlistTests(unittest.TestCase):
    def check(self, allowed=(), denied=()):
        for command in allowed:
            with self.subTest(command=command):
                self.assertEqual(hook.decide(command), (True, ""))
        for command, rule in denied:
            with self.subTest(command=command):
                self.assertEqual(hook.decide(command), (False, rule))

    def test_syntax_and_substitutions(self):
        self.check(
            allowed=[
                'echo "$(date -u +%s)"',
                "echo `date`",
                "true && echo ok || echo no",
                "python3 x.py 2>&1 | tail -n 5",
                "python3 x.py &> /tmp/x.log",
                "export TOKEN=$(az account get-access-token --resource 499b84ac-1321-427f-aa17-267ca6975798"
                " --query accessToken -o tsv)",
                "cat > /tmp/a.txt <<'EOF'\nnot run: $(kubectl get pods) `whoami`\nEOF\necho done",
                "f(){ echo hi; }; f",
                "if [ -f /tmp/x ]; then cat /tmp/x; fi",
                "for i in 1 2; do echo \"$i\"; done",
                "n=$((1 + $(date +%s) % 7)); [[ $n =~ ^(1|2)$ ]] && echo \"${n:-0}\"",
                "a=(one \"$(date)\" three); echo \"${a[1]}\" $'tab\\there'",
                "cat <<EOF\nplain $HOME text\nEOF",
            ],
            denied=[
                ('echo "$(kubectl get pods)"', "R-COMMAND"),
                ("echo `whoami`", "R-COMMAND"),
                ("cat > /tmp/a.txt <<EOF\n$(date)\nEOF", "R-HEREDOC"),
                ("cat <<EOF\n$\\\n(date)\nEOF", "R-HEREDOC"),
                ("case x in x) echo;; esac", "R-UNSUPPORTED"),
                ("sleep 1 &", "R-UNSUPPORTED"),
                ('echo "abc', "R-SYNTAX"),
                ("cat > /tmp/a.txt <<'EOF'\nno closing line\n", "R-SYNTAX"),
                ("f(){ kubectl get pods; }; f", "R-COMMAND"),
                ("$CMD --version", "R-DYNAMIC"),
                ("diff <(kubectl get pods) /tmp/x", "R-COMMAND"),
                ("echo \"${x:-$(kubectl get pods)}\"", "R-COMMAND"),
                ("true || f(){ echo hi; }; f", "R-COMMAND"),
            ])

    def test_commands(self):
        self.check(
            allowed=[
                "az login --identity --client-id bdf85de3-711a-40fe-b0f6-1d0848d36a17 --allow-no-subscriptions",
                "az account get-access-token --resource https://prometheus.monitor.azure.com"
                " --query accessToken -o tsv",
                "python3 -m json.tool /tmp/a.json",
                "sleep 60",
                "timeout 300 python3 x.py",
                "git -C ~/release-train/src log -1",
                'ghget "pulls/1"',
                "command -v jq",
                "ls /tmp | xargs -0 -n 1 echo",
            ],
            denied=[
                ("/usr/bin/curl https://example.com", "R-DYNAMIC"),
                ("bash -c 'echo hi'", "R-COMMAND"),
                ("env", "R-COMMAND"),
                ("gh --version", "R-COMMAND"),
                ("kubectl version", "R-COMMAND"),
                ("timeout 30 kubectl get pods", "R-COMMAND"),
                ("az rest --method get --url https://example.com", "R-AZ"),
                ("az keyvault key list --vault-name x", "R-AZ"),
                ("git push origin HEAD", "R-GIT"),
                ("git -c core.pager=cat log", "R-GIT"),
                ("find /tmp -name x -delete", "R-FIND"),
                ("sleep 61", "R-SLEEP"),
                ('sleep "$N"', "R-SLEEP"),
                ("timeout python3 x.py", "R-WRAPPER"),
                ("xargs rm -rf /", "R-WRITE"),
                ("python3 -m pip install x", "R-PYTHON"),
                ("timeout 5 ghget pulls/1", "R-COMMAND"),
                ("xargs --frobnicate echo", "R-WRAPPER"),
            ])

    def test_blocked_list(self):
        for name in BLOCKED:
            with self.subTest(name=name):
                self.assertNotIn(name, hook.PROGRAMS)
                self.assertNotIn(name, hook.HELPERS)
                self.assertEqual(hook.decide(name + " x"), (False, "R-COMMAND"))

    def test_curl(self):
        self.check(
            allowed=[
                "curl -sS https://example.com/x -o /tmp/x",
                "curl -sS -G --data-urlencode 'query=up' \"$AMW/api/v1/query\"",
                "curl -sS -H \"Authorization: Bearer $T\" -d 'query=up'"
                " https://ci-dev-aks-eus-mac-abcd.eastus.prometheus.monitor.azure.com/api/v1/query",
                "curl -sS --data @/tmp/q.json https://management.azure.com/subscriptions/"
                "9b96ebbd-c57a-42d1-bbe9-b69296e4c7fb/resourceGroups/defaultresourcegroup-eus/providers/"
                "Microsoft.OperationalInsights/workspaces/ci-dev-aks-mac-eus-workspace/api/query?api-version=2020-08-01",
                "curl -sS -X POST -H 'Content-Type: application/json' -d @/tmp/g.json"
                " https://cicd-graf-metrics-wcus-dkechtfecuadeuaw.wcus.grafana.azure.com/api/ds/query",
            ],
            denied=[
                ("curl -X POST https://example.com/x -d @/tmp/b.json", "R-CURL-WRITE"),
                ("curl --data 'query=up' \"$URL\"", "R-CURL-WRITE"),
                ("curl -X DELETE https://api.github.com/repos/Azure/prometheus-collector/git/refs/x", "R-CURL-OPTION"),
                ("curl -T /tmp/x https://example.com/", "R-CURL-OPTION"),
                ("curl -K /tmp/cfg https://example.com/", "R-CURL-OPTION"),
                ("curl -sS https://example.com -o /etc/x", "R-WRITE"),
                ("curl -d x https://a.b.prometheus.monitor.azure.com/api/v1/query/../../x", "R-CURL-WRITE"),
                ("curl --outp /etc/x https://example.com", "R-CURL-OPTION"),
            ])

    def test_write_targets_and_source(self):
        self.check(
            allowed=[
                "echo x > /tmp/a",
                "echo x >> ~/release-train/a",
                "echo x > /dev/null",
                "cp a /root/release-train/b",
                'mkdir -p "$RELEASE_TRAIN_WORK_DIR/out"',
                "source '/root/release-train/requests/rq-00000000-a1/env.sh'",
                'source "$RELEASE_TRAIN_WORK_DIR/rt.sh"',
                ". ~/release-train/x/rt.sh",
            ],
            denied=[
                ("echo x > /etc/hosts", "R-WRITE"),
                ("echo x | tee /root/.bashrc", "R-WRITE"),
                ("sed -i s/a/b/ /etc/x", "R-WRITE"),
                ("tar -xzf a.tgz -C /usr/local", "R-WRITE"),
                ("source /tmp/evil.sh", "R-SOURCE"),
                ("echo x > /tmp/../etc/x", "R-WRITE"),
                ("echo x > \"/etc/$F\"", "R-WRITE"),
            ])

    def test_git(self):
        self.check(
            allowed=[
                ENGINE_CHECK,
                ENGINE_TICK,
                "git -C ~/release-train/src sparse-checkout set tools/release-train .github/skills",
                "git clone -q --depth 1 -b main " + REPO,
            ],
            denied=[(command + " " + REPO, "R-GIT") for command in (
                "git clone -u x", "git clone --upload-pack=x", "git clone --template=/tmp/t",
                "git clone -c core.hooksPath=/tmp")] + [
                ("git fetch --upload-pack=x origin", "R-GIT"),
                ("git clone https://github.com/Azure/prometheus-collector.git /etc/x", "R-WRITE"),
                ("git diff --output=/etc/x", "R-WRITE"),
            ])

    def test_input(self):
        first_wins = '{"tool_name":"RunInTerminal","tool_name":"ReadFile","tool_input":{"command":"gh --version"}}'
        self.assertEqual(main_rule(first_wins), "R-COMMAND")
        swapped = '{"tool_name":"ReadFile","tool_name":"RunInTerminal","tool_input":{"command":"gh --version"}}'
        self.assertEqual(main_rule(swapped), "")
        command_twice = '{"tool_name":"RunInTerminal","tool_input":{"command":"echo hi","command":"gh --version"}}'
        self.assertEqual(main_rule(command_twice), "")
        command_twice = '{"tool_name":"RunInTerminal","tool_input":{"command":"gh --version","command":"echo hi"}}'
        self.assertEqual(main_rule(command_twice), "R-COMMAND")
        self.assertEqual(main_rule({"tool_name": "ReadFile", "tool_input": {"command": "gh --version"}}), "")
        self.assertEqual(main_rule({"tool_name": "RunInTerminal",
                                    "tool_input": {"command": "echo hi", "isBackground": True}}), "")
        for tool_input in ({}, {"command": 123}, {"command": ["echo"]}, {"command": "   "}, "echo hi"):
            with self.subTest(tool_input=tool_input):
                self.assertEqual(main_rule({"tool_name": "RunInTerminal", "tool_input": tool_input}), "R-INPUT")
        self.assertEqual(main_rule({"tool_input": {"command": "echo hi"}}), "R-INPUT")

    def test_output(self):
        line = run_main(json.dumps({"tool_name": "RunInTerminal",
                                    "tool_input": {"command": "kubectl get pods # Q7xMARKER"}}).encode())
        self.assertEqual(line.count("\n"), 1)
        self.assertTrue(line.endswith("\n"))
        out = json.loads(line)
        self.assertIs(out["ok"], False)
        self.assertEqual(out["hookSpecificOutput"], {"permissionDecision": "deny"})
        self.assertEqual(out["reason"], hook.REASON % "R-COMMAND")
        self.assertLess(len(out["reason"]), 256)
        self.assertNotIn("Q7xMARKER", line)
        allowed = run_main(json.dumps({"tool_name": "RunInTerminal", "tool_input": {"command": "echo hi"}}).encode())
        self.assertEqual(json.loads(allowed), {"ok": True})
        for stdin in (b"{not json", b'{"tool_name": "RunInTerminal", "x": "\xff"}'):
            with self.subTest(stdin=stdin):
                proc = subprocess.run([sys.executable, str(HOOK)], input=stdin, capture_output=True, timeout=60)
                self.assertEqual(proc.returncode, 0)
                lines = proc.stdout.decode("utf-8").splitlines()
                self.assertEqual(len(lines), 1)
                self.assertEqual(json.loads(lines[0])["reason"], hook.REASON % "R-INPUT")


if __name__ == "__main__":
    unittest.main()
