"""File checks for the SRE Agent definition in tools/release-train/agent and the skills its runs execute.

No PyYAML: small line parsers read the front matter and YAML used here, so flow lists stay on one line.
"""
import fnmatch
import importlib.util
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
RT = ROOT / "tools" / "release-train"
AGENT = RT / "agent"
DEFINITION = AGENT / "definition"
SKILLS = ROOT / ".github" / "skills"
HOOK_PY = AGENT / "terminal_allowlist.py"
HOOK_YAML = DEFINITION / "hooks" / "terminal-allowlist.yaml"
RUNBOOK = SKILLS / "release-train" / "SKILL.md"
WORKER_SKILLS = ("create-release-version-pr", "validate-release-ready-image-ci-dev",
                 "validate-release-ready-image-ci-prod", "upgrade-me-mdsd")
WORKER_HEADING = "## Release-train worker mode"
REGENERATE = ("run the regeneration command in tools/release-train/agent/README.md section 7 (Terminal hook) "
              "from the repository root, then rerun the tests")
TOOLS = ["RunInTerminal", "Terminal", "ReadFile", "read_skill_file"]
CUSTOM_AGENT_FIELDS = {"name", "description", "tools", "mcpTools", "allowedSkills", "maxReflectionCount",
                       "temperature", "allowParallelToolCalls"}
TASKS = (("release-train-driver", "0,30 * * * *", "Driver run"),
         ("release-train-worker", "15,45 * * * *", "Worker run"))
CATALOG_HEADER = "# GET /api/v2/agent/tools on ci-prom-release-train, 2026-12-18. <name><TAB>deny|allow"
HOOK_HEADER = (
    r"name: release-train-terminal-allowlist",
    r"eventType: PreToolUse",
    r"activationMode: always",
    r"description: \S.*",
    r"hook:",
    r"  type: command",
    r"  matcher: RunInTerminal",
    r"  timeout: [1-9][0-9]*",
    r"  failMode: block",
    r"  script: \|",
)
NOT_FETCHED = frozenset((
    "github.com",  # links; git goes through allowedCodeRepositories
    # the agent portal link (config.json agent.portalUrl, logic-app.bicep agentPortalUrl); never fetched
    "sre.azure.com",
    "nvd.nist.gov", "portal.azure.com", "ms.portal.azure.com", "docs.github.com",
    "prometheus.monitor.azure.com",  # the AMW token audience
))
NEVER_ADD = {  # entry -> a host it stands for
    "*.vault.azure.net": "kv.vault.azure.net",
    "*.azmk8s.io": "aks.hcp.eastus.azmk8s.io",
    "github.com": "github.com",
    "uploads.github.com": "uploads.github.com",
    "github-private.visualstudio.com": "github-private.visualstudio.com",
}
NOWHERE = ("vault.azure.net", "azmk8s.io", "uploads.github.com", "github-private.visualstudio.com")

_spec = importlib.util.spec_from_file_location("terminal_allowlist", HOOK_PY)
hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook)

_KEY = re.compile(r"([A-Za-z][A-Za-z0-9_-]*):(?: +(.*?))? *")
_OPEN = re.compile(r"( *)```(\w*)(?:\s+[^`]*)?")  # the language may be followed by more info: ```python mm.py
_CLOSE = re.compile(r" *```\s*")
_URL = re.compile(r"https://([A-Za-z0-9.-]*)(.?)")
_HELPER = re.compile(r"([a-z_][a-z0-9_]*)\(\)\s*\{")


def read(path):
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def rel(path):
    return path.relative_to(ROOT).as_posix()


def front_matter(path):
    """The lines between the opening and closing `---` lines, and the body after them."""
    lines = read(path).split("\n")
    if lines[0] != "---" or "---" not in lines[1:]:
        raise AssertionError("%s: no front matter" % rel(path))
    end = lines.index("---", 1)
    return lines[1:end], "\n".join(lines[end + 1:])


def flat(lines, where):
    """Top-level `key: value` pairs as a dict of raw values; repeated keys and nested lines fail."""
    out = {}
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = _KEY.fullmatch(line)
        if not m:
            raise AssertionError("%s: not a one-line 'key: value': %r" % (where, line))
        if m.group(1) in out:
            raise AssertionError("%s: repeated key %s" % (where, m.group(1)))
        out[m.group(1)] = m.group(2) or ""
    return out


def unquote(value):
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def flow_list(value, where):
    if not (value.startswith("[") and value.endswith("]")):
        raise AssertionError("%s: %r isn't a one-line flow list" % (where, value))
    inner = value[1:-1].strip()
    return [unquote(item.strip()) for item in inner.split(",")] if inner else []


