# Release train: one-time infrastructure setup

The biweekly release train runs [`tools/release-train/conductor.py`](../conductor.py) from the scheduled pipeline [`.pipelines/azure-pipeline-release-train.yml`](../../../.pipelines/azure-pipeline-release-train.yml) every 15 minutes. This guide covers everything that has to exist before the first run:

- [`logic-app.bicep`](logic-app.bicep) deploys the email relay (section 2).
- Everything else is created once, by hand, with the `az`, `gh` and portal steps below.

**Conventions**
- Commands are PowerShell 7, run from the repository root, unless marked `bash`.
- On Windows, `az` is a batch file that mangles `&` and inline JSON. Commands that need either are given for bash (Azure Cloud Shell or WSL).
- Never paste the relay URL or any token into issues, PRs, chat or pipeline logs.

**Tools:** Azure CLI with Bicep (`az bicep install`) and the `azure-devops` extension (`az extension add --name azure-devops`), GitHub CLI, Python 3.9 or later.

**Placeholders**

| Placeholder | Meaning |
|---|---|
| `<subscription>`, `<rg>`, `<location>` | Subscription, resource group and region for the relay, Key Vault and managed identities |
| `<kv>` | Key Vault name |
| `<team-shared-mailbox>` | Shared mailbox the email is sent from |
| `<authorizing-account>` | Account that has Send As on the shared mailbox and authorizes the Office 365 connection |
| `<test-address>` | Address that receives all email during the shadow week |
| `<app-id>`, `<installation-id>` | GitHub App ID and its installation ID on the `Azure` org |
| `<rt-principal-id>`, `<val-principal-id>` | Object (principal) IDs of the two managed identities (section 5.4) |
| `<ci-subscription>` | Subscription of the CI clusters, Azure Monitor workspaces and Grafana |
| `<github-service-connection-id>` | Existing GitHub service connection in github-private/azure |
| `<release-train-definition-id>` | ID of the new pipeline definition (section 5.1) |

**Who can do each step**

| Step | Access needed |
|---|---|
| Resource group, relay, vault, identities | Contributor, plus Owner or User Access Administrator for role assignments, on `<rg>` |
| Send As on the shared mailbox | Exchange administrator |
| GitHub App permissions | App manager of `azure-monitor-assistant` (owned by the `microsoftengineering` org), then an owner of the `Azure` org to approve |
| Labels, pinning the control issue | Maintain or Admin on Azure/prometheus-collector |
| Pipeline, environment, library, service connections, pipeline security | Project Administrator in github-private/azure |
| Adding an identity to an ADO organization, feed permissions | Organization administrator or feed owner (github-private, msazure) |
| Roles on the CI clusters, workspaces and Grafana; Kubernetes RBAC | Owner or User Access Administrator in `<ci-subscription>`; cluster admin on each cluster |

**Setup order:**
1. Create the two managed identities (5.4, step 1).
2. Key Vault (3), without the App key.
3. Email relay (2).
4. GitHub App (4), then import its key (3.3).
5. Azure DevOps (5).
6. Labels (6).
7. Pre-go-live checklist (7).

## 1. Overview

```text
Azure DevOps github-private/azure: pipeline prometheus-collector-release-train
(pool Azure-Pipelines-CI-Test-EO, 1ES template; every stage checks out main)

[Tick stage]     action=run, scheduled every 15 minutes; environment release-train
                 (exclusive lock, runLatest): conductor.py tick
[Control stage]  action=stop or action=resume, queued by a person: conductor.py control
  credentials:   service connection prometheus-release-train (managed identity)
                 job access token SYSTEM_ACCESSTOKEN (build service identity)
                 RT_LOGICAPP_URL (Key Vault secret rt-logicapp-url via variable group)
  |
  |-- Key Vault: az keyvault key sign, key rt-github-app-key (RS256)
  |      --> GitHub App JWT --> installation token
  |      --> GitHub REST on Azure/prometheus-collector: branches, commits, PRs, issues,
  |          labels, releases; reads Dependabot alerts, checks and statuses
  |-- ADO REST (job access token): queue, cancel and read 978, 979, 1196, 1205 and the
  |      train's own skill runs; read 440 and 1127; download skill-output artifacts
  |-- Logic App relay (POST to the SAS URL) --> Office 365, shared mailbox
  |      --> ci-prometheus-aks-addons@microsoft.com
  |-- SafeFly V2 (Entra token, resource api://f6f1426c-4d1b-44d8-8e36-db5824a21fe2): R2D drafts
  |-- packages.microsoft.com (PMC, anonymous): Linux MetricsExtension and mdsd versions
  '-- msazure Official NuGet feed (Entra token for Azure DevOps): Windows ME and MA versions

[Skill stage]    action=skill, queued by a tick: run_skill.sh runs one read-only skill
                 with Copilot CLI and publishes the skill-output artifact
  credentials:   service connection prometheus-release-train-validation (managed identity)
                 COPILOT_GITHUB_TOKEN (Key Vault secret rt-copilot-token, hidden from the
                 agent's shell)
  |
  |-- GitHub Copilot API (rt-copilot-token)
  |-- AKS CI clusters (az aks get-credentials + kubelogin): kubectl get, describe, logs,
  |      port-forward; helm history
  |-- Azure Monitor workspaces (PromQL) and Azure Managed Grafana: read
  |-- ADO REST, read only, with the validation identity's own Entra token: 440, 978, 979
  '-- skill-output artifact (verdict.json) --> read by a later tick
```

| Credential | Kind | Used in | Allows |
|---|---|---|---|
| Service connection `prometheus-release-train` | Managed identity, workload identity federation | Tick, control; Key Vault link of variable group `release-train` | Sign with `rt-github-app-key`, read the Key Vault secrets, SafeFly V2 calls, msazure `Official` feed read |
| Job access token (`azure Build Service (github-private)`) | ADO job token, mapped as `SYSTEM_ACCESSTOKEN` | Tick, control | Queue, cancel and read the release pipelines and the train's own runs |
| GitHub App `azure-monitor-assistant` | Installation token minted each run, valid 1 hour | Tick, control | Branches, commits, PRs, issues, labels, releases on Azure/prometheus-collector; it can't merge to `main` |
| `rt-logicapp-url` | Logic App SAS URL (bearer secret) | Tick, control | Send email that passes the relay's checks |
| Service connection `prometheus-release-train-validation` | Managed identity, workload identity federation | Skill | Read the CI clusters, workspaces, Grafana and ADO builds |
| `rt-copilot-token` | Fine-grained token of a Copilot-licensed bot account | Skill | Copilot requests only |
| Office 365 API connection | Delegated OAuth token of `<authorizing-account>` | Logic App only | Send as the shared mailbox |

