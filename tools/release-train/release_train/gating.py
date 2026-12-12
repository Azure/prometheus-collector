"""Classify open PRs for release gating and decide the gating set.

Pure functions only: the conductor owns all network I/O and state persistence.
"""
from __future__ import annotations

import copy
import posixpath
import re

DEFAULTS: dict = {
    "label": "release-gating",
    "otelBranchPrefixes": ["bot/otelcollector-upgrade-"],
    "otelTitleRegex": r"(?i)(upgrade|bump).*(otelcollector|opentelemetry.collector|target.?allocator|otel-allocator)",
    "memdsdBranchPrefixes": ["bot/me-mdsd-upgrade-"],
    "memdsdTitleRegex": r"(?i)(upgrade|bump).*(metricsext|MetricsExtension|mdsd|GenevaMonitoringAgent)",
    "dependabotLogins": ["dependabot"],
    "dependabotBranchPrefix": "dependabot/",
    "sreAgentLogins": ["azure-monitor-assistant"],
    "sreAgentBranchPrefix": "sre-agent/",
    # Mirrors the ignore-everything gomod entries in .github/dependabot.yml.
    "ignoredDependabotDirs": [
        "otelcollector/prometheusreceiver",
        "otelcollector/otel-allocator",
        "otelcollector/opentelemetry-collector-builder",
        "otelcollector/prom-config-validator-builder",
        "mixins/kubernetes/scripts",
    ],
    "optMainModules": [
        "otelcollector",
        "otelcollector/shared",
        "otelcollector/shared/configmap/mp",
        "otelcollector/shared/configmap/ccp",
    ],
}

_ADVISORY_RE = re.compile(r"\b(?:CVE-\d{4}-\d{4,}|GHSA(?:-[0-9a-z]{4}){3}|GO-\d{4}-\d{4,})\b", re.IGNORECASE)
_QID_RE = re.compile(r"(?i)\bQID[\s:#-]*(\d{5,})")
_CVE_PHRASE_RE = re.compile(r"(?i)\bCVE[\s-]+remediation")
_QID_HEADER_RE = re.compile(r"(?i)^(?:qualys\s+)?qids?$")
_TABLE_SEPARATOR_RE = re.compile(r"^\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?$")
_DEPENDABOT_TITLE_RE = re.compile(
    r"^\s*(?:\[security\]\s*)?(?:[a-z][\w-]*(?:\([^)]*\))?!?:\s*)?"
    r"bump\s+(?P<pkg>\S+)\s+from\s+\S+\s+to\s+\S+(?P<rest>.*)$",
    re.IGNORECASE,
)
_DEPENDABOT_DIR_RE = re.compile(r"^\s+in\s+(?P<dir>/\S*)(?:\s+in\s+the\s+\S+\s+group)?\s*$", re.IGNORECASE)
_DEPENDABOT_ROOT_RE = re.compile(r"^(?:\s+in\s+the\s+\S+\s+group)?\s*$", re.IGNORECASE)
_GO_MODULE_FILES = ("go.mod", "go.sum")
_MAX_NOTE_IDS = 8


def _cfg(gcfg: dict | None) -> dict:
    cfg = dict(DEFAULTS)
    if gcfg:
        cfg.update(gcfg)
    return cfg


def _as_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return list(value)


def _login(login: str | None) -> str:
    login = (login or "").strip().lower()
    if login.startswith("app/"):
        login = login[len("app/"):]
    if login.endswith("[bot]"):
        login = login[: -len("[bot]")]
    return login


def _path(path: str) -> str:
    path = (path or "").strip()
    while path.startswith("./"):
        path = path[2:]
    return path.strip("/")


def normalize_pr_graphql(node: dict) -> dict:
    """Flatten one pullRequests node from the conductor's GraphQL query."""
    author = node.get("author")
    files = None
    files_conn = node.get("files")
    if files_conn is not None:
        paths = [f["path"] for f in files_conn.get("nodes") or [] if f and f.get("path")]
        total = files_conn.get("totalCount")
        files = None if total is not None and total > len(paths) else paths
    commits = (node.get("commits") or {}).get("nodes") or []
    rollup = ((commits[-1] or {}).get("commit") or {}).get("statusCheckRollup") if commits else None
    mergeable = node.get("mergeable")
    return {
        "number": node.get("number"),
        "title": node.get("title") or "",
        "body": node.get("body") or "",
        "url": node.get("url") or "",
        "draft": bool(node.get("isDraft")),
        "createdAt": node.get("createdAt"),
        # GraphQL returns a null author for deleted accounts, which GitHub shows as "ghost".
        "author": _login(author.get("login")) if author else "ghost",
        "authorIsBot": bool(author) and author.get("__typename") == "Bot",
        "headRef": node.get("headRefName") or "",
        "baseRef": node.get("baseRefName") or "",
        "labels": [n["name"] for n in (node.get("labels") or {}).get("nodes") or [] if n and n.get("name")],
        "assignees": [n["login"] for n in (node.get("assignees") or {}).get("nodes") or [] if n and n.get("login")],
        "reviewDecision": node.get("reviewDecision") or None,
        "mergeable": mergeable if mergeable in ("MERGEABLE", "CONFLICTING") else "UNKNOWN",
        "autoMerge": node.get("autoMergeRequest") is not None,
        "files": files,
        "headSha": node.get("headRefOid"),
        "checks": (rollup.get("state") or None) if rollup else None,
    }