def skill_name(path):
    lines = read(path).split("\n")
    if lines[0] != "---" or "---" not in lines[1:]:
        return None
    for line in lines[1:lines.index("---", 1)]:
        m = re.fullmatch(r"name:\s*(.*?)\s*", line)
        if m:
            return unquote(m.group(1))
    return None


def bash_blocks(path, heading=None):
    """(heading found, [(first line number, text)]) for the ```bash blocks of a Markdown file, or of the
    sections whose `## ` line is `heading`. A section ends at the next `## ` line outside a fence."""
    found = inside = heading is None
    blocks, fence = [], None
    for number, line in enumerate(read(path).split("\n"), 1):
        if fence is not None:
            indent, lang, first, body = fence
            if _CLOSE.fullmatch(line):
                if inside and lang == "bash":
                    blocks.append((first, "\n".join(body)))
                fence = None
            else:
                body.append(line[len(indent):] if line.startswith(indent) else line.lstrip(" "))
            continue
        m = _OPEN.fullmatch(line)
        if m:
            fence = (m.group(1), m.group(2), number + 1, [])
        elif heading is not None and line.startswith("## "):
            inside = line.rstrip() == heading
            found = found or inside
    if fence is not None:
        raise AssertionError("%s:%d: unterminated code fence" % (rel(path), fence[2] - 1))
    return found, blocks


def skill_sections():
    """(path, section found, bash blocks) for the four skills' worker-mode sections and the whole runbook."""
    out = []
    for name in WORKER_SKILLS:
        path = SKILLS / name / "SKILL.md"
        out.append((path,) + bash_blocks(path, WORKER_HEADING))
    out.append((RUNBOOK,) + bash_blocks(RUNBOOK))
    return out


def fill(text):
    text = text.replace("<dir>", "/root/release-train/requests/rq-00000000-a1")
    return re.sub(r"<[a-z][a-z0-9-]*>", "x", text)


def host_allowed(host, hosts):
    for entry in hosts:
        if entry.startswith("*."):
            if host.endswith(entry[1:]) and len(host) > len(entry) - 1:
                return True
        elif host == entry:
            return True
    return False


def egress():
    return json.loads(read(AGENT / "egress.json"))["properties"]["sandboxConfiguration"]


def deny_entries():
    """The settings.yaml deny entries, after checking the file's shape."""
    lines = [line for line in read(DEFINITION / "settings.yaml").split("\n")
             if line.strip() and not line.lstrip().startswith("#")]
    if lines[:4] != ["toolPermissions:", "  allow: []", "  ask: []", "  deny:"]:
        raise AssertionError("settings.yaml must start with toolPermissions:, allow: [], ask: [] and deny:")
    entries = []
    for line in lines[4:]:
        m = re.fullmatch(r'    - (?:"([^"\\]+)"|([A-Za-z0-9_.-]+))', line)
        if not m:
            raise AssertionError("settings.yaml: not a deny entry: %r" % line)
        entries.append(m.group(1) or m.group(2))
    return entries


def coverage_lines():
    """(file, line number, text) for every line the egress coverage test scans."""
    out = []
    for path in [RT / "config.json", RT / "conductor.py"] + sorted((RT / "release_train").glob("*.py")):
        out.extend((rel(path), n, line) for n, line in enumerate(read(path).split("\n"), 1))
    for path, _, blocks in skill_sections():
        for first, text in blocks:
            out.extend((rel(path), first + i, line) for i, line in enumerate(text.split("\n")))
    return out


