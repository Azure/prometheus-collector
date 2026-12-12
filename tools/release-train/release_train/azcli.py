"""Token helpers backed by the Azure CLI (pipeline: AzureCLI@2 with workload identity)."""
from __future__ import annotations

import json
import shutil
import subprocess

ADO_RESOURCE = "499b84ac-1321-427f-aa17-267ca6975798"


class AzError(RuntimeError):
    pass


def az(args: list, run=subprocess.run, timeout: float = 120) -> str:
    exe = shutil.which("az") or shutil.which("az.cmd") or "az"
    proc = run([exe] + list(args), capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise AzError(f"az {' '.join(args[:3])} failed ({proc.returncode}): {(proc.stderr or '').strip()[:400]}")
    return proc.stdout


def access_token(resource: str, run=subprocess.run) -> str:
    out = az(["account", "get-access-token", "--resource", resource, "--query", "accessToken", "-o", "tsv"], run=run)
    token = out.strip()
    if not token:
        raise AzError(f"empty access token for {resource}")
    return token


def ado_token(env: dict, run=subprocess.run) -> str:
    """System.AccessToken in the pipeline; an Entra token from the Azure CLI locally."""
    for name in ("RT_ADO_TOKEN", "SYSTEM_ACCESSTOKEN"):
        if env.get(name):
            return env[name]
    return access_token(ADO_RESOURCE, run=run)


def keyvault_sign(key_id: str, digest_b64: str, run=subprocess.run) -> dict:
    out = az(["keyvault", "key", "sign", "--id", key_id, "--algorithm", "RS256", "--digest", digest_b64, "-o", "json"],
             run=run)
    return json.loads(out)