def parse_dependabot_title(title: str | None) -> tuple[str | None, str | None]:
    """Return (package, directory) from a single-dependency Dependabot title.

    The directory has no leading slash ("" is the repo root, which Dependabot omits
    from titles). Grouped and unrecognized titles return (None, None).
    """
    m = _DEPENDABOT_TITLE_RE.match(title or "")
    if not m:
        return None, None
    pkg, rest = m.group("pkg"), m.group("rest")
    d = _DEPENDABOT_DIR_RE.match(rest)
    if d:
        return pkg, _path(d.group("dir"))
    if _DEPENDABOT_ROOT_RE.match(rest):
        return pkg, ""
    return pkg, None


def _is_dependabot(pr: dict, cfg: dict) -> bool:
    logins = {_login(x) for x in _as_list(cfg["dependabotLogins"])}
    return _login(pr.get("author")) in logins and (pr.get("headRef") or "").startswith(cfg["dependabotBranchPrefix"])


def _is_sre_agent(pr: dict, cfg: dict) -> bool:
    # The same GitHub App also opens the bot/otelcollector-upgrade-* PRs, so require the branch too.
    logins = {_login(x) for x in _as_list(cfg["sreAgentLogins"])}
    prefix = cfg.get("sreAgentBranchPrefix") or ""
    return _login(pr.get("author")) in logins and bool(prefix) and (pr.get("headRef") or "").startswith(prefix)


def _matching_prefix(head: str, prefixes) -> str | None:
    return next((p for p in _as_list(prefixes) if p and head.startswith(p)), None)


def _table_cells(line: str) -> list[str]:
    s = line.strip()
    if "|" not in s:
        return []
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _table_qids(text: str) -> set[str]:
    """QIDs listed in a markdown table column headed "QID", as SRE-agent PRs do."""
    found: set[str] = set()
    lines = text.splitlines()
    i = 0
    while i + 1 < len(lines):
        header = _table_cells(lines[i])
        col = next((k for k, c in enumerate(header) if _QID_HEADER_RE.match(c.strip("*`_ "))), None)
        if col is None or not _TABLE_SEPARATOR_RE.match(lines[i + 1].strip()):
            i += 1
            continue
        i += 2
        while i < len(lines) and "|" in lines[i]:
            row = _table_cells(lines[i])
            if col < len(row):
                found.update(re.findall(r"\b\d{5,}\b", row[col]))
            i += 1
    return found


def _text_ids(text: str) -> set[str]:
    ids = {m.group(0).upper() for m in _ADVISORY_RE.finditer(text)}
    ids.update(f"QID-{m.group(1)}" for m in _QID_RE.finditer(text))
    ids.update(f"QID-{q}" for q in _table_qids(text))
    return ids


def _ignored_dirs_touched(files: list[str] | None, cfg: dict) -> list[str]:
    """The ignored dirs a PR touches, or [] unless every changed file is under one."""
    if not files:
        return []
    dirs = [d for d in (_path(x) for x in _as_list(cfg["ignoredDependabotDirs"])) if d]
    hits = set()
    for f in files:
        p = _path(f)
        match = next((d for d in dirs if p == d or p.startswith(d + "/")), None)
        if match is None:
            return []
        hits.add(match)
    return sorted(hits)


def _opt_main_modules_touched(files: list[str] | None, title_dir: str | None, cfg: dict) -> list[str]:
    modules = {_path(m) for m in _as_list(cfg["optMainModules"])}
    if files is None:
        return [title_dir] if title_dir in modules else []
    dirs = {posixpath.dirname(_path(f)) for f in files if posixpath.basename(_path(f)) in _GO_MODULE_FILES}
    return sorted(dirs & modules)


def _mentions(text: str, name: str) -> bool:
    # Path-aware boundaries so go.opentelemetry.io/otel doesn't match go.opentelemetry.io/otel/metric.
    return re.search(r"(?<![\w.@/-])" + re.escape(name) + r"(?![\w/-])", text, re.IGNORECASE) is not None