class HookFilesTest(unittest.TestCase):
    def test_hook_yaml_layout_and_script(self):
        lines = read(HOOK_YAML).split("\n")
        for number, pattern in enumerate(HOOK_HEADER, 1):
            line = lines[number - 1] if number <= len(lines) else ""
            self.assertTrue(re.fullmatch(pattern, line),
                            "terminal-allowlist.yaml line %d is %r, expected %r" % (number, line, pattern))
        keys = [line.split(":")[0].strip() for line in lines[5:len(HOOK_HEADER)]]
        self.assertEqual(sum(key in ("command", "script") for key in keys), 1)
        self.assertLessEqual(int(lines[7].split(":")[1]), 300)
        body = lines[len(HOOK_HEADER):]
        self.assertEqual(body[-1:], [""], "terminal-allowlist.yaml must end with one newline: " + REGENERATE)
        body = body[:-1]
        unindented = [n for n, line in enumerate(body, len(HOOK_HEADER) + 1) if line and not line.startswith("    ")]
        self.assertEqual(unindented, [], "script lines not indented 4 spaces: " + REGENERATE)
        script = "".join(line[4:] + "\n" for line in body)
        source = read(HOOK_PY)
        if script != source:
            a, b = script.split("\n"), source.split("\n")
            n = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
            self.fail("terminal-allowlist.yaml's script differs from terminal_allowlist.py at line %d: %s"
                      % (n + 1, REGENERATE))

    def test_hook_script_text(self):
        text = read(HOOK_PY)
        lines = text.split("\n")
        self.assertEqual(lines[0], "#!/usr/bin/env python3")
        self.assertEqual([n for n, line in enumerate(lines, 1) if any(ord(c) > 127 for c in line)], [],
                         "non-ASCII lines")
        self.assertEqual([n for n, line in enumerate(lines, 1) if "\t" in line], [], "lines with tabs")
        self.assertEqual([n for n, line in enumerate(lines, 1) if line != line.rstrip()], [],
                         "lines with trailing whitespace")
        self.assertTrue(text.endswith("\n") and not text.endswith("\n\n"), "must end with exactly one newline")
        self.assertLessEqual(len(text.encode("utf-8")), 60000)
        self.assertEqual([n for n, line in enumerate(lines, 1) if "${" in line], [],
                         "lines with a parameter reference; build the text as '$' + '{'")


class DefinitionTest(unittest.TestCase):
    def test_parameters(self):
        tasks = {"triggers/scheduled-tasks/%s.md" % name for name, _, _ in TASKS}
        for path in sorted(p for p in DEFINITION.rglob("*") if p.is_file()):
            where = path.relative_to(DEFINITION).as_posix()
            found = sorted(re.findall(r"\$\{[^}\n]*\}?", read(path)))
            self.assertEqual(found, ["${taskStatus}", "${trainMode}"] if where in tasks else [], where)
        lines, _ = front_matter(DEFINITION / "sreagent.md")
        self.assertEqual(lines, ["schemaVersion: 1", "parameters:", "  taskStatus:", "    type: string",
                                 "    default: Paused", "  trainMode:", "    type: string", "    default: shadow"])

    def test_custom_agent(self):
        where = "custom-agents/release-train.md"
        lines, body = front_matter(DEFINITION / where)
        fm = flat(lines, where)
        self.assertLessEqual(set(fm), CUSTOM_AGENT_FIELDS)
        self.assertEqual(fm.get("name"), "release-train")
        self.assertEqual(flow_list(fm.get("tools", ""), where), TOOLS)
        self.assertEqual(flow_list(fm.get("mcpTools", ""), where), [])
        self.assertEqual(fm.get("allowParallelToolCalls"), "false")
        self.assertGreater(len(body.strip()), 50)
        skills = flow_list(fm.get("allowedSkills", ""), where)
        self.assertEqual(len(skills), len(set(skills)))
        config = json.loads(read(RT / "config.json"))["skills"]
        expected = {config[kind] for kind in ("bump", "devValidation", "prodValidation", "memdsd")}
        self.assertEqual(set(skills), expected | {"release-train"})
        names = {skill_name(p) for p in SKILLS.glob("*/SKILL.md")}
        self.assertEqual(sorted(set(skills) - names), [], "allowedSkills without a SKILL.md of that name")

    def test_scheduled_tasks(self):
        for name, cron, section in TASKS:
            where = "triggers/scheduled-tasks/%s.md" % name
            with self.subTest(task=name):
                lines, body = front_matter(DEFINITION / where)
                fm = flat(lines, where)
                self.assertEqual(sorted(fm), sorted(["name", "description", "cronExpression", "agent", "agentMode",
                                                     "status"]))
                self.assertEqual(fm["name"], name)
                self.assertTrue(fm["description"])
                self.assertEqual(fm["cronExpression"], '"%s"' % cron)
                self.assertEqual(fm["agent"], "release-train")
                self.assertEqual(fm["agentMode"], "autonomous")
                self.assertEqual(fm["status"], '"${taskStatus}"')
                self.assertEqual([line for line in body.split("\n") if line.strip()][-1], "Mode: ${trainMode}")
                self.assertIn(section, body)

    def test_repository(self):
        where = "repositories/prometheus-collector.yaml"
        self.assertEqual(flat(read(DEFINITION / where).split("\n"), where), {
            "name": "prometheus-collector",
            "type": "GitHub",
            "url": "https://github.com/Azure/prometheus-collector",
            "branch": "main",
            "description": "Release train engine (tools/release-train) and release skills (.github/skills).",
            "autoRegisterSkills": "true",
        })

    def test_settings_and_catalog(self):
        deny = deny_entries()
        self.assertTrue(deny)
        self.assertEqual(len(deny), len(set(deny)), "repeated deny entries")
        patterns = [p for p in deny if not re.fullmatch(r"(bash|shell|execute_bash)\(.*\)", p)]
        lines = read(AGENT / "tool-catalog.txt").split("\n")
        self.assertEqual(lines[0], CATALOG_HEADER)
        self.assertEqual(lines[-1], "", "tool-catalog.txt must end with a newline")
        verdicts, names = {}, []
        for number, line in enumerate(lines[1:-1], 2):
            m = re.fullmatch(r"(\S+)\t(deny|allow)", line)
            self.assertTrue(m, "tool-catalog.txt line %d: %r" % (number, line))
            names.append(m.group(1))
            verdicts[m.group(1)] = m.group(2)
        self.assertEqual(names, sorted(set(names)), "tool-catalog.txt must be sorted and unique")
        wrong = [name for name in names
                 if verdicts[name] != ("deny" if any(fnmatch.fnmatchcase(name, p) for p in patterns) else "allow")]
        self.assertEqual(wrong, [], "verdicts that disagree with settings.yaml")
        self.assertEqual([verdicts.get(tool) for tool in TOOLS], ["allow"] * len(TOOLS))


