# Release train engine

The release train ships a prometheus-collector release every two weeks. It runs everything from the PR cutoff through the AKS and Arc extension rollouts, aiming for an AKS canary every other Tuesday. `conductor.py` is the engine.

People review PRs, and approve the ADO and EV2 gates and the SafeFly requests. The engine submits the SafeFly request when `safefly.submit` is true in `config.json`, which stays false until SafeFly confirms that a managed identity can submit; otherwise it saves a draft, and the rollout email asks a person to submit it. Every failure and every approval wait is emailed to ci-prometheus-aks-addons@microsoft.com, with the steps that unblock it.

| To | Read |
|---|---|
| Operate the train: schedule, gating, commands, emergency stop, and what each email asks you to do | [Automated release train](../../internal/docs/BUILDANDRELEASE.md#automated-release-train) |
| Set up the agent: access, egress, the agent definition, the go-live checklist and troubleshooting | [agent/README.md](agent/README.md) |
| Set up the email relay and the watchdog | [infra/README.md](infra/README.md) |
| Change the code | This file |

## How it works

The Azure SRE Agent `ci-prom-release-train` runs two scheduled tasks as its custom agent `release-train`. Both follow the runbook skill [`release-train`](../../.github/skills/release-train/SKILL.md) and run the engine from the agent's copy of `main`:
- The **driver** (`0,30 * * * *`, UTC) runs one `tick`.
- The **worker** (`15,45 * * * *`, UTC) claims one skill request, runs that skill's worker mode, and submits the outputs with `skill-result`.

[Agent runtime](#agent-runtime) has the details.

All state lives in GitHub:
- Issues the train opened (as `agent.githubActor`) and labelled `release-train` hold it as hidden JSON in the issue body. The train ignores state, `/release` commands and the `release-train-stopped` label on any other issue, so the `release-train` label alone, which triage access can add, never gives control of the train:
  - The **Release train control** issue holds the train-wide state: the stop record, email dedup, approval waits, processed comments, commands waiting to be retried, runs queued outside the train, and the known runs still in progress.
  - Each cycle has a tracking issue holding that cycle's state, including its skill requests.
- Two refs outside `refs/heads`:
  - `refs/release-train/lease/<epoch>`: the lease, held by the one run that may write.
  - `refs/release-train/heartbeat`: the last completed tick, which the watchdog reads.

A tick:

1. Runs the GitHub preflight, then takes the lease.
2. Loads the control and tracking issues.
3. Looks for release-pipeline runs queued outside the train. It reads each pipeline's runs queued since the train went live (at most the last 21 days), and every run still in progress, whenever it was queued:
   - A run pinned to an open cycle's candidate is adopted once the cycle has reached the step that would queue it: 978 after dev validation, 1196 and 1205 after prod validation. Found earlier, it's held: the train pauses, and once it's resumed, the cycle follows the run from that step instead of queueing its own, unless the run was cancelled or failed by then. A run that had already failed or been cancelled when the train found it is only noted, at any step, so the cycle doesn't follow it. `/release retarget` is refused while a held run is in progress, and once the release pipeline runs for the candidate.
   - Any other 978 run pauses the train, unless it already failed or was cancelled. That includes a run pinned to the candidate of a cycle that's closed (done, skipped, superseded or missed), and a run queued before the train went live, if it's still in progress.
   - Other 1196 and 1205 runs are only noted.
   - A run the train only noted because it had failed or been cancelled (including a held run cancelled before its cycle followed it) is classified again if a stage of it is rerun: a 978 run then pauses the train, and a run pinned to an open cycle's candidate is held or adopted. The scan reads the runs in progress last and classifies a run that's in both lists as that list shows it, so a stage rerun that starts between the two reads is classified on that tick.
   - If the scan doesn't finish (a run list can't be read in full, a run's pinned build can't be read, or an adoption fails), no 978, 1196 or 1205 run is queued on that tick.
4. Applies `/release` comment commands.
5. Evaluates the stop state.
6. If the train is running, it:
   - closes duplicate issues
   - supersedes cycles that an emergency release overtook, at any step. That includes a cycle whose rollout is queued, unless the release ships a build of the same commit as the cycle's candidate
   - starts the current cycle at its prep time
   - closes missed cycles
   - advances every open cycle, which includes recording skill requests and acting on submitted skill results
   - sends approval emails and reminders
7. Applies a stop that arrived during the tick.
8. Syncs each issue's open or closed state with its phase, and saves all state.
9. Writes the heartbeat, then releases the lease.

Design rules:

- **Idempotent.** A tick derives everything from the issues plus live GitHub and ADO data, so a failed or cancelled tick is safe to repeat. Every email has a dedup key.
- **One writer at a time.** A run that writes takes the lease first, by creating the next `refs/release-train/lease/<epoch>` ref. Creating a ref is atomic, so only one run gets each epoch. The lease lasts 20 minutes, is renewed while the run works, and is checked before every write. A run that finds it held exits `locked`, and the next scheduled run tries again.
- **Guarded writes.** Every GitHub, ADO, SafeFly and email write goes through `guard.py`. The guard re-checks the stop state and then the lease; under `--dry-run` it only logs the write. A write that has to wait for a new token is checked once the token is here, so a slow token can't carry it past a stop or a lost lease. Nor can a slow lease check (a re-read of the lease or a renewal): when it leaves the last stop read `limits.stopRecheckSeconds` or more old, the stop state is read again and then the lease, and after three such rounds in a row the write is refused as if the stop state couldn't be read. A branch commit or a SafeFly draft takes several requests, and each one is checked: a stop part-way leaves the branch as it was, or leaves the SafeFly draft without its answers until the train resumes.
- **No long work in a tick.** A tick only records a skill request. The worker runs the skill in its own agent thread, and `skill-result` feeds the outputs to a tick that holds the lease.
- **Humans approve; the engine merges only its own and bot PRs.** The engine squash-merges a PR, pinned to its head SHA, once a person with write access or above has approved that head commit and none has requested changes, its `mergeable_state` is `clean`, and the head commit has at least one check run or status, every one of which succeeded or was skipped. An approval of an earlier commit doesn't count: the main ruleset keeps approvals when new commits are pushed, so after Dependabot or the train updates a branch, someone approves it again. A request for changes counts whichever commit it was made on. Reviews from anyone else don't count either way, and if a reviewer's permission can't be read, nothing merges on that tick. It merges only the train's own PRs and the gating PRs opened by the bots in `merge.botAuthors`; people merge their own PRs. It never approves a gate.
- **REST only, one repository.** The agent's GitHub connection authenticates only REST calls under `/repos/Azure/prometheus-collector/`. So the engine uses no GraphQL, no `/search` and no asset uploads, and therefore no auto-merge, no draft-to-ready and no issue pinning. Commits go through the Git Data API, so GitHub signs them. Branches only fast-forward: the `code-reviews` ruleset blocks force-pushes and deletions on every branch.
- **Fail closed.** A missing or inconsistent skill verdict counts as NOT_READY. A stop label the train can't read never resumes it. While the stop label or commands can't be read, the train changes nothing: it emails a conductor error and tries again on the next tick. That includes a comment listing that doesn't end within 100 requests; each tick then reads on from where the last one stopped, so a `/release stop` behind thousands of comments is still found. It also includes 100 or more open issues carrying both `release-train` and the stop label: the train reads only the newest 100, so one of its own issues could be beyond them, and it waits until the stop label is removed from the issues it didn't open. To load its state, the train lists only the `release-train` issues it opened (GitHub filters them by creator), so issues others label can't push its own out of the listing. It reads at most 500 open ones and 300 closed ones updated in the last 30 days; when it finds that many, it can't tell whether one more holds its control or a cycle's state, so the run changes nothing and writes no heartbeat (the watchdog emails), and the log says to remove the `release-train` label from the issues the train no longer needs. A command it can't handle yet (its author's permission or the stop state can't be read, an API call fails, or a listing it needs doesn't end) is retried on later ticks: until a pending `/release stop` is handled, the train changes nothing, and any other command is dropped with a reply after a day. The control issue keeps such a command by its comment ID (up to `limits.maxPendingCommands`), and each tick reads it again by ID, so the comment cursor moves on past it and later commands are still read in time. A failed GitHub preflight, a write that GitHub attributes to another account (`ActorMismatch`) or a lost lease (`LeaseLost`) ends the run with no further writes and no heartbeat, so the heartbeat goes stale and the watchdog emails. A tick that can't save the control state writes no heartbeat either ([Known limitations](#known-limitations)).
- **Public by default.** Issues and comments carry only summaries and links. Transcripts and evidence stay in the agent's threads, which only the agent's users can read. The lease and heartbeat refs are public, and hold only times, run IDs, error classes and the stop state.
- **Liveness.** Every completed tick writes the heartbeat, unless it couldn't save the control state. The watchdog emails when no tick has completed for 2 hours; see [infra/README.md](infra/README.md).
- **Python 3.9+ standard library only.** A tick installs nothing.

## Cycle phases

Each cycle targets an AKS canary on Tuesday T. Targets are 14 days apart, anchored at Tue Jan 12, 2027.

| Phase | What the train does | Moves on when |
|---|---|---|
| `PREP` | • Opens the tracking issue<br>• Runs the ME/mdsd/MA upgrade check. For new Windows packages, it first creates their draft releases and emails the upload steps (see below)<br>• Labels gating PRs `release-gating`; CODEOWNERS requests their reviews. From then on, every tick merges the eligible gating PRs that are approved and green<br>• Comments the cutoff time on other non-draft PRs to `main` | Prep time (Tue T-7 06:00 PT), once the digest email is sent |
| `PREGATE` | • Re-checks gating PRs every tick and emails new ones<br>• At Thu T-5 13:00 PT, posts final reminders and freezes the non-CVE gating set | The cutoff (Fri T-4 13:00 PT) |
| `GATE` | Blocks while gating PRs are open, or while an earlier cycle is between its version bump and 978. Emails daily while blocked | • The gate clears → `BUMP_SKILL`<br>• Nothing merged since the last bump → `SKIPPED` |
| `BUMP_SKILL` | Requests the `create-release-version-pr` skill, checks its patch against the guardrail, then commits `bot/release-<version>` through the Git Data API and opens the PR. PRs merged after the skill read `main` are added to the release notes | • The PR is open → `BUMP_PR`<br>• `otelcollector/VERSION` was already bumped by hand → `CANDIDATE` |
| `BUMP_PR` | Emails for approval, and merges the PR once it's approved and its checks are green | The PR is merged |
| `CANDIDATE` | Finds the newest 440 run of the bump merge commit among the runs on `main` queued since an hour before the merge, reading 100 at a time and up to 500, then waits for its dev-cluster deploys. If it couldn't read them all and none of those it read is a run of the commit, it emails at once instead of reporting that no build exists | The candidate is deployed |
| `CONFIG_TESTS` | Queues 979 | 979 succeeded or partially succeeded, or `/release override-validation`. The waiver reaches both validation skills, which record only `config-processing-979` as a warning naming who waived it and why |
| `VALIDATE_DEV` | Waits for the candidate's TestKube run and for the nightly test window (09:00–10:30 UTC) to pass. Then requests the dev validation skill with each dev cluster's deploy window, taken from the ADO deploy jobs; the skill checks them against AMW | READY, or override |
| `RELEASE_HOLD` | Holds a READY result from a weekend or holiday until the next business day 06:00 UTC. The hold is checked again, at the current time, right before the queue request, so a tick that reaches the request after a weekend or holiday has begun (midnight PT) queues nothing | 978 is queued, pinned to the candidate |
| `RELEASE` | • Pushes the release-notes branch<br>• Approval emails for `Deploy_to_Prod_Clusters` and `Push_Images` | `Deploy_to_Prod_Clusters` succeeded |
| `SOAK` | Waits 24 hours | The soak ends |
| `VALIDATE_PROD` | Waits for 978 to finish pushing all images, then requests the prod validation skill | READY, or override. The cycle is now canary-ready |
| `CANARY_HOLD` | • Holds until the cycle's canary day at `calendar.canary.timePT` (06:00 PT), and holds weekends and holidays until the next business day 06:00 UTC. The holds are checked again, at the current time, right before the queue request<br>• Queues 1196 pinned to the candidate<br>• Drafts the SafeFly request, and submits it when `safefly.submit` is true<br>• Sends the rollout email | 1196 is queued |
| `ROLLOUT_AKS` | Approval emails and reminders for `PROD_Managed_SDP`, then for the six sovereign-cloud stages | 1196 succeeded |
| `ROLLOUT_ARC` | Queues 1205 pinned to the candidate; approval emails and reminders | 1205 succeeded. The train posts a summary → `DONE` |

**The release-notes PR.** The branch `bot/release-notes-<version>` is pushed when 978 is queued. It fills this release's `<TBD>` image tags from the candidate's tag, and backfills older releases' `<TBD>` tags from their 978 runs. It also lists every PR the candidate ships that the bump skill didn't see: PRs merged after the skill's base commit, including those merged while the bump PR was open or after a `/release retarget`. They go under **AKS and Arc Container Images**. The train opens the PR, not as a draft, only once MCR serves all four image tags. Then it emails for approval, and merges the PR once it's approved and its checks are green.

**Windows ME/MA packages.** Windows images download the ME and MA packages from GitHub releases, and the engine can't upload release assets. So at prep, for each new Windows package, the engine creates a **draft** prerelease (`Prometheus-ME-Windows-<version>` or `Prometheus-MA-Windows-<version>`, with hyphens for the version's dots) whose body has the feed package's SHA-256, and emails the upload steps. A person downloads the package from the msazure `Official` feed, uploads it to the draft and publishes the release. A package is ready when its release is published and has the asset, with that SHA-256 as its `digest`. The engine requests the `upgrade-me-mdsd` skill once every Windows package is ready, or at prep when there's none. If the uploads aren't done by prep + `memdsd.windowsUploadHours` (48), or by the gating freeze if that comes first, only the Windows packages that aren't ready move to the next cycle, which reuses their draft releases. The Linux pins and any Windows package that is ready go ahead: the ME and MA pins in `setup.ps1` are independent. If nothing is left to bump, the cycle has no upgrade PR.

**Skill requests expire.** A worker's claim on a request lasts 90 minutes. A request gets up to 3 attempts and must finish within 8 hours (12 for `upgrade-me-mdsd`). An expired request counts as NOT_READY, and the step's skill-failure email goes out.

Terminal phases:

| Phase | Meaning |
|---|---|
| `DONE` | The Arc rollout succeeded |
| `SKIPPED` | Nothing to release, or `/release skip` |
| `SUPERSEDED` | A release made outside the train shipped this version or a newer one. The train stops following the cycle's runs, and the SUPERSEDED email lists the rollout runs to cancel |
| `MISSED` | The next cycle's prep started before this cycle's version bump |

`/release restart` revives a `SKIPPED` or `SUPERSEDED` cycle. A restarted cycle releases even when nothing was merged after the last version bump: its bump request sets `allowNoCommits`.

**Approval waits are tracked separately from phases.** Every tick reads the timelines of the runs the train queued or adopted. A wait is either:
- a pending `Checkpoint.Approval` record (an ADO environment approval)
- an EV2 `ApprovalTask` that shows "Waiting for Approval" without "Request Approved"

A new wait is emailed at once. After that, one combined reminder goes out every hour, Mon–Fri 07:00–19:00 PT, not on holidays.

## Code layout

| Path | Contents |
|---|---|
| `conductor.py` | Command-line entry point |
| `config.json` | Schedule, pipelines, skills, guardrails, merges, SafeFly, the agent, the lease, skill requests and limits |
| `agent/` | The SRE Agent definition, the terminal hook, the egress allowlist, the Container Insights manifest for the prod CI cluster, and the setup guide |
| `infra/` | Logic App Bicep (the email relay and the watchdog) and its setup guide |
| `release_train/` | The engine package |
| `tests/` | `unittest` suites, in-memory GitHub and ADO fakes, fixtures from real PRs and runs |
| [`../../.github/skills/release-train/SKILL.md`](../../.github/skills/release-train/SKILL.md) | The runbook skill the scheduled tasks follow |

| Module | Purpose |
|---|---|
| `machine.py` | `Train.tick()`: loading, commands, stop and resume, cycle lifecycle, approval emails |
| `cycle.py` | `CycleRunner`: one cycle's phase handlers, merges, commands and emails |
| `schedule.py` | Calendar: the cycle grid, holiday shifts, queue slots, reminder window |
| `gating.py` | Pure PR classification: otel/TA, ME/mdsd/MA, Dependabot, CVE fixes |
| `memdsd.py` | ME/mdsd/MA version discovery (PMC repodata, NuGet feed) and pin bumps |
| `releasenotes.py` | `<TBD>` image-tag fill, backfill and MCR checks |
| `timeline.py` | ADO timeline reading: approval waits, failed stages |
| `verdict.py` | Fail-closed `verdict.json` parsing |
| `agentwork.py` | Skill requests, claims and results |
| `lease.py` | The lease and heartbeat refs |
| `skills.py` | The patch guardrail and apply |
| `safefly.py` | SafeFly V2 draft, then submit when enabled; never reads a request's status, and never gates EV2 |
| `notifier.py` | Email rendering, dedup and throttling, approval reminders, Logic App calls with an Entra token |
| `state.py` | Hidden JSON state in issue bodies, and issue markdown |
| `commands.py` | `/release` comment parsing and authorization |
| `guard.py` | Stop and lease re-check, and dry run, for every write |
| `github.py` | GitHub REST only, every call under `/repos/Azure/prometheus-collector/`: Git Data API commits and merges; every mutation goes through the guard |
| `ado.py` | ADO REST: runs, timelines, pinned queueing, cancel |
| `azcli.py` | Managed identity login, and Entra tokens through `az account get-access-token` |
| `net.py` | HTTP, with retries for reads |
| `tz.py` | Time zones: `zoneinfo`, or built-in US Pacific DST rules when tzdata is missing |
| `config.py` | Loads and validates `config.json` |

## Command line

Run from the repository root:

```text
python3 tools/release-train/conductor.py tick [--force-step STEP]
python3 tools/release-train/conductor.py claim-skill
python3 tools/release-train/conductor.py claim-skill --dry-run --skill KIND --inputs FILE --base SHA
python3 tools/release-train/conductor.py skill-result --id RQ --dir DIR
python3 tools/release-train/conductor.py lease-status
python3 tools/release-train/conductor.py calendar [--from YYYY-MM-DD] [--count N]
python3 tools/release-train/conductor.py validate
python3 tools/release-train/conductor.py test-email
```

| Command | What it does | Writes |
|---|---|---|
| `tick` | One tick over all open cycles | Yes, under the lease |
| `claim-skill` | Claims the oldest claimable skill request and prepares its request directory (see [Agent runtime](#agent-runtime)). With `--skill`, `--inputs` and `--base`, which go together and only with `--dry-run`, it creates a synthetic request instead, for testing a skill | The claim, under the lease |
| `skill-result` | Runs a tick with that request's outputs; see [Skill runs](#skill-runs). With `--dry-run`, it only validates them | Yes, under the lease |
| `lease-status` | The top lease, whether it has expired, and the heartbeat | None |
| `calendar` | The next `N` cycles (default 6) whose target canary is on or after the date (default: today PT), plus the holiday-coverage warning. Reads only `config.json` | None |
| `validate` | Checks `config.json`, and that each `skills` value is the `name` of a skill under `.github/skills` | None |
| `test-email` | Sends one fixed test email to `email.to` through the email workflow. Ignores the stop state and the lease | Email |

Global options go before or after the command. One that doesn't apply to the command is ignored, unless it makes the command invalid:

| Option | Meaning |
|---|---|
| `--runtime agent\|local` | Where the engine runs; see below. Default: `agent` |
| `--config PATH` | Reads another config file. Default: `config.json` next to `conductor.py` |
| `--json` | Prints exactly one JSON document on stdout. The human log goes to the log file and stderr |
| `--dry-run` | Reads everything and writes nothing: no PRs, comments, queued runs, SafeFly requests, email, lease or heartbeat. Logs each write it skips |
| `--now ISO` | Simulated current time, ISO 8601. Needs `--dry-run` |
| `--email-to ADDR[,ADDR]` | Sends every email to these addresses instead of `email.to`, for testing. The email workflow accepts only its allowed recipients; see [infra/README.md](infra/README.md) |
| `--wait-lock` | When the lease is held, tries again every 15–30 seconds for up to `lease.waitLockSeconds`, then gives up with `locked` |

Runtimes:
- **`agent`**, the default (the scheduled tasks pass no runtime option). GitHub requests carry no Authorization header: the agent's GitHub connection adds the GitHub App's token to REST calls under `/repos/Azure/prometheus-collector/`. The engine signs in to Azure as the agent's managed identity (`az login --identity`), and gets ADO, SafeFly and email tokens with `az account get-access-token`.
- **`local`**, on a developer machine. GitHub requests use `GITHUB_TOKEN`, the only environment variable the engine reads, and Azure tokens come from your own `az login`. `tick`, `claim-skill` and `skill-result` run only with `--dry-run` and need `GITHUB_TOKEN`; the read-only commands work without it. `test-email` runs only in the agent.

`--force-step` values. Each skips one time gate on this tick:

| Value | Effect |
|---|---|
| `PREP` | Starts the next cycle that has no tracking issue now (needed to go live mid-cycle) |
| `GATE` | Runs the final reminder, the freeze and the cutoff now |
| `RELEASE_HOLD` | Skips the business-day hold for 978 |
| `SOAK` | Skips the prod soak |
| `CANARY_HOLD` | Skips the canary-day and business-day holds for 1196 |

**JSON output.** With `--json`, a command prints one line of JSON and nothing else. Every command prints the same keys. A tick that hit one error looks like this:

```json
{"schema": 1, "command": "tick", "status": "failed", "dryRun": false, "runtime": "agent",
 "now": "2027-01-05T14:00:03Z", "run": "a1b2c3d4e5f6",
 "actions": {"comment": 3, "email": 1},
 "errors": [{"where": "cycle 2027-01-12 GATE", "class": "HttpError"}],
 "skillRequests": {"pending": 1, "claimed": 0, "ids": ["rq-1a2b3c4d"]},
 "stopped": false,
 "lease": {"held": true, "epoch": 42, "released": true},
 "heartbeat": "written",
 "nextMilestone": {"cycle": "2027-01-12", "step": "cutoff", "at": "2027-01-08T21:00:00Z"},
 "log": "/root/release-train/logs/20270105T140003Z-tick-a1b2c3d4.log",
 "request": null, "calendar": null, "validation": null, "leaseStatus": null, "email": null}
```

- No untrusted text, anywhere: no PR titles or bodies, comments, skill outputs or HTTP error bodies. The scheduled runs report only what's in the JSON.
- `status`:
  - `ok`
  - `locked`: another run holds the lease
  - `stopped`: a soft stop is active. `claim-skill` then claims nothing, and `skill-result` consumes nothing: the claim expires, and the request is retried after the train resumes
  - `failed`: `errors` isn't empty
  - `none`: `claim-skill` found nothing to claim
  - `claimed`: `claim-skill` claimed a request
  - `stale`: `skill-result` found the request unknown, done, expired or past its deadline, or the tick didn't consume the result (for example, the cycle had moved on)
- `actions` counts the guarded writes by their first word; in a dry run, the writes it would make. A write that its last check refuses isn't sent or counted: a 978 or 1196 queue whose hold began while the tick ran, or a cancel of a run that started deploying.
- `errors[]`: `where` is a fixed engine location (a cycle and step, or a module), and `class` the exception's class. Never a message.
- `run` is 12 random hex characters, new for every command. It names the run in the lease, claims, the heartbeat and the log file.
- `heartbeat` is `written`, `failed` or `skipped` (a dry run, or a tick that couldn't save the control state).
- A key the command doesn't use is `null`, except `actions` (`{}`) and `errors` (`[]`). The keys only some commands use:

  | Command | Key |
  |---|---|
  | `claim-skill` | `request`: `{"id", "kind", "skill", "attempt", "deadline", "dir", "env"}` once claimed. A dry run reports what it would claim without `dir` and `env`, except for a synthetic request |
  | `skill-result` | `request`: `{"id", "consumed", "outcome"}`. With `--dry-run`, `{"id", "outcome", "problems"}`, where `problems` is a count |
  | `calendar` | `calendar`: `{"cycles": [{"cycle", "shiftDays", "prep", "finalReminder", "cutoff", "releaseEarliest", "canary"}], "warnings": [...]}`. Times are UTC, and `canary` is a date |
  | `validate` | `validation`: `{"errors": [...], "warnings": [...]}` |
  | `lease-status` | `leaseStatus`: `{"lease": {"top", "holder", "run", "acquiredAt", "expiresAt", "expired"}, "heartbeat": {...} or null}` |
  | `test-email` | `email`: `{"to", "subject", "sent"}`. `sent` is false in a dry run |

Exit codes:

| Code | Meaning |
|---|---|
| `0` | `ok`, `locked`, `stopped`, `none`, `claimed` or `stale` |
| `1` | `failed` |
| `2` | A usage or configuration error, or `validate` found errors. An unknown option or a missing value prints no JSON |

Every command writes its full human log to `~/release-train/logs/<YYYYMMDDTHHMMSSZ>-<command>-<run[:8]>.log`, the JSON's `log`, and deletes logs older than 14 days when it starts. Without `--json`, the log also goes to stdout.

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

A read-only rehearsal against live GitHub and ADO, from your machine, looks like this:

```text
python3 tools/release-train/conductor.py tick --runtime local --dry-run --now 2027-01-08T21:05:00Z
```

It needs `GITHUB_TOKEN` and an `az login` that can read the ADO project. In the agent, use the runbook's [Manual commands](../../.github/skills/release-train/SKILL.md#manual-commands).

## Agent runtime

The agent definition in [`agent/definition/`](agent/definition/) creates two scheduled tasks. Both run as the custom agent `release-train`, which loads the [`release-train`](../../.github/skills/release-train/SKILL.md) runbook skill and follows one of its sections:

| Task | Schedule (UTC) | Section | What it runs |
|---|---|---|---|
| `release-train-driver` | `0,30 * * * *` | Driver run | One `tick` |
| `release-train-worker` | `15,45 * * * *` | Worker run | `claim-skill`. If it claims a request: that skill's `## Release-train worker mode`, then `skill-result`, once more if that returns `failed` or `locked` |

The engine is the agent's copy of `main` (`/root/sreagent/terminalRoot/codeRefs/prometheus-collector`, synced about every 30 minutes). If that copy is missing, the runbook clones `main` into `~/release-train/src` and runs the engine from there.

Each task prompt ends with the line `Mode: live` or `Mode: shadow`, from the definition parameter `trainMode`. In shadow mode, every engine command runs with `--dry-run`, and the worker only reports what it would claim. The parameter `taskStatus` (`Paused` or `Active`) sets both tasks' status every time the definition is applied: an apply without `Active` pauses them. [agent/README.md](agent/README.md) says how to apply it.

`claim-skill` prepares a request directory, `~/release-train/requests/<id>-a<attempt>/`:

| Path | Contents |
|---|---|
| `request.json` | `id`, `kind`, `skill`, `attempt`, `baseSha`, `deadline` and `cycle` |
| `inputs.json` | The request's inputs |
| `env.sh` | `RELEASE_TRAIN_NONINTERACTIVE=1`, the request ID, the paths of `inputs.json`, `out/`, `repo/` and `work/`, and the managed identity's client ID |
| `out/` | The result files only: `verdict.json`, and for PR skills `changes.patch`, `pr-title.txt` and `pr-body.md` |
| `work/` | The skill's scratch space: helpers, reports, query results, worktrees |
| `repo/` | A blobless clone of the repository, detached at the request's base commit, with a clean tree |

`claim-skill` deletes request directories older than `agentwork.retainDays`.

Where to look:
- Each scheduled run's thread in the agent shows the engine's JSON summary. Only the agent's users can read threads.
- `lease-status` shows the lease and the heartbeat.
- Engine logs stay in the agent's terminal. To read one, ask the agent in a portal chat for the engine log of that run: it shows the last 200 lines. Scheduled runs never read logs.

Hard stop: comment `/release stop <reason>`, then pause both tasks in the agent portal. See [Stop and resume](../../internal/docs/BUILDANDRELEASE.md#stop-and-resume).

## Configuration

`config.json` is checked on every run; `validate` also warns about settings that are off. Before go-live, fill the fields listed in the agent README's [pre-go-live checklist](agent/README.md#11-pre-go-live-checklist).

| Key | Meaning |
|---|---|
| `calendar.anchorTarget`, `cadenceDays` | The grid of target canaries: `anchorTarget` (a Tuesday), then every `cadenceDays` days (a positive whole number; 14 keeps every target on a Tuesday). Changing the anchor leaves open cycles off the new grid |
| `calendar.prep`, `finalReminder`, `cutoff` | Days before T, and a PT time of day |
| `calendar.releaseOffsetDays`, `queueSlotUTC` | When 978 is queued (T-1), and the business-day slot after a weekend or holiday |
| `calendar.canary.timePT` | The earliest PT time 1196 is queued on the cycle's canary day: the first business day on or after T and after 978's day (so Wednesday when a Monday holiday moves 978 to Tuesday) |
| `calendar.soakHours` | The prod soak, in whole hours (the prod validation skill takes an integer) |
| `calendar.nightlyBlackoutUTC` | The nightly test window (pipeline 1127); dev validation doesn't start inside it, and the dev skill gets it as `avoidWindowUtc` |
| `calendar.reminders` | Approval reminder interval, minimum gap between reminders, weekdays (0 = Monday) and PT window |
| `calendar.holidays`, `holidaysCoverThrough`, `holidayWarningDays` | Holidays. The prep digest, `calendar` and `validate` warn when `holidaysCoverThrough` is less than `holidayWarningDays` (90) days away |
| `calendar.projectionHours` | Step durations for the projected canary day in at-risk emails |
| `ado.pipelines`, `pipelineNames` | Pipeline definition IDs and display names |
| `ado.rolloutParameters` | Template parameters for 1196 and 1205 |
| `ado.candidateJobs`, `devClusters`, `maxWindowBuilds` | Which 440 jobs deploy to which dev cluster (ci-dev-aks-mac-eus, ci-dev-aks-tests, ciprom-dev-aks-otlp and ci-dev-arc-wcus), and which branches deploy there. Every cluster's deploy window comes from these jobs, and the dev skill gets one window per cluster as `deployWindows`: from the end of the candidate's deploy job to the start of the earliest later deploy job by another non-PR 440 run on those branches. Runs take the `Deploy` stage lock in no fixed order, so that run may have been queued before the candidate. The train reads at most `maxWindowBuilds` (15) run timelines for this; if that budget or a 100-run ADO list runs out first, the window is marked incomplete. The skill checks the ci-dev-aks-mac-eus window against AMW, and passes the 979 run and each TestKube job only if it ran inside its cluster's window and that window is complete |
| `ado.releaseProdStage`, `releasePushStage`, `aksProdStage` | Stage names the train watches |
| `agent` | The managed identity's client ID (`uamiClientId`), the GitHub account every write must come from (`githubActor`), and the agent's portal URL for email links (`portalUrl`). The train reads state and commands only from issues `githubActor` opened, so changing it makes the train ignore its open issues and start again with a new control issue |
| `lease` | The lease's lifetime (`ttlMinutes`, 20), when to renew it (`renewBelowMinutes`, 10), when a stalled run stops writing (`minRemainingMinutes`, 5), how many old lease refs to keep (`keepEpochs`), how often a run re-reads the lease refs (`reReadSeconds`), and how long `--wait-lock` waits (`waitLockSeconds`) |
| `agentwork` | Skill requests: the deadline per kind (`deadlineHours`), `maxAttempts`, how long a claim lasts (`claimMinutes`), where request directories go (`requestsRoot`), and how long they're kept (`retainDays`) |
| `skills`, `guardrails` | Each kind's skill name, and the paths each PR-producing skill may change |
| `gating.memdsdTitleRegex` | Title pattern for ME/mdsd/MA upgrade PRs |
| `merge.botAuthors` | The bot accounts whose PRs the train may merge once they're approved and green: its own PRs, and gating PRs these bots opened. Default: Dependabot and azure-monitor-assistant |
| `safefly` | Drafting is off until `serviceId` and `changeTypeId` are set. `submit` submits each complete draft; it stays false until SafeFly confirms that the agent's managed identity can submit. `fixedAnswers` and `extraAnswers` fill the questionnaire; see below |
| `memdsd`, `releaseNotes` | Package sources, how long to wait for the Windows package uploads (`memdsd.windowsUploadHours`), the MCR manifest URL, and how many 978 runs to search for the `<TBD>` backfill |
| `email.logicAppUrl`, `email.tokenResource` | The email workflow's URL without its `sig` parameter, and the audience of the Entra token sent with each email. A live `tick` or `skill-result` with `logicAppUrl` null is a usage error |
| `email`, `labels`, `controlIssueTitle`, `botLogins`, `limits` | Recipients and dedup, names, and size limits |

**SafeFly requests.**
- The draft always answers `ev2.build` (the 1196 run ID) and `ado.build` (its link), plus the team risk and its justification.
- `extraAnswers` maps further question names to templates. A template can use `{start}`, `{end}`, `{version}`, `{runId}`, `{candidateTag}` and `{links}`.
- `{start}` is the queue time rounded up to the hour, and `{end}` is `{start}` plus `windowHours`. Both are UTC, formatted `YYYY-MM-DDTHH:MM:SS`.
- The anticipated window reaches SafeFly only through `extraAnswers`.
- Unknown question names are logged and left unanswered.
- With `submit` true, the train submits a draft that has every answer, and the rollout email links the request for SafeFly's reviewers. A failed submit isn't retried: the email asks a person to submit the draft, as it does when `submit` is false.

## Skill runs

A skill run has four steps:

1. **Request.** A tick records a skill request in the cycle's state: the kind (`bump`, `devValidation`, `prodValidation` or `memdsd`), its skill, the inputs and the base commit.
2. **Claim.** The worker's `claim-skill` claims the oldest pending request for 90 minutes and prepares its request directory.
3. **Run.** The worker follows the skill's `## Release-train worker mode` section. The skill asks no questions and writes nothing outside its request directory. It reads ADO, AMW, Container Insights through ARM, Grafana and the GitHub REST API. Its result files go in `out/`, and everything else in `work/`.
4. **Result.** `skill-result` checks the result files, then runs a tick under the lease. In that tick, the cycle's step consumes the result like any other: it records the verdict, sends the failure emails, or checks the patch against the guardrail and opens the PR.

What keeps a skill run in bounds:
- The custom agent has four tools: the terminal (RunInTerminal and Terminal), ReadFile and read_skill_file. The agent's write tools are denied.
- A terminal hook allows only the commands the skills and the runbook use. It's defense in depth only: programs it allows, such as `python3`, can still do whatever the sandbox allows.
- An egress allowlist limits the hosts the terminal can reach.
- The patch guardrail limits what a PR skill can change, and people review every PR.
- Only the engine writes. Skills only read, and the hook blocks every GitHub request that could write, and `git push`.

Expiry and retries: when a claim runs out, the request goes back to pending, and the next worker run claims it again, up to `agentwork.maxAttempts` (3) attempts. A request expires after its last attempt, or once its deadline passes (`agentwork.deadlineHours`: 8 hours, 12 for `memdsd`). The first valid result wins: `skill-result` accepts a result while the request is pending or claimed and before its deadline, whatever the attempt. A result handed in at or after the deadline isn't used: `skill-result` reports `stale`, and the request expires with the usual failure email.

The skills' `## Release-train worker mode` sections define the inputs and outputs:

| Kind | Skill | Inputs | Verdict must echo |
|---|---|---|---|
| `bump` | [`create-release-version-pr`](../../.github/skills/create-release-version-pr/SKILL.md) | `version`, `previousVersion`, `baseSha`, `releaseDate`, and `allowNoCommits` (`true`) for a restarted cycle | `candidateTag` (= `version`) |
| `devValidation` | [`validate-release-ready-image-cidev`](../../.github/skills/validate-release-ready-image-ci-dev/SKILL.md) | `candidateTag`, `buildRunId`, `buildSha`, `configTestsRunId`, `configTestsOverride`, `deployWindows`, `avoidWindowUtc` | `candidateTag` |
| `prodValidation` | [`validate-release-ready-image-ciprod`](../../.github/skills/validate-release-ready-image-ci-prod/SKILL.md) | `candidateTag`, `releaseRunId`, `deployedAt`, `soakHours`, `configTestsRunId`, `configTestsOverride` | `candidateTag` |
| `memdsd` | [`upgrade-me-mdsd`](../../.github/skills/upgrade-me-mdsd/SKILL.md) | `baseSha`, `current`, `targets`, `rehosted` (per Windows package: `tag`, `asset`, `sha256`, `url`, and `feed` with the feed package's `package`, `version` and `url`) | `baseSha` |

Validation requests use the candidate's commit as their base, so the skill's `repo/` is the candidate commit.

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

An expired request counts as NOT_READY.

PR-producing skills pass their patch through a guardrail before the engine commits it through the Git Data API:
- The patch may touch only the paths in `guardrails.<kind>`. For `memdsd`, the pin files are left out: the engine bumps the pins itself.
- No binary, mode, rename, copy or symlink changes. The bump patch can't be empty; the ME/mdsd/MA patch can, when only the pins change.
- The patch is applied with `git apply` in a scratch directory to the files at the base commit.

To test a skill outside a cycle, ask the agent in a portal chat for the runbook's skill test ([Manual commands](../../.github/skills/release-train/SKILL.md#manual-commands)). `claim-skill --dry-run --skill KIND --inputs FILE --base SHA` creates a synthetic request directory, the agent follows the skill's worker mode, and `skill-result --dry-run` validates the result: the verdict with the kind's required checks and echoes, the size limits, the patch guardrail, and `git apply --check` of the patch in `repo/`. It writes no state.

## Tests

```text
python3 -m unittest discover -s tools/release-train/tests -t tools/release-train
```

The suites cover the calendar (DST and the 2027 holiday collisions), gating, merge eligibility, ME/mdsd discovery and the Windows upload wait, release notes, SafeFly drafts and submission, verdicts, timelines, the lease, skill requests, the REST GitHub client, and the command line and its JSON contract.
- `tests/fakes.py` answers the real GitHub and ADO clients' HTTP calls in memory. The end-to-end tests in `test_machine.py` therefore exercise URLs, pagination and payloads along with the state machine.
- Fixtures come from real PRs and from real runs of 440, 978 and 1196, plus PMC repodata and NuGet indexes.
- `test_terminal_allowlist.py` tests the terminal hook. `test_agent_definition.py` checks the `agent/` folder, and runs every `bash` block of the runbook and of the skills' worker modes through the hook.

[`.github/workflows/release-train-tests.yml`](../../.github/workflows/release-train-tests.yml) runs the suites on Python 3.9, 3.12 and 3.14. It runs for changes to `tools/release-train/**`, `.github/skills/**`, `.github/dependabot.yml` or the workflow file.

## Known limitations

**Before go-live:**
- Access is still pending: the managed identity's membership of the ADO organization, read access to the msazure feed, SafeFly, and the shared mailbox the email workflow sends from.
- SafeFly `serviceId` and `changeTypeId` are empty, so drafting is off. The anticipated window also needs an `extraAnswers` entry.
- How long an EV2 approval request stays pending is unknown, for example a 1196 run queued on a Friday afternoon.
- The holiday list needs confirming.

**Behavior to know:**
- A person uploads the Windows ME and MA packages: the agent's GitHub connection doesn't cover release asset uploads.
- The terminal hook is defense in depth only.
- Applying the agent definition sets both tasks' status; an apply without `"taskStatus":"Active"` pauses them.
- No GraphQL, so no auto-merge, no draft-to-ready and no issue pinning. Pin the control issue by hand.
- A skill run that outlives its claim can be claimed again; the first valid result wins.
- KSM upgrade PRs don't gate. MCR tags are checked anonymously.
- A Dependabot PR has no human owner to mention, so it gets no reminder comments; the emails list it.
- Command text on issues is public. Users with triage access can stop the train by adding the stop label to one of its issues.
- Post each command as a new comment. Once the train has read a comment posted more than a week after an older one, editing that older comment into a command does nothing: the train ignores it, and so does the stop check. A command already waiting to be retried still counts.
- `--cancel-pending` can cancel a 1196 run that is waiting for sovereign-cloud approvals after its PROD stage finished.
- `--cancel-pending` reads each run again, without retries, and then checks the lease once more, right before sending its cancel. ADO can't make a cancel conditional on the run's state, so a job that starts while the cancel request is on its way is still cancelled.
- The train reopens tracking and control issues that a human closed. Use `/release skip` to drop a cycle.
- `/release retry` of 978 or 1196 on a weekend or holiday waits for the next business day 06:00 UTC, like the first run. A 1205 retry is queued at once. The retry's reply goes by the time the tick started: if the tick reaches the queue request after midnight PT and the new day is a weekend or holiday, the run waits too, and the tracking issue's phase says until when.
- `/release restart` stops following the cycle's runs, so they get no more approval reminders.
- `/release restart` before the cutoff runs the ME/mdsd/MA upgrade step again if its skill request expired while the cycle was closed.
- 979 `partiallySucceeded` counts as passed.
- If a tick dies between queueing a run and saving state, the next tick can queue a duplicate.
- The run scan (step 3 of a tick) reads the run lists once per tick, so a run queued outside the train, or a stage rerun of a run it noted, that starts after those reads is classified on the next tick. A cycle can queue its own 978, 1196 or 1205 run in between. It then keeps following its own run: another run for its candidate is noted on the tracking issue and its approvals are emailed too, a 1196 or 1205 run for another build is noted, and a 978 run for another build pauses the train. Each run needs its approvals before it deploys, so cancel the one that isn't wanted instead of approving it.
- A release-notes PR still open at `DONE` is left for humans.
- Going live mid-cycle needs `--force-step PREP`.
- A cycle that starts right after a release can be `SKIPPED` as a no-op. `/release restart` releases it anyway, with release notes that list only the image tags.
- Issue events are read up to 10 pages per issue.
- The train never merges a PR with 1,000 or more reviews, or with more than 1,000 check runs on its head commit: it reads 10 pages of each and can't tell what lies past them. A person merges such a PR; a gating PR's checklist says so. 1,000 or more open PRs to `main` stop the gating scan, and the train emails a conductor error.
- A pause record for a run queued outside the train is pruned after 30 days. After that, it no longer supersedes cycles. A held run's record is kept while its cycle is open, so the cycle can still follow the run.
- Superseding a cycle doesn't cancel its runs. The SUPERSEDED email (high importance when it lists any) and the tracking issue list the cycle's 1196 and 1205 runs that haven't finished, and a person cancels them. A listed run that isn't cancelled rolls the cycle's release candidate out after the release that superseded it.
- The train reads a 978 run's version from its pinned 440 build's number, which 440 sets to the build's image tag. A 978 run queued outside the train for a build whose number isn't an image tag (one that failed before setting it, for example) pauses the train but supersedes no cycle; its STOPPED email says to `/release skip` a cycle it replaces.
- The train forgets a run 30 days after it last saw the run in progress, or after the run's cycle closed if that's later. A stage rerun of a forgotten 978 run counts as a run queued outside the train, so it pauses the train.
- The control state has to fit in the control issue's body (`limits.issueBodyMaxChars`, 65,000 characters), which hundreds of runs queued outside the train could fill. A state over that is cut to 90% of it before it's saved, the oldest records first within each group, in this order:
  1. records of runs the train no longer acts on: held or adopted runs of closed cycles, runs of no known version that paused the train or were seen while it was stopped, and runs it only noted, except runs it only noted because they had failed or been cancelled
  2. email and error dedup records, so a repeat email can go out early
  3. those failed or cancelled runs, if they were queued before the window the run scan reads (step 3 of a tick)
  4. adopted runs of open cycles, and runs of a known version that paused the train or were seen while it was stopped
  5. known-run entries of runs with no record left. A stage rerun of such a run counts as a new run, so it can pause the train.

  A run whose record is cut is missing from the prep digest, and it stays known unless it's one of those failed or cancelled runs. Held runs an open cycle may still follow, those failed or cancelled runs queued inside the scan's window, commands waiting to be retried, processed comments, approval waits and the stop state are never cut. The cut is reported as a conductor error, which emails when it happens on consecutive ticks. If the state still doesn't fit, nothing is saved and the tick writes no heartbeat, so the watchdog emails.
