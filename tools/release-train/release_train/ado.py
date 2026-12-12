"""Azure DevOps REST client: runs, timelines, pinned queueing, cancel and artifacts."""
from __future__ import annotations

import io
import urllib.parse
import zipfile

from . import net
from .timeline import Timeline

API = "7.1"


class Ado:
    def __init__(self, cfg: dict, token: str, guard, log, request=None, raw=None):
        a = cfg["ado"]
        self.base = f"{a['organizationUrl'].rstrip('/')}/{urllib.parse.quote(a['project'])}"
        self.alias = a["pipelineResourceAlias"]
        self.names = a.get("pipelineNames") or {}
        self.token = token
        self.guard = guard
        self.log = log
        self._request = request or net.request_json
        self._raw = raw or net.request
        self._timelines: dict = {}

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"}

    def url(self, path: str, **params) -> str:
        params = {k: v for k, v in params.items() if v is not None}
        params.setdefault("api-version", API)
        return f"{self.base}/_apis/{path}?{urllib.parse.urlencode(params)}"

    def results_url(self, build_id) -> str:
        return f"{self.base}/_build/results?buildId={build_id}"

    def pipeline_name(self, pipeline_id) -> str:
        return self.names.get(str(pipeline_id), f"pipeline {pipeline_id}")

    def get(self, path: str, **params):
        return self._request("GET", self.url(path, **params), self._headers())

    # --- reads ---------------------------------------------------------------
    def build(self, build_id: int) -> dict:
        return self.get(f"build/builds/{int(build_id)}")

    def run(self, pipeline_id: int, run_id: int) -> dict:
        return self.get(f"pipelines/{int(pipeline_id)}/runs/{int(run_id)}")

    def pinned(self, pipeline_id: int, run_id: int) -> tuple:
        """(pinned 440 run id, image tag) of a run's pipeline resource, or (None, None)."""
        res = ((self.run(pipeline_id, run_id).get("resources") or {}).get("pipelines") or {}).get(self.alias) or {}
        pid = (res.get("pipeline") or {}).get("id")
        return (int(pid) if pid else None), res.get("version")

    def timeline(self, pipeline_id: int, build_id: int, cache: bool = True) -> Timeline:
        key = int(build_id)
        if not cache or key not in self._timelines:
            data = self.get(f"build/builds/{key}/timeline")
            self._timelines[key] = Timeline.from_response(data, pipeline_id, key, self.base)
        return self._timelines[key]

    def builds(self, definition: int, branch: str | None = None, top: int = 50, min_time: str | None = None,
               status: str | None = None, order: str = "queueTimeDescending") -> list:
        data = self.get("build/builds", definitions=int(definition), branchName=branch, **{"$top": top},
                        minTime=min_time, statusFilter=status, queryOrder=order) or {}
        return data.get("value") or []

    def builds_for_commit(self, definition: int, sha: str, branch: str = "refs/heads/main", top: int = 50) -> list:
        return [b for b in self.builds(definition, branch=branch, top=top) if b.get("sourceVersion") == sha]

    # --- writes ----------------------------------------------------------------
    def queue(self, pipeline_id: int, desc: str, pin_run: int | None = None, ref: str = "refs/heads/main",
              version: str | None = None, params: dict | None = None, preview: bool = False,
              bypass: bool = False) -> dict | None:
        self_repo = {"refName": ref}
        if version:
            self_repo["version"] = version
        body = {"resources": {"repositories": {"self": self_repo}}, "templateParameters": params or {}}
        if pin_run:
            body["resources"]["pipelines"] = {self.alias: {"runId": int(pin_run)}}
        if preview:
            body["previewRun"] = True
            return self._request("POST", self.url(f"pipelines/{int(pipeline_id)}/runs"), self._headers(), body)
        if not self.guard.permit(desc, needs_result=True, bypass=bypass):
            return None
        return self._request("POST", self.url(f"pipelines/{int(pipeline_id)}/runs"), self._headers(), body, retries=0)

    def cancel(self, build_id: int, desc: str, bypass: bool = False):
        if not self.guard.permit(desc, bypass=bypass):
            return None
        return self._request("PATCH", self.url(f"build/builds/{int(build_id)}"), self._headers(),
                             {"status": "cancelling"})

    # --- artifacts ---------------------------------------------------------------
    def artifact_files(self, build_id: int, name: str) -> dict | None:
        """Files of a build artifact as {relative path: bytes} (top-level folder stripped), or None."""
        try:
            art = self.get(f"build/builds/{int(build_id)}/artifacts", artifactName=name)
        except net.HttpError as exc:
            if exc.status == 404:
                return None
            raise
        url = ((art or {}).get("resource") or {}).get("downloadUrl")
        if not url:
            return None
        if "format=" not in url:
            url += ("&" if "?" in url else "?") + "format=zip"
        _, _, data = self._raw("GET", url, self._headers(), timeout=300)
        files = {}
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                parts = info.filename.replace("\\", "/").split("/")
                rel = "/".join(parts[1:]) if len(parts) > 1 and parts[0] == name else "/".join(parts)
                files[rel] = zf.read(info)
        return files