Separation rules. Keep them when editing the pipeline YAML; a secret reaches a step only through that step's `env:` mapping.
- Tick and control steps never get cluster credentials.
- The skill step runs an LLM agent. It must never get the GitHub App, the relay URL or a token that can queue pipelines. It needs no job access token, because skills read ADO with the validation identity's own Entra token.
- The skill job's npm feed login (`npmAuthenticate`) writes the job access token into `copilot.npmrc`, which the agent could read. The Copilot CLI install step deletes that file, so keep the install and the deletion together, before any step that runs Copilot.
- Neither managed identity gets write access to any Azure resource.

## 2. Email relay

### 2.1 What the template deploys

| Resource | Type | Default name | Notes |
|---|---|---|---|
| Logic App (Consumption) | `Microsoft.Logic/workflows` | `prometheus-release-train-email` | HTTP request trigger `manual` (POST) |
| Office 365 Outlook API connection | `Microsoft.Web/connections`, managed API `office365` | `prometheus-release-train-office365` | Needs a one-time OAuth consent (2.5) |
| Diagnostic setting (optional) | `Microsoft.Insights/diagnosticSettings` | `release-train-email-logs` | `WorkflowRuntime` logs, when `logAnalyticsWorkspaceId` is set |
| Key Vault secret (optional) | `Microsoft.KeyVault/vaults/secrets` | `rt-logicapp-url` | Trigger callback URL, when `keyVaultName` is set |

The workflow does the following:
1. It checks the request: schema, recipients, subject prefix and body size.
2. It sends the email with **Send an email from a shared mailbox (V2)** (`SharedMailboxSendEmailV2`).
3. It answers synchronously. Rejected and failed requests end as Failed runs (codes `RequestRejected` and `SendFailed`), so they stand out in run history.

The callback URL is a bearer secret and is never a deployment output. Anyone who holds it can send email that passes the checks, so the checks limit what a leaked URL can do. Anyone with `Microsoft.Logic/workflows/triggers/listCallbackUrl/action` on the workflow (for example a Contributor) can read the URL. Keep role assignments on `<rg>` tight.

### 2.2 Request and responses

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
| 401 | The URL's signature is invalid, for example after the access key was regenerated. |
| 403 | The caller IP is not in `allowedCallerIpRanges`. |
| 502 | Office 365 send failed. The body has `actionStatus`, `code`, `error` and `details`. |
| 504 | No response within the synchronous limit (about 2 minutes). |

The conductor builds the payload as follows:
- `to` is `email.to` from [`config.json`](../config.json), or `RT_EMAIL_OVERRIDE`, joined with `;`.
- Subjects look like `[prometheus-collector release vX.Y.Z] KIND: text`.

Keep `email.subjectPrefix` in `config.json` equal to `requiredSubjectPrefix`.

### 2.3 Parameters and outputs

| Parameter | Type | Default | Purpose |
|---|---|---|---|
| `sharedMailbox` | string | **required** | Shared mailbox the email is sent from |
| `location` | string | resource group location | Region for all resources |
| `workflowName` | string | `prometheus-release-train-email` | Logic App name |
| `connectionName` | string | `prometheus-release-train-office365` | API connection name |
| `deployConnection` | bool | `true` | Create or update the API connection. Pass `false` on every later deployment: updating the connection can reset its authorization. The first deployment needs `true`. |
| `allowedRecipients` | array | `['ci-prometheus-aks-addons@microsoft.com']` | Recipient allow-list (trimmed, case-insensitive) |
| `requiredSubjectPrefix` | string | `[prometheus-collector release` | Required subject prefix |
| `maxBodyChars` | int | `200000` | Maximum `htmlBody` length |
| `allowedCallerIpRanges` | array | `[]` | Caller CIDR ranges. Empty allows any IP, which ADO hosted agents need because their IPs change. |
| `logAnalyticsWorkspaceId` | string | `''` | Log Analytics workspace resource ID for `WorkflowRuntime` logs |
| `keyVaultName` | string | `''` | Existing vault **in the same resource group** that receives secret `rt-logicapp-url`. For a vault elsewhere, see 2.9. |
| `tags` | object | `{}` | Tags for all resources |

Outputs: `workflowName`, `workflowId`, `connectionName` and `connectionAuthorizationPortalUrl` (the portal blade where the connection is authorized).

### 2.4 Deploy

The deploying account needs Contributor on `<rg>`, which also covers writing the Key Vault secret through Azure Resource Manager. Create the vault first (section 3.2) when you pass `keyVaultName`.

```powershell
az login
az account set --subscription <subscription>
az group create --name <rg> --location <location>   # skip if the group exists

$template = 'tools/release-train/infra/logic-app.bicep'
az deployment group what-if --resource-group <rg> --template-file $template `
  --parameters sharedMailbox=<team-shared-mailbox> keyVaultName=<kv>
az deployment group create --resource-group <rg> --name release-train-email --template-file $template `
  --parameters sharedMailbox=<team-shared-mailbox> keyVaultName=<kv> --query properties.outputs
```

Later deployments, such as allow-list changes or URL rotation, add `deployConnection=false`. For repeatable deployments, use a parameter file next to the template. Keep it out of git, because the repository is public. Deploy it with `az deployment group create --resource-group <rg> --name release-train-email --parameters tools/release-train/infra/release-train-email.bicepparam`.

```bicep
// tools/release-train/infra/release-train-email.bicepparam
using './logic-app.bicep'

param sharedMailbox = '<team-shared-mailbox>'
param keyVaultName = '<kv>'
param deployConnection = false
param allowedRecipients = [
  'ci-prometheus-aks-addons@microsoft.com'
]
param logAnalyticsWorkspaceId = ''
```

### 2.5 Authorize the Office 365 connection (one time)

Bicep can't do the OAuth consent. A person does it once, after the first deployment.

1. Grant `<authorizing-account>` **Send As** on the shared mailbox. An Exchange administrator does this in the Exchange admin center (Recipients > Mailboxes > the shared mailbox > Delegation > Send as), or in Exchange Online PowerShell:
   ```powershell
   Add-RecipientPermission -Identity <team-shared-mailbox> -Trustee <authorizing-account> -AccessRights SendAs -Confirm:$false
   ```
   Prefer a team service account over a personal one. The connection stops working when that account leaves, loses Send As or has its sign-in revoked.
2. Open the authorization blade:
   ```powershell
   az deployment group show --resource-group <rg> --name release-train-email `
     --query properties.outputs.connectionAuthorizationPortalUrl.value -o tsv
   ```
   Or go to the API connection `prometheus-release-train-office365` > **Edit API connection**.
3. Select **Authorize** and sign in as `<authorizing-account>` in the pop-up, then select **Save**.
4. Check the status. It must be `Connected`:
   ```powershell
   az resource show --resource-group <rg> --resource-type Microsoft.Web/connections `
     --name prometheus-release-train-office365 --query "properties.statuses[0].status" -o tsv
   ```

