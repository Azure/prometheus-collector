"""Skill outputs and the guardrails of their patches.

A tick never runs a skill itself: it records a skill request (agentwork.py), the agent's worker runs the skill in
the request's directory, and `conductor.py skill-result` hands the files the skill left in `out/` (verdict.json and,
for PR skills, changes.patch, pr-title.txt and pr-body.md) to the tick as a SkillOutput.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field

from . import memdsd
from . import verdict as verdict_mod

_DIFF_HEADER = re.compile(r"^diff --git a/(.+?) b/(.+)$")
_FORBIDDEN = re.compile(r"^(GIT binary patch|old mode|new mode|deleted file mode|new file mode 120000|similarity index|"
                        r"rename from|rename to|copy from|copy to)", re.MULTILINE)


class PatchError(Exception):
    pass


@dataclass
class SkillOutput:
    run_id: str  # the skill request id
    verdict: verdict_mod.Verdict
    files: dict = field(default_factory=dict)
    link: str = ""

    def text(self, name: str) -> str | None:
        data = self.files.get(name)
        return data.decode("utf-8", "replace") if data is not None else None


def guardrail_paths(cfg: dict, kind: str) -> list | None:
    """The paths a skill's changes.patch may touch (config.json "guardrails"); None for a skill that opens no PR.
    The ME/mdsd skill may not touch the pin files: the engine bumps those pins itself."""
    paths = (cfg.get("guardrails") or {}).get(kind)
    if paths is None:
        return None
    if kind == "memdsd":
        pins = set(memdsd.PIN_FILES.values())
        return [p for p in paths if p not in pins]
    return list(paths)


# --- patches -----------------------------------------------------------------------

def patch_paths(patch: str) -> list:
    paths = []
    for line in patch.splitlines():
        m = _DIFF_HEADER.match(line)
        if m:
            for p in m.groups():
                if p not in paths:
                    paths.append(p)
    return paths


def check_guardrail(patch: str, allowed: list) -> list:
    """Problems with a patch: paths outside `allowed`, binary/mode/rename/symlink changes, or no changes."""
    problems = []
    paths = patch_paths(patch)
    if not paths:
        problems.append("patch contains no file changes")
    for p in paths:
        if p.startswith("/") or ".." in p.split("/"):
            problems.append(f"unsafe path {p!r}")
        elif not any(p == a or (a.endswith("/") and p.startswith(a)) for a in allowed):
            problems.append(f"path {p} is outside the allowed set ({', '.join(allowed)})")
    m = _FORBIDDEN.search(patch)
    if m:
        problems.append(f"patch contains a forbidden change ({m.group(1)})")
    return problems


def apply_patch(patch: str, base: dict, git: str | None = None) -> dict:
    """Apply a git patch to {path: text|None} base contents with `git apply` in a scratch dir.

    Returns {path: new text|None (deleted)} for every path the patch touches.
    """
    git = git or shutil.which("git") or "git"
    tmp = tempfile.mkdtemp(prefix="rt-patch-")
    try:
        for path, content in base.items():
            if content is None:
                continue
            full = os.path.join(tmp, *path.split("/"))
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8", newline="") as fh:
                fh.write(content)
        patch_file = os.path.join(tmp, ".rt.patch")
        with open(patch_file, "w", encoding="utf-8", newline="") as fh:
            fh.write(patch)
        env = dict(os.environ, GIT_CEILING_DIRECTORIES=os.path.dirname(tmp))
        # Keep line endings byte-exact: system/global git config (e.g. Git for Windows' core.autocrlf=true) would
        # otherwise rewrite the patched files' line endings.
        cmd = [git, "-c", "core.autocrlf=false", "-c", "core.eol=lf", "-c", "core.safecrlf=false",
               "apply", "--whitespace=nowarn", ".rt.patch"]
        proc = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True, env=env, timeout=120)
        if proc.returncode != 0:
            raise PatchError((proc.stderr or proc.stdout or "git apply failed").strip()[:800])
        out = {}
        for path in patch_paths(patch):
            full = os.path.join(tmp, *path.split("/"))
            if os.path.exists(full):
                with open(full, encoding="utf-8", newline="") as fh:
                    out[path] = fh.read()
            else:
                out[path] = None
        return out
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
