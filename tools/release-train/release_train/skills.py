"""Dispatch Copilot CLI skills as `action=skill` pipeline runs and read their outputs.

A tick never runs a skill itself: it queues a separate run of the release-train
pipeline pinned to a base commit, and a later tick reads the `skill-output`
artifact (verdict.json, transcript.md, skill-run.json and, for PR skills,
changes.patch, pr-title.txt and pr-body.md).
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field

from . import verdict as verdict_mod

_DIFF_HEADER = re.compile(r"^diff --git a/(.+?) b/(.+)$")
_FORBIDDEN = re.compile(r"^(GIT binary patch|old mode|new mode|deleted file mode|new file mode 120000|similarity index|"
                        r"rename from|rename to|copy from|copy to)", re.MULTILINE)


class PatchError(Exception):
    pass


@dataclass
class SkillOutput:
    run_id: int
    verdict: verdict_mod.Verdict
    files: dict = field(default_factory=dict)
    link: str = ""

    def text(self, name: str) -> str | None:
        data = self.files.get(name)
        return data.decode("utf-8", "replace") if data is not None else None


def encode_inputs(inputs: dict) -> str:
    return base64.b64encode(json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode("utf-8")).decode("ascii")


class SkillRunner:
    def __init__(self, cfg: dict, ado, pipeline_id: int | None, log):
        self.cfg = cfg
        self.ado = ado
        self.pipeline_id = pipeline_id
        self.artifact = cfg["skills"].get("artifactName", "skill-output")
        self.log = log

    def name(self, key: str) -> str:
        return self.cfg["skills"][key]

    def queue(self, key: str, inputs: dict, base_sha: str, desc: str) -> int | None:
        if not self.pipeline_id:
            raise RuntimeError("SYSTEM_DEFINITIONID (release-train pipeline id) is not set; cannot queue skill runs")
        params = {"action": "skill", "skillName": self.name(key), "skillInputsB64": encode_inputs(inputs)}
        run = self.ado.queue(self.pipeline_id, desc, ref="refs/heads/main", version=base_sha, params=params)
        return int(run["id"]) if run else None

    def poll(self, run_id: int, key: str, expected: dict | None = None, required=None) -> SkillOutput | None:
        """None while the run is in progress; otherwise its parsed (fail-closed) output. `required` defaults to the
        skill's REQUIRED checks."""
        build = self.ado.build(run_id)
        if build.get("status") != "completed":
            return None
        link = self.ado.results_url(run_id)
        files = self.ado.artifact_files(run_id, self.artifact) or {}
        raw = files.get("verdict.json")
        if raw is None:
            v = verdict_mod.Verdict("NOT_READY", problems=[
                f"skill run {run_id} finished ({build.get('result')}) without a verdict.json artifact"])
        else:
            v = verdict_mod.parse(raw, expected_skill=self.name(key), expected=expected,
                                  required=verdict_mod.REQUIRED.get(key, ()) if required is None else required)
        # 1ES steps that run after the skill (SBOM, scans, publish) can fail the job after a READY
        # verdict was written; a run that didn't succeed never counts as READY.
        if v.ready and build.get("result") not in ("succeeded", "partiallySucceeded"):
            v.problems.append(f"skill run {run_id} finished with result {build.get('result')!r}")
            v.status = "NOT_READY"
        return SkillOutput(run_id=int(run_id), verdict=v, files=files, link=link)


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
