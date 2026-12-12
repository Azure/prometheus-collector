#!/usr/bin/env bash
# Runs one release-train skill headless with GitHub Copilot CLI. It always leaves a
# fail-closed <out-dir>/verdict.json and <out-dir>/skill-run.json for the conductor.
#
# Usage: run_skill.sh <skill-name> <inputs.json> <out-dir>
#
# Optional environment:
#   RT_COPILOT_MODEL          passed to copilot --model
#   RT_SKILL_TIMEOUT_MINUTES  wall-clock limit for the copilot run (default 150)
#   COPILOT_GITHUB_TOKEN      Copilot CLI credential; hidden from the agent's shell
#
# Exits 0 whenever the arguments were valid, even if the skill failed: verdict.json carries
# the result. Exits 2 for invalid arguments (still writing the fallback verdict when possible).
set -euo pipefail

readonly ALLOWED_SKILLS=(
  create-release-version-pr
  validate-release-ready-image-cidev
  validate-release-ready-image-ciprod
  upgrade-me-mdsd
)

# Deny rules beat --allow-all-tools. A "shell(cmd sub)" rule matches the command plus its first
# subcommand, and the ":*" form matches by prefix, in case a CLI is not parsed by subcommand.
# These are defense in depth: the read-only roles of the pipeline identities are the real boundary.
DENY_TOOLS=('shell(git push)' 'shell(gh)')
for sub in delete apply patch edit scale rollout annotate label create replace drain cordon \
  uncordon taint set exec cp debug run expose autoscale certificate; do
  DENY_TOOLS+=("shell(kubectl $sub)" "shell(kubectl $sub:*)")
done
for sub in install upgrade uninstall rollback delete test push; do
  DENY_TOOLS+=("shell(helm $sub)" "shell(helm $sub:*)")
done
for sub in pipelines devops repos keyvault role ad; do
  DENY_TOOLS+=("shell(az $sub)" "shell(az $sub:*)")
done
readonly DENY_TOOLS

usage() {
  echo "Usage: $(basename "$0") <skill-name> <inputs.json> <out-dir>" >&2
  exit 2
}