### 2.6 Test the relay

These tests send a real email to the team alias. To avoid that, add `<test-address>` to the allow-list first (2.7) and send to it.

```powershell
$url = az keyvault secret show --vault-name <kv> --name rt-logicapp-url --query value -o tsv
$body = @{
  to         = 'ci-prometheus-aks-addons@microsoft.com'
  subject    = '[prometheus-collector release] test'
  htmlBody   = '<p>Release train email relay test.</p>'
  importance = 'Normal'
} | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri $url -ContentType 'application/json' -Body $body -StatusCodeVariable status
$status   # 202, and the email arrives from the shared mailbox

# Negative test: recipient and subject are rejected with 400 and nothing is sent.
$bad = @{ to = 'someone@example.com'; subject = 'test'; htmlBody = '<p>x</p>' } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri $url -ContentType 'application/json' -Body $bad -SkipHttpErrorCheck -StatusCodeVariable status
$status   # 400
Remove-Variable url
```

With curl (`bash`):

```bash
url=$(az keyvault secret show --vault-name <kv> --name rt-logicapp-url --query value -o tsv)
curl -sS -w '\nHTTP %{http_code}\n' -X POST "$url" -H 'Content-Type: application/json' \
  -d '{"to":"ci-prometheus-aks-addons@microsoft.com","subject":"[prometheus-collector release] test","htmlBody":"<p>Release train email relay test.</p>","importance":"Normal"}'
unset url
```

### 2.7 Recipient allow-list and `RT_EMAIL_OVERRIDE`

- The conductor sends every email to `email.to` in `config.json`, which is `ci-prometheus-aks-addons@microsoft.com`.
- Setting `RT_EMAIL_OVERRIDE` in the variable group `release-train-settings` replaces those recipients for every email. It takes a comma-separated list. Use it during shadow runs to send everything to `<test-address>`.
- Every address the conductor uses must be in `allowedRecipients`. Otherwise every email is rejected with 400.

To add `<test-address>`:
- Add it to `allowedRecipients` in the parameter file and redeploy (2.4).
- Or, in `bash`:
  ```bash
  az deployment group create --resource-group <rg> --name release-train-email \
    --template-file tools/release-train/infra/logic-app.bicep \
    --parameters sharedMailbox=<team-shared-mailbox> keyVaultName=<kv> deployConnection=false \
      allowedRecipients='["ci-prometheus-aks-addons@microsoft.com","<test-address>"]'
  ```

Remove it again before go-live (section 7).

### 2.8 Rotate the callback URL

Rotate when the URL may have leaked, or as team policy requires. The URL is signed with the workflow's **primary** access key.

1. Regenerate the primary key. In the portal: Logic App > Settings > **Access keys** > regenerate the primary key. Or in `bash`:
   ```bash
   az rest --method post \
     --url "/subscriptions/<subscription>/resourceGroups/<rg>/providers/Microsoft.Logic/workflows/prometheus-release-train-email/regenerateAccessKey?api-version=2019-05-01" \
     --body '{"keyType":"Primary"}'
   ```
   The old URL stops working at once and returns 401.
2. Redeploy right away with `keyVaultName=<kv> deployConnection=false`. The deployment writes the new URL as a new version of `rt-logicapp-url`.
3. Pipeline runs read the variable group when they start, so the next tick uses the new URL. An email that fails in between isn't marked as sent, so a later tick sends it again.

### 2.9 Store the URL by hand (vault in another resource group)

`keyVaultName` only works for a vault in the deployment's resource group. For a vault elsewhere, deploy without `keyVaultName` and copy the URL yourself in `bash` (don't echo it):

```bash
url=$(az rest --method post \
  --url "/subscriptions/<subscription>/resourceGroups/<rg>/providers/Microsoft.Logic/workflows/prometheus-release-train-email/triggers/manual/listCallbackUrl?api-version=2019-05-01" \
  --query value -o tsv)
az keyvault secret set --vault-name <kv> --name rt-logicapp-url --value "$url" --output none
unset url
```

Repeat this after every key rotation.

## 3. Key Vault

### 3.1 Objects

One vault holds everything; the team's existing vault is fine. Secrets User access is granted at vault scope, so if the vault holds unrelated secrets, prefer a dedicated vault.

| Name | Object | Content | Written by | Read by |
|---|---|---|---|---|
| `rt-logicapp-url` | Secret | Logic App trigger callback URL | The Bicep deployment (`keyVaultName`) or 2.9 | Variable group `release-train` > `RT_LOGICAPP_URL` (tick, control) |
| `rt-copilot-token` | Secret | GitHub token for Copilot CLI | You (3.4) | Variable group `release-train` > `COPILOT_GITHUB_TOKEN` (skill) |
| `rt-github-app-key` | **Key**: RSA 2048, not exportable, operations `sign` and `verify` | GitHub App private key | You (3.3) | `prometheus-release-train`, sign only |

The pipeline never reads the App private key. It signs the JWT `header.payload` inside Key Vault: `az keyvault key sign --algorithm RS256 --digest <base64 SHA-256 of header.payload>`. The vault must be reachable from the agent pool `Azure-Pipelines-CI-Test-EO`, because both the variable group and the signing run on the agent.

### 3.2 Create the vault and grant yourself setup roles

Skip `az keyvault create` when you reuse a vault. The vault must use Azure RBAC; the steps below assume it.

```powershell
az keyvault create --name <kv> --resource-group <rg> --location <location> `
  --enable-rbac-authorization true --enable-purge-protection true --retention-days 90

$kvId = az keyvault show --name <kv> --query id -o tsv
$me = az ad signed-in-user show --query id -o tsv
az role assignment create --assignee-object-id $me --assignee-principal-type User --role "Key Vault Secrets Officer" --scope $kvId
az role assignment create --assignee-object-id $me --assignee-principal-type User --role "Key Vault Crypto Officer" --scope $kvId
```

Remove your two setup roles when setup is done, unless you look after rotation.

### 3.3 Import the GitHub App private key

Generate a private key for the release train on the App's settings page (section 4.2). GitHub downloads it as a `.pem` file. Import it as a non-exportable key, check that signing works, and then delete the file:

```powershell
az keyvault key import --vault-name <kv> --name rt-github-app-key --pem-file .\<app>.private-key.pem `
  --exportable false --ops sign verify
Remove-Item .\<app>.private-key.pem

# Signing check (needs sign permission: Crypto Officer above, or Crypto User).
$digest = [Convert]::ToBase64String([Security.Cryptography.SHA256]::HashData([Text.Encoding]::UTF8.GetBytes('release-train')))
az keyvault key sign --id https://<kv>.vault.azure.net/keys/rt-github-app-key --algorithm RS256 --digest $digest --query kid -o tsv
```

Also empty the Recycle Bin, or otherwise delete the file securely, if your machine keeps deleted files.