def _linked_alerts(pr: dict, alerts, title_dir: str | None) -> list[dict]:
    if not alerts:
        return []
    files = pr.get("files")
    if files is not None:
        dirs = {posixpath.dirname(_path(f)) for f in files}
    elif title_dir is not None:
        dirs = {title_dir}
    else:
        return []
    text = (pr.get("title") or "") + "\n" + (pr.get("body") or "")
    linked = []
    for alert in alerts:
        if not isinstance(alert, dict) or (alert.get("state") or "").lower() != "open":
            continue
        dep = alert.get("dependency") or {}
        name = ((dep.get("package") or {}).get("name") or "").strip()
        manifest = _path(dep.get("manifest_path") or "")
        if name and manifest and posixpath.dirname(manifest) in dirs and _mentions(text, name):
            linked.append(alert)
    return linked


def _join_names(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _ignored_note(dirs: list[str]) -> str:
    plural = len(dirs) > 1
    noun = "modules" if plural else "module"
    if all(d.startswith("otelcollector/") for d in dirs):
        return (
            f"Dependabot PR only touches upstream-regenerated {noun} {', '.join(dirs)}; "
            f"close it (upgrade.sh regenerates {'them' if plural else 'it'})"
        )
    return f"Dependabot PR only touches {noun} ignored in .github/dependabot.yml ({', '.join(dirs)}); close it"


def _consolidate_note(module: str, cfg: dict) -> str:
    modules = [_path(m) for m in _as_list(cfg["optMainModules"])]
    root = modules[0]
    short = [m if i == 0 or not m.startswith(root + "/") else m[len(root) + 1:] for i, m in enumerate(modules)]
    return (
        f"Single-module bump of /opt/main module {module}; "
        f"repo convention bumps {_join_names(short)} together"
    )


def _ids_text(ids) -> str:
    ids = sorted(ids)
    if len(ids) <= _MAX_NOTE_IDS:
        return ", ".join(ids)
    return ", ".join(ids[:_MAX_NOTE_IDS]) + f" and {len(ids) - _MAX_NOTE_IDS} more"


def classify_pr(pr: dict, alerts: list | None, gcfg: dict | None = None) -> dict:
    """Auto-detect whether a normalized PR gates the release (before label/waiver/freeze logic)."""
    cfg = _cfg(gcfg)
    title = pr.get("title") or ""
    text = title + "\n" + (pr.get("body") or "")
    head = pr.get("headRef") or ""
    base = pr.get("baseRef") or ""
    draft = bool(pr.get("draft"))
    files = pr.get("files")
    categories: set[str] = set()
    ids: set[str] = set()
    notes: list[str] = []
    close_suggested = consolidate = False

    if draft:
        notes.append("Draft PR; not gating until it is marked ready for review")
    if base != "main":
        notes.append(f"Base branch is {base or '(unknown)'}, not main; not gating")

    # Dependabot titles end in "in /otelcollector/...", which the title regexes would match.
    from_dependabot = _is_dependabot(pr, cfg)
    for category, label, prefixes_key, regex_key in (
        ("otel-upgrade", "otelcollector upgrade", "otelBranchPrefixes", "otelTitleRegex"),
        ("memdsd-upgrade", "ME/mdsd upgrade", "memdsdBranchPrefixes", "memdsdTitleRegex"),
    ):
        if _matching_prefix(head, cfg[prefixes_key]):
            categories.add(category)
            notes.append(f"{label} (branch {head})")
        elif not from_dependabot and cfg.get(regex_key) and re.search(cfg[regex_key], title):
            categories.add(category)
            notes.append(f"{label} (title matches {regex_key})")

    title_dir = None
    if from_dependabot and base == "main":
        categories.add("dependabot")
        pkg, title_dir = parse_dependabot_title(title)
        where = f" in /{title_dir}" if title_dir is not None else ""
        notes.append(f"Dependabot update of {pkg or 'dependencies'}{where}")
        ignored = _ignored_dirs_touched(files, cfg)
        if ignored:
            close_suggested = True
            notes.append(_ignored_note(ignored))
        modules = _opt_main_modules_touched(files, title_dir, cfg)
        if len(modules) == 1:
            consolidate = True
            notes.append(_consolidate_note(modules[0], cfg))

    text_ids = _text_ids(text)
    if text_ids:
        categories.add("cve")
        ids.update(text_ids)
        notes.append(f"Security fix referencing {_ids_text(text_ids)}")
    elif _CVE_PHRASE_RE.search(text):
        categories.add("cve")
        notes.append('Title or body says "CVE remediation"')

    if "dependabot" in categories:
        for alert in _linked_alerts(pr, alerts, title_dir):
            adv = alert.get("security_advisory") or {}
            alert_ids = [i.upper() for i in (adv.get("ghsa_id"), adv.get("cve_id")) if i]
            categories.add("cve")
            ids.update(alert_ids)
            dep = alert.get("dependency") or {}
            notes.append(
                f"Linked to open Dependabot alert #{alert.get('number')} ({', '.join(alert_ids) or 'no advisory id'}) "
                f"for {(dep.get('package') or {}).get('name')} in {_path(dep.get('manifest_path') or '')}"
            )

    if _is_sre_agent(pr, cfg) and not categories:
        notes.append('SRE agent PR without CVE/GHSA/GO/QID ids or "CVE remediation"; not auto-gating')

    return {
        "number": pr.get("number"),
        "gating": bool(categories) and not close_suggested and not draft and base == "main",
        "categories": sorted(categories),
        "cve": "cve" in categories,
        "ids": sorted(ids),
        "closeSuggested": close_suggested,
        "consolidate": consolidate,
        "notes": notes,
    }


def pr_needs(pr: dict, gcfg: dict | None = None) -> list[str]:
    """What a PR still needs before it can merge, in a stable order."""
    needs = []
    if pr.get("draft"):
        needs.append("mark ready for review")
    if pr.get("mergeable") == "CONFLICTING":
        hint = " (comment `@dependabot rebase`)" if _is_dependabot(pr, _cfg(gcfg)) else ""
        needs.append("resolve merge conflicts" + hint)
    checks = (pr.get("checks") or "").upper()
    if checks in ("FAILURE", "ERROR"):
        needs.append("fix failing checks")
    elif checks in ("PENDING", "EXPECTED"):
        needs.append("wait for checks")
    review = pr.get("reviewDecision") or None
    if review in (None, "REVIEW_REQUIRED"):
        needs.append("approval")
    elif review == "CHANGES_REQUESTED":
        needs.append("address requested changes")
    if not needs:
        needs.append("auto-merge pending" if pr.get("autoMerge") else "merge (approved, checks green)")
    return needs


def _class_for(classes: dict, number: int) -> dict:
    cls = classes.get(number)
    if cls is None:
        cls = classes.get(str(number))
    return cls or {}


def decide_gating_set(
    prs: list[dict],
    classes: dict,
    gstate: dict | None,
    *,
    frozen: bool,
    now_iso: str,
    label: str = "release-gating",
) -> tuple[dict, dict]:
    """Decide which open PRs gate the version bump. Returns (result, new_gstate)."""
    gstate = copy.deepcopy(gstate or {})
    labeled = dict(gstate.get("labeled") or {})
    waived = dict(gstate.get("waived") or {})
    rolled = {int(n) for n in gstate.get("rolled") or []}
    frozen_set = {int(n) for n in gstate.get("frozenSet") or []}

    gating, to_label, manual, newly_waived, rolled_over, close_suggested, reminders, consolidate = (
        [] for _ in range(8)
    )
    seen = set()
    for pr in prs:
        if pr.get("number") is None or pr.get("draft") or pr.get("baseRef") != "main":
            continue
        n = int(pr["number"])
        if n in seen:
            continue
        seen.add(n)
        key = str(n)
        cls = _class_for(classes, n)
        is_gating = False
        if cls.get("closeSuggested"):
            close_suggested.append(n)
        if cls.get("consolidate"):
            consolidate.append(n)

        # The label is the source of truth once present: removing it is how the team waives.
        if label.lower() in {str(x).lower() for x in pr.get("labels") or []}:
            is_gating = True
            if key not in labeled:
                manual.append(n)
            waived.pop(key, None)
        elif key in labeled:
            if key not in waived:
                waived[key] = now_iso
                newly_waived.append(n)
        elif key in waived:
            pass
        elif cls.get("gating"):
            if cls.get("cve") or not frozen or n in frozen_set:
                is_gating = True
                to_label.append(n)
            else:
                rolled_over.append(n)
                rolled.add(n)

        if is_gating:
            gating.append(n)
            rolled.discard(n)
        elif not cls.get("closeSuggested"):
            reminders.append(n)

    result = {
        "gating": sorted(gating),
        "toLabel": sorted(to_label),
        "manual": sorted(manual),
        "newlyWaived": sorted(newly_waived),
        "rolledOver": sorted(rolled_over),
        "closeSuggested": sorted(close_suggested),
        "reminders": sorted(reminders),
        "consolidate": sorted(consolidate),
    }
    new_gstate = gstate
    new_gstate["labeled"] = labeled
    new_gstate["waived"] = waived
    new_gstate["rolled"] = sorted(rolled)
    new_gstate["frozenSet"] = gstate.get("frozenSet")
    return result, new_gstate


def freeze_set(result: dict) -> list[int]:
    """The gating set to persist as frozenSet at the final reminder."""
    return sorted(result.get("gating") or [])
