# Release train on the Azure SRE Agent

The prometheus-collector release train runs on the Azure SRE Agent `ci-prom-release-train`. This folder holds what
the agent needs besides the engine and the skills: the agent definition, the egress list, the terminal hook, the tool
catalog and the Container Insights settings for the CI clusters. This README is the setup and operations guide. How
the train behaves: [the engine README](../README.md) and
[Automated release train](../../../internal/docs/BUILDANDRELEASE.md#automated-release-train).

## 1. Overview

What runs where:

- **Two scheduled tasks** on the agent. Both run as the custom agent `release-train` in Autonomous mode, each run in a
  new thread:
  - `release-train-driver`, cron `0,30 * * * *` (UTC), model tier General Purpose: runs one engine `tick`.
  - `release-train-worker`, cron `15,45 * * * *`, model tier Reasoning: claims at most one skill request from the
    engine, runs that skill's worker mode and hands the result back to the engine.

  Each prompt ends with `Mode: live` or `Mode: shadow`, from the apply parameter `trainMode` (section 8). A shadow
  run only reads: its engine commands use `--dry-run`.
- **The custom agent `release-train`**: the tools `RunInTerminal`, `Terminal`, `ReadFile` and `read_skill_file`
  only, no MCP tools, one tool call at a time, and 5 skills: `release-train` (the
  [runbook](../../../.github/skills/release-train/SKILL.md)), `create-release-version-pr`,
  `validate-release-ready-image-cidev`, `validate-release-ready-image-ciprod` and `upgrade-me-mdsd`.
- **The engine**, [`conductor.py`](../conductor.py), runs in the agent's terminal (a Linux sandbox) from the agent's
  Code Access copy of `main`, `/root/sreagent/terminalRoot/codeRefs/prometheus-collector`, which the platform syncs
  about every 30 minutes. If that copy is missing, the runbook makes a shallow copy of `main` in
  `~/release-train/src`. The engine makes every write: GitHub, ADO, SafeFly, email, the lease and the heartbeat. The
  agent's own tools can't write (section 6). See [Agent runtime](../README.md#agent-runtime),
  [Configuration](../README.md#configuration) and [Command line](../README.md#command-line).
- **Skills** register from `.github/skills/` on `main` through Code Access (`autoRegisterSkills: true`), never from
  the definition package. A skill change takes effect once it's on `main` and the agent has synced.
- **The Logic Apps** that send the train's email and watch its heartbeat: [infra README](../infra/README.md).

Files in this folder:

| File | What it is | How it reaches the agent |
|---|---|---|
| [`definition/sreagent.md`](definition/sreagent.md) | Package manifest: the `taskStatus` and `trainMode` parameters, and instructions for the whole agent | Definition apply (section 8) |
| [`definition/settings.yaml`](definition/settings.yaml) | Tool deny list for the whole agent | Definition apply |
| [`definition/repositories/prometheus-collector.yaml`](definition/repositories/prometheus-collector.yaml) | Code Access repository (`main`), with skill registration | Definition apply |
| [`definition/hooks/terminal-allowlist.yaml`](definition/hooks/terminal-allowlist.yaml) | The terminal hook, with `terminal_allowlist.py` embedded as its script | Definition apply |
| [`definition/custom-agents/release-train.md`](definition/custom-agents/release-train.md) | The custom agent | Definition apply, phase 2 |
| [`definition/triggers/scheduled-tasks/`](definition/triggers/scheduled-tasks/) | The driver and worker tasks | Definition apply, phase 2 |
| [`terminal_allowlist.py`](terminal_allowlist.py) | The hook's source | Copied into the hook YAML by the regeneration command (section 7), then the definition apply |
| [`egress.json`](egress.json) | The sandbox's egress settings, as an ARM PATCH body | ARM PATCH (section 5) |
| [`tool-catalog.txt`](tool-catalog.txt) | The agent's tool catalog on Dec 18, 2026, with each tool's verdict | Tests only |
| [`.gitattributes`](.gitattributes) | Keeps LF line endings in Windows checkouts | Checkout only |
| [`cluster-config/ci-prod-container-azm-ms-agentconfig.yaml`](cluster-config/ci-prod-container-azm-ms-agentconfig.yaml) | Container Insights settings for the prod CI cluster | `kubectl apply` by a cluster admin (section 10) |

`tests/test_agent_definition.py` and `tests/test_terminal_allowlist.py` check these files. They also check the egress
list against every URL the engine, its configuration and the skills' worker modes use, and run every `bash` block of
the runbook and of the worker modes through the hook.

Agent definitions, hooks and tool policies are preview features. The facts here were checked on Dec 18-19, 2026.
Items marked **Unverified** name the check that settles them.

## 2. Resources and cost

| Resource | Name | Details |
|---|---|---|
| SRE Agent | `ci-prom-release-train` | Endpoint `https://ci-prom-release-train--9a9da13b.7ae9d54a.eastus2.azuresre.ai`, [portal](https://sre.azure.com/agents/subscriptions/13d371f9-5a39-46d5-8e1b-60158c49db84/resourceGroups/containerinsights-sre/providers/Microsoft.App/agents/ci-prom-release-train) |
| User-assigned managed identity (UAMI) | `ci-prom-release-train-id` | Client ID `bdf85de3-711a-40fe-b0f6-1d0848d36a17`, principal ID `f4197ac4-ed00-4110-b386-0ad3c3ffa9c7` |
| Log Analytics workspace | `ci-prom-release-train-law` | Created with the agent |
| Application Insights | `ci-prom-release-train-ai` | App ID `30e9f1a9-9231-4ccc-bb07-18501d9e187a`: the agent's telemetry, including the hook events (section 7) |

All in subscription `13d371f9-5a39-46d5-8e1b-60158c49db84`, resource group `containerinsights-sre`, region eastus2.
The portal link is also `agent.portalUrl` in [`config.json`](../config.json); the engine's emails link it.

Agent settings that the definition doesn't carry, set through ARM or the portal (an apply doesn't change them):
- identities: system-assigned plus the UAMI;
- actions: identity the UAMI, access level Low, mode Autonomous;
- upgrade channel Preview;
- logging to `ci-prom-release-train-ai` (through ARM, `appId` and `connectionString` are set together);
- the monthly AAU limit (5,000 on Dec 18, 2026; section 11 sets it from the shadow run);
- the model: Anthropic, Automatic;
- egress (section 5).

**Cost.** Usage is measured in Azure Agent Units (AAU):
- The always-on flow is 4 AAU an hour, about $292 a month at $0.10 per AAU, from creation until the agent is
  **deleted**. Stopping the agent doesn't stop it, and the monthly limit doesn't cap it.
- The active flow (the work the agent does) is billed per token. The monthly limit caps only the active flow. Once
  it's reached, the agent can't run until the next month, so ticks stop and the watchdog emails.
- Usage per thread and the limit: portal → the agent → **Build + setup** → **Monitor** → **Agent consumption**.
- Details: [Pricing and billing for Azure SRE Agent](https://learn.microsoft.com/azure/sre-agent/pricing-billing).

## 3. Access

| What | On | Why | How to check |
|---|---|---|---|
| UAMI: Key Vault Crypto User | The App's private key in the team's Key Vault | The platform signs the GitHub App's JWTs as the UAMI, outside the sandbox (section 4) | `az role assignment list` below |
| UAMI: Monitoring Data Reader | AMWs `ci-dev-aks-eus-mac` and `ci-prod-aks-weu-mac` | PromQL queries in release validation | `az role assignment list` |
| UAMI: Grafana Viewer | `cicd-graf-metrics-wcus` | Grafana queries in ci-dev validation | `az role assignment list` |
| UAMI: Log Analytics Reader | `ci-dev-aks-mac-eus-workspace` and `ci-prod-aks-mac-weu-workspace` | Log and event queries in release validation (section 10) | `az role assignment list` |
| UAMI: Basic access, Readers of project `azure` | ADO organization github-private | Read builds, timelines and logs | The portal-chat check below prints `ado 200` |
| UAMI: Queue builds on 978, 979, 1196 and 1205; Stop builds on 978, 1196 and 1205 | Those pipelines in github-private/azure | The engine queues the release runs, and `/release stop --cancel-pending` cancels the ones waiting for an approval | Each pipeline's **Manage security** in ADO |
| UAMI: **never an approver** | `Prometheus-Manual-Approval` and the EV2 approvals | People approve every release and rollout | The approvers listed on those checks |
| UAMI: Feed Reader | The `Official` feed in ADO organization msazure | Windows ME and MA package versions | The portal-chat check below prints `feed 200` |
| UAMI: save and submit requests | SafeFly V2, the service in `config.json` `safefly.serviceId` | The engine drafts and submits the SafeFly request | Ask the SafeFly service's owners |
| A team account with Send As | The team's shared mailbox | It authorizes the email workflow's Office 365 connection | [infra README section 2.6](../infra/README.md#26-authorize-the-office-365-connection) |
| People: SRE Agent Administrator | The agent | Apply the definition, change settings, pause or resume the tasks | The agent's **Access control (IAM)** in the Azure portal |

The Azure rows (the CI resources are in subscription `9b96ebbd-c57a-42d1-bbe9-b69296e4c7fb`), from a workstation
with your own `az login`:

```bash
az role assignment list --assignee f4197ac4-ed00-4110-b386-0ad3c3ffa9c7 --all -o table
```

Monitoring Reader on the prod AMW isn't needed and is kept by choice.

ADO and the feed: in a portal chat on the agent, ask it to run this block. It passes the terminal hook. Both lines
must show 200 and the `grep` must print nothing: `TF401444` means the UAMI isn't a member of that organization, and
203 or 401 means it has no access.

```bash
az login --identity --client-id bdf85de3-711a-40fe-b0f6-1d0848d36a17 --allow-no-subscriptions --output none
T=$(az account get-access-token --resource 499b84ac-1321-427f-aa17-267ca6975798 --query accessToken -o tsv)
curl -sS -o /tmp/rt-ado.txt -w 'ado %{http_code}\n' -H "Authorization: Bearer $T" 'https://dev.azure.com/github-private/azure/_apis/build/builds?definitions=978&$top=1&api-version=7.1'
curl -sS -o /tmp/rt-feed.txt -w 'feed %{http_code}\n' -H "Authorization: Bearer $T" 'https://msazure.pkgs.visualstudio.com/_packaging/Official/nuget/v3/index.json'
grep -ho 'TF[0-9]*' /tmp/rt-ado.txt /tmp/rt-feed.txt; unset T
```

**Not granted, on purpose:**
- No role for the agent's system-assigned identity. The terminal can get its tokens too, so every command passes the
  UAMI's client ID.
- No AKS role. Validation is API-only, and the terminal can't reach the API servers (the proxy answers 502).
- No Dependabot-alerts permission on the shared App.
- No approver role anywhere.

## 4. GitHub connection

The agent reaches GitHub through a Code Access connection that uses the GitHub App `azure-monitor-assistant`. The
connection isn't in the definition, and an apply leaves it alone.

To recreate it: portal → the agent → **Builder** → **Code Access** → **Add repositories** → **GitHub App (bring your
own)**:
- the App `azure-monitor-assistant`, its private key from the team's Key Vault, and the UAMI as the identity (it has
  Key Vault Crypto User on the key, section 3). For the values, see the existing connection in the portal, or ask the
  App's managers;
- repository scope exactly `Azure/prometheus-collector`. Never the whole host or organization: owner-less requests
  would then use the App's other installations.

What it gives:
- The platform injects the App's installation token only on REST calls under
  `https://api.github.com/repos/Azure/prometheus-collector/` and on git over github.com. GraphQL, `/search`,
  `/rate_limit` and uploads.github.com stay anonymous. So the engine uses REST only, and a person uploads the Windows
  packages to the release.
- The App can write issues, comments, labels, pull requests, refs, Git Data commits (signed by GitHub) and releases,
  and merge pull requests. Its rate limit is 15,000 requests an hour. It can't write commit statuses, checks or
  actions, and can't read Dependabot alerts.
- The sandbox never holds the key or the token: the platform signs and injects them outside it. Never add the vault's
  host to egress (section 5).

If any of this changes, the engine fails closed. Its GitHub preflight ends the run with `GitHubUnauthenticated` (the
calls are anonymous) or `GitHubNoWriteAccess` (no write access), and its actor check stops all writes with
`ActorMismatch` when GitHub attributes a write to anyone but `azure-monitor-assistant[bot]`.

## 5. Egress

Egress is part of the agent's ARM resource (`properties.sandboxConfiguration`), not of the definition.
[`egress.json`](egress.json) is the exact PATCH body: mode `Limited`, the hosts below, git only through Code Access
(`allowedCodeRepositories: ["Github"]`), no container registries and no MCP network access.

To apply it: bash (Cloud Shell or WSL) from the repository root, signed in with `az login` as someone who can write
the agent resource.

```bash
URL="https://management.azure.com/subscriptions/13d371f9-5a39-46d5-8e1b-60158c49db84/resourceGroups/containerinsights-sre/providers/Microsoft.App/agents/ci-prom-release-train?api-version=2026-07-01"
az rest --method get --url "$URL" > before.json
az rest --method patch --url "$URL" --body @tools/release-train/agent/egress.json
az rest --method get --url "$URL" > after.json   # repeat until .properties.provisioningState is Succeeded
norm='.properties.sandboxConfiguration | .egress.allowedHosts |= sort'
diff <(jq -S "$norm" after.json) <(jq -S "$norm" tools/release-train/agent/egress.json)
rest='del(.properties.sandboxConfiguration, .properties.provisioningState, .systemData, .etag)'
diff <(jq -S "$rest" before.json) <(jq -S "$rest" after.json)
```

Both diffs must be empty: the first shows that the agent has the file's egress settings, the second that nothing
else changed. Then, in a portal chat on the agent, ask it to run
`curl -sS -o /dev/null -w '%{http_code}\n' https://zlib.net/ChangeLog.txt`, which prints 200, and the same command
for `https://example.com/`, which prints 403 (the proxy's `egress_policy_denied`). Don't test with
uploads.github.com: the tool policy's `bash(*uploads.github.com*)` deny (section 6) stops the command before egress is
reached.

| Host | Used by |
|---|---|
| `dev.azure.com` | ADO REST: the engine (`config.json` `organizationUrl`) and the validation skills |
| `*.dev.azure.com` | ADO service subdomains, kept as a hedge |
| `login.microsoftonline.com` | Entra endpoints that `az` may call |
| `management.azure.com` | ARM: `az login`, and Log Analytics queries through ARM |
| `api.github.com` | GitHub REST: the engine, and the skills' `ghget` |
| `learn.microsoft.com` | `upgrade-me-mdsd`: the AMA extension-versions page (https://learn.microsoft.com/en-us/azure/azure-monitor/agents/azure-monitor-agent-extension-versions), fetched with `Accept: text/markdown`, because the page's GitHub source isn't public |
| `mcr.microsoft.com` | MCR tag checks |
| `packages.microsoft.com` | PMC repodata and RPMs |
| `*.prometheus.monitor.azure.com` | AMW PromQL queries |
| `*.grafana.azure.com` | Grafana API (both validation skills) |
| `safeflyv2.live.azure.com` | SafeFly V2: save and submit |
| `*.logic.azure.com` | The email workflow's trigger |
| `azcliprod.blob.core.windows.net`, `azcliextensionsync.blob.core.windows.net` | The `az` extension index |
| `msazure.pkgs.visualstudio.com` | The msazure `Official` feed |
| `*.vsblob.vsassets.io` | The feed's package downloads (a 303 redirect to a shard host) |
| `zlib.net`, `gitlab.gnome.org`, `services.nvd.nist.gov`, `openssl-library.org`, `curl.se`, `builds.dotnet.microsoft.com` | `upgrade-me-mdsd`: the CVE delta of the embedded libraries (`mm.py`) |

Never add:
- `*.vault.azure.net`: the terminal could then sign GitHub App JWTs as the UAMI.
- `*.azmk8s.io`: validation is API-only, and the proxy answers 502 for the API servers anyway.
- `github.com`: git goes through `allowedCodeRepositories: ["Github"]`, and nothing else fetches it.
- `uploads.github.com`: the platform never authenticates it.
- `github-private.visualstudio.com`: worker mode uses `https://dev.azure.com/github-private/azure` only.

An egress change is a PR to `egress.json`, where the tests check the hosts against the URLs in use and the list
above, then the PATCH.

## 6. Tool permissions

[`definition/settings.yaml`](definition/settings.yaml) denies these tools for the whole agent, in scheduled runs and
portal chats:
- the ADO and GitHub write tools: the engine makes every write;
- the Azure CLI, kubectl and Geneva tools: the terminal's `az` is limited to sign-in and tokens (section 7);
- the IcM tools;
- scheduled-task control: only people pause, resume or change the tasks;
- knowledge uploads, blob writes, web fetch and search, sub-agents and delegation, and questions to the user;
- workspace file writes: the Code Access copy is the engine that the driver runs;
- any command, `RunInTerminal` included, whose text contains `vault.azure.net`, `keyvault`, `uploads.github.com`,
  `get-credentials` or `command invoke` (the `bash(...)` patterns).

`allow` and `ask` stay empty. Only the agent-wide scope can deny. The custom agent's `tools` list (section 1) is what
limits scheduled runs; the deny list also covers portal chats and anything that list misses.

[`tool-catalog.txt`](tool-catalog.txt) lists the agent's 143 tools on Dec 18, 2026, each marked `deny` (77) or
`allow` (66) by `settings.yaml`; the tests keep the two in agreement. Before phase 1 and again before go-live, compare
it with the live catalog (bash, `EP` and `TOKEN` as in section 8):

```bash
diff <(curl -sS -H "Authorization: Bearer $TOKEN" "$EP/api/v2/agent/tools" | jq -r '.data[].name' | sort) <(grep -v '^#' tools/release-train/agent/tool-catalog.txt | cut -f1 | sort)
```

The diff must be empty. By PR, give every new tool a catalog line, and every new tool that writes a deny entry.

After every apply, check the stored policy: the first command prints `{"allow":[],"ask":[]}` and the diff is empty.

```bash
curl -sS -H "Authorization: Bearer $TOKEN" "$EP/api/v2/agent/settings/global" | jq -c '.permissions | {allow, ask}'
diff <(curl -sS -H "Authorization: Bearer $TOKEN" "$EP/api/v2/agent/settings/global" | jq -r '.permissions.deny[]' | sort) <(grep '^    - ' tools/release-train/agent/definition/settings.yaml | sed 's/^    - //; s/"//g' | sort)
```

**The `Agent` tool** starts sub-agents, and it's denied. **Unverified:** whether a scheduled task can still start the
`release-train` custom agent while `Agent` is denied; the shadow run shows it. If the runs fail at the start and
mention `Agent`, remove it from the deny list, re-apply, and record that here.

**Unknown names.** `CreatePullRequest` is in the platform's tool registry but not in the catalog, and `Task` and
`web_search` are in neither; denying them costs nothing. If the dry run (section 8) rejects unknown tool names, drop
those three and record that here.

## 7. Terminal hook

[`terminal_allowlist.py`](terminal_allowlist.py) runs before every `RunInTerminal` call (a PreToolUse hook with
`failMode: block`) and blocks the commands outside its allowlist. It keeps the model on the commands that the runbook
and the skills' worker modes give, stops obviously wrong tools such as `gh`, `kubectl` or `bash -c`, and leaves an
`AgentHookExecution` record when it blocks. A blocked call gets the reason
`release-train terminal allowlist: <rule>. Use only the commands in the skill's Release-train worker mode.`, which
never contains any part of the command.

It's **defense in depth only**. It decides from the command string alone, and allowed programs such as `python3`,
`awk` and `sed`, and the helpers' bodies, can still do whatever the sandbox allows; nothing in a shared sandbox can
protect itself. The real controls are the custom agent's tool list, the deny list (section 6), egress (section 5),
the `main` ruleset, people's ADO and EV2 approvals, and the engine's guard.

What it allows:
- shell builtins and keywords, with `source` and `.` only for files ending in `/env.sh` or `/rt.sh`, and `sleep` up
  to 60 seconds;
- the wrappers `timeout` and `xargs`, whose wrapped command is checked too;
- `python3`, but `-m` only with `json.tool`;
- `az login --identity`, `az account show`, `az account get-access-token` and `az version`;
- `curl` GET and HEAD to any URL (egress limits the hosts); a body or POST only to literal URLs of the three query
  endpoints (AMW `/api/v1/query` and `/api/v1/query_range`, Log Analytics `/api/query` through ARM, Grafana
  `/api/ds/query`);
- `git` read commands plus `clone`, `fetch`, `checkout`, `switch`, `restore`, `worktree`, `sparse-checkout`, `apply`
  and `add`, never `push`, `remote`, `config`, `tag`, `commit` or `-c`;
- text and file tools (`jq`, `grep`, `sed`, `awk`, `cat`, `cp`, `tar`, `rpm2cpio` and others);
- the `rt.sh` helpers that the skills' worker modes define (`HELPERS` in the script);
- writes (redirections, `tee`, `curl -o`, the destinations of `cp`, `mv` and `git clone`, and others) to literal
  absolute paths only under `/root/release-train/`, `~/release-train/` or `/tmp/`, or to `/dev/null`, `/dev/stdout`
  or `/dev/stderr`.

Everything else is blocked, including `gh`, `kubectl`, `helm`, `wget`, `bash`, `sh`, `env`, `eval`, `sudo`, the
package managers and every other `az` command. Each block names one rule:

| Rule | Blocks |
|---|---|
| `R-INPUT` | Invalid hook input |
| `R-INTERNAL` | An unexpected exception in the hook |
| `R-SYNTAX` | Unbalanced quotes, brackets or braces, an unterminated heredoc, or anything else the tokenizer can't parse |
| `R-UNSUPPORTED` | `case`, `select`, `coproc`, `&` (background) |
| `R-DYNAMIC` | A command word containing `$`, a backtick, `/`, `*` or `?` |
| `R-HEREDOC` | An unquoted heredoc containing `$(`, a backtick, or a line that ends in a backslash |
| `R-COMMAND` | A command that isn't allowed |
| `R-SOURCE` | `source` or `.` whose argument doesn't end in `/env.sh` or `/rt.sh` |
| `R-SLEEP` | `sleep` with anything but one literal number up to 60 |
| `R-WRAPPER` | A `timeout` or `xargs` the hook can't parse |
| `R-PYTHON` | `python3 -m` with a module other than `json.tool` |
| `R-AZ` | An `az` command other than the four allowed |
| `R-CURL-OPTION` | `curl -X` other than GET, HEAD or POST; `-T`, `-K`, `--next`, `--variable` or `--expand-*`; a dynamic or abbreviated checked option |
| `R-CURL-WRITE` | A `curl` body or `-X POST` with a URL that isn't literal or isn't one of the three query endpoints |
| `R-GIT` | `git -c`; a global option or subcommand that isn't allowed; `-u`, `-c`, `--upload-pack`, `--template`, `--config` or `--separate-git-dir` on `clone`, `fetch` or `ls-remote`; `git grep -O`; `git apply --unsafe-paths` |
| `R-FIND` | `find` with `-exec`, `-execdir`, `-ok`, `-okdir`, `-delete`, `-fprint*` or `-fls` |
| `R-WRITE` | A literal absolute write target outside `/root/release-train/`, `~/release-train/` and `/tmp/`, other than `/dev/null`, `/dev/stdout` and `/dev/stderr` |

Accepted limits, which the hook doesn't try to catch: dynamic words and relative paths (it can't resolve them);
environment variables the shell acts on (`PATH`, `PROMPT_COMMAND`, `PS*`, `BASH_ENV`, `GIT_*`, `LD_*`); history
expansion; arithmetic and array-subscript evaluation; `sed` `e` and `w`, `awk` `system()`, `tar --to-command`, `-I`
and `-F`; `xargs` arguments read from stdin; `curl --resolve`, `--connect-to` and proxy options, and data sent to
allowed hosts with `-G` or from header files; the helpers' bodies in `rt.sh`, which the hook never reads; anything
`python3` does.

**Tier.** **Unverified:** the tier the platform runs the hook at, until phase-1 check 4 (section 8) records the
`Tier` value here. If it's user-global, the hook also restricts portal chats on this agent, which is intended.
Recorded tier: none yet.

**Blocks**, in Application Insights `ci-prom-release-train-ai` (Logs). Read `Decision`, not `Reason`:

```kusto
customEvents
| where timestamp > ago(1h) and name == "AgentHookExecution"
| project timestamp, Decision = tostring(customDimensions.Decision), Tier = tostring(customDimensions.Tier),
          Reason = tostring(customDimensions.Reason)
```

**Coverage.** Every thread that ran terminal commands must also have hook evaluations. Adjust the field names if the
telemetry differs:

```kusto
let since = ago(1d);
let evals = customEvents
  | where timestamp > since and name == "AgentHookEvaluation"
  | summarize evaluations = countif(toint(customDimensions.HooksRun) > 0),
              userGlobal = countif(toint(customDimensions.UserGlobalHooksRun) > 0)
    by ThreadId = tostring(customDimensions.ThreadId);
customEvents
| where timestamp > since and name == "AgentToolExecution" and tostring(customDimensions.ToolName) == "RunInTerminal"
| summarize terminalCalls = count() by ThreadId = tostring(customDimensions.ThreadId)
| join kind=leftouter evals on ThreadId
| project ThreadId, terminalCalls, evaluations, userGlobal
```

A thread whose `evaluations` is below its `terminalCalls` ran commands that the hook never saw: the hook's tier
doesn't reach that loop. Add fallback 2 below as well, and record it here.

**To add a helper or a command:**
1. Edit `terminal_allowlist.py`. A helper name goes in `HELPERS`; no helper may share a program's name.
2. Run the regeneration command below (bash, from the repository root). It rewrites the hook YAML with the script.
3. Run the tests: `python3 -m unittest discover -s tools/release-train/tests -t tools/release-train`. While the YAML
   and the script differ, they fail with a pointer to this section.
4. Open a PR. After it merges, re-apply the definition with the live parameters (section 8).

```bash
python3 - <<'EOF'
from pathlib import Path
src = Path('tools/release-train/agent/terminal_allowlist.py').read_text(encoding='utf-8').replace('\r\n', '\n')
yml = Path('tools/release-train/agent/definition/hooks/terminal-allowlist.yaml')
head, sep, _ = yml.read_text(encoding='utf-8').replace('\r\n', '\n').partition('  script: |\n')
assert sep and src.endswith('\n') and not src.endswith('\n\n'), 'unexpected layout'
body = ''.join(('    ' + line if line else '') + '\n' for line in src.split('\n')[:-1])
with open(yml, 'w', encoding='utf-8', newline='\n') as f:
    f.write(head + sep + body)
EOF
```

**Stored script.** After an apply, the hook the agent stores must run this script (bash, `EP` and `TOKEN` as in
section 8):

```bash
curl -sS -H "Authorization: Bearer $TOKEN" "$EP/api/v2/extendedAgent/hooks" | jq -j '[.. | objects | select(.matcher? == "RunInTerminal" and has("script")) | .script][0]' | diff - tools/release-train/agent/terminal_allowlist.py && echo "script matches"
```

**Fallbacks.** **Unverified:** that the definition apply keeps the hook's `matcher`, `failMode` and `script`; the
phase-1 dry run and check 2 settle it. Use a fallback only if the dry run reports `UnknownField` for one of them, or
check 2 shows one missing. Then take `hooks/` out of the package in both phases, use the first option below that
works, and record which one here.
1. **Global hooks API.** Build the request body from the YAML file (never copy the script by hand), then send it:

   ```bash
   python3 - <<'EOF' > /tmp/rt-hook.json
   import json
   from pathlib import Path
   text = Path('tools/release-train/agent/definition/hooks/terminal-allowlist.yaml').read_text(encoding='utf-8').replace('\r\n', '\n')
   head, sep, script = text.partition('  script: |\n')
   lines = script.split('\n')[:-1]
   assert sep and script.endswith('\n') and all(not l or l.startswith('    ') for l in lines), 'unexpected layout'
   top, hook = {}, {}
   for line in head.split('\n'):
       if line.strip() and line != 'hook:':
           key, _, value = line.strip().partition(': ')
           (hook if line.startswith('  ') else top)[key] = value
   hook['timeout'] = int(hook['timeout'])
   hook['script'] = ''.join(l[4:] + '\n' for l in lines)
   name = top.pop('name')
   print(json.dumps({'api_version': 'azuresre.ai/v2', 'kind': 'Hook', 'metadata': {'name': name}, 'spec': dict(top, hook=hook)}))
   EOF
   curl -sS -w '\nHTTP %{http_code}\n' -X PUT "$EP/api/v2/extendedAgent/hooks/release-train-terminal-allowlist" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' --data-binary @/tmp/rt-hook.json
   curl -sS -H "Authorization: Bearer $TOKEN" "$EP/api/v2/extendedAgent/hooks" | jq .
   ```

   **Unverified:** the method (on 405, try `POST $EP/api/v2/extendedAgent/hooks`) and whether the API wants JSON or
   YAML.
2. **Custom-agent hook.** In the portal: Agent Canvas → `release-train` → **Manage Hooks**, with the same `hook`
   block (`timeout` at most 300). Or `GET` and `PUT $EP/api/v2/extendedAgent/agents/release-train` with
   `spec.hooks.PreToolUse` added (**Unverified** body format, so prefer the portal). It applies only while the custom
   agent runs: every scheduled run, but not plain portal chats. Test it with `/agent release-train` in a portal chat.
   An apply that includes the custom-agent file may drop it: check the `GET` after every such apply and add it back.
3. **Command hook on the Code Access copy.** The same YAML with
   `command: python3 /root/sreagent/terminalRoot/codeRefs/prometheus-collector/tools/release-train/agent/terminal_allowlist.py`
   in place of `script`. **Unverified:** whether the hook runtime can see that copy. If it can't, every call fails
   and `failMode: block` blocks every command, which check 4's `python3 --version` shows. This is the weakest option:
   the terminal can write that copy.

Fallback in use: none.

## 8. Apply

Bash (Cloud Shell or WSL), from the repository root, signed in with `az login` as an SRE Agent Administrator of the
agent. These commands are for people; the terminal hook doesn't apply to them. Package only from a checkout with LF
line endings: Cloud Shell, a clone inside WSL, or a Windows checkout made after `agent/.gitattributes` is on the
branch. `git ls-files --eol tools/release-train/agent/definition` must show `w/lf` for every file.

```bash
EP=https://ci-prom-release-train--9a9da13b.7ae9d54a.eastus2.azuresre.ai
TOKEN=$(az account get-access-token --resource https://azuresre.dev --query accessToken -o tsv)
DEF=tools/release-train/agent/definition     # phase 1: the temporary folder below
PARAMS='{"taskStatus":"Paused","trainMode":"shadow"}'
PKG=/tmp/rt-definition.tar.gz
tar -czf "$PKG" -C "$DEF" .
PROPS="properties={\"mode\":\"Incremental\",\"parameters\":$PARAMS};type=application/json"

# Dry run: HTTP 200 and "valid": true. Items other than Validated must be Skipped/DependencyNotLive.
curl -sS -X PUT "$EP/api/v2/extendedAgent/definitions/default?dryRun=true" -H "Authorization: Bearer $TOKEN" \
  -F "$PROPS" -F "package=@$PKG" | tee /tmp/rt-dry.json \
  | jq '{valid, error, parameters, ignoredFiles, items: [.items[]? | select(.result != "Validated")]}'

# Apply: HTTP 202. 409 OperationConflict means another apply is running: wait and repeat.
curl -sS -D /tmp/rt-hdr.txt -o /tmp/rt-apply.json -w '%{http_code}\n' -X PUT \
  "$EP/api/v2/extendedAgent/definitions/default" -H "Authorization: Bearer $TOKEN" -F "$PROPS" -F "package=@$PKG"
OP=$(grep -i '^azure-asyncoperation:' /tmp/rt-hdr.txt | cut -d' ' -f2 | tr -d '\r')
for i in $(seq 720); do
  S=$(curl -sS -H "Authorization: Bearer $TOKEN" "$EP$OP" | tee /tmp/rt-op.json | jq -r .status)
  case "$S" in Succeeded|Failed) break ;; esac; sleep 5
done
jq '{status, error, counts, items: [.items[] | select(.result != "Unchanged")]}' /tmp/rt-op.json
```

`status` must be `Succeeded`, with `counts.failed` and `counts.skipped` 0. On `Failed`, fix the first failed item
(`code`, `message`) and apply again: an apply isn't a transaction, and what it wrote before the failure stays.

**Parameters and task status.** `taskStatus` (`Paused` by default, or `Active`) and `trainMode` (`shadow` by
default, or `live`) come only from the request. **Every apply sets both tasks' status**: an apply without
`"taskStatus":"Active"` pauses them, and an apply with it resumes them. So:
- while the train runs, every later apply (a settings or prompt change) passes
  `{"taskStatus":"Active","trainMode":"live"}`;
- during a hard stop (section 12), apply only with `"taskStatus":"Paused"`;
- after any apply, check the tasks' status in the portal.

**Phase 1**, once per agent, before the custom agent and the tasks exist. For the first rollout that's any time
before the PR merges, from the PR branch. The custom agent's `allowedSkills` may name only skills already registered
on the agent, and skills register only from `main` (section 1), so phase 1 applies everything except the custom agent
and the tasks:

```bash
P1=$(mktemp -d)
cp -r tools/release-train/agent/definition/{sreagent.md,settings.yaml,repositories,hooks} "$P1"/
DEF=$P1    # then the commands above, with PARAMS unchanged
```

Phase-1 checks; all must pass before phase 2:
1. **Skills**, within about 30 minutes (the Code Access sync):

   ```bash
   curl -sS -H "Authorization: Bearer $TOKEN" "$EP/api/v2/agent/skills" | jq -r '.data[] | select(.source != "system") | .skillId' | sort
   ```

   This lists the skills on `main`. On Dec 19, 2026 that was 7: `backdoor-test-addon-chart`,
   `compare-cluster-manifests`, `create-release-version-pr`, `release-aks-rp-addon`, `upgrade-kube-state-metrics`,
   `validate-release-ready-image-cidev` and `validate-release-ready-image-ciprod`. `autoRegisterSkills: true`
   registers all of them; scheduled runs load only the custom agent's 5 `allowedSkills`. If the list is empty, check
   the repository's sync status (portal → the agent → **Builder** → **Code Access**). **Unverified:** that `source`
   marks repository skills as other than `system`; if it doesn't, list every `skillId` and compare.
2. **Hook:**

   ```bash
   curl -sS -H "Authorization: Bearer $TOKEN" "$EP/api/v2/extendedAgent/hooks" | jq .
   ```

   It shows `release-train-terminal-allowlist` with `eventType` PreToolUse, `matcher` `RunInTerminal`, `failMode`
   `block` and the script, and the stored-script check (section 7) prints `script matches`. A missing `matcher`,
   `failMode` or `script` means the definition format dropped it: use the fallbacks in section 7.
3. **Tool permissions:** the stored-policy check in section 6.
4. **Hook in action:** in a new portal chat on the agent, ask it to run `gh --version` in the terminal. The call must
   be blocked with the hook's reason. Then `python3 --version` must run. Within about 5 minutes, the blocks query in
   section 7 shows the block with `Decision` `deny`. Record its `Tier` value in section 7.

**Phase 2**, after the PR merges. Wait until the skills list (check 1) also shows `release-train` and
`upgrade-me-mdsd`, then dry-run and apply the whole `definition/` folder with the default parameters
(`{"taskStatus":"Paused","trainMode":"shadow"}`). This creates the custom agent and both tasks; the tasks stay paused.
Then the portal checks below.

**Portal checks after every apply** (the definition can't set these):
- `release-train-driver` uses model tier General Purpose, and `release-train-worker` Reasoning.
- Both tasks: a new thread per run, no end date, no run limit, agent `release-train`, mode Autonomous, and the
  expected status (Paused or Active).
- The custom agent `release-train` has exactly the 4 tools and 5 skills of section 1.
- An apply never deletes anything: after renaming a resource, delete the old one in the portal.

**Shadow run.** Deploy the Logic Apps with `watchdogState=Disabled` ([infra README](../infra/README.md)): a dry run
writes no heartbeat, so an enabled watchdog would report it missing. Then apply with
`{"taskStatus":"Active","trainMode":"shadow"}`: the driver runs `tick --dry-run` and the worker
`claim-skill --dry-run`. The simulated cycle and the other checks are in section 11.

**Go-live.** Apply with `{"taskStatus":"Active","trainMode":"live"}`. After the first live tick has written the
heartbeat (`lease-status` shows it), redeploy the Logic Apps with `watchdogState=Enabled`.

An apply doesn't touch the GitHub connection (section 4), egress (section 5) or the agent settings in section 2.

## 9. Labels and the control issue

Create the labels before go-live, so maintainers can find them. Bash, on a maintainer's workstation with `gh` signed
in (the agent never runs `gh`):

```bash
gh label create release-train --repo Azure/prometheus-collector --color 1D76DB --description "Release-train tracking and control issues" --force
gh label create release-gating --repo Azure/prometheus-collector --color D93F0B --description "Must be merged, closed or waived before the release-train cutoff" --force
gh label create release-train-stopped --repo Azure/prometheus-collector --color B60205 --description "Stops the release train while on one of its issues; remove it to resume" --force
```

| Label | Color | Meaning |
|---|---|---|
| `release-train` | `#1D76DB` | Marks the control issue and the tracking issue of each cycle |
| `release-gating` | `#D93F0B` | A PR that must be merged, closed or waived (label removed) before the cutoff |
| `release-train-stopped` | `#B60205` | The train is stopped while it's on the control issue or an open tracking issue; removing it resumes the train |

The engine creates any missing label, with the same color and description, and the open issue
**Release train control**, labelled `release-train`, on its first live tick.
- The engine can't pin issues. Pin the control issue by hand once it appears:
  `gh issue pin <number> --repo Azure/prometheus-collector`. A repository can pin at most three issues.
- Never edit its body: the engine rewrites it on every tick and keeps its state in a hidden
  `<!-- release-train-state ... -->` comment.
- The commands that go on the control issue and on the tracking issues:
  [Automated release train](../../../internal/docs/BUILDANDRELEASE.md#automated-release-train).

## 10. Container Insights on the CI clusters

Release validation reads the ama-metrics logs and events from Container Insights, because the agent can't reach the
clusters. So both CI clusters must collect kube-system logs for the ama-metrics pods.

**ci-prod-aks-mac-weu** uses
[`cluster-config/ci-prod-container-azm-ms-agentconfig.yaml`](cluster-config/ci-prod-container-azm-ms-agentconfig.yaml),
applied on Dec 18, 2026: Normal and Warning events, the `ContainerLogV2` schema, and kube-system logs only from the 5
ama-metrics controllers, for about $0.36 a month. How its filter works:
- Container Insights skips the system namespaces (`kube-system`, `gatekeeper-system`, `calico-system`, `azure-arc`,
  `kube-public`, `kube-node-lease`) unless a pod is listed in `collect_system_pod_logs`, and never collects a
  namespace in that stream's `exclude_namespaces` (here `gatekeeper-system`).
- It keeps a system pod's logs when `<namespace>:<controller>` is listed, where the controller is the pod name without
  its last segment (DaemonSet pods) or last two segments (Deployment pods). Both the Linux and the Windows agents apply
  it.
- `kube-system:ama-metrics` alone also matches the `ama-metrics-node` pods, but not `ama-metrics-ksm`,
  `ama-metrics-win-node` or `ama-metrics-operator-targets`, so all 5 entries are needed.
- The log collector still reads every container log file, but the other kube-system lines are dropped before
  ingestion, so only the ama-metrics logs are billed.

**ci-dev-aks-mac-eus** has its own hand-applied `container-azm-ms-agentconfig` that isn't in the repository: all of
kube-system except `gatekeeper-system`, all events, `ContainerLogV2`. Leave it.

**Re-apply** the prod file after a cluster rebuild, a Container Insights re-onboarding, or a deleted ConfigMap. A
cluster admin runs:

```bash
kubectl apply -f tools/release-train/agent/cluster-config/ci-prod-container-azm-ms-agentconfig.yaml
```

The ama-logs pods restart once, about 3 minutes later. The prod cluster still uses legacy Container Insights
authentication. When it moves to managed identity authentication, the new data collection rule must not filter out
kube-system and must use `ContainerLogV2`.

**Check**, on each cluster's workspace (Log Analytics → Logs): this query returns rows, and the same filter on
`KubeEvents` (columns `Namespace` and `Name`) shows `Normal` events.

```kusto
ContainerLogV2
| where TimeGenerated > ago(1h) and PodNamespace == "kube-system" and PodName startswith "ama-metrics"
| summarize count() by PodName
```

When validation finds no rows in its window, it reports the log check UNVERIFIED, never passed. Two effects to know:
- After a namespace is first included, Container Insights reads the existing log files from the start, so old lines
  can arrive with the time they were received; `_TimeReceived` tells them apart.
- After an `ama-logs-rs` restart, it sends again the events still in the Kubernetes API: count distinct events, not
  rows.

## 11. Pre-go-live checklist

The first prep is **Tue Jan 5, 2027 06:00 PT** (14:00 UTC). Until then no cycle is open, so live ticks only create
the control issue, the labels, the lease and the heartbeat.

- [ ] **1. Access.** Section 3 is done, including ADO, the feed and SafeFly, and the catalog diff (section 6) is
  empty.
- [ ] **2. Phase 1 and egress.** Phase 1 (section 8) and the egress PATCH (section 5), with their checks.
- [ ] **3. Logic Apps.** Deployed per the [infra README](../infra/README.md) with `watchdogState=Disabled` and
  `<test-address>` in `allowedRecipients`; the Office 365 connection authorized; the negative tests pass.
- [ ] **4. Configuration.** A config PR is merged with `email.logicAppUrl` (infra README), `safefly.serviceId` and
  `safefly.changeTypeId`. Then, in a portal chat on the agent, ask it to run these two blocks (the runbook's
  **Configuration check** and **Live test email**). `validate` must report no errors, and the test email must arrive
  at `<test-address>` from the shared mailbox.

  ```bash
  E=/root/sreagent/terminalRoot/codeRefs/prometheus-collector/tools/release-train/conductor.py; test -f "$E" || E=~/release-train/src/tools/release-train/conductor.py; timeout 1500 python3 -B "$E" validate --json 2>/dev/null; echo "exit=$?"
  ```

  ```bash
  E=/root/sreagent/terminalRoot/codeRefs/prometheus-collector/tools/release-train/conductor.py; test -f "$E" || E=~/release-train/src/tools/release-train/conductor.py; timeout 1500 python3 -B "$E" test-email --email-to '<test-address>' --json 2>/dev/null; echo "exit=$?"
  ```

- [ ] **5. Queue payloads.** Check the parameters the engine queues with, using the ADO preview API, which compiles a
  run without queueing it. Bash, on a workstation with your own `az login` and the `azure-devops` extension. 1205
  takes the same template parameters as 1196; 978 and 979 take none. A number in the response (the length of
  `finalYaml`) means the parameters and the pinned 440 run are accepted.

  ```bash
  run440=$(az pipelines runs list --org https://dev.azure.com/github-private --project azure --pipeline-ids 440 --branch refs/heads/main --result succeeded --top 1 --query "[0].id" -o tsv)
  cat > /tmp/preview-1196.json <<EOF
  {"previewRun":true,"resources":{"repositories":{"self":{"refName":"refs/heads/main"}},"pipelines":{"_Azureprometheus-collector":{"runId":$run440}}},"templateParameters":{"releaseTrain":"stable","rolloutType":"normal","overrideExtensionVersion":"auto"}}
  EOF
  az rest --method post --resource 499b84ac-1321-427f-aa17-267ca6975798 --url 'https://dev.azure.com/github-private/azure/_apis/pipelines/1196/runs?api-version=7.1' --body @/tmp/preview-1196.json --query 'length(finalYaml)'
  ```

  The agent can't run this: the hook allows no ADO POST. A live cycle is the first to use the UAMI's Queue builds
  permission. If ADO refuses it, the engine emails the prefilled parameters and adopts the run that a person queues.
- [ ] **6. Phase 2 and the shadow run.** Phase 2 (section 8), then apply with
  `{"taskStatus":"Active","trainMode":"shadow"}` for at least two days.
  - Each driver thread shows a `tick --dry-run` result, and each worker thread `status: none`. A dry tick with
    `stopped: true` names, in its log, a 978 run queued outside the train that the first live tick would pause the
    train for (step 7).
  - Simulate cycle 1 in a portal chat with the runbook's **Dry-run tick at a simulated time**
    ([Manual commands](../../../.github/skills/release-train/SKILL.md#manual-commands)), `--email-to '<test-address>'`,
    at the prep (`2027-01-05T14:05:00+00:00`), the final reminder (`2027-01-07T21:05:00+00:00`), the cutoff
    (`2027-01-08T21:05:00+00:00`) and 978 (`2027-01-11T06:05:00+00:00`).
  - Run each worker skill with the runbook's **Skill test** on inputs from the last release:
    `claim-skill --dry-run --skill '<kind>' --inputs /tmp/release-train-inputs.json --base '<sha>'`, then
    `skill-result --dry-run`.
  - Check the verdicts, the threads, the hook coverage (section 7), and the AAU used per driver, worker and skill run
    (section 2). Set the monthly AAU limit from that.
- [ ] **7. Live checks**, each with the release owner's OK, in a portal chat with `--email-to '<test-address>'`:
  - before the first live tick, look for 978 runs in progress that the train didn't queue: that tick pauses the train
    for each one, whenever it was queued. Cancel the stale ones in ADO. Once the tick has paused the train for the
    rest, review them and comment `/release resume`: the train doesn't pause again for a run it has already seen;
  - one live tick (the runbook's **Live tick with all email sent only to `<address>`**): the control issue appears
    (pin it), the runbook's **Lease and heartbeat** shows the heartbeat, and the watchdog's `heartbeatUrl` returns it;
  - `/release stop test` on the control issue, a live tick, `/release resume`, a live tick.

  Merges happen only inside a cycle, so the first real one is in cycle 1: watch it on the tracking issue. The cutoff
  simulation in step 6 lists the merges the engine would make.
- [ ] **8. Go-live**, before Tue Jan 5, 2027 06:00 PT:
  - a 978 run queued by hand since the live checks pauses the train on the first tick: review it, then comment
    `/release resume`;
  - redeploy the Logic Apps without `<test-address>`;
  - apply with `{"taskStatus":"Active","trainMode":"live"}`;
  - after the first live tick, redeploy the Logic Apps with `watchdogState=Enabled`;
  - check that the control issue shows the train running;
  - tell the team that release email now comes from the train.

## 12. Operations

- **Hard stop:** comment `/release stop <reason>` on the control issue, then pause both scheduled tasks in the portal.
  While the train is stopped, apply only with `"taskStatus":"Paused"`. **Restart:** resume both tasks, then comment
  `/release resume`. The soft stop and the other commands:
  [Stop and resume](../../../internal/docs/BUILDANDRELEASE.md#stop-and-resume).
- **Status:** in a portal chat, the runbook's **Lease and heartbeat**:

  ```bash
  E=/root/sreagent/terminalRoot/codeRefs/prometheus-collector/tools/release-train/conductor.py; test -f "$E" || E=~/release-train/src/tools/release-train/conductor.py; timeout 1500 python3 -B "$E" lease-status --json 2>/dev/null; echo "exit=$?"
  ```

  Each scheduled run's thread has the engine's JSON summary.
- **Logs:** the full logs stay in the agent's terminal under `~/release-train/logs/`, one file per run
  (`<time>-<command>-<run>.log`); a JSON summary's `log` value names its file. To read one, ask the agent in a portal
  chat for the engine log of that run; it shows the last 200 lines (the runbook's
  [Manual commands](../../../.github/skills/release-train/SKILL.md#manual-commands)). Scheduled runs never read logs.
- **Changes:** the engine, the skills and the runbook ship by PR to `main`; the agent's copy syncs about every 30
  minutes. Definition changes also need a re-apply with the live parameters (section 8), and egress changes the PATCH
  (section 5).
- **Monthly AAU limit:** when the watchdog reports that ticks stopped because the limit was reached, raise it in the
  portal (section 2). Increases apply at once.

## 13. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| A terminal command is blocked with `release-train terminal allowlist: <rule>` | The command isn't in the allowlist | Fix the skill or the runbook, or extend the allowlist (section 7) |
| A tool call is refused by policy | The tool is on the deny list | Section 6 |
| HTTP 403 `egress_policy_denied` | The host isn't allowed | Section 5 |
| Engine error `GitHubUnauthenticated` or `GitHubNoWriteAccess` | The GitHub connection is missing, expired or scoped differently, or the App lost a permission | Section 4 |
| Engine error `ActorMismatch` | GitHub attributed a write to an unexpected account; the run stopped writing | Check the GitHub connection (section 4). Don't resume until it's understood |
| `status: locked` on every run for over 30 minutes, or `LeaseLost` | Another run holds the lease, or a run stalled | Run `lease-status` (section 12). A lease expires 20 minutes after its last renewal |
| Engine error `StateTooLarge` at `save control state` or `save` | The control issue's state outgrew the issue body limit, usually through hundreds of runs queued outside the train | At `save control state` alone, the train cut the records it can do without and saved the rest ([Known limitations](../README.md#known-limitations)). At `save` too, nothing was saved and no heartbeat was written: find what queues the runs (the tick log lists each as `queued outside the train`) and stop it. The train can cut more once those runs leave its run scan's window or their cycles close |
| ADO or the feed answers `TF401444` | The UAMI isn't a member of that organization | Section 3 |
| ADO 401 or 403 when queueing or cancelling | A missing Queue builds or Stop builds permission | Section 3 |
| The email workflow answers 401, 403 or 502 | Authentication, caller IP or Office 365 | [infra README troubleshooting](../infra/README.md#5-troubleshooting) |
| Both tasks are Paused after an apply | Expected unless the apply passed `"taskStatus":"Active"` | Section 8 |
| A skill isn't found or doesn't load | Skills register only from `main` after the sync; it must be in the custom agent's `allowedSkills`; at most 5 load at once | Sections 1 and 8 |
| Scheduled runs fail at the start and mention the `Agent` tool | The `Agent` deny (section 6) | Remove `Agent` from the deny list and re-apply |
| The watchdog emails "no completed tick" | The tasks are paused or failing, the monthly AAU limit is reached, or the GitHub connection broke | Check the tasks' status and run history, the AAU limit (section 2), the latest threads' errors, the GitHub connection (section 4) and `lease-status` |
| A validation verdict is UNVERIFIED for logs | Container Insights has no rows for the ama-metrics pods | Section 10 |

## 14. Later hardening

- A sparse Code Access checkout of only `tools/release-train` and `.github/skills`, for a smaller copy.
- An on-demand worker that the engine starts through an agent HTTP trigger, so the worker no longer runs every 30
  minutes.
- Asking the SRE Agent team to inject GitHub credentials on uploads.github.com, which would remove the human upload of
  the Windows packages.
- Recording the hook's tier in section 7 once it's known.