### 3.4 Store the Copilot token

Copilot CLI in the skill stage authenticates with a token that belongs to a bot or service **user** account. That account needs a Copilot seat whose policies allow Copilot CLI.

1. Sign in to GitHub as the bot account. Create a **fine-grained** personal access token: resource owner is the bot account itself (not an organization), repository access is **Public repositories**, and the only permission is **Copilot Requests**. It needs no repository write permissions. Classic tokens (`ghp_`) aren't accepted.
2. Store it without echoing it:
   ```powershell
   $token = Read-Host -MaskInput 'Copilot token'
   az keyvault secret set --vault-name <kv> --name rt-copilot-token --value $token --output none
   Remove-Variable token
   ```
3. Note the token's expiry date and plan its rotation (3.6).

### 3.5 Runtime access

Section 5.4 assigns these roles. The vault needs no access policies, because it uses Azure RBAC.

| Principal | Role | Scope |
|---|---|---|
| `prometheus-release-train` managed identity | Key Vault Crypto User | Key `rt-github-app-key` only |
| `prometheus-release-train` managed identity | Key Vault Secrets User | Vault (the variable group lists and reads the two secrets) |

### 3.6 Credential rotation

| Credential | How to rotate | When |
|---|---|---|
| `rt-logicapp-url` | Section 2.8 | Possible leak, or team policy |
| `rt-github-app-key` | Generate a new key in the App, then import it under the same name (3.3); this creates a new version, which the pipeline uses at once because `RT_GITHUB_APP_KEY_ID` has no version. Check that a tick succeeds, then delete the old key in the App settings. | Possible leak, or yearly |
| `rt-copilot-token` | Create a new token (3.4), run `az keyvault secret set` again, then revoke the old token | Before it expires |
| Office 365 connection | Authorize again (2.5) | When sends fail with an authorization error, or the authorizing account changes |
| Service connections | Nothing to rotate: workload identity federation has no secret | - |

## 4. GitHub App

Use the existing App `azure-monitor-assistant`: App ID 1435322, owned by the `microsoftengineering` org and installed on Azure/prometheus-collector. Its current permissions (Contents write, Metadata read, Pull requests write) aren't enough.

A dedicated App with the same permissions, installed only on this repository, also works. In that case, update `botLogins` in `config.json`.

### 4.1 Permissions

An App manager edits the App (Settings > Developer settings > GitHub Apps > `azure-monitor-assistant` > Permissions & events). An owner of the `Azure` org then approves the request on the installation (org Settings > GitHub Apps). Until it's approved, the installation keeps its old permissions.

| Permission | Access | Used for |
|---|---|---|
| Repository: Contents | Read and write | Branches, commits through the Git Data API, releases that re-host the Windows ME and MA packages |
| Repository: Pull requests | Read and write | Open PRs, label them, request reviews, enable auto-merge |
| Repository: Issues | Read and write | Control and tracking issues, labels, comments, `/release` commands |
| Repository: Metadata | Read | Required by GitHub |
| Repository: Dependabot alerts | Read | Release gating on open alerts |
| Repository: Actions | Read | Workflow run results |
| Repository: Checks | Read | Check runs on PRs |
| Repository: Commit statuses | Read | Commit statuses on PRs |
| Organization: Members | Read | Request reviews from the `prometheus-collector-devs` team |

`.github/workflows/otelcollector-upgrade.yml` also mints tokens for this App. They get the wider permissions too, unless that workflow narrows them with the `permission-*` inputs of `actions/create-github-app-token`.

### 4.2 Private key

Generate a separate private key for the release train in the App settings (Private keys > **Generate a private key**). Then you can revoke it without affecting other users of the App. Import it into Key Vault (3.3) and delete the downloaded file. No copy of the key stays outside Key Vault.

### 4.3 App ID and installation ID

- **App ID:** shown on the App's settings page, or returned by `gh api /apps/azure-monitor-assistant --jq .id`.
- **Installation ID:** an `Azure` org owner can read it from the org's GitHub Apps page. The **Configure** URL ends in `/settings/installations/<installation-id>`. Anyone with sign permission on the key can also look it up with the conductor's JWT helper:

```powershell
Push-Location tools/release-train
$keyId = 'https://<kv>.vault.azure.net/keys/rt-github-app-key'
$jwt = python -c "from release_train import ghapp; print(ghapp.app_jwt('<app-id>', '$keyId'))"
$h = @{ Authorization = "Bearer $jwt"; Accept = 'application/vnd.github+json' }
(Invoke-RestMethod -Uri https://api.github.com/repos/Azure/prometheus-collector/installation -Headers $h).id
# After the org owner approves: check the granted permissions and that a token can be minted.
(Invoke-RestMethod -Uri https://api.github.com/app/installations/<installation-id> -Headers $h).permissions
python -c "from release_train import ghapp; ghapp.installation_token('<app-id>', '<installation-id>', '$keyId'); print('installation token OK')"
Remove-Variable jwt, h
Pop-Location
```

Record these values in the variable group `release-train-settings` (5.3):

| Variable | Value |
|---|---|
| `RT_GITHUB_APP_ID` | `<app-id>` |
| `RT_GITHUB_APP_INSTALLATION_ID` | `<installation-id>` |
| `RT_GITHUB_APP_KEY_ID` | `https://<kv>.vault.azure.net/keys/rt-github-app-key`, the full key identifier without a version |

### 4.4 Branch protection

The App can't merge to `main`: the ruleset requires a human approval and a code owner review.
- The App only opens PRs, labels them, requests reviews and enables auto-merge. A maintainer's approval completes the merge.
- Don't add the App to any ruleset bypass list.
- Auto-merge must stay enabled in the repository settings (it is today).

## 5. Azure DevOps

All steps are in organization `https://dev.azure.com/github-private`, project `azure`.

```powershell
az devops configure --defaults organization=https://dev.azure.com/github-private project=azure
```

### 5.1 Pipeline definition

```powershell
az pipelines create --name prometheus-collector-release-train `
  --repository Azure/prometheus-collector --repository-type github --branch main `
  --yml-path .pipelines/azure-pipeline-release-train.yml `
  --service-connection <github-service-connection-id> --skip-first-run true
