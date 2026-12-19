"""Azure CLI helpers: the agent's managed-identity login and access tokens."""
from __future__ import annotations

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


def login_identity(client_id: str, run=subprocess.run) -> None:
    """Signs the Azure CLI in as the user-assigned managed identity `client_id` (no subscription needed)."""
    az(["login", "--identity", "--client-id", client_id, "--allow-no-subscriptions", "--output", "none"], run=run)


def access_token(resource: str, run=subprocess.run) -> str:
    out = az(["account", "get-access-token", "--resource", resource, "--query", "accessToken", "-o", "tsv"], run=run)
    token = out.strip()
    if not token:
        raise AzError(f"empty access token for {resource}")
    return token