[[ $# -eq 3 && -n "$1" && -n "$2" && -n "$3" ]] || usage
SKILL="$1"
INPUTS="$2"
OUT_DIR="$3"

PYTHON="${PYTHON:-python3}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../../.." && pwd)"
TIMEOUT_MINUTES="${RT_SKILL_TIMEOUT_MINUTES:-150}"
STARTED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
COPILOT_VERSION=""
COPILOT_EXIT=""
VERDICT_SOURCE="skill"

if ! mkdir -p "$OUT_DIR"; then
  echo "run_skill.sh: cannot create output directory '$OUT_DIR'" >&2
  exit 2
fi
OUT_DIR="$(cd "$OUT_DIR" && pwd)"
VERDICT="$OUT_DIR/verdict.json"
if [[ -f "$INPUTS" ]]; then
  INPUTS="$(cd "$(dirname "$INPUTS")" && pwd)/$(basename "$INPUTS")"
fi
# A verdict left by an earlier step must never be mistaken for this run's result.
rm -f "$VERDICT" "$OUT_DIR/verdict.invalid.json"

py() {
  PYTHONIOENCODING=utf-8 "$PYTHON" "$@"
}

# write_fallback BLOCKER: writes the fail-closed NOT_READY verdict.
write_fallback() {
  py - "$VERDICT" "$SKILL" "$1" "${BUILD_BUILDID:-unknown}" <<'PY'
import json
import sys

path, skill, blocker, build_id = sys.argv[1:]
verdict = {
    "schemaVersion": 1,
    "skill": skill,
    "verdict": "NOT_READY",
    "checks": [],
    "blockers": [blocker],
    "unblockSteps": [
        f"Inspect transcript.md in the skill-output artifact of run {build_id}, fix the cause, "
        "then comment /release retry on the release-train issue"
    ],
}
with open(path, "w", encoding="utf-8") as f:
    json.dump(verdict, f, indent=2)
    f.write("\n")
PY
  VERDICT_SOURCE="fallback"
}

write_skill_run() {
  py - "$OUT_DIR/skill-run.json" "$SKILL" "$STARTED_AT" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    "$COPILOT_VERSION" "$COPILOT_EXIT" "$TIMEOUT_MINUTES" "$INPUTS" "$VERDICT_SOURCE" \
    "${BUILD_BUILDID:-}" <<'PY'
import hashlib
import json
import sys

(path, skill, started, finished, version, exit_code, timeout_minutes, inputs,
 verdict_source, build_id) = sys.argv[1:]


def as_int(value):
    try:
        return int(value)
    except ValueError:
        return None


try:
    with open(inputs, "rb") as f:
        inputs_sha256 = hashlib.sha256(f.read()).hexdigest()
except OSError:
    inputs_sha256 = None

record = {
    "schemaVersion": 1,
    "skill": skill,
    "startedAt": started,
    "finishedAt": finished,
    "copilotVersion": version or None,
    "copilotExitCode": as_int(exit_code),
    "timeoutMinutes": as_int(timeout_minutes),
    "inputsSha256": inputs_sha256,
    "verdictSource": verdict_source,
    "buildId": build_id or None,
}
with open(path, "w", encoding="utf-8") as f:
    json.dump(record, f, indent=2)
    f.write("\n")
PY
}

# reject MESSAGE: invalid invocation. Leaves a fail-closed verdict and exits 2.
reject() {
  echo "run_skill.sh: $1" >&2
  write_fallback "$1"
  write_skill_run
  FINALIZED=true
  exit 2
}

# Any unexpected failure must still leave a fail-closed verdict behind.
FINALIZED=false
# Invoked by the EXIT trap. shellcheck 0.9 (ubuntu-24.04 runners) reports this as SC2317, newer versions as SC2329.
# shellcheck disable=SC2317,SC2329
on_exit() {
  local rc=$?
  if [[ "$FINALIZED" != "true" ]]; then
    if [[ -f "$VERDICT" ]]; then
      mv -f "$VERDICT" "$OUT_DIR/verdict.invalid.json" || true
    fi
    write_fallback "run_skill.sh failed unexpectedly with exit code $rc" || true
    write_skill_run || true
  fi
  exit "$rc"
}
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

is_allowed_skill() {
  local s
  for s in "${ALLOWED_SKILLS[@]}"; do
    if [[ "$1" == "$s" ]]; then
      return 0
    fi
  done
  return 1
}

# Prints why the inputs file is unusable; prints nothing when it holds a JSON object.
inputs_problem() {
  py - "$INPUTS" <<'PY'
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as f:
        data = json.load(f)
except (OSError, ValueError) as exc:
    print(f"cannot read JSON from the inputs file: {exc}")
else:
    if not isinstance(data, dict):
        print("the inputs file does not hold a JSON object")
PY
}

render_prompt() {
  py - "$SCRIPT_DIR/prompt-template.md" "$SKILL" "$INPUTS" <<'PY'
import json
import re
import sys

template_path, skill, inputs_path = sys.argv[1:]
with open(template_path, encoding="utf-8") as f:
    template = f.read()
with open(inputs_path, encoding="utf-8") as f:
    text = json.dumps(json.load(f), indent=2, ensure_ascii=False)
# One argv string is capped at 128 KiB; the agent can read the full file instead.
limit = 60000
raw = text.encode("utf-8")
if len(raw) > limit:
    text = (raw[:limit].decode("utf-8", "ignore")
            + "\n... (truncated; read the complete JSON from $RELEASE_TRAIN_INPUTS)")
fence = "`" * max(3, 1 + max((len(run) for run in re.findall(r"`+", text)), default=0))
values = {"SKILL": skill, "INPUTS_JSON": f"{fence}json\n{text}\n{fence}"}
sys.stdout.write(re.sub(r"\{\{(SKILL|INPUTS_JSON)\}\}", lambda m: values[m.group(1)], template))
PY
}

# Prints the verdict when verdict.json is valid; otherwise explains why on stderr and fails.
verdict_status() {
  py - "$VERDICT" <<'PY'
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as f:
        data = json.load(f)
except (OSError, ValueError) as exc:
    sys.exit(f"verdict.json is unreadable: {exc}")
if not isinstance(data, dict):
    sys.exit("verdict.json is not a JSON object")
version = data.get("schemaVersion")
if type(version) is not int or version != 1:
    sys.exit(f"verdict.json has schemaVersion {version!r}, expected 1")
if data.get("verdict") not in ("READY", "NOT_READY", "UNVERIFIED"):
    sys.exit(f"verdict.json has verdict {data.get('verdict')!r}")
print(data["verdict"])
PY
}

# Pipeline artifacts are not masked like logs, so redact secrets the agent may have echoed.
scrub_secrets() {
  py - "$OUT_DIR" <<'PY'
import os
import re
import sys

root = sys.argv[1]
secrets = [os.environ.get(k, "") for k in ("SYSTEM_ACCESSTOKEN", "COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")]
secrets = [s for s in secrets if len(s) >= 8]
tokens = re.compile(
    r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r"|\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})"
)
for folder, _, names in os.walk(root):
    for name in names:
        path = os.path.join(folder, name)
        try:
            with open(path, "rb") as f:
                text = f.read().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        clean = text
        for secret in secrets:
            clean = clean.replace(secret, "***")
        clean = tokens.sub("***", clean)
        if clean != text:
            with open(path, "wb") as f:
                f.write(clean.encode("utf-8"))
            print(f"Redacted secrets in {os.path.relpath(path, root)}")
PY
}

is_allowed_skill "$SKILL" || reject "Unknown skill '$SKILL'; run_skill.sh only runs: ${ALLOWED_SKILLS[*]}"
[[ "$TIMEOUT_MINUTES" =~ ^[1-9][0-9]*$ ]] || reject "RT_SKILL_TIMEOUT_MINUTES must be a positive integer, got '$TIMEOUT_MINUTES'"
problem="$(inputs_problem)"
[[ -z "$problem" ]] || reject "Invalid skill inputs ($INPUTS): $problem"

export RELEASE_TRAIN_NONINTERACTIVE=1
export RELEASE_TRAIN_INPUTS="$INPUTS"
export RELEASE_TRAIN_OUTPUT_DIR="$OUT_DIR"
export COPILOT_TASK_WAIT_TIMEOUT_SECONDS="${COPILOT_TASK_WAIT_TIMEOUT_SECONDS:-900}"
export COPILOT_SKILLS_DIRS="$REPO_ROOT/.github/skills"
export COPILOT_AUTO_UPDATE=false

# shellcheck disable=SC2016 # ADO passes an undefined $(secret) through as literal text
if [[ "${COPILOT_GITHUB_TOKEN:-}" == '$('* ]]; then
  echo "warning: COPILOT_GITHUB_TOKEN holds an unexpanded pipeline macro; is the secret defined?" >&2
  unset COPILOT_GITHUB_TOKEN
fi

render_prompt > "$OUT_DIR/prompt.md"
PROMPT="$(<"$OUT_DIR/prompt.md")"

COPILOT_ARGS=(
  -p "$PROMPT"
  --no-ask-user
  --no-auto-update
  --allow-all-tools
  --allow-all-paths
  --allow-all-urls
  --secret-env-vars=COPILOT_GITHUB_TOKEN
  "--share=$OUT_DIR/transcript.md"
  "--log-dir=$OUT_DIR/logs"
)
for rule in "${DENY_TOOLS[@]}"; do
  COPILOT_ARGS+=("--deny-tool=$rule")
done
if [[ -n "${RT_COPILOT_MODEL:-}" ]]; then
  COPILOT_ARGS+=("--model=$RT_COPILOT_MODEL")
fi

if command -v copilot >/dev/null 2>&1; then
  COPILOT_VERSION="$(timeout 120 copilot --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.]+)?' | head -n 1 || true)"
  echo "Running skill $SKILL with Copilot CLI ${COPILOT_VERSION:-unknown} (timeout ${TIMEOUT_MINUTES}m), output in $OUT_DIR"
  set +e
  (cd "$REPO_ROOT" && timeout --kill-after=60 "${TIMEOUT_MINUTES}m" copilot "${COPILOT_ARGS[@]}" </dev/null)
  COPILOT_EXIT=$?
  set -e
  echo "copilot exited with code $COPILOT_EXIT"
else
  echo "run_skill.sh: copilot is not on PATH" >&2
  COPILOT_EXIT=127
fi

scrub_secrets

reason=""
if [[ ! -f "$VERDICT" ]]; then
  reason="Skill run did not produce a valid verdict.json (copilot exit code $COPILOT_EXIT)"
elif ! status="$(verdict_status)"; then
  mv -f "$VERDICT" "$OUT_DIR/verdict.invalid.json"
  reason="Skill run did not produce a valid verdict.json (copilot exit code $COPILOT_EXIT)"
elif [[ "$status" == "READY" && "$COPILOT_EXIT" != "0" ]]; then
  # A READY verdict from a run that crashed or timed out may predate checks that never ran.
  mv -f "$VERDICT" "$OUT_DIR/verdict.invalid.json"
  reason="Skill wrote a READY verdict but copilot exited with code $COPILOT_EXIT, so the run may be incomplete"
fi
if [[ -n "$reason" ]]; then
  echo "run_skill.sh: $reason; writing the fail-closed verdict" >&2
  write_fallback "$reason"
fi
write_skill_run
FINALIZED=true

echo "verdict.json (from $VERDICT_SOURCE):"
cat "$VERDICT"
exit 0