az pipelines show --name prometheus-collector-release-train --query id -o tsv   # <release-train-definition-id>
```

- Reuse the GitHub service connection of the other prometheus-collector pipelines. Add `--folder-path` to place the pipeline next to them.
- The YAML has the `*/15 * * * *` schedule on `main` with `always: true`. Check it under the pipeline's ... menu > **Scheduled runs**. Until go-live, `RELEASE_TRAIN_ENABLED=false` keeps the scheduled ticks from acting.
- Set `ado.releaseTrainPipelineId` in `config.json` to the definition ID.

### 5.2 Environment `release-train` with an exclusive lock

1. Pipelines > Environments > **New environment**: name `release-train`, resource **None** > Create.
2. In the environment, open **Approvals and checks** > **+** > **Exclusive lock** > Create. Add no approvals: ticks would wait for them.
3. In the environment's ... menu, open **Security** > **Pipeline permissions** > **+** > `prometheus-collector-release-train`. Grant it to no other pipeline.

The tick stage deploys to this environment with `lockBehavior: runLatest`. While one tick runs, newer ticks wait. Only the newest waiting tick runs next; older waiting ticks are canceled. Ticks never overlap, and canceled ticks are expected. Control and skill stages don't use the environment, so a tick never blocks or cancels them.

### 5.3 Variable groups

Both groups are referenced at the top of the pipeline YAML. Authorize each one for this pipeline only (Library > group > **Pipeline permissions**), and restrict the group's **Security** to the team. Anyone who can edit `release-train-settings` can switch the train on and off and redirect its email.

**`release-train`, linked to Key Vault.** Create it in the portal; the CLI can't link a vault.
1. Library > **+ Variable group** > name `release-train`.
2. Turn on **Link secrets from an Azure key vault as variables**. Pick the service connection `prometheus-release-train` (5.4) and the vault `<kv>`.
3. **+ Add** > select `rt-logicapp-url` and `rt-copilot-token` > OK > **Save**.

**`release-train-settings`, plain values:**

```powershell
az pipelines variable-group create --name release-train-settings --authorize false --variables `
  RELEASE_TRAIN_ENABLED=false RT_GITHUB_APP_ID=<app-id> RT_GITHUB_APP_INSTALLATION_ID=<installation-id> `
  RT_GITHUB_APP_KEY_ID=https://<kv>.vault.azure.net/keys/rt-github-app-key
```

| Variable | Value |
|---|---|
| `RELEASE_TRAIN_ENABLED` | `true` runs the train. `false` stops it, like `/release stop`. Keep it `false` until the shadow week (section 7). |
| `RT_GITHUB_APP_ID`, `RT_GITHUB_APP_INSTALLATION_ID`, `RT_GITHUB_APP_KEY_ID` | Section 4.3 |
| `RT_EMAIL_OVERRIDE` (optional) | Comma-separated addresses that receive every email instead of the team alias. Each one must be in the relay allow-list (2.7). |
| `RT_COPILOT_MODEL` (optional) | Model passed to Copilot CLI in skill runs |

The pipeline gets the secrets as `$(rt-logicapp-url)` and `$(rt-copilot-token)`, and maps them only into the steps that need them. Plain values are exported to every step automatically.

### 5.4 Service connections and identities

Use two Azure Resource Manager service connections with workload identity federation, each backed by its own user-assigned managed identity. Keep them separate:
- The tick, which writes to GitHub and ADO and sends email, never holds cluster credentials.
- The skill runs, which run an LLM agent, never hold GitHub-write or email credentials.

**Step 1: create the managed identities.**

```powershell
foreach ($name in 'prometheus-release-train', 'prometheus-release-train-validation') {
  az identity create --resource-group <rg> --name $name --location <location> `
    --query "{name:name, clientId:clientId, principalId:principalId}" -o table
}
```

Keep each `clientId`; it identifies the identity in the service connection. Each `principalId` is `<rt-principal-id>` or `<val-principal-id>`.

**Step 2: create each service connection.** Do this twice: `prometheus-release-train` (subscription `<subscription>`) and `prometheus-release-train-validation` (subscription `<ci-subscription>`).
1. Project settings > Service connections > **New service connection** > **Azure Resource Manager**.
2. Identity type **App registration or managed identity (manual)**, credential **Workload identity federation**.
3. Name it after the identity, with tenant `72f988bf-86f1-41af-91ab-2d7cd011db47`. ADO then shows an **Issuer** and a **Subject identifier**.
4. Add those as a federated credential on the managed identity. For the second connection, use `prometheus-release-train-validation` in both names.
   ```powershell
   az identity federated-credential create --resource-group <rg> --identity-name prometheus-release-train `
     --name ado-prometheus-release-train --issuer <issuer-from-ado> --subject <subject-from-ado> `
     --audiences api://AzureADTokenExchange
   ```
5. Back in ADO, enter the subscription and the identity's client ID.
6. Leave **Grant access permission to all pipelines** cleared. Select **Verify and save**. If verification fails only because the identity has no role at subscription scope, choose **Save without verification**.
7. In the service connection's **Security**, add `prometheus-collector-release-train` under **Pipeline permissions**.

**Tick and control identity: `prometheus-release-train`**

| Access | How |
|---|---|
| Sign with the App key | `az role assignment create --assignee-object-id <rt-principal-id> --assignee-principal-type ServicePrincipal --role "Key Vault Crypto User" --scope "$kvId/keys/rt-github-app-key"` |
| Read the secrets (also used by the variable group link) | `az role assignment create --assignee-object-id <rt-principal-id> --assignee-principal-type ServicePrincipal --role "Key Vault Secrets User" --scope $kvId` |
| SafeFly V2 | The conductor calls `https://safeflyv2.live.azure.com/api/v1.0` with a token for `api://f6f1426c-4d1b-44d8-8e36-db5824a21fe2`. Ask the SafeFly team to authorize the identity as a caller for the service. Fill `safefly.serviceId` and `safefly.changeTypeId` in `config.json`. Until then, the conductor skips drafting and emails the details instead. |
| msazure `Official` NuGet feed | The conductor reads MetricsExtension and GenevaMonitoringAgent versions from `https://msazure.pkgs.visualstudio.com/_packaging/Official/nuget/v3/flat2/` with an Entra token for Azure DevOps. Add the identity to the msazure organization through msazure's usual access process, and give it **Feed Reader** on the `Official` feed. |

`$kvId` is the value from 3.2. This identity needs no other Azure role.

**Skill identity: `prometheus-release-train-validation`.** All of these are read-only and in `<ci-subscription>`.

| Resource | Role |
|---|---|
| AKS `ci-dev-aks-mac-eus` (RG `ci-dev-aks-mac-eus-rg`), `ci-dev-aks-tests` (RG `ci-dev-aks-tests`), `ciprom-dev-aks-otlp` (RG `ciprom-dev-aks-otlp`), `ci-prod-aks-mac-weu` (RG `ci-prod-aks-mac-weu-rg`) | Azure Kubernetes Service Cluster User Role, plus **Azure Kubernetes Service RBAC Reader** when the cluster uses Azure RBAC for Kubernetes authorization |
| Azure Monitor workspaces of ci-dev (query endpoint `ci-dev-aks-eus-mac-mih6.eastus`) and ci-prod (`ci-prod-aks-weu-mac`) | Monitoring Data Reader (PromQL queries) and Monitoring Reader (`az monitor account show`, platform metrics) |
| Azure Managed Grafana `cicd-graf-metrics-wcus` | Grafana Viewer |

```powershell
$val = '<val-principal-id>'
function Grant([string]$role, [string]$scope) {
  az role assignment create --assignee-object-id $val --assignee-principal-type ServicePrincipal --role $role --scope $scope --output none
}
$clusters = @{ 'ci-dev-aks-mac-eus' = 'ci-dev-aks-mac-eus-rg'; 'ci-dev-aks-tests' = 'ci-dev-aks-tests'
               'ciprom-dev-aks-otlp' = 'ciprom-dev-aks-otlp'; 'ci-prod-aks-mac-weu' = 'ci-prod-aks-mac-weu-rg' }
foreach ($name in $clusters.Keys) {
  $aks = az aks show --subscription <ci-subscription> --resource-group $clusters[$name] --name $name `
    --query "{id:id, azureRbac:aadProfile.enableAzureRbac}" | ConvertFrom-Json
  Grant 'Azure Kubernetes Service Cluster User Role' $aks.id
  if ($aks.azureRbac) { Grant 'Azure Kubernetes Service RBAC Reader' $aks.id }
  else { Write-Host "$name uses Kubernetes RBAC: bind ClusterRole view to $val (see below)" }
}

