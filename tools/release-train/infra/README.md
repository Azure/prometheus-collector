# Release-train email and watchdog Logic Apps

## 1. Overview

The prometheus-collector release train runs on the Azure SRE Agent `ci-prom-release-train`; its setup is in the
[agent README](../agent/README.md). This guide covers [`logic-app.bicep`](logic-app.bicep), which deploys:
- the **email workflow**, which sends the train's email from the team's shared mailbox;
- the **watchdog workflow**, which emails the team when the train stops completing ticks;
- **alerts** on failed runs of either workflow.

```text
engine (agent terminal) --POST + Entra token for the UAMI--> email workflow --Office 365 (shared mailbox)--> alias
watchdog workflow (hourly) --GET--> raw.githubusercontent.com heartbeat --if stale--> Office 365 --> alias
RunsFailed metric alert (each workflow) --> action group --> alias (no Office 365 involved)
```

Who does what:
- Deploying (2.5), reading the callback URL (2.7) and the other `az` commands need Contributor on `<rg>`.
- An Exchange administrator grants Send As on the shared mailbox, and an account with Send As authorizes the Office
  365 connection (2.6).
- `email.logicAppUrl` in [`config.json`](../config.json) changes by PR (2.7).

Commands are bash (Cloud Shell or WSL), run from the repository root after `az login`. Replace the placeholders
`<subscription>`, `<rg>`, `<location>`, `<team-shared-mailbox>`, `<authorizing-account>` and `<test-address>`. Any
resource group works; the agent's own (`containerinsights-sre`) is a good choice. The workflows must be in the tenant
of the agent's managed identity, because the email workflow accepts only tokens that tenant issues (2.2).

## 2. Email workflow

### 2.1 What the template deploys

| Resource | Type | Default name | Notes |
|---|---|---|---|
| Email workflow (Logic App, Consumption) | `Microsoft.Logic/workflows` | `prometheus-release-train-email` | HTTP request trigger `manual` (POST), Entra authentication (2.2) |
| Watchdog workflow (Logic App, Consumption) | `Microsoft.Logic/workflows` | `prometheus-release-train-watchdog` | Hourly recurrence (section 3) |
| Office 365 Outlook API connection | `Microsoft.Web/connections`, managed API `office365` | `prometheus-release-train-office365` | Used by both workflows. Needs a one-time authorization (2.6) |
| Diagnostic settings (optional) | `Microsoft.Insights/diagnosticSettings` | `release-train-email-logs`, `release-train-watchdog-logs` | `WorkflowRuntime` logs of each workflow, when `logAnalyticsWorkspaceId` is set |
| Action group | `Microsoft.Insights/actionGroups` | `prometheus-release-train-alerts` | Emails `alertEmail` (section 4) |
| Metric alerts | `Microsoft.Insights/metricAlerts` | `<workflow>-runs-failed`, one per workflow | Failed runs (section 4) |

Nothing stores or outputs the trigger's callback URL, and the template creates no secret.

The email workflow does the following:
1. It checks the request: schema, recipients, subject prefix and body size.
2. It sends the email with **Send an email from a shared mailbox (V2)** (`SharedMailboxSendEmailV2`), with a
   90-second timeout and 2 retries.
3. It answers synchronously. Rejected and failed requests end as Failed runs (codes `RequestRejected` and
   `SendFailed`), so they stand out in run history and raise the failed-runs alert (section 4).

### 2.2 Authentication

The trigger accepts only Microsoft Entra tokens for the agent's user-assigned managed identity (UAMI). Its OAuth
policy `releaseTrainUami` requires three claims:

| Claim | Value | Parameter |
|---|---|---|
| `iss` | `https://sts.windows.net/<tenantId>/` | `tenantId` (default: the deployment's tenant) |
| `aud` | `https://management.azure.com/` | `tokenAudience` |
| `appid` | `bdf85de3-711a-40fe-b0f6-1d0848d36a17`, the client ID of `ci-prom-release-train-id` | `uamiClientId` |

SAS authentication is disabled (`sasAuthenticationPolicy` `Disabled`), so a request whose URL carries the `sig`
parameter is refused. The URL that the engine uses is the callback URL without `sig` (2.7), and it isn't a secret.
With SAS disabled, the workflow's access keys grant nothing, so they need no rotation.

The engine, in the agent's terminal, gets a token for `email.tokenResource` (`https://management.azure.com/`) as the
UAMI and sends it as `Authorization: Bearer <token>` with the JSON request (2.3). It fetches the token on a run's
first email and reuses it; after a 401 it fetches a new one and retries once, after the same stop and lease checks as
the first attempt. The checks (recipient allow-list, subject prefix and body cap) still limit what a compromised
caller could send.

**Unverified:** that the resource provider keeps `sasAuthenticationPolicy`. The Bicep types don't know the property
yet, so the template adds it with `union()`. After the first deployment, this must show `sasAuthenticationPolicy`
with `state` `Disabled` next to the `releaseTrainUami` policy, and the `sig` test in 2.8 must be refused:

```bash
az rest --method get --url "/subscriptions/<subscription>/resourceGroups/<rg>/providers/Microsoft.Logic/workflows/prometheus-release-train-email?api-version=2019-05-01" --query properties.accessControl
```

If SAS stays enabled, the Entra policy still works, but the full callback URL (with `sig`) is then a bearer secret:
anyone who has it can send email that passes the checks, and anyone with
`Microsoft.Logic/workflows/triggers/listCallbackUrl/action` on the workflow (for example a Contributor on `<rg>`) can
read it. Keep role assignments on `<rg>` tight, never paste the full URL anywhere, and record the result here.

### 2.3 Request and responses

```json
{
  "to": "ci-prometheus-aks-addons@microsoft.com",
  "subject": "[prometheus-collector release v6.99.0] APPROVAL NEEDED: Release (978) Deploy_to_Prod_Clusters",
  "htmlBody": "<p>...</p>",
  "importance": "High"
}
```

| Field | Required | Rule |
|---|---|---|
| `to` | Yes | Recipients separated by `;`. Every entry, trimmed and lowercased, must be in `allowedRecipients`. An empty entry (for example from a trailing `;`) is rejected. |
| `subject` | Yes | Must start with `requiredSubjectPrefix` (case-insensitive). |
| `htmlBody` | Yes | At most `maxBodyChars` characters. |
| `importance` | No | `Low`, `Normal` (default) or `High`. Case-sensitive. |

| Status | Meaning |
|---|---|
| 202 | Sent. Body `{"status":"sent"}`. |
| 400 | Rejected: body `{"status":"rejected","errors":[...]}`, and the run is Failed. A schema mismatch (missing field, wrong type, unknown `importance`) is also a 400, but no run starts; see the trigger history. |
| 401 | No token, a token for another identity or audience, or a request carrying `sig`. |
| 403 | The caller IP isn't in `allowedCallerIpRanges`. Keep that list empty: the agent's outbound addresses aren't fixed. |
| 502 | Office 365 send failed. The body has `actionStatus`, `code`, `error` and `details`. |
| 504 | No response within the synchronous limit (about 2 minutes). |

The engine builds the request as follows:
- `to` is `email.to` from [`config.json`](../config.json), or the addresses of the engine's `--email-to` option on a
  manual run (2.9), joined with `;`.
- Subjects look like `[prometheus-collector release vX.Y.Z] KIND: text`. Keep `email.subjectPrefix` in `config.json`
  equal to `requiredSubjectPrefix`.
- It accepts any 2xx and waits up to 130 seconds for the answer, longer than the workflow's synchronous limit, so a
  slow send ends with the workflow's own 202, 502 or 504. It sends a request again only once after a 401, with a
  new token. Whenever it has just fetched a token, it checks the stop state and the lease again before sending.
  After a 429 or any other failure the email isn't marked as sent, so a later tick sends it again.

### 2.4 Parameters and outputs

| Parameter | Type | Default | Purpose |
|---|---|---|---|
| `sharedMailbox` | string | **required** | Shared mailbox the email is sent from |
| `location` | string | resource group location | Region for all resources except the global action group and alerts |
| `workflowName` | string | `prometheus-release-train-email` | Email workflow name |
| `connectionName` | string | `prometheus-release-train-office365` | API connection name |
| `deployConnection` | bool | `true` | Create or update the API connection. Pass `false` on every later deployment: updating the connection can reset its authorization. The first deployment needs `true`. |
| `allowedRecipients` | array | `['ci-prometheus-aks-addons@microsoft.com']` | Recipient allow-list (trimmed, case-insensitive) |
| `requiredSubjectPrefix` | string | `[prometheus-collector release` | Required subject prefix |
| `maxBodyChars` | int | `200000` | Maximum `htmlBody` length |
| `allowedCallerIpRanges` | array | `[]` | Caller CIDR ranges. Empty allows any IP; keep it empty, because the agent's outbound addresses aren't fixed. |
| `uamiClientId` | string | `bdf85de3-711a-40fe-b0f6-1d0848d36a17` | The `appid` that tokens must carry (2.2) |
| `tenantId` | string | the deployment's tenant | The tenant in the `iss` that tokens must carry |
| `tokenAudience` | string | `https://management.azure.com/` (`environment().resourceManager`) | The `aud` that tokens must carry. Must equal `email.tokenResource` in `config.json`, including the trailing slash. |
| `logAnalyticsWorkspaceId` | string | `''` | Log Analytics workspace resource ID for the `WorkflowRuntime` logs of both workflows |
| `watchdogWorkflowName` | string | `prometheus-release-train-watchdog` | Watchdog workflow name |
| `watchdogState` | string | `Enabled` | `Enabled` or `Disabled`: the watchdog workflow's state (section 3). The email workflow is always enabled. |
| `heartbeatUrl` | string | `https://raw.githubusercontent.com/Azure/prometheus-collector/refs/release-train/heartbeat/heartbeat.json` | The heartbeat the watchdog reads |
| `alertEmail` | string | `ci-prometheus-aks-addons@microsoft.com` | Receives the watchdog's email and the failed-runs alerts |
| `agentPortalUrl` | string | the agent's page in the SRE Agent portal | Linked from the watchdog's email |
| `staleHours` | int | `2` | The heartbeat is stale when its last completed tick is older than this |
| `repeatHours` | int | `6` | How often the watchdog repeats its email; use a divisor of 24 |
| `stoppedRepeatHours` | int | `24` | How often it repeats while the heartbeat says the train is stopped |
| `actionGroupName` | string | `prometheus-release-train-alerts` | Action group of the failed-runs alerts |
| `tags` | object | `{}` | Tags for all resources |

Outputs: `workflowName`, `workflowId`, `watchdogWorkflowName`, `connectionName` and
`connectionAuthorizationPortalUrl` (the portal blade where the connection is authorized).

### 2.5 Deploy

The first deployment keeps the watchdog disabled: the engine writes the heartbeat only on live ticks, so an enabled
watchdog would report it missing until the first one (section 3).

```bash
az login
az account set --subscription <subscription>
az group create --name <rg> --location <location>   # skip if the group exists
az deployment group what-if --resource-group <rg> --template-file tools/release-train/infra/logic-app.bicep \
  --parameters sharedMailbox=<team-shared-mailbox> watchdogState=Disabled
az deployment group create --resource-group <rg> --name release-train-email \
  --template-file tools/release-train/infra/logic-app.bicep \
  --parameters sharedMailbox=<team-shared-mailbox> watchdogState=Disabled --query properties.outputs
```

Every deployment sets every parameter, so each later one must repeat the current values:
- `deployConnection=false`, so the authorized connection isn't reset;
- `watchdogState`: `Disabled` until go-live, because the default is `Enabled`;
- `allowedRecipients`, while it holds `<test-address>` (2.9).

A parameter file keeps them together. Keep it out of git, because the repository is public:

```bicep
// tools/release-train/infra/release-train-email.bicepparam
using './logic-app.bicep'

param sharedMailbox = '<team-shared-mailbox>'
param deployConnection = false
param watchdogState = 'Disabled'
param allowedRecipients = [
  'ci-prometheus-aks-addons@microsoft.com'
]
param logAnalyticsWorkspaceId = ''
```

```bash
az deployment group create --resource-group <rg> --name release-train-email \
  --parameters tools/release-train/infra/release-train-email.bicepparam --query properties.outputs
```

### 2.6 Authorize the Office 365 connection

Bicep can't do the OAuth consent. A person does it once, after the first deployment.

1. Grant `<authorizing-account>` **Send As** on the shared mailbox. An Exchange administrator does this in the
   Exchange admin center (Recipients > Mailboxes > the shared mailbox > Delegation > Send as), or in Exchange Online
   PowerShell:

   ```powershell
   Add-RecipientPermission -Identity <team-shared-mailbox> -Trustee <authorizing-account> -AccessRights SendAs -Confirm:$false
   ```

   Prefer a team service account over a personal one. The connection stops working when that account leaves, loses
   Send As or has its sign-in revoked.
2. Open the authorization blade at the link this prints, or go to the API connection
   `prometheus-release-train-office365` > **Edit API connection**:

   ```bash
   az deployment group show --resource-group <rg> --name release-train-email \
     --query properties.outputs.connectionAuthorizationPortalUrl.value -o tsv
   ```

3. Select **Authorize** and sign in as `<authorizing-account>` in the pop-up, then select **Save**.
4. Check the status. It must be `Connected`:

   ```bash
   az resource show --resource-group <rg> --resource-type Microsoft.Web/connections \
     --name prometheus-release-train-office365 --query "properties.statuses[0].status" -o tsv
   ```

### 2.7 Configure the engine

Get the trigger's callback URL and remove its `sig` parameter. Keep `api-version`, `sp` and `sv`:

```bash
url=$(az rest --method post --url "/subscriptions/<subscription>/resourceGroups/<rg>/providers/Microsoft.Logic/workflows/prometheus-release-train-email/triggers/manual/listCallbackUrl?api-version=2019-05-01" --query value -o tsv)
nosig=$(python3 -c 'import sys, urllib.parse as up; p = up.urlsplit(sys.argv[1]); print(up.urlunsplit(p._replace(query="&".join(x for x in p.query.split("&") if x.split("=")[0] != "sig"))))' "$url")
echo "$nosig"
```

Set `email.logicAppUrl` in [`config.json`](../config.json) to the printed URL, by PR. The engine's configuration check
rejects a URL that still has `sig` or isn't on `*.logic.azure.com`. Keep the shell open for the negative tests in 2.8,
which use `url` and `nosig`.

### 2.8 Test

**Positive**, once the engine with the new URL is on `main`: in a portal chat on the agent, run `test-email` with
`--email-to '<test-address>'` (step 4 of the agent README's
[pre-go-live checklist](../agent/README.md#11-pre-go-live-checklist)). The email arrives at `<test-address>` from the
shared mailbox, which also shows that the OAuth policy accepts the agent's token.

**Negative**, from a workstation, in the shell from 2.7. `<test-address>` must already be in `allowedRecipients`
(2.9), so that a request that gets through anyway reaches only you. Each `curl` prints the status:

```bash
body='{"to":"<test-address>","subject":"[prometheus-collector release] negative test","htmlBody":"<p>This must not arrive.</p>"}'
# No token: 401.
curl -sS -o /dev/null -w '%{http_code}\n' -X POST "$nosig" -H 'Content-Type: application/json' -d "$body"
# A token for your own account (wrong appid): 401.
T=$(az account get-access-token --resource https://management.azure.com/ --query accessToken -o tsv)
curl -sS -o /dev/null -w '%{http_code}\n' -X POST "$nosig" -H "Authorization: Bearer $T" -H 'Content-Type: application/json' -d "$body"
# The full URL with sig: refused. Write down the status you get.
curl -sS -o /dev/null -w '%{http_code}\n' -X POST "$url" -H 'Content-Type: application/json' -d "$body"
unset T url
```

None of them sends email. If one answers 202 and the email arrives, authentication isn't as described in 2.2: stop
and fix it before go-live.

### 2.9 Recipients and `--email-to`

- The engine sends every email to `email.to` in `config.json`, which is `ci-prometheus-aks-addons@microsoft.com`.
- A manual run can pass the engine's `--email-to` option (one or more addresses, separated by commas), which replaces
  the recipients of every email that run sends. People use it in a portal chat, through the runbook's
  `--email-to '<address>'` commands; the scheduled tasks never pass it.
- Every address must be in `allowedRecipients`. Otherwise the email workflow rejects the email with 400.

Add `<test-address>` before the shadow run, together with the other current values (2.5), or in the parameter file:

```bash
az deployment group create --resource-group <rg> --name release-train-email \
  --template-file tools/release-train/infra/logic-app.bicep \
  --parameters sharedMailbox=<team-shared-mailbox> deployConnection=false watchdogState=Disabled \
    allowedRecipients='["ci-prometheus-aks-addons@microsoft.com","<test-address>"]'
```

Remove it again at go-live (step 8 of the agent README's checklist).

## 3. Watchdog

The watchdog workflow runs every hour at minute 10 (UTC). It reads `heartbeatUrl`, the `heartbeat.json` that the
engine commits to the ref `refs/release-train/heartbeat` at the end of every live tick and skill result, without
authentication, and retries transient errors twice, 30 seconds apart. raw.githubusercontent.com caches the file for
up to 5 minutes, which doesn't matter here. Each run decides from its scheduled time alone and keeps no state:

| Case | When it emails | Subject |
|---|---|---|
| **Stale:** the last completed tick (`lastTick.at`) is more than `staleHours` (2) hours old | In the first hour after the heartbeat became stale, then every `repeatHours` (6) hours, or every `stoppedRepeatHours` (24) while the heartbeat says `"stopped": true` | `[prometheus-collector release] WATCHDOG: no completed tick for <N>h` |
| **Missing or unreadable:** the request fails, the file isn't JSON, or it has no valid `lastTick.at` | At the runs whose UTC hour is a multiple of `repeatHours`: with the default, 00:10, 06:10, 12:10 and 18:10 UTC | `[prometheus-collector release] WATCHDOG: heartbeat missing` |
| Otherwise | Never | |

The email goes to `alertEmail` from the shared mailbox, through the same Office 365 connection as the email workflow,
with High importance. It shows the heartbeat's last tick time, run, command, status, error classes, last error and
stop state (or, for a missing heartbeat, why it couldn't be read), what to check, and a link to the agent README's
[troubleshooting](../agent/README.md#13-troubleshooting). A missing heartbeat doesn't fail the run, because the email
reports it; a failed send does, and the failed-runs alert (section 4) reports that.

**Enabling it.** Keep `watchdogState=Disabled` until the first live tick has written the heartbeat: a dry run writes
none, so an enabled watchdog would report the heartbeat missing every 6 hours. At go-live (step 8 of the agent README's
[pre-go-live checklist](../agent/README.md#11-pre-go-live-checklist)), after the first live tick, redeploy with
`watchdogState=Enabled`. Then open the watchdog workflow in the portal, select **Run trigger** once, and check the
run: the heartbeat request returns 200 and no email is sent.

**During a hard stop** (`/release stop` and both scheduled tasks paused; agent README
[section 12](../agent/README.md#12-operations)), no ticks run. Once a tick has recorded the stop, the heartbeat says
`"stopped": true` and the watchdog emails once a day. If the tasks were paused before a tick recorded the stop, it
emails every `repeatHours` hours. A stop alone doesn't trigger it: the ticks still run and write the heartbeat.

## 4. Failed-runs alerts

- The action group `prometheus-release-train-alerts` (short name `rt-alerts`) has one email receiver,
  `release-train-alias`, which sends to `alertEmail` with the common alert schema.
- Two metric alerts, `prometheus-release-train-email-runs-failed` and `prometheus-release-train-watchdog-runs-failed`,
  check every hour whether the workflow had a failed run (`RunsFailed`, total over the last hour, above 0). Severity
  2; they resolve by themselves.
- A run fails when the email workflow rejects a request or can't send it, and when either workflow's email action
  fails.

The alerts are sent by Azure Monitor, not through Office 365, so they still arrive when the Office 365 connection is
broken, which is exactly when the workflows can't send. To check delivery: portal → **Monitor** → **Alerts** →
**Action groups** → `prometheus-release-train-alerts` → **Test action group**.

## 5. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| The email workflow returns 400 with `"status":"rejected"` | A recipient isn't in `allowedRecipients` (often an `--email-to` address), the subject prefix changed, or the body exceeds `maxBodyChars`. `errors` says which. | Fix the command or `config.json`, or redeploy with the new allow-list (2.9). |
| The email workflow returns 400 and no run appears | The request doesn't match the trigger schema, for example a missing field or `importance` not exactly `Low`, `Normal` or `High`. | See the workflow > Overview > **Trigger history**. |
| The email workflow returns 401 | No token, a token for another identity or audience, or a request carrying `sig`. | Check that `email.tokenResource` equals `tokenAudience` (2.4) and that `email.logicAppUrl` has no `sig` (2.7). The engine already retried once with a new token. |
| The email workflow returns 403 | The caller IP isn't in `allowedCallerIpRanges`. | Clear the list: the agent's outbound addresses aren't fixed. |
| The email workflow returns 502 with an authorization or `Unauthorized` error | The Office 365 connection expired or was revoked: password reset, account disabled, sign-in revoked. The connection status isn't `Connected`. | Authorize again (2.6). |
| The email workflow returns 502 with `ErrorSendAsDenied` | `<authorizing-account>` lost Send As on the shared mailbox. | Grant Send As again, or authorize with another account that has it (2.6). |
| The email workflow returns 502 whose `actionStatus` is `TimedOut`, or 504 | Office 365 is slow: the send action gave up after 90 seconds, or the workflow didn't answer within its synchronous limit. The engine doesn't retry. | The email isn't marked as sent, so a later tick sends it again. If Office 365 delivered it late, it can arrive twice. |
| "WATCHDOG: heartbeat missing" right after a deployment | The watchdog was enabled before the first live tick. | Redeploy with `watchdogState=Disabled` until then (section 3). |
| "WATCHDOG: no completed tick" once a day | A hard stop: the train is stopped and both tasks are paused. | Expected. It ends once the tasks are resumed and a tick completes. |
| A `RunsFailed` alert | A run of that workflow failed. | Open its run history (below). Usually the Office 365 connection: 2.6. |
| The watchdog stays silent while ticks have stopped | The watchdog workflow is `Disabled`, or its runs fail, which the alert reports. | Check its state and run history. Redeploy with `watchdogState=Enabled`. |

For the engine's side (the agent, its tasks and the heartbeat), see the agent README's
[troubleshooting](../agent/README.md#13-troubleshooting).

**Run history.** Portal: the workflow > Overview > **Runs history**. Select a run to see each action's inputs and
outputs, including the send action's error. In bash, with `<workflow>` either `prometheus-release-train-email` or
`prometheus-release-train-watchdog`:

```bash
az rest --method get \
  --url "/subscriptions/<subscription>/resourceGroups/<rg>/providers/Microsoft.Logic/workflows/<workflow>/runs" \
  --url-parameters api-version=2019-05-01 '$top=10' \
  --query "value[].{start:properties.startTime, status:properties.status, error:properties.error.code}" -o table
```

With `logAnalyticsWorkspaceId` set, failed runs of both workflows can be queried in Log Analytics:

```kusto
AzureDiagnostics
| where ResourceProvider == "MICROSOFT.LOGIC" and Category == "WorkflowRuntime"
| where OperationName has "workflowRunCompleted" and status_s == "Failed"
| project TimeGenerated, resource_workflowName_s, resource_runId_s, error_code_s
| order by TimeGenerated desc
```
