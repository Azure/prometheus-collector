# Release train conductor

The release train ships a prometheus-collector release every two weeks. It runs everything from the PR cutoff through the AKS and Arc extension rollouts, aiming for an AKS canary every other Tuesday.

Humans only review PRs, approve the ADO and EV2 gates, and submit the SafeFly request. Every failure and every approval wait is emailed to ci-prometheus-aks-addons@microsoft.com, with the steps that unblock it.

| To | Read |
|---|---|
| Operate the train: schedule, gating, commands, emergency stop, and what each email asks you to do | [Automated release train](../../internal/docs/BUILDANDRELEASE.md#automated-release-train) |
| Set it up: email relay, Key Vault, GitHub App, ADO pipeline and identities, go-live checklist, troubleshooting | [infra/README.md](infra/README.md) |
| Change the code | This file |

## How it works

[`.pipelines/azure-pipeline-release-train.yml`](../../.pipelines/azure-pipeline-release-train.yml) runs `conductor.py tick` every 15 minutes.

All state lives in GitHub issues labelled `release-train`, as hidden JSON in the issue body:
- The **Release train control** issue holds the train-wide state: the stop record, email dedup, approval waits, processed comments, and runs queued outside the train.
- Each cycle has a tracking issue holding that cycle's state.

A tick:

1. Loads the control and tracking issues.
2. Looks for release-pipeline runs queued outside the train:
   - A 978 run the train didn't queue pauses the train.
   - A 1196 or 1205 run pinned to a cycle's candidate is adopted.
3. Applies `/release` comment commands.
4. Evaluates the stop state.
5. If the train is running, it:
   - closes duplicate issues
   - supersedes cycles that an emergency release overtook
   - starts the current cycle at its prep time
   - closes missed cycles
   - advances every open cycle
   - sends approval emails and reminders
6. Applies a stop that arrived during the tick.
7. Syncs each issue's open or closed state with its phase, and saves all state.

Design rules:

- **Idempotent.** A tick derives everything from the issues plus live GitHub and ADO data, so a failed or cancelled tick is safe to repeat. Every email has a dedup key.
- **One tick at a time.** The tick stage holds the exclusive lock of the `release-train` environment with `lockBehavior: runLatest`, so waiting ticks collapse into the newest one. Stop/resume runs and skill runs take no lock.
- **Guarded writes.** Every GitHub, ADO, SafeFly and email write goes through `guard.py`. The guard re-checks the stop state first; under `--dry-run` it only logs the write. A branch commit or a SafeFly draft takes several requests, and each one is checked: a stop part-way leaves the branch as it was, or leaves the SafeFly draft without its answers until the train resumes.
- **No long work in a tick.** Copilot CLI skills run in separate `action=skill` runs of the same pipeline, and a later tick reads their artifact.
- **Humans merge and approve.** The train opens PRs, enables auto-merge and requests reviews. It never merges a PR, approves a gate or submits a SafeFly request.
- **Fail closed.** A missing or inconsistent skill verdict counts as NOT_READY. A stop label the train can't read never resumes it. While the stop label or commands can't be read, the train changes nothing: it emails a conductor error and tries again on the next tick.
- **Public by default.** Issues and comments carry only summaries and links. Transcripts and evidence stay in private ADO artifacts.
- **Python 3.9+ standard library only.** A tick installs nothing.

## Cycle phases

Each cycle targets an AKS canary on Tuesday T. Targets are 14 days apart, anchored at Tue Jan 12, 2027.

| Phase | What the train does | Moves on when |
|---|---|---|
| `PREP` | • Opens the tracking issue<br>• Runs the ME/mdsd/MA upgrade check<br>• Labels gating PRs `release-gating`, enables their auto-merge and requests reviews<br>• Comments the cutoff time on other non-draft PRs to `main` | Prep time (Tue T-7 06:00 PT), once the digest email is sent |
| `PREGATE` | • Re-checks gating PRs every tick and emails new ones<br>• At Thu T-5 13:00 PT, posts final reminders and freezes the non-CVE gating set | The cutoff (Fri T-4 13:00 PT) |
| `GATE` | Blocks while gating PRs are open, or while an earlier cycle is between its version bump and 978. Emails daily while blocked | • The gate clears → `BUMP_SKILL`<br>• Nothing merged since the last bump → `SKIPPED` |
| `BUMP_SKILL` | Queues a `create-release-version-pr` skill run, checks its patch against the guardrail, then pushes `bot/release-<version>` and opens the PR. PRs merged after the skill read `main` are added to the release notes | • The PR is open → `BUMP_PR`<br>• `otelcollector/VERSION` was already bumped by hand → `CANDIDATE` |
| `BUMP_PR` | Emails for approval | The PR is merged |
| `CANDIDATE` | Finds the 440 run of the bump merge commit and waits for its dev-cluster deploys | The candidate is deployed |
| `CONFIG_TESTS` | Queues 979 | 979 succeeded or partially succeeded, or `/release override-validation` |
| `VALIDATE_DEV` | Waits for the candidate's TestKube run and for the nightly test window (09:00–10:30 UTC) to pass. Then queues the dev validation skill run with the candidate's helm revision windows | READY, or override |
| `RELEASE_HOLD` | Holds a READY result from a weekend or holiday until the next business day 06:00 UTC | 978 is queued, pinned to the candidate |
| `RELEASE` | • Opens the release-notes PR<br>• Approval emails for `Deploy_to_Prod_Clusters` and `Push_Images` | `Deploy_to_Prod_Clusters` succeeded |
| `SOAK` | Waits 24 hours | The soak ends |
| `VALIDATE_PROD` | Waits for 978 to finish pushing all images, then queues the prod validation skill run | READY, or override. The cycle is now canary-ready |
| `CANARY_HOLD` | • Holds weekends and holidays until the next business day 06:00 UTC<br>• Queues 1196 pinned to the candidate<br>• Drafts the SafeFly request<br>• Sends the rollout email | 1196 is queued |
| `ROLLOUT_AKS` | Approval emails and reminders for `PROD_Managed_SDP`, then for the six sovereign-cloud stages | 1196 succeeded |
| `ROLLOUT_ARC` | Queues 1205 pinned to the candidate; approval emails and reminders | 1205 succeeded. The train posts a summary → `DONE` |

The release-notes PR is opened as a draft. It fills this release's `<TBD>` image tags from the candidate's tag, and backfills older releases' `<TBD>` tags from their 978 runs. It also lists every PR the candidate ships that the bump skill didn't see: PRs merged after the skill's base commit, including those merged while the bump PR was open or after a `/release retarget`. They go under **AKS and Arc Container Images**. Once MCR serves all four image tags, the train:
- marks the PR ready
- enables auto-merge
- requests review
- emails for approval

Terminal phases:

| Phase | Meaning |
|---|---|
| `DONE` | The Arc rollout succeeded |
| `SKIPPED` | Nothing to release, or `/release skip` |
| `SUPERSEDED` | A release made outside the train shipped this version or a newer one |
| `MISSED` | The next cycle's prep started before this cycle's version bump |

`/release restart` revives a `SKIPPED` or `SUPERSEDED` cycle.

**Approval waits are tracked separately from phases.** Every tick reads the timelines of the runs the train queued or adopted. A wait is either:
- a pending `Checkpoint.Approval` record (an ADO environment approval)
- an EV2 `ApprovalTask` that shows "Waiting for Approval" without "Request Approved"

A new wait is emailed at once. After that, one combined reminder goes out every hour, Mon–Fri 07:00–19:00 PT, not on holidays.

## Code layout

| Path | Contents |
|---|---|
| `conductor.py` | Command-line entry point |
| `config.json` | Schedule, pipelines, skills, guardrails, SafeFly and limits |
| `infra/` | Logic App Bicep and the setup guide |
| `release_train/` | The conductor package |
| `skills/run_skill.sh` | Runs one skill headless with Copilot CLI, in `action=skill` runs |
| `skills/prompt-template.md` | The prompt `run_skill.sh` gives Copilot CLI |
| `tests/` | `unittest` suites, in-memory GitHub and ADO fakes, fixtures from real PRs and runs |

| Module | Purpose |
|---|---|
| `machine.py` | `Train.tick()`: loading, commands, stop and resume, cycle lifecycle, approval emails, control runs |
| `cycle.py` | `CycleRunner`: one cycle's phase handlers, commands and emails |
| `schedule.py` | Calendar: the cycle grid, holiday shifts, queue slots, reminder window |
| `gating.py` | Pure PR classification: otel/TA, ME/mdsd/MA, Dependabot, CVE fixes |
| `memdsd.py` | ME/mdsd/MA version discovery (PMC repodata, NuGet feed) and pin bumps |
| `releasenotes.py` | `<TBD>` image-tag fill, backfill and MCR checks |
| `timeline.py` | ADO timeline reading: approval waits, failed stages |
| `verdict.py` | Fail-closed `verdict.json` parsing |
| `skills.py` | `action=skill` dispatch, artifact reading, and the patch guardrail and apply |
| `safefly.py` | SafeFly V2 draft; never submits |
| `notifier.py` | Email rendering, dedup and throttling, approval reminders, Logic App calls |
| `state.py` | Hidden JSON state in issue bodies, and issue markdown |
| `commands.py` | `/release` comment parsing and authorization |
| `guard.py` | Stop re-check and dry run for every write |
| `github.py` | GitHub REST and GraphQL; every mutation goes through the guard |
| `ghapp.py` | GitHub App installation tokens; a Key Vault key signs the JWT, so the private key never leaves the vault |
| `ado.py` | ADO REST: runs, timelines, pinned queueing, cancel, artifacts |
| `azcli.py` | Entra tokens through `az account get-access-token` |
| `net.py` | HTTP with retries |
| `tz.py` | Time zones: `zoneinfo`, or built-in US Pacific DST rules when tzdata is missing |
| `config.py` | Loads and validates `config.json` |

## Command line

Run from the repository root:

```text
python3 tools/release-train/conductor.py tick [--dry-run] [--now ISO] [--force-step STEP]
python3 tools/release-train/conductor.py control --action stop|resume [--reason TEXT] [--cancel-pending] [--dry-run] [--by NAME]
python3 tools/release-train/conductor.py calendar [--from YYYY-MM-DD] [--count N]
python3 tools/release-train/conductor.py validate-config
```

`--config PATH`, placed before the subcommand, reads another config file (default: `config.json` next to the script).

| Option | Meaning |
|---|---|
| `tick --dry-run` | Reads everything and writes nothing: no PRs, comments, queued runs or email. Logs each write it skips |
| `tick --now` | Simulated current time, ISO 8601. Needs `--dry-run` |
| `tick --force-step` | Skips one time gate on this tick. See below |
| `control --reason` | Why the train is stopped. Stop only |
| `control --cancel-pending` | Stop only: also cancels the train's runs that are only waiting for an approval |
| `control --by` | Who asked; named in the email. Default: `BUILD_REQUESTEDFOR` |

`--force-step` values:

| Value | Effect |
|---|---|
| `PREP` | Starts the next cycle that has no tracking issue now (needed to go live mid-cycle) |
| `GATE` | Runs the final reminder, the freeze and the cutoff now |
| `RELEASE_HOLD` | Skips the business-day hold for 978 |
| `SOAK` | Skips the prod soak |
| `CANARY_HOLD` | Skips the business-day hold for 1196 |

Exit codes:

| Code | Meaning |
|---|---|
| `0` | Done |
| `1` | Errors; the pipeline run fails so they're visible |
| `2` | Usage or configuration error |

| Environment variable | Use |
|---|---|
| `GITHUB_TOKEN` | GitHub token. Takes precedence over the App credentials (local runs) |
| `RT_GITHUB_APP_ID`, `RT_GITHUB_APP_INSTALLATION_ID`, `RT_GITHUB_APP_KEY_ID` | GitHub App credentials. The key ID is the Key Vault key that signs the App JWT |
| `SYSTEM_ACCESSTOKEN`, `RT_ADO_TOKEN` | ADO token. Without either, `az account get-access-token` is used |
| `RT_LOGICAPP_URL` | Email relay URL. A live tick fails without it |
| `RT_EMAIL_OVERRIDE` | Sends every email to these addresses instead (testing); see [infra §2.7](infra/README.md#27-recipient-allow-list-and-rt_email_override) |
| `RELEASE_TRAIN_ENABLED` | `false` stops the train |
| `SYSTEM_DEFINITIONID` | The pipeline's own ID, used to queue skill runs while `ado.releaseTrainPipelineId` is null |
| `BUILD_REQUESTEDFOR` | Who queued a control run |
| `RT_COPILOT_MODEL`, `RT_SKILL_TIMEOUT_MINUTES` | Skill runs: Copilot model, and timeout (default 150 minutes) |

`calendar` prints the upcoming cycles. It reads only `config.json`:

```text
$ python3 tools/release-train/conductor.py calendar --from 2027-01-01 --count 2
cycle 2027-01-12
  prep                            Tue Jan 5 2027 06:00 PST (14:00 UTC)
  final reminder + freeze         Thu Jan 7 2027 13:00 PST (21:00 UTC)
  cutoff + version bump PR        Fri Jan 8 2027 13:00 PST (21:00 UTC)
  release 978 queued (earliest)   Sun Jan 10 2027 22:00 PST (06:00 UTC)
  target canary                   Tue Jan 12 2027
cycle 2027-01-26
  prep                            Tue Jan 19 2027 06:00 PST (14:00 UTC)
  ...
```

A read-only rehearsal against live GitHub and ADO looks like this:

```text
python3 tools/release-train/conductor.py tick --dry-run --now 2027-01-08T21:05:00Z
```

It needs GitHub and ADO credentials. Once a skill run would be queued, it also needs `SYSTEM_DEFINITIONID` or `ado.releaseTrainPipelineId`.

## Pipeline parameters

Queue the release-train pipeline by hand with these parameters:

| Parameter | Applies to | Use |
|---|---|---|
| `action` | — | `run` (default; a tick), `stop`, `resume`, or `skill` |
| `dryRun` | run, stop, resume | `--dry-run` |
| `simulateNow` | run | `--now`; needs `dryRun` |
| `forceStep` | run | `--force-step` |
| `reason` | stop | `--reason` |
| `cancelPending` | stop | `--cancel-pending` |
| `skillName`, `skillInputsB64` | skill | Set by the conductor when it queues a skill run; not for manual use |

The three stages are selected at compile time from `action`:
- **Tick:** lock, 30-minute timeout.
- **Control** (stop/resume): no lock, so a waiting tick never holds it up.
- **Skill:** no lock, 180-minute timeout, and no GitHub or ADO write credentials.

## Configuration

`config.json` is validated on every run; `validate-config` also warns about settings that are off. Before go-live, fill the fields listed in [infra §7](infra/README.md#7-pre-go-live-checklist).

| Key | Meaning |
|---|---|
| `calendar.anchorTarget`, `cadenceDays` | The grid of target canary Tuesdays. Changing the anchor leaves open cycles off the new grid |
| `calendar.prep`, `finalReminder`, `cutoff` | Days before T, and a PT time of day |
| `calendar.releaseOffsetDays`, `queueSlotUTC` | When 978 is queued (T-1), and the business-day slot after a weekend or holiday |
| `calendar.soakHours` | The prod soak, in whole hours (the prod validation skill takes an integer) |
| `calendar.nightlyBlackoutUTC` | The nightly test window (pipeline 1127); dev validation doesn't start inside it, and the dev skill gets it as `avoidWindowUtc` |
| `calendar.reminders` | Approval reminder interval, minimum gap between reminders, weekdays (0 = Monday) and PT window |
| `calendar.holidays`, `holidaysCoverThrough`, `holidayWarningDays` | Holidays. The prep digest, `calendar` and `validate-config` warn when `holidaysCoverThrough` is less than `holidayWarningDays` (90) days away |
| `calendar.projectionHours` | Step durations for the projected canary day in at-risk emails |
| `ado.pipelines`, `pipelineNames` | Pipeline definition IDs and display names |
| `ado.rolloutParameters` | Template parameters for 1196 and 1205 |
| `ado.candidateJobs`, `devClusters` | Which 440 jobs deploy to which dev cluster (ci-dev-aks-mac-eus, ci-dev-aks-tests, ciprom-dev-aks-otlp and ci-dev-arc-wcus), and which branches deploy there. The dev skill gets one deploy window per cluster as `deployWindows`; Arc has no helm history, so its window comes only from these jobs |
| `ado.releaseTrainPipelineId` | This pipeline's definition ID. When null, `SYSTEM_DEFINITIONID` is used |
| `ado.releaseProdStage`, `releasePushStage`, `aksProdStage` | Stage names the train watches |
| `skills`, `guardrails` | Skill names, and the paths each PR-producing skill may change |
| `gating.memdsdTitleRegex` | Title pattern for ME/mdsd/MA upgrade PRs |
| `safefly` | Drafting is off until `serviceId` and `changeTypeId` are set. `fixedAnswers` and `extraAnswers` fill the questionnaire; see below |
| `memdsd`, `releaseNotes` | Package sources, the MCR manifest URL, and how many 978 runs to search for the `<TBD>` backfill |
| `email`, `labels`, `controlIssueTitle`, `reviewTeam`, `botLogins`, `limits` | Recipients and dedup, names, and size limits |

**SafeFly drafts.**
- The draft always answers `ev2.build` (the 1196 run ID) and `ado.build` (its link), plus the team risk and its justification.
- `extraAnswers` maps further question names to templates. A template can use `{start}`, `{end}`, `{version}`, `{runId}`, `{candidateTag}` and `{links}`.
- `{start}` is the queue time rounded up to the hour, and `{end}` is `{start}` plus `windowHours`. Both are UTC, formatted `YYYY-MM-DDTHH:MM:SS`.
- The anticipated window reaches SafeFly only through `extraAnswers`.
- Unknown question names are logged and left unanswered.

## Skill runs

The conductor queues an `action=skill` run pinned to a `main` commit, with `skillName` and `skillInputsB64` (base64 JSON). The skill stage:

- Installs the pinned Copilot CLI (`RT_COPILOT_CLI_VERSION`) from the npm feed, plus kubectl, kubelogin and helm. The feed login writes the job access token into an `.npmrc` file, so the install deletes that file before Copilot runs.
- Runs `skills/run_skill.sh <skill> <inputs.json> <out-dir>`, which:
  - uses the prompt in `skills/prompt-template.md`
  - runs with `--no-ask-user` and a deny list. The deny list blocks:
    - `git push` and `gh`
    - mutating `kubectl` and `helm` subcommands
    - `az pipelines`, `az devops`, `az repos`, `az keyvault`, `az role` and `az ad`
  - always leaves a fail-closed `verdict.json`
- Publishes the `skill-output` artifact:
  - `verdict.json`, `transcript.md`, `skill-run.json`
  - for PR skills, also `changes.patch`, `pr-title.txt` and `pr-body.md`
- Gets read-only cluster, AMW and Grafana access through its own service connection, `prometheus-release-train-validation`.
- Its only GitHub credential is `COPILOT_GITHUB_TOKEN`, a fine-grained token limited to Copilot requests. It gets no GitHub App token and no `SYSTEM_ACCESSTOKEN`.

The skills' "Non-interactive mode (release train)" sections define the inputs and outputs:

| Skill | Inputs | Verdict must echo |
|---|---|---|
| [`create-release-version-pr`](../../.github/skills/create-release-version-pr/SKILL.md) | `version`, `previousVersion`, `baseSha`, `releaseDate` | `candidateTag` (= `version`) |
| [`validate-release-ready-image-cidev`](../../.github/skills/validate-release-ready-image-ci-dev/SKILL.md) | `candidateTag`, `buildRunId`, `buildSha`, `configTestsRunId`, `deployWindows`, `avoidWindowUtc` | `candidateTag` |
| [`validate-release-ready-image-ciprod`](../../.github/skills/validate-release-ready-image-ci-prod/SKILL.md) | `candidateTag`, `releaseRunId`, `deployedAt`, `soakHours`, `configTestsRunId` | `candidateTag` |
| [`upgrade-me-mdsd`](../../.github/skills/upgrade-me-mdsd/SKILL.md) | `baseSha`, `current`, `targets`, `rehosted` | `baseSha` |

A verdict looks like this:

```json
{
  "schemaVersion": 1,
  "skill": "validate-release-ready-image-cidev",
  "verdict": "READY",
  "candidateTag": "7.7.0-main-01-08-2027-1a2b3c4d",
  "checks": [{"name": "ama-metrics pods healthy", "status": "pass", "details": "..."}],
  "blockers": [],
  "unblockSteps": []
}
```

`verdict.py` downgrades a verdict to NOT_READY when any of these holds:
- `schemaVersion` isn't 1
- the skill name doesn't match
- an expected echo is missing or different. An echo counts at the top level or under `inputs`.
- `verdict` isn't READY, NOT_READY or UNVERIFIED
- a READY verdict has no passing check, has a failing check, or lists blockers
- a READY verdict lacks a required check, or reports one as skipped

The required checks are the `REQUIRED` list in each skill's verdict command, mirrored in `verdict.REQUIRED`; `test_timeline_verdict` keeps the two in sync. For `upgrade-me-mdsd` the list depends on the components being upgraded. The other checks are optional: dev validation's `testkube-summary` and `grafana-dashboards`, and prod validation's `grafana-dashboards`.

A check's outcome comes from its first `status`, `result`, `outcome` or `state` field, compared case-insensitively. A check with none of these is read from a boolean `passed`, and otherwise fails.

| Kind | Values | Allowed in a READY verdict |
|---|---|---|
| Pass | `pass`, `passed`, `ok`, `success`, `succeeded`, `ready`, `green` | Yes |
| Warn | `warn`, `warning` | Yes |
| Skip | `skip`, `skipped`, `n/a`, `na`, `not_applicable`, `notapplicable`, `info` | Only for optional checks |
| Fail | Anything else | No |

A skill run whose result isn't succeeded or partially succeeded never counts as READY.

PR-producing skills pass their patch through a guardrail before the conductor commits it through the GitHub API:
- The patch may touch only the paths in `guardrails.<skill>`.
- No binary, mode, rename, copy or symlink changes, and no empty patch.
- The patch is applied with `git apply` in a scratch directory to the files at the base commit.

## Tests

```text
python3 -m unittest discover -s tools/release-train/tests -t tools/release-train
```

The suites cover the calendar (DST and the 2027 holiday collisions), gating, ME/mdsd discovery, release notes, SafeFly payloads, verdicts, timelines and the CLI.
- `tests/fakes.py` answers the real GitHub and ADO clients' HTTP calls in memory. The end-to-end tests in `test_machine.py` therefore exercise URLs, pagination and payloads along with the state machine.
- Fixtures come from real PRs and from real runs of 440, 978 and 1196, plus PMC repodata and NuGet indexes. The Dependabot alerts are synthetic, so the repo's open alerts are never published.

[`.github/workflows/release-train-tests.yml`](../../.github/workflows/release-train-tests.yml) runs the suites on Python 3.9, 3.10 and 3.14, and checks `run_skill.sh` with `bash -n` and shellcheck. It runs for changes to `tools/release-train/**`, `.github/dependabot.yml` or the four release-train skills' `SKILL.md` files.

## Known limitations

**Before go-live:**
- SafeFly `serviceId` and `changeTypeId` are empty, so drafting is off. The anticipated window also needs an `extraAnswers` entry.
- Not yet proven on the 1ES agents:
  - Copilot CLI egress
  - `commands: restricted`
  - `keepAzSessionActive` (needs a workload-identity service connection)
  - tick duration and cost

  The 1ES template drops `settableVariables`.
- How long an EV2 approval request stays pending is unknown, for example a 1196 run queued on a Friday afternoon.
- The holiday list needs confirming.
- The GitHub App needs org-owner approval, and the skill stage needs read access to the npm feed.

**Behavior to know:**
- KSM upgrade PRs don't gate. MCR tags are checked anonymously.
- A Dependabot PR has no human owner to mention, so it gets no reminder comments; the emails list it.
- Command text on issues is public. Users with triage access can stop the train with the label.
- Control runs take no lock. A control run writes a higher `controlRev`, which ticks adopt.
- `--cancel-pending` can cancel a 1196 run that is waiting for sovereign-cloud approvals after its PROD stage finished.
- The train reopens tracking and control issues that a human closed. Use `/release skip` to drop a cycle.
- `/release retry` of 978 or 1196 on a weekend or holiday waits for the next business day 06:00 UTC, like the first run. A 1205 retry is queued at once.
- `/release restart` stops following the cycle's runs, so they get no more approval reminders.
- 979 `partiallySucceeded` counts as passed.
- If a tick dies between queueing a run and saving state, the next tick can queue a duplicate.
- A release-notes PR still open at `DONE` is left for humans.
- Going live mid-cycle needs `--force-step PREP`.
- A cycle that starts right after a release can be `SKIPPED` as a no-op.
- Issue events are read up to 10 pages per issue.
- A pause record for a run queued outside the train is pruned after 30 days. After that, it no longer supersedes cycles.