# Find the workspaces and Grafana, then grant on their IDs.
az resource list --subscription <ci-subscription> --resource-type Microsoft.Monitor/accounts `
  --query "[].{id:id, query:properties.metrics.prometheusQueryEndpoint}" -o table
az resource list --subscription <ci-subscription> --resource-type Microsoft.Dashboard/grafana `
  --query "[].{id:id, endpoint:properties.endpoint}" -o table
# For each of the two workspace IDs:
Grant 'Monitoring Data Reader' '<workspace-id>'; Grant 'Monitoring Reader' '<workspace-id>'
Grant 'Grafana Viewer' '<grafana-id>'
```

**Kubernetes RBAC.** AKS RBAC Reader and the `view` ClusterRole don't cover everything the skills read: Helm release history (stored as Secrets in `default`), port-forwarding to the ama-metrics pods, and the `azmonitoring.coreos.com` custom resources. A cluster admin applies the manifest below on each of the four clusters (`kubectl apply -f <file>`). On a cluster that uses Kubernetes RBAC instead of Azure RBAC, also run `kubectl create clusterrolebinding release-train-view --clusterrole=view --user=<val-principal-id>`. AKS identifies a managed identity by its object ID, so that ID is the user name.

The Secrets rule lets the identity read every Secret in `default`. Accept that, or skip it; the skills then report Helm history as unverified.

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: {name: release-train-helm-history, namespace: default}
rules:
- {apiGroups: [""], resources: ["secrets"], verbs: ["get", "list"]}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata: {name: release-train-helm-history, namespace: default}
roleRef: {apiGroup: rbac.authorization.k8s.io, kind: Role, name: release-train-helm-history}
subjects:
- {apiGroup: rbac.authorization.k8s.io, kind: User, name: "<val-principal-id>"}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: {name: release-train-port-forward, namespace: kube-system}
rules:
- {apiGroups: [""], resources: ["pods/portforward"], verbs: ["get", "create"]}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata: {name: release-train-port-forward, namespace: kube-system}
roleRef: {apiGroup: rbac.authorization.k8s.io, kind: Role, name: release-train-port-forward}
subjects:
- {apiGroup: rbac.authorization.k8s.io, kind: User, name: "<val-principal-id>"}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata: {name: release-train-monitor-crs}
rules:
- {apiGroups: ["azmonitoring.coreos.com"], resources: ["podmonitors", "servicemonitors"], verbs: ["get", "list"]}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata: {name: release-train-monitor-crs}
roleRef: {apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: release-train-monitor-crs}
subjects:
- {apiGroup: rbac.authorization.k8s.io, kind: User, name: "<val-principal-id>"}
```

**ADO read access for skills.** Skills read 440, 978 and 979 runs, timelines and logs with the validation identity's own token. Add the identity to the github-private organization (Organization settings > Users > **Add users**, search by its name). Stakeholder access is usually enough for read-only pipeline access; use Basic if reads return 401. Then grant it **View builds** and **View build pipeline** on 440, 978 and 979, or add it to the project's Readers group.

### 5.5 Build service identity permissions

The tick and control stages call ADO with the job access token. Its identity depends on Project settings > Pipelines > Settings:
- **Limit job authorization scope to current project for non-release pipelines** on: `azure Build Service (github-private)`.
- Off: `Project Collection Build Service (github-private)`.

For each definition, set the permissions below to **Allow**: Pipelines > the pipeline > ... > **Manage security** > select the identity (add it if missing).

| Definition | Queue builds | Stop builds | View builds | View build pipeline | Edit queue build configuration |
|---|---|---|---|---|---|
| 978 Release | Allow | Allow | Allow | Allow | Allow |
| 979 Config tests | Allow | Allow | Allow | Allow | Allow |
| 1196 AKS extension rollout | Allow | Allow | Allow | Allow | Allow |
| 1205 Arc extension rollout | Allow | Allow | Allow | Allow | Allow |
| `<release-train-definition-id>` release train (queues its own `action=skill` runs) | Allow | Allow | Allow | Allow | Allow |
| 440 Azure.prometheus-collector | - | - | Allow | Allow | - |
| 1127 Nightly | - | - | Allow | Allow | - |

- **Edit queue build configuration** lets the identity pass free-text parameters when it queues, such as `overrideExtensionVersion` and `skillInputsB64`.
- Approval waits are read from run timelines, so the identity needs no access to the approval environments.

The skill stage installs Copilot CLI from the npm feed `github-private` (`https://pkgs.dev.azure.com/github-private/_packaging/github-private/npm/registry/`), using the same job identity. In that feed's settings > **Permissions**, give the identity **Feed and Upstream Reader (Collaborator)**. Feed Reader is enough only if the pinned Copilot CLI version is already saved in the feed.

### 5.6 Pipeline permissions

Authorize `prometheus-collector-release-train`, and only it, on every protected resource it uses. Otherwise the first run waits with "This pipeline needs permission to access a resource"; select **View** > **Permit** once.

| Resource | Where |
|---|---|
| Environment `release-train` | Environments > `release-train` > Security (5.2) |
| Variable groups `release-train`, `release-train-settings` | Library > group > Pipeline permissions (5.3) |
| Service connections `prometheus-release-train`, `prometheus-release-train-validation` | Service connections > connection > Security (5.4) |
| Agent pool `Azure-Pipelines-CI-Test-EO` | Project settings > Agent pools > pool > Security, if the pool isn't open to all pipelines |
| Repository `1ESPipelineTemplates/1ESPipelineTemplates` | Prompted on the first run |

### 5.7 OneBranch queue fallback

