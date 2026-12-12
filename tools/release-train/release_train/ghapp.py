"""GitHub App installation tokens; the App's private key never leaves Key Vault."""
from __future__ import annotations

import base64
import hashlib
import json
import time

from . import azcli, net


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64any(text: str) -> bytes:
    text = text.strip()
    padded = text + "=" * (-len(text) % 4)
    if "-" in text or "_" in text:
        return base64.urlsafe_b64decode(padded)
    return base64.b64decode(padded)


def app_jwt(app_id: str, key_id: str, now: float | None = None, sign=None) -> str:
    """RS256 JWT for the App, signed by `az keyvault key sign` (or `sign(digest_b64) -> dict`)."""
    now = int(time.time() if now is None else now)
    header = b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = b64url(json.dumps({"iat": now - 60, "exp": now + 540, "iss": str(app_id)}, separators=(",", ":")).encode())
    signing_input = f"{header}.{payload}"
    digest = base64.b64encode(hashlib.sha256(signing_input.encode("ascii")).digest()).decode("ascii")
    result = (sign or (lambda d: azcli.keyvault_sign(key_id, d)))(digest)
    sig = result.get("signature") or result.get("result") or result.get("value")
    if not sig:
        raise RuntimeError("Key Vault sign returned no signature")
    return f"{signing_input}.{b64url(_b64any(sig))}"


def installation_token(app_id: str, installation_id: str, key_id: str, request=None, sign=None) -> str:
    jwt = app_jwt(app_id, key_id, sign=sign)
    data = (request or net.request_json)(
        "POST", f"https://api.github.com/app/installations/{installation_id}/access_tokens",
        {"Authorization": f"Bearer {jwt}", "Accept": "application/vnd.github+json",
         "X-GitHub-Api-Version": "2022-11-28"}, {}, retries=2)
    return data["token"]


def resolve_token(env: dict) -> str:
    if env.get("GITHUB_TOKEN"):
        return env["GITHUB_TOKEN"]
    missing = [k for k in ("RT_GITHUB_APP_ID", "RT_GITHUB_APP_INSTALLATION_ID", "RT_GITHUB_APP_KEY_ID") if not env.get(k)]
    if missing:
        raise RuntimeError(f"GitHub credentials missing: set GITHUB_TOKEN or {', '.join(missing)}")
    return installation_token(env["RT_GITHUB_APP_ID"], env["RT_GITHUB_APP_INSTALLATION_ID"], env["RT_GITHUB_APP_KEY_ID"])