class EgressTest(unittest.TestCase):
    def test_egress(self):
        sandbox = egress()
        self.assertEqual(set(sandbox), {"egress", "packages"})
        self.assertIsNone(sandbox["packages"])
        body = sandbox["egress"]
        self.assertEqual(set(body), {"mode", "allowedHosts", "allowedCodeRepositories", "allowedRegistries",
                                     "allowHttpMcpServerNetworkAccess", "httpProxy", "vnetConfiguration"})
        self.assertEqual(body["mode"], "Limited")
        hosts = body["allowedHosts"]
        self.assertEqual(len(hosts), len(set(hosts)), "repeated hosts")
        self.assertEqual(body["allowedCodeRepositories"], ["Github"])
        self.assertEqual(body["allowedRegistries"], [])
        self.assertIs(body["allowHttpMcpServerNetworkAccess"], False)
        self.assertIsNone(body["httpProxy"])
        self.assertIsNone(body["vnetConfiguration"])
        for entry, sample in NEVER_ADD.items():
            self.assertNotIn(entry, hosts)
            self.assertFalse(host_allowed(sample, hosts), sample)

    def test_egress_coverage(self):
        hosts = egress()["egress"]["allowedHosts"]
        missing, forbidden = [], []
        for where, number, line in coverage_lines():
            line = line.replace("\\.", ".")
            for m in _URL.finditer(line):
                host = m.group(1).lower().rstrip(".")
                if host and m.group(2) not in ("$", "{", "<", "*") \
                        and host not in NOT_FETCHED and not host_allowed(host, hosts):
                    missing.append("%s:%d: %s" % (where, number, host))
            forbidden.extend("%s:%d: %s" % (where, number, name) for name in NOWHERE if name in line.lower())
        self.assertEqual(missing, [], "hosts that egress.json doesn't allow")
        self.assertEqual(forbidden, [], "never-add hosts")
        for name in NOWHERE[:3]:
            self.assertFalse(host_allowed(name, hosts) or host_allowed("x." + name, hosts), name)


class SkillsTest(unittest.TestCase):
    def test_helpers_match_skills(self):
        names = set()
        for name in WORKER_SKILLS:
            _, blocks = bash_blocks(SKILLS / name / "SKILL.md", WORKER_HEADING)
            for _, text in blocks:
                if 'rt.sh"' in text and "<<'EOF'" in text:
                    names.update(m.group(1) for m in map(_HELPER.match, text.split("\n")) if m)
        self.assertEqual(hook.HELPERS, names, "missing from HELPERS: %s; defined in no skill: %s"
                         % (sorted(names - hook.HELPERS), sorted(hook.HELPERS - names)))

    def test_skill_bash_blocks_pass_hook(self):
        for path, found, blocks in skill_sections():
            where = rel(path)
            with self.subTest(file=where):
                self.assertTrue(found, "%s has no '%s' section" % (where, WORKER_HEADING))
                self.assertTrue(blocks, "%s: no ```bash block to check" % where)
            for first, text in blocks:
                allowed, rule = hook.decide(fill(text))
                with self.subTest(file=where, line=first):
                    self.assertTrue(allowed, "%s:%d: the terminal hook denies this block (%s)" % (where, first, rule))


if __name__ == "__main__":
    unittest.main()