1196 and 1205 are OneBranch pipelines and may refuse runs queued by a service identity. If a queue call is refused, the conductor emails the alias the prefilled queue parameters: branch, pinned 440 run and template parameters. A person queues the run by hand. The conductor adopts it, because the run is pinned to the cycle's candidate, and handles its approvals as usual. No setup is needed beyond 5.5.

## 6. GitHub labels and control issue

```powershell
$repo = 'Azure/prometheus-collector'
gh label create release-train --repo $repo --color 1D76DB --description "Release-train tracking and control issues" --force
gh label create release-gating --repo $repo --color D93F0B --description "Must be merged, closed or waived before the release-train cutoff" --force
gh label create release-train-stopped --repo $repo --color B60205 --description "Stops the release train while present; remove it to resume" --force
```

| Label | Color | Meaning |
|---|---|---|
| `release-train` | `#1D76DB` | Marks the control issue and the per-cycle tracking issues |
| `release-gating` | `#D93F0B` | A PR that must be merged, closed or waived (label removed) before the cutoff |
| `release-train-stopped` | `#B60205` | The train is stopped while it's present; removing it resumes the train |

The conductor creates any missing label, with the same color and description, when it creates the control issue. Running these commands first only makes the labels exist before go-live, so maintainers can find them.

**Control issue.** The conductor creates the open issue **Release train control**, labelled `release-train`, on its first live tick if it's missing.
- Pin it after it appears: `gh issue pin <number> --repo Azure/prometheus-collector`. A repository can pin at most three issues.
- The conductor rewrites the issue body on every tick. Its state is kept in a hidden `<!-- release-train-state ... -->` comment in the body. Never edit the body.
- Stop and resume the whole train here with `/release stop` and `/release resume` comments, or with the `release-train-stopped` label. The cycle commands (`restart`, `retry`, `skip`, `override-validation`, `retarget`) go on that cycle's tracking issue. Only commenters with write access or above are honored. See [Automated release train](../../../internal/docs/BUILDANDRELEASE.md#automated-release-train) for each command.

## 7. Pre-go-live checklist

The first prep tick is **Tue Jan 5, 2027 06:00 PT** (14:00 UTC), for the canary target Tue Jan 12. Before then, no cycle is open, so ticks don't queue releases or open release PRs.

- [ ] **Infrastructure.** Sections 2 to 6 are done, and `RELEASE_TRAIN_ENABLED` is `false`.
- [ ] **Config.**
  - `safefly.serviceId`, `safefly.changeTypeId` and `ado.releaseTrainPipelineId` are filled in `tools/release-train/config.json`.
  - The config check prints `config OK` and no warnings:
    ```powershell
    python tools/release-train/conductor.py validate-config
    ```
- [ ] **Local dry run.** `--dry-run` reads GitHub and ADO and prints what it would do, but writes nothing: no PRs, comments, queued runs or email.
  - `GITHUB_TOKEN` replaces the App token. Your `az login` session supplies the ADO token and needs read access to the builds.
  - `--now` simulates the first prep tick.
  ```powershell
  az login
  $env:GITHUB_TOKEN = gh auth token
  python tools/release-train/conductor.py tick --dry-run
  python tools/release-train/conductor.py tick --dry-run --now 2027-01-05T14:05:00+00:00
  Remove-Item Env:GITHUB_TOKEN
  ```
- [ ] **Relay.** The tests in 2.6 return 202 and 400, and the email arrives from the shared mailbox.
- [ ] **Pipeline dry run.** Queue the pipeline by hand with `action=run` and `dryRun=true`, once without and once with `simulateNow=2027-01-05T14:05:00+00:00`.
  - Permit the resources on the first run (5.6).
  - The log shows an installation token minted through Key Vault, the secrets resolved, and no 401 or 403.
- [ ] **Skill runs.** Queue `action=skill` once with `skillName` `validate-release-ready-image-cidev` and once with `validate-release-ready-image-ciprod`. Set `skillInputsB64` to inputs from the last release; the inputs tables are in `.github/skills/validate-release-ready-image-ci-dev/SKILL.md` and `.github/skills/validate-release-ready-image-ci-prod/SKILL.md`. For example, part of the ci-prod inputs:
  ```powershell
  [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes('{"candidateTag":"<tag>","releaseRunId":<978-run-id>}'))
  ```
  Each run publishes `skill-output` with a `verdict.json`, and its log has no `Forbidden`, 401 or 403 from kubectl, helm, Azure Monitor, Grafana or ADO.
- [ ] **Queue payloads.** Validate the payloads the conductor sends with the ADO preview API, which compiles the run without queueing it.
  - 1196 and 1205 take `releaseTrain`, `rolloutType` and `overrideExtensionVersion`. 978 and 979 take no template parameters.
  - A response with `finalYaml` means the parameters and the pinned 440 run are accepted.
  ```powershell
  $run440 = az pipelines runs list --pipeline-ids 440 --branch refs/heads/main --result succeeded --top 1 --query "[0].id" -o tsv
  @{ previewRun = $true
     resources = @{ repositories = @{ self = @{ refName = 'refs/heads/main' } }
                    pipelines = @{ '_Azureprometheus-collector' = @{ runId = [int]$run440 } } }
     templateParameters = @{ releaseTrain = 'stable'; rolloutType = 'normal'; overrideExtensionVersion = 'auto' }
  } | ConvertTo-Json -Depth 6 | Set-Content preview-1196.json
  az rest --method post --resource 499b84ac-1321-427f-aa17-267ca6975798 `
    --url "https://dev.azure.com/github-private/azure/_apis/pipelines/1196/runs?api-version=7.1" `
    --body '@preview-1196.json' --query "length(finalYaml)"
  Remove-Item preview-1196.json
  ```
- [ ] **Shadow week**, the week before the first prep.
  1. Add `<test-address>` to the relay allow-list (2.7).
  2. Set `RT_EMAIL_OVERRIDE=<test-address>` and `RELEASE_TRAIN_ENABLED=true`.
  3. Check that ticks run every 15 minutes without overlap and that the control issue appears; pin it.
  4. Check stop and resume both ways: `/release stop test` and `/release resume`, and pipeline runs with `action=stop` and `action=resume`. Email reaches only `<test-address>`.
  5. If the team releases by hand that week, the train pauses itself, as designed. Resume it afterwards.
- [ ] **Go-live**, before Tue Jan 5, 2027 06:00 PT.
  1. Delete `RT_EMAIL_OVERRIDE`.
  2. Redeploy the relay without `<test-address>` (`deployConnection=false`).
  3. Keep `RELEASE_TRAIN_ENABLED=true`.
  4. Check that the control issue shows the train neither stopped nor paused.
  5. Tell the team that release email now comes from the train.

