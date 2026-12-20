"""Persist train state in GitHub issue bodies (hidden JSON block + readable checklist)."""
from __future__ import annotations

import json
import re

from .net import HttpError
from .tz import fmt_date, fmt_pt, parse_iso

# encode() escapes < and > and json.dumps writes one line, so a real block never spans markup or lines.
_STATE_RE = re.compile(r"<!--\s*release-train-state\s+(\{[^<>\n]*\})\s*-->")
_MARKER_RE = re.compile(r"<!--(?=\s*release-train-state)")
_TRUNCATED = "\n\n_(truncated)_"

PHASES = [
    "PREP", "PREGATE", "GATE", "BUMP_SKILL", "BUMP_PR", "CANDIDATE", "CONFIG_TESTS", "VALIDATE_DEV",
    "RELEASE_HOLD", "RELEASE", "SOAK", "VALIDATE_PROD", "CANARY_HOLD", "ROLLOUT_AKS", "ROLLOUT_ARC", "DONE",
]
TERMINAL = {"DONE", "SKIPPED", "SUPERSEDED", "MISSED"}

COMMANDS_HELP = (
    "**Commands** (comment on this issue; write access required): "
    "`/release stop [--cancel-pending] <reason>`, `/release resume`, `/release restart`, `/release retry`, "
    "`/release skip`, `/release override-validation <reason>`, `/release retarget <440 runId>`."
)


def extract(body: str | None) -> dict | None:
    """The state in the body's last block: render() appends the real block after the visible text."""
    if not body:
        return None
    m = None
    for m in _STATE_RE.finditer(body):
        pass
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except ValueError:
        return None


def visible(body: str | None) -> str:
    """An issue body without its state block: the part people read."""
    return _STATE_RE.sub("", (body or "").replace("\r\n", "\n")).rstrip()


def encode(state: dict) -> str:
    text = json.dumps(state, sort_keys=True, separators=(",", ":"))
    return text.replace("<", "\\u003c").replace(">", "\\u003e")


class StateTooLarge(HttpError):
    """The state block alone is longer than an issue body may be. Raised instead of sending a body GitHub would
    reject with HTTP 422, so the callers handle it like any failed issue write."""

    def __init__(self, message: str):
        Exception.__init__(self, message)
        self.status = 422
        self.url = ""
        self.body = message
        self.headers = {}


def _build(text: str, state: dict) -> str:
    return f"{text.rstrip()}\n\n<!-- release-train-state {encode(state)} -->\n"


def body_chars(visible: str, state: dict) -> int:
    """The length of render(visible, state) when nothing has to be cut."""
    return len(_build(_MARKER_RE.sub("&lt;!--", visible), state))


