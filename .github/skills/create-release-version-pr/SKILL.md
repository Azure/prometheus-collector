---
name: create-release-version-pr
description: Create a prometheus-collector version bump and release notes PR by reviewing every commit merged to main since the previous version bump PR. Use when "create a release PR", "create version bump PR", "prepare release notes", "cut a prometheus-collector release", or "make a PR like #1607".
allowed-tools:
  - run_in_terminal
  - read_file
  - edit_file
  - create_file
---

# Create Release Version and Release Notes PR

Create a release PR like [#1607](https://github.com/Azure/prometheus-collector/pull/1607). The PR must update only:

- `otelcollector/VERSION`
- `RELEASENOTES.md`

The release notes must account for every commit merged to `main` after the previous version bump PR. Do not rely only on commit titles or a hand-selected list.

## Inputs

- **New version** in `MAJOR.MINOR.PATCH` format. Optional: when omitted, bump the current minor version and reset patch to zero.
- **Release date** in `MM-DD-YYYY` format. Default to the current date in Pacific Time if the user does not provide one.

When the user explicitly supplies a version, use it after validation. Otherwise derive the version from `otelcollector/VERSION` on `origin/main`:

```powershell
$currentSemanticVersion = [version]$currentVersion
$newVersion = "{0}.{1}.0" -f `
    $currentSemanticVersion.Major, `
    ($currentSemanticVersion.Minor + 1)
```

For example, `7.2.1` becomes `7.3.0`. Do not ask for confirmation of this default minor bump.

When the date is omitted, calculate it with:

```powershell
$releaseDate = [TimeZoneInfo]::ConvertTimeBySystemTimeZoneId(
    [DateTimeOffset]::UtcNow,
    "Pacific Standard Time"
).ToString("MM-dd-yyyy")
```

## Execution Rules

- Use `gh` for GitHub PR and repository queries.
- Fetch the latest `origin/main` before calculating the release range.
- Never discard or overwrite an existing dirty worktree.
- Create an isolated git worktree from `origin/main` for the release branch.
- Inspect every commit and associated PR in the release range.
- Include every commit exactly once in the release audit.
- Do not commit, push, or create a PR when the user asks only for a preview or draft.
- When the user asks to create the PR, commit, push, and run `gh pr create` without an additional confirmation prompt.

## Non-interactive mode (release train)

This section applies only when `RELEASE_TRAIN_NONINTERACTIVE=1`. Interactive runs ignore it. The biweekly release-train conductor runs this skill headless through `tools/release-train/skills/run_skill.sh` (`copilot -p … --no-ask-user`). The conductor then applies the patch, enforces the path guardrail, pushes a bot branch and opens the PR itself. Phases 2–6 still apply, with the overrides below.

**Rules**

- Never ask the user and never wait for input. Where this file says "ask the user" or "stop", fail the matching check and finish with `NOT_READY`.
- Never `git commit`, `git push`, create a remote branch or call a GitHub write API.
- The runner denies every `gh` command, so replace each `gh` step as the phase mapping says:
  - Use local `git` for commits, subjects and changed paths.
  - Use `ghget` (defined below) for read-only GitHub REST GETs. It sends `GH_TOKEN` when the pipeline sets one. Anonymous calls are limited to 60 per hour, so use the bulk PR listing rather than one call per PR.
  - If a GitHub call fails or is rate-limited, fail `commit-inventory` with the curl error. Don't guess PR associations.
- Write all outputs to `$RELEASE_TRAIN_OUTPUT_DIR` (`$OUT` below). Keep scratch files in `$WORK`, a git-ignored folder inside the worktree. Never print tokens or use `set -x`.
- The commands in this section are bash. The `git` commands in Phases 2–6 also run in bash once the PowerShell backtick line continuations are joined.
- Always write `verdict.json`, even after an unexpected failure.
- Keep the final chat answer to 5 lines or fewer, because the transcript is archived.

**Inputs.** These come from the JSON file at `$RELEASE_TRAIN_INPUTS` and replace the Inputs section above:

| Key | Example | Use |
|-----|---------|-----|
| `version` | `7.7.0` | The new version. Use it verbatim and echo it as `candidateTag`. It is always the minor bump the conductor computed, so don't re-derive or negotiate it. |
| `previousVersion` | `7.6.0` | Must equal `otelcollector/VERSION` at `baseSha`. |
| `baseSha` | full SHA | Replaces `origin/main` everywhere: the worktree base, the end of the commit range and the patch base. |
| `releaseDate` | `01-08-2027` | `MM-DD-YYYY` date for the `## Release` heading and the four image tags. |

Validate the inputs first. The block below replaces Phase 1: there is no `gh repo view` or `gh api user`, no branch and no `-b`. The worktree is detached at `baseSha`, after full history is fetched.

```bash
mkdir -p "$RELEASE_TRAIN_OUTPUT_DIR"
cat > "$RELEASE_TRAIN_OUTPUT_DIR/.rt.sh" <<'EOF'
OUT="$RELEASE_TRAIN_OUTPUT_DIR"; IN="$RELEASE_TRAIN_INPUTS"
# chk NAME STATUS DETAILS [EVIDENCE_URL...] appends a checks[] entry; unblock TEXT appends an unblockSteps[] entry.
chk(){ jq -nc --arg n "$1" --arg s "$2" --arg d "$3" '{name:$n,status:$s,details:$d,evidence:$ARGS.positional}' --args "${@:4}" >> "$OUT/.checks.jsonl"; }
unblock(){ jq -nc --arg s "$1" '$s' >> "$OUT/.unblock.jsonl"; }
inp(){ jq -r --arg k "$1" '.[$k] // empty' "$IN"; }
# ghget API_PATH: read-only GitHub REST GET (gh is denied); on failure curl prints the HTTP status.
ghget(){ local t="${GH_TOKEN:-${GITHUB_TOKEN:-}}"; curl -fsSL --retry 3 -H "Accept: application/vnd.github+json" ${t:+-H "Authorization: Bearer $t"} "https://api.github.com/$1"; }
VERSION=$(inp version); PREV_VERSION=$(inp previousVersion); BASE_SHA=$(inp baseSha); RELEASE_DATE=$(inp releaseDate)
EOF
. "$RELEASE_TRAIN_OUTPUT_DIR/.rt.sh"
bad=()
[[ $VERSION =~ ^[0-9]+\.[0-9]+\.[0-9]+$ && $PREV_VERSION =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || bad+=("version and previousVersion must be MAJOR.MINOR.PATCH")
[[ $VERSION != "$PREV_VERSION" && $(printf '%s\n' "$PREV_VERSION" "$VERSION" | sort -V | tail -1) == "$VERSION" ]] || bad+=("version $VERSION is not greater than $PREV_VERSION")
[[ $BASE_SHA =~ ^[0-9a-f]{40}$ ]] || bad+=("baseSha must be a full commit SHA")
[[ $RELEASE_DATE =~ ^(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])-[0-9]{4}$ ]] || bad+=("releaseDate must be MM-DD-YYYY")
git fetch --no-tags $([ "$(git rev-parse --is-shallow-repository)" = true ] && echo --unshallow) origin +refs/heads/main:refs/remotes/origin/main
git merge-base --is-ancestor "$BASE_SHA" origin/main || bad+=("baseSha is not on main")
[ "$(git show "$BASE_SHA:otelcollector/VERSION" | tr -d '[:space:]')" = "$PREV_VERSION" ] || bad+=("otelcollector/VERSION at baseSha is not $PREV_VERSION")
WT="$(dirname "$(git rev-parse --show-toplevel)")/rt-release-$VERSION-$(date -u +%Y%m%d%H%M%S)"
((${#bad[@]})) || { git worktree add --detach "$WT" "$BASE_SHA" && mkdir "$WT/.rt-work" && echo '*' > "$WT/.rt-work/.gitignore" \
  && printf "WT='%s'\nWORK='%s'\n" "$WT" "$WT/.rt-work" >> "$OUT/.rt.sh"; } || bad+=("git worktree add $WT failed")
if ((${#bad[@]})); then
  chk inputs fail "$(printf '%s; ' "${bad[@]}")"
  unblock "Fix the release-train inputs listed in the inputs check, then re-run this skill"
else
  chk inputs pass "$PREV_VERSION -> $VERSION at ${BASE_SHA:0:8}, release date $RELEASE_DATE" "https://github.com/Azure/prometheus-collector/commit/$BASE_SHA"
fi
```

If `inputs` fails, go straight to **Checks and verdict**. Shell state may not persist between tool calls, so start every later command with `. "$RELEASE_TRAIN_OUTPUT_DIR/.rt.sh" && cd "$WT"`.

**Phase mapping**

| Phase | Headless behavior |
|-------|-------------------|
| Inputs; Phase 1 | Use the block above. Don't derive the version or the Pacific-time date. |
| Phase 2 | Use `$BASE_SHA` wherever the phase says `origin/main`. Replace step 4's `gh` calls as described in **GitHub without `gh`** below. If no boundary is found, `previous-release-boundary` fails. If the boundary's `otelcollector/VERSION` differs from `previousVersion`, keep the boundary Phase 2 selected and mark the check `warn`. |
| Phase 3 | The range is `$PREV_SHA..$BASE_SHA`. Zero commits fails `commit-inventory`. Replace step 2's `gh` calls as described in **GitHub without `gh`**. Save the audit table as `$OUT/audit.md`. |
| Phase 4 | Don't ask about a genuinely ambiguous PR. List it under **AKS and Arc Container Images**, the conservative category, and mark `classification` as `warn`, naming the PR. |
| Phase 5 | Use `releaseDate` in the heading and in all four tags. Keep `<TBD>`, because the release build doesn't exist yet. |
| Phase 6 | Run it as written against `$BASE_SHA`, then run the guardrail below. For step 3, compare each URL and title with the PR listing. A missing or duplicate entry fails `commit-inventory`. A heading or tag problem fails `release-notes-format`. |
| Phase 7 | Skip it. Write the outputs below instead. |
| Failure Handling | "Stop and report" means: fail the matching check, with the exact command and error. Leave the worktree in place. |

**GitHub without `gh`.** After Phase 2 step 3, append `PREV_SHA=<boundary merge SHA>` to `$OUT/.rt.sh`. Then list every PR merged into `main` since the day before the boundary. The search API has its own rate limit and returns 100 PRs per call:

```bash
. "$RELEASE_TRAIN_OUTPUT_DIR/.rt.sh" && cd "$WT"
SINCE=$(date -u -d "@$(( $(git show -s --format=%ct "$PREV_SHA") - 86400 ))" +%F); : > "$WORK/prs.jsonl"; ok=
for p in 1 2 3 4 5; do
  page=$(ghget "search/issues?q=repo:Azure/prometheus-collector+is:pr+is:merged+base:main+merged:%3E%3D$SINCE&per_page=100&page=$p") \
    && jq -e '.incomplete_results==false' <<<"$page" >/dev/null || break
  jq -c '.items[]|{number,title,url:.html_url,mergedAt:.pull_request.merged_at,labels:[.labels[].name],body}' <<<"$page" >> "$WORK/prs.jsonl"
  [ "$(jq '.items|length' <<<"$page")" -lt 100 ] && { ok=1; break; }
done
[ -n "$ok" ] && echo "$(wc -l < "$WORK/prs.jsonl") PRs listed" || echo "PR listing failed: fail commit-inventory with the error above"
```

- **PR number:** use the trailing `(#N)` in the commit subject. Confirm that `#N` is in the listing, with a `mergedAt` within 10 minutes of the commit time (`git show -s --format=%cI {SHA}`). Only a commit without `(#N)` needs a core API call: `ghget repos/Azure/prometheus-collector/commits/{SHA}/pulls`. Accept only a returned PR whose `merge_commit_sha` is that commit.
- **PR details:** take the title, body, labels and URL from the listing. Take changed paths from `git diff --name-only {SHA}^1 {SHA}`.
- **Failures:** a failed listing, or a commit whose PR can't be confirmed, fails `commit-inventory`. A direct commit with no PR stays a commit-URL entry, as in Phase 3.

**Outputs.** Run these from the worktree root. Staging with `git add -A` makes new files appear in the diff; never commit.

```bash
. "$RELEASE_TRAIN_OUTPUT_DIR/.rt.sh" && cd "$WT" && git add -A
CHANGED=$(git diff --cached --name-only "$BASE_SHA" | LC_ALL=C sort | paste -sd' ' -)
[ "$CHANGED" = "RELEASENOTES.md otelcollector/VERSION" ]                    # guardrail-paths
git diff --binary --cached "$BASE_SHA" > "$OUT/changes.patch"
[ -s "$OUT/changes.patch" ] && git apply -R --check "$OUT/changes.patch"   # patch-written
printf 'version bump and rel notes for %s release\n' "$VERSION" > "$OUT/pr-title.txt"
```

`pr-body.md` holds only the description. The conductor inserts it under `# PR Description` in `.github/pull_request_template.md`, marks every checklist item N/A and adds a footer. So don't include the template, its checklists or a `# PR Description` line:

1. Write the Phase 7 step 4 body, without its `# PR Description` line, to `$OUT/pr-body.md`.
2. In the **Release notes** paragraph, close the range at `baseSha`: "after #{PREVIOUS_RELEASE_PR} (`{PREVIOUS_RELEASE_SHORT_SHA}`) through `{BASE_SHA_SHORT}`".

The PR is public. Use only GitHub PR and commit links in it: no ADO links, tokens or internal data.

**Checks and verdict.** Record these checks, in this order:

| `name` | `fail` when | `warn` when |
|--------|-------------|-------------|
| `inputs` | Any entry in `bad` | — |
| `previous-release-boundary` | No boundary PR, or its merge commit isn't an ancestor of `baseSha` | Boundary VERSION ≠ `previousVersion` |
| `commit-inventory` | Zero commits, a failed or rate-limited GitHub call, an unconfirmed commit-to-PR association, or a commit missing or duplicated after Phase 6 | — |
| `classification` | — | A PR was placed by the ambiguity default |
| `release-notes-format` | Phase 6 checks 5–6 fail, or `git diff --check` reports problems | — |
| `guardrail-paths` | Changed paths are not exactly `RELEASENOTES.md` and `otelcollector/VERSION` | — |
| `patch-written` | `changes.patch` is empty or doesn't reverse-apply, or `pr-title.txt` or `pr-body.md` is missing | — |

`READY` means the patch was produced and every check except `classification` was recorded without `fail` or `skipped`. Anything else is `NOT_READY`; this skill never returns `UNVERIFIED`. Record each check once with `chk`, using GitHub links as evidence. For each blocker, call `unblock` with a concrete fix. Then write and validate the verdict in one command. On success the scratch files are removed.

```bash
. "$RELEASE_TRAIN_OUTPUT_DIR/.rt.sh"; touch "$OUT/.checks.jsonl" "$OUT/.unblock.jsonl"
SUMMARY="..."   # one paragraph, see below
REQUIRED='["inputs","previous-release-boundary","commit-inventory","release-notes-format","guardrail-paths","patch-written"]'
jq -s --arg tag "$VERSION" --arg summary "$SUMMARY" --argjson req "$REQUIRED" --slurpfile unblock "$OUT/.unblock.jsonl" '
  ([.[] | select(.status=="fail" or (.status=="skipped" and (.name|IN($req[])))) | "\(.name): \(.details)"]
   + [$req - [.[].name] | select(length>0) | "not evaluated: \(join(", "))"]) as $b
  | (if ($b|length)==0 then "READY" else "NOT_READY" end) as $v
  | {schemaVersion:1, skill:"create-release-version-pr", verdict:$v, candidateTag:$tag, summary:$summary, checks:., blockers:$b,
     unblockSteps:(if $v=="READY" then [] elif ($unblock|length)>0 then $unblock else ["Resolve the blockers above, then re-run this skill"] end),
     generatedAt:(now|floor|todate)}' "$OUT/.checks.jsonl" > "$OUT/verdict.json"
jq -e --arg tag "$VERSION" '.schemaVersion==1 and .skill=="create-release-version-pr" and .candidateTag==$tag and (.summary|length)>0 and .summary!="..."
  and (.verdict|IN("READY","NOT_READY")) and (.generatedAt|test("^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$"))
  and all(.checks[]; .status|IN("pass","fail","warn","skipped"))
  and (if .verdict=="READY" then (.blockers|length)==0 and all(.checks[]; .status!="fail")
       else (.blockers|length)>0 and (.unblockSteps|length)>0 end)' "$OUT/verdict.json" >/dev/null \
  && rm -f "$OUT/.checks.jsonl" "$OUT/.unblock.jsonl" "$OUT/.rt.sh" || echo "verdict.json invalid: fix and rewrite it"
```

`$SUMMARY` is one paragraph covering:

- the version change
- the boundary PR and commit
- the number of commits reviewed
- the entry count in each category

## Phase 1: Prepare an Isolated Release Worktree

1. Verify the repository:

   ```powershell
   git remote get-url origin
   gh repo view Azure/prometheus-collector --json nameWithOwner
   git fetch origin --prune
   ```

2. If the user supplied a version, validate it:

   ```powershell
   if ($suppliedVersion -and $suppliedVersion -notmatch '^\d+\.\d+\.\d+$') {
       throw "Version must use MAJOR.MINOR.PATCH format."
   }
   ```

3. Read the current version from `origin/main`:

   ```powershell
   $currentVersion = (git show origin/main:otelcollector/VERSION).Trim()
   ```

4. Select the new version:

   ```powershell
   $currentSemanticVersion = [version]$currentVersion
   if ($suppliedVersion) {
       $newVersion = $suppliedVersion
   } else {
       $newVersion = "{0}.{1}.0" -f `
           $currentSemanticVersion.Major, `
           ($currentSemanticVersion.Minor + 1)
   }

   $newSemanticVersion = [version]$newVersion
   if ($newSemanticVersion -le $currentSemanticVersion) {
       throw "New version must be greater than $currentVersion."
   }
   ```

5. Create a branch and isolated worktree. Obtain the GitHub login dynamically:

   ```powershell
   $login = gh api user --jq .login
   $branch = "$login/release-{NEW_VERSION}"
   $worktree = Join-Path (Split-Path (git rev-parse --show-toplevel) -Parent) "prometheus-collector-release-{NEW_VERSION}"

   git show-ref --verify --quiet "refs/heads/$branch"
   if ($LASTEXITCODE -eq 0) {
       throw "Local branch $branch already exists."
   }

   git ls-remote --exit-code --heads origin $branch
   if ($LASTEXITCODE -eq 0) {
       throw "Remote branch $branch already exists."
   }

   git worktree add -b $branch $worktree origin/main
   ```

   Perform all remaining file changes and git operations inside this worktree.

## Phase 2: Find the Previous Version Bump PR

The previous release boundary is the most recent commit on `main` that changed both `otelcollector/VERSION` and `RELEASENOTES.md`, mapped back to its merged PR. This includes full and scoped releases such as CCP-only releases. Do not merely choose the latest Git tag, latest release-note-only update, or search by PR title.

1. List first-parent commits that changed `otelcollector/VERSION`:

   ```powershell
   git log origin/main --first-parent --format='%H%x09%s' -- otelcollector/VERSION
   ```

2. Starting with the newest candidate, compare it with its first parent:

   ```powershell
   git diff --name-only "{CANDIDATE_SHA}^1" "{CANDIDATE_SHA}"
   ```

3. Select the first candidate whose changed paths contain both:

   - `otelcollector/VERSION`
   - `RELEASENOTES.md`

4. Map the selected commit to its merged PR:

   - Extract a PR number from a trailing `(#1234)` when available.
   - Otherwise query:

     ```powershell
     gh api `
       -H "Accept: application/vnd.github+json" `
       repos/Azure/prometheus-collector/commits/{CANDIDATE_SHA}/pulls
     ```

   - Select only a PR merged into `main` whose `merge_commit_sha` is the selected commit.
   - Verify its files:

     ```powershell
     gh pr view {PR_NUMBER} --repo Azure/prometheus-collector `
       --json number,title,mergedAt,mergeCommit,files,url
     ```

5. Record:

   - Previous release PR number and URL
   - Previous release merge commit SHA
   - Previous version from that merge commit
   - Previous release date from the first release heading added by that PR

6. Verify the selected merge commit is an ancestor of `origin/main`:

   ```powershell
   git merge-base --is-ancestor {PREVIOUS_RELEASE_SHA} origin/main
   ```

   Stop if no valid previous version bump PR is found or if its merge commit is not on `main`.

## Phase 3: Build the Complete Commit and PR Inventory

1. List every first-parent commit merged after the previous release:

   ```powershell
   git log --first-parent --reverse `
     --format='%H%x09%s' `
     {PREVIOUS_RELEASE_SHA}..origin/main
   ```

   First-parent history is authoritative for what entered `main`.

2. For each commit:

   - Extract the PR number from a trailing `(#1234)` when present.
   - If the number is absent or uncertain, query associated PRs:

     ```powershell
     gh api `
       -H "Accept: application/vnd.github+json" `
       repos/Azure/prometheus-collector/commits/{COMMIT_SHA}/pulls
     ```

   - Use only a PR that was merged into `main` and contains this commit.
   - Query the PR title, body, labels, merge commit, and complete file list:

     ```powershell
     gh pr view {PR_NUMBER} --repo Azure/prometheus-collector `
       --json number,title,body,labels,files,mergeCommit,mergedAt,url
     ```

   - For direct commits with no associated PR, retain the commit title and use a commit URL.

3. Maintain an audit table with one row per first-parent commit:

   | Commit | PR/commit URL | Title | Changed paths | Category | Included |
   |--------|---------------|-------|---------------|----------|----------|

4. Do not silently exclude:

   - Dependabot updates
   - Reverts
   - Release-note hash follow-up PRs
   - Documentation, pipeline, test, workflow, or skill changes
   - Merge commits with unclear titles

5. Exclude a commit only when it is proven to be a duplicate representation of another first-parent entry. Document the reason in the audit.

## Phase 4: Classify Release Note Entries

Use the same two sections as PR #1607:

### AKS and Arc Container Images

Use this category when a PR affects any shipped artifact or its runtime behavior, including:

- Collector, Target Allocator, configuration reader, Fluent Bit, or kube-state-metrics code
- Runtime dependencies used by shipped binaries or images
- Helm chart templates, default configuration, RBAC, toggles, or manifests
- Dockerfiles, base images, packaging, or image build inputs
- Scraping, ingestion, authentication, networking, telemetry, or runtime bug fixes

**All dependency updates belong in this category.** Any PR whose title begins with
`build(deps):` or `build(deps-dev):`, or that is otherwise a dependency bump, is listed
here regardless of which module or directory it touches. This includes bumps confined to
test modules such as `otelcollector/test/ginkgo-e2e/*`, to `internal/referenceapp/*`, and
to repository tooling such as `tools/az-prom-rules-converter`. Do not split dependency
updates across the two categories based on whether the module ships in an image.

### Pipeline/Docs/Templates Updates

Use this category when a PR affects only:

- CI/CD pipelines, GitHub workflows, or build/test infrastructure
- Tests that do not alter a shipped image
- Documentation or release notes
- Repository automation, tools, templates, or skills

Never place a dependency update here, even when it only touches pipeline, test, tooling,
or documentation modules.

If a PR affects both categories, list it once under **AKS and Arc Container Images**. Use the PR title as the entry text unless it is unclear; make only a minimal clarification based on the PR body and diff.

Each entry must use this format:

```markdown
  + PR title (https://github.com/Azure/prometheus-collector/pull/1234)
```

For direct commits:

```markdown
  + Commit title (https://github.com/Azure/prometheus-collector/commit/FULL_SHA)
```

Preserve chronological merge order within each category. Do not list the new release PR itself.

## Phase 5: Update Version and Release Notes

1. Replace the exact content of `otelcollector/VERSION` with the new version. Preserve the file's existing trailing-newline convention.

2. Insert a new release section immediately after the top-level heading in `RELEASENOTES.md`:

   ```markdown
   ## Release {MM-DD-YYYY}
   * Linux image - `mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-collector/images:{NEW_VERSION}-main-{MM-DD-YYYY}-<TBD>`
   * Windows image - `mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-collector/images:{NEW_VERSION}-main-{MM-DD-YYYY}-<TBD>-win`
   * TA image - `mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-collector/images:{NEW_VERSION}-main-{MM-DD-YYYY}-<TBD>-targetallocator`
   * cfg sidecar image - `mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-collector/images:{NEW_VERSION}-main-{MM-DD-YYYY}-<TBD>-cfg`
   * AKS and Arc Container Images :
     + ...

   * Pipeline/Docs/Templates Updates:
     + ...
   ```

3. Omit an empty category rather than adding placeholder text.

4. Leave `<TBD>` in all four image tags. The merge/build commit hash is added by a later PR.

5. Do not alter existing release sections.

## Phase 6: Completeness Verification

Before committing:

1. Re-run the first-parent log and compare it with the audit table.
2. Confirm every commit is included exactly once.
3. Confirm every PR URL exists and matches its title.
4. Confirm no PR merged before or at the previous release boundary is included.
5. Confirm the new section is the first release section.
6. Confirm all four image tags contain:

   - The exact new version
   - The exact release date
   - `<TBD>`
   - The correct component suffix

7. Confirm the only changed files are:

   ```text
   RELEASENOTES.md
   otelcollector/VERSION
   ```

   Use:

   ```powershell
   git diff --check
   git status --short
   git diff -- RELEASENOTES.md otelcollector/VERSION
   ```

Stop and resolve any missing, duplicate, or unexplained entry before proceeding.

## Phase 7: Commit, Push, and Create the PR

> **Headless (`RELEASE_TRAIN_NONINTERACTIVE=1`):** skip this phase. Don't commit, push or run `gh pr create`; write the outputs described in [Non-interactive mode (release train)](#non-interactive-mode-release-train) instead.

1. Commit:

   ```powershell
   git add RELEASENOTES.md otelcollector/VERSION
   git commit -m "version bump and rel notes for {NEW_VERSION} release" `
     -m "Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>"
   ```

2. Push:

   ```powershell
   git push -u origin {BRANCH_NAME}
   ```

3. Create the PR:

   ```powershell
   gh pr create --repo Azure/prometheus-collector `
     --base main `
     --head {BRANCH_NAME} `
     --title "version bump and rel notes for {NEW_VERSION} release" `
     --body-file {PR_BODY_FILE}
   ```

4. The PR body must include:

   ```markdown
   # PR Description
   Version bump and release notes for the **{NEW_VERSION}** release.

   ## Version
   `otelcollector/VERSION`: `{OLD_VERSION}` -> `{NEW_VERSION}`.

   ## Release notes
   Adds `## Release {MM-DD-YYYY}` and covers every commit merged to `main`
   after #{PREVIOUS_RELEASE_PR} (`{PREVIOUS_RELEASE_SHORT_SHA}`).

   **AKS and Arc Container Images**
   - PR title (#1234)

   **Pipeline/Docs/Templates Updates**
   - PR title (#1235)

   ## Follow-up
   Image tags intentionally use `<TBD>`. After this PR merges and the build
   produces `{NEW_VERSION}-main-{MM-DD-YYYY}-<hash>`, update the release notes
   with the actual hash.
   ```

   Omit empty category summaries from the PR body.

5. Return:

   - PR URL
   - New version and release date
   - Previous release boundary PR and commit
   - Total commits reviewed
   - Count in each release-note category

## Failure Handling

- If GitHub API or `gh` authentication fails, stop and report the exact command and error.
- If commit-to-PR association is ambiguous, inspect the commit and candidate PRs; do not guess.
- If a PR's category is genuinely ambiguous after reviewing its files and body, ask the user one focused question.
- If the worktree path or release branch already exists, do not delete it automatically.
- If commit, push, or PR creation fails, leave the worktree and branch intact and report the recovery command.