## 8. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Relay returns 400 with `"status":"rejected"` | A recipient isn't allow-listed (often `RT_EMAIL_OVERRIDE`), the subject prefix changed, or the body exceeds `maxBodyChars`. `errors` says which. | Fix the variable or config, or redeploy with the new allow-list (2.7). |
| Relay returns 400 and no run appears | The request doesn't match the trigger schema, for example a missing field or `importance` not exactly `Low`, `Normal` or `High`. | See Logic App > Overview > **Trigger history**. |
| Relay returns 401 | The access key was regenerated but `rt-logicapp-url` wasn't refreshed, or the URL is truncated. | Redeploy with `keyVaultName=<kv> deployConnection=false`, or use 2.9. |
| Relay returns 403 | The caller IP isn't in `allowedCallerIpRanges`. | Widen or clear the ranges; ADO hosted agents have changing IPs. |
| Relay returns 502 with an authorization or `Unauthorized` error | The Office 365 connection expired or was revoked: password reset, account disabled, sign-in revoked. The connection status isn't `Connected`. | Authorize again (2.5). |
| Relay returns 502 with `ErrorSendAsDenied` | `<authorizing-account>` lost Send As on the shared mailbox. | Grant Send As again, or authorize with another account that has it. |
| Relay times out or returns 504 | Office 365 is slow. The conductor waits 60 seconds and doesn't retry. | The email isn't marked as sent, so a later tick sends it again. If Office 365 delivered it late, it can arrive twice. |
| `az keyvault key sign` returns 403 (missing `keys/sign/action`) | `prometheus-release-train` lacks Key Vault Crypto User on the key. | Assign it (5.4). New role assignments can take about 10 minutes to apply. |
| Key Vault says `sign` isn't allowed on the key | The key was imported without the `sign` operation. | Import it again with `--ops sign verify` (3.3); this creates a new version. |
| Key Vault returns `ForbiddenByFirewall` or the connection fails | The vault firewall blocks the agent pool. | Allow the pool's network, or use a vault reachable from `Azure-Pipelines-CI-Test-EO`. |
| GitHub returns 401 when minting the installation token | `RT_GITHUB_APP_KEY_ID` points to a key that isn't this App's, or `RT_GITHUB_APP_ID` is wrong. | Check both (4.3). |
| GitHub returns 404 when minting the installation token | Wrong `RT_GITHUB_APP_INSTALLATION_ID`, or the App isn't installed on the repository. | Look it up again (4.3). |
| GitHub returns 403 "Resource not accessible by integration" | A permission is missing, or the `Azure` org owner hasn't approved the new permissions. | Section 4.1; check the installation's `permissions` (4.3). |
| Run fails at the start with Key Vault secrets that can't be read | The variable group's service connection lacks Key Vault Secrets User, a secret is disabled, or the vault firewall blocks the agent. | 3.5, 5.3 |
| Run waits for "permission to access a resource" | The pipeline isn't authorized for a resource. | **View** > **Permit** (5.6). |
| Many ticks show as canceled | Expected: `runLatest` cancels older waiting ticks while one runs. | Investigate only if single ticks often run longer than 15 minutes. |
| ADO returns 401 or 403 when queueing or canceling | The job identity lacks Queue builds, Stop builds or Edit queue build configuration, or you set permissions on the other build service identity. | 5.5 |
| ADO returns 400 when queueing ("Unexpected parameter", value not allowed) | The target pipeline's parameters changed. | Update `ado.rolloutParameters` in `config.json`; check with the preview call (section 7). |
| 1196 or 1205 queue refused | OneBranch refuses service identity queues. | Expected fallback (5.7): queue the run from the email; the train adopts it. |
| SafeFly draft skipped, fallback email sent | `safefly.serviceId` or `changeTypeId` is empty, or SafeFly rejects the identity's token. | Fill the config; ask the SafeFly team to authorize the identity (5.4). |
| msazure feed returns 401 or 203 (sign-in page) | The identity isn't in the msazure organization or lacks Feed Reader on `Official`. | 5.4 |
| Skill log: `forbidden` for secrets, `pods/portforward`, `podmonitors` or `servicemonitors` | Kubernetes RBAC from 5.4 is missing on that cluster. | Apply the manifest (5.4). |
| Skill log: AMW query or Grafana returns 403 | A Monitoring Data Reader, Monitoring Reader or Grafana Viewer assignment is missing. | 5.4 |
| Skill log: ADO returns 401 or 203 | The validation identity isn't a github-private user, or lacks View builds. | 5.4, ADO read access |
| Skill log: `AADSTS700024` | The Azure token expired during a long run. | Keep `keepAzSessionActive: true` and workload identity federation on the validation connection. |
| Skill: Copilot CLI authentication fails | `rt-copilot-token` expired or is a classic token, or the bot account lost its Copilot seat. | Rotate the token (3.4). |
| Skill: `npm install` of Copilot CLI returns 401 or 403 | The job identity lacks permission on the `github-private` npm feed. | 5.5 |
| A request to an external host fails from the agent | 1ES network isolation. Tick and control stages need `api.github.com`, `*.logic.azure.com`, `*.vault.azure.net`, `safeflyv2.live.azure.com`, `packages.microsoft.com`, `msazure.pkgs.visualstudio.com` and `mcr.microsoft.com`. The skill stage also needs:<br>• the Copilot API: `*.githubcopilot.com` and the bot account's plan subdomain, for example `*.business.githubcopilot.com` ([Copilot allowlist reference](https://docs.github.com/en/copilot/reference/copilot-allowlist-reference))<br>• the npm feed (`pkgs.dev.azure.com`)<br>• `dl.k8s.io`, plus `github.com` and its release-download host for kubelogin (`az aks install-cli`)<br>• `get.helm.sh`<br>• the Azure endpoints of the CI resources<br>`upgrade-me-mdsd` also reads release notes and CVE data from the hosts its SKILL.md names (NVD, openssl-library.org, curl.se, zlib.net and others); without them it reports UNVERIFIED. | Ask the pool owners for an exception. |

**Logic App run history.** Portal: Logic App > Overview > **Runs history**. Select a run to see each action's inputs and outputs, including the `Send_email` error. In `bash`:

```bash
az rest --method get \
  --url "/subscriptions/<subscription>/resourceGroups/<rg>/providers/Microsoft.Logic/workflows/prometheus-release-train-email/runs" \
  --url-parameters api-version=2019-05-01 '$top=10' \
  --query "value[].{start:properties.startTime, status:properties.status, error:properties.error.code}" -o table
```

With `logAnalyticsWorkspaceId` set, failed runs can be queried in Log Analytics:

```kusto
AzureDiagnostics
| where ResourceProvider == "MICROSOFT.LOGIC" and Category == "WorkflowRuntime"
| where OperationName has "workflowRunCompleted" and status_s == "Failed"
| project TimeGenerated, resource_workflowName_s, resource_runId_s, error_code_s
| order by TimeGenerated desc
```
