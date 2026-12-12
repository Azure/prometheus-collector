"""Parse and authorize `/release ...` comment commands."""
from __future__ import annotations

import re
from dataclasses import dataclass

COMMANDS = {"stop", "resume", "restart", "retry", "skip", "override-validation", "retarget"}
CONTROL_COMMANDS = {"stop", "resume"}
ALLOWED_ROLES = {"admin", "maintain", "write"}
_LINE = re.compile(r"^\s*/release\s+([a-z-]+)\b(.*)$", re.IGNORECASE)


@dataclass
class Command:
    name: str
    args: str
    cancel_pending: bool
    comment_id: int
    issue_number: int
    author: str
    created_at: str
    url: str

    @property
    def reason(self) -> str:
        return self.args.strip()


def parse(comment: dict) -> Command | None:
    body = comment.get("body") or ""
    for line in body.splitlines():
        m = _LINE.match(line)
        if not m:
            continue
        name = m.group(1).lower()
        if name not in COMMANDS:
            return Command(name=f"unknown:{name}", args=m.group(2), cancel_pending=False, comment_id=comment["id"],
                           issue_number=issue_number(comment), author=_login(comment),
                           created_at=comment.get("created_at", ""), url=comment.get("html_url", ""))
        args = m.group(2)
        cancel = False
        if name == "stop" and re.search(r"(^|\s)--cancel-pending(\s|$)", args):
            cancel = True
            args = re.sub(r"(^|\s)--cancel-pending(?=\s|$)", " ", args)
        return Command(name=name, args=args.strip(), cancel_pending=cancel, comment_id=comment["id"],
                       issue_number=issue_number(comment), author=_login(comment),
                       created_at=comment.get("created_at", ""), url=comment.get("html_url", ""))
    return None


def _login(comment: dict) -> str:
    return ((comment.get("user") or {}).get("login") or "").strip()


def is_bot(comment: dict) -> bool:
    user = comment.get("user") or {}
    return user.get("type") == "Bot" or (user.get("login") or "").endswith("[bot]")


def issue_number(comment: dict) -> int:
    url = comment.get("issue_url") or ""
    tail = url.rstrip("/").rsplit("/", 1)[-1]
    return int(tail) if tail.isdigit() else 0


def authorized(permission: dict | None) -> bool:
    if not permission:
        return False
    role = (permission.get("role_name") or "").lower()
    perm = (permission.get("permission") or "").lower()
    return role in ALLOWED_ROLES or perm in ("admin", "write")


def retarget_run_id(cmd: Command) -> int | None:
    m = re.match(r"^\s*(\d+)\s*$", cmd.args)
    return int(m.group(1)) if m else None