def render(visible: str, state: dict, max_chars: int = 65000) -> str:
    """The issue body: the visible text, then the state as a hidden block. A body over `max_chars` first loses
    the older half of state["history"] until it fits or the history is empty, then the end of the visible text.
    If the state block still doesn't fit, raises StateTooLarge: bounding the rest of the state is the caller's job.
    """
    # Visible text quotes PR titles and stop reasons; break any state marker in it so only the footer parses.
    visible = _MARKER_RE.sub("&lt;!--", visible)
    body = _build(visible, state)
    if len(body) <= max_chars:
        return body
    trimmed = dict(state)
    if "history" in trimmed:
        history = list(trimmed.get("history") or [])
        while history and len(_build(visible, dict(trimmed, history=history))) > max_chars:
            history = history[len(history) // 2:] if len(history) > 1 else []
        trimmed["history"] = history
    body = _build(visible, trimmed)
    if len(body) <= max_chars:
        return body
    block = len(_build("", trimmed))
    if block > max_chars:
        raise StateTooLarge(f"the state block alone needs {block} characters; an issue body may have {max_chars}")
    budget = max_chars - block - len(_TRUNCATED)
    return _build(visible[:budget] + _TRUNCATED if budget >= 0 else "", trimmed)


def _box(done: bool) -> str:
    return "[x]" if done else "[ ]"


def _link(text: str, url: str | None) -> str:
    return f"[{text}]({url})" if url else text


def cycle_markdown(st: dict, cyc, ado_url: str, repo_url: str, extra: list | None = None) -> str:
    def run_url(run_id):
        return f"{ado_url}/_build/results?buildId={run_id}" if run_id else None

    phase = st.get("phase", "PREP")
    # A skipped/superseded/missed cycle shows the steps it reached before it closed, not a full checklist.
    shown = phase if phase in PHASES else st.get("closedFrom") or "PREP"
    idx = PHASES.index(shown) if shown in PHASES else 0
    reached = lambda p: idx > PHASES.index(p) or phase == "DONE"  # noqa: E731
    bump = st.get("bump") or {}
    cand = st.get("candidate") or {}
    rel = st.get("release") or {}
    aks = st.get("aks") or {}
    arc = st.get("arc") or {}
    dev = st.get("devValidation") or {}
    prod = st.get("prodValidation") or {}
    cfg_tests = st.get("configTests") or {}
    notes = st.get("releaseNotes") or {}
    lines = [
        f"## Release train v{st.get('version') or '?'} — canary target {fmt_date(cyc.target)}",
        "",
        f"**Phase:** `{phase}`" + (f" — {st.get('phaseNote')}" if st.get("phaseNote") else ""),
        "",
        "### Checklist",
        f"- {_box(reached('PREP'))} Prep: reminders, gating labels, ME/mdsd check ({fmt_pt(cyc.prep)})",
        f"- {_box(bool(st.get('frozen')))} Final reminder and gating freeze ({fmt_pt(cyc.final_reminder)})",
        f"- {_box(reached('GATE'))} Cutoff and gate ({fmt_pt(cyc.cutoff)})",
        f"- {_box(bool(bump.get('mergedSha')))} Version bump PR "
        + (_link(f"#{bump['pr']}", f"{repo_url}/pull/{bump['pr']}") if bump.get("pr") else "") + " merged",
        f"- {_box(bool(cand.get('buildId')))} Candidate build "
        + (_link(cand.get("tag") or str(cand["buildId"]), run_url(cand["buildId"])) if cand.get("buildId") else ""),
        f"- {_box(cfg_tests.get('result') == 'succeeded' or bool(cfg_tests.get('override')))} Config tests (979) "
        + (_link(str(cfg_tests['runId']), run_url(cfg_tests['runId'])) if cfg_tests.get("runId") else ""),
        f"- {_box(dev.get('verdict') == 'READY' or bool(dev.get('override')))} Dev validation"
        + (f": {dev.get('verdict')}" if dev.get("verdict") else ""),
        f"- {_box(bool(rel.get('runId')))} Release 978 queued (slot {fmt_pt(cyc.release_target)}) "
        + (_link(str(rel['runId']), run_url(rel['runId'])) if rel.get("runId") else ""),
        f"- {_box(bool(rel.get('prodDeployedAt')))} Prod clusters deployed; 24h soak",
        f"- {_box(prod.get('verdict') == 'READY' or bool(prod.get('override')))} Prod validation"
        + (f": {prod.get('verdict')}" if prod.get("verdict") else ""),
        f"- {_box(bool(aks.get('runId')))} AKS rollout 1196 queued (canary target {fmt_date(cyc.canary_date)}) "
        + (_link(str(aks['runId']), run_url(aks['runId'])) if aks.get("runId") else ""),
        f"- {_box(bool(arc.get('runId')))} Arc rollout 1205 queued "
        + (_link(str(arc['runId']), run_url(arc['runId'])) if arc.get("runId") else ""),
        f"- {_box(bool(notes.get('ready')))} Release notes `<TBD>` PR "
        + (_link(f"#{notes['pr']}", f"{repo_url}/pull/{notes['pr']}") if notes.get("pr") else ""),
        f"- {_box(phase == 'DONE')} Done",
        "",
    ]
    if extra:
        lines += ["### Status", ""] + [f"- {line}" for line in extra] + [""]
    gating = st.get("gating") or {}
    if gating.get("prs"):
        lines += ["### Gating PRs", ""]
        for pr in gating["prs"]:
            needs = ", ".join(pr.get("needs") or []) or "ready to merge"
            pr_url = f"{repo_url}/pull/{pr['number']}"
            title = (pr.get("title") or "")[:100].replace("<", "&lt;").replace(">", "&gt;")
            lines.append(f"- {_link('#' + str(pr['number']), pr_url)} {title} — {needs}")
        lines.append("")
    hist = st.get("history") or []
    if hist:
        lines += ["<details><summary>History</summary>", ""]
        for h in hist[-40:]:
            at = parse_iso(h.get("at"))
            lines.append(f"- {fmt_pt(at, with_utc=False)}: {h.get('event')}")
        lines += ["", "</details>", ""]
    lines += [COMMANDS_HELP, "", "_Maintained by the release-train conductor. Do not edit the hidden state block._"]
    return "\n".join(lines)


def control_markdown(gstate: dict) -> str:
    stopped = gstate.get("stopped")
    status = "**STOPPED**" if stopped else "running"
    lines = [
        "## prometheus-collector release train control",
        "",
        f"**Status:** {status}",
    ]
    if stopped:
        lines.append(f"Stopped at {fmt_pt(parse_iso(stopped.get('since')))} by {stopped.get('by', 'unknown')}: "
                     f"{stopped.get('reason', '')}")
    lines += [
        "",
        "Comment `/release stop [--cancel-pending] <reason>` or `/release resume` here (write access required), "
        "or add/remove the `release-train-stopped` label. Cycle commands go on each cycle's tracking issue.",
        "",
        f"Last conductor tick: {fmt_pt(parse_iso(gstate.get('lastTickAt')))}",
        "",
        "_Maintained by the release-train conductor. Do not edit the hidden state block._",
    ]
    return "\n".join(lines)
