# Build Instructions

## Build Changes Locally

1. From the [otelcollector/opentelemetry-collector-builder](../opentelemetry-collector-builder/) directory, run `make`. For Windows, run `.\makefile_windows.ps1`.
2. cd into the [otelcollector](../) directory and run:

    ```
    docker build -t <myregistry>/<myrepository>:<myimagetag> -f .\build\{linux|windows}\Dockerfile .
    ```

    Example :

    ```
    docker build -t containerinsightsprod.azurecr.io/public/azuremonitor/containerinsights/cidev/prometheus-collector/images:myprometheuscollector-1 .
    ```
3. Login in registry and run:
    ```
    docker push `<myregistry>/<myrepository>:<myimagetag>` (after successfully logging into registry/repository)
    ```

    Example : 
    ```
    docker push containerinsightsprod.azurecr.io/public/azuremonitor/containerinsights/cidev/prometheus-collector/images:myprometheuscollector-1
    ```

## Build Changes with Azure Pipelines

Edit the file [.pipelines/azure-pipeline-build.yml](../../.pipelines/azure-pipeline-build.yml) to add your branch to trigger a build when you push to it:

```
trigger:
  batch: true
  branches:
    include:
    - main
    - <add your branch here>
```

PRs to the `main` branch are setup to build images with a tag using the branch name, so you can remove the branch added above before making a PR.

The ADO build number is set to be the same as the image tag.

### Golang Version

The default Golang version for the [1ES hosted pools](https://eng.ms/docs/cloud-ai-platform/developer-services/one-engineering-system-1es/1es-docs) is used. To switch from using the default version, add the following task and specfiy the version such as:

```
- task: GoTool@0
  inputs:
    version: '1.18'
```

# Builds and Releases

## Azure Pipelines
Each commit to a PR for `main` or a merge into `main` generates a build with [Azure Pipelines](https://github-private.visualstudio.com/azure/_build?definitionId=440). 

The following are the formats for the image tags, helm chart versions, and git tags:
  - Linux image tag: `{helm chart semver}-{branch}-{date in pacific timezone}-{commit id}`
  - Windows image tag: `{helm chart semver}-{branch}-{date in pacific timezone}-{commit id}-win`
  - Chart version/image tag: `{helm chart semver}-{branch}-{date in pacific timezone}-{commit id}`
  - Git Tag: `v{helm chart semver}-{branch}-{date in pacific timezone}-{commit id}`
  
Each merge into `main` will push the image to the public mcr and deploy to the dev clusters. If the pods fail to deploy properly, then after fixing the issue on the cluster, you can go back to the build and click `Rerun failed jobs` to try to re-deploy without having to re-build and re-push the images.

## Automated release train

The release train cuts a release every two weeks without anyone driving it. Each cycle aims for an AKS extension canary on a Tuesday: the first is Tue Jan 12, 2027, then every 14 days. The [engine](../../tools/release-train/README.md) runs on the Azure SRE Agent `ci-prom-release-train`. One scheduled task runs a tick every 30 minutes; a second runs the release skills when a tick asks for them.

People still:
- review and approve PRs
- approve the ADO and EV2 approval gates
- approve SafeFly requests (SafeFly reviewers)
- submit the SafeFly draft when the train didn't
- upload the Windows ME/MA packages when the train asks

Every failure, and every wait for a person, is emailed to ci-prometheus-aks-addons@microsoft.com with the steps that unblock it. If the train itself stops running, a watchdog emails the same address.

The train runs the version bump PR, release 978, the release-notes PR, AKS rollout 1196 and Arc rollout 1205. It doesn't do the other steps in [Release Process](#release-process): `.trivyignore` cleanup, addon-token-adapter versions, AgentBaker, AKS-RP, the control plane and remote write.

Where to look:
- **Tracking issue** `Release train <cycle> (v<version>)`, labelled `release-train`: the cycle's checklist, current step, runs and PRs. Cycle commands go here.
- **Release train control** issue: stop and resume.
- **The run's thread in the agent**: details and validation evidence. Only the agent's users can read threads.
- [Agent setup and troubleshooting](../../tools/release-train/agent/README.md).
- [The email relay and the watchdog](../../tools/release-train/infra/README.md).

### Schedule

Times are Pacific unless marked UTC. `python3 tools/release-train/conductor.py calendar` prints the dates of the next cycles.

| When | What happens |
|---|---|
| Tue 06:00, a week before the canary | **Prep.** Opens the tracking issue, and opens an ME/mdsd/MA upgrade PR if newer packages exist. If the upgrade has new Windows packages, the train first asks for their upload, and opens the upgrade PR once they're in (see [Gating PRs](#gating-prs)). Labels gating PRs `release-gating`. Comments the cutoff time on the other open PRs. Emails a digest |
| Thu 13:00 | **Final reminder and freeze.** Comments on gating PRs that are still open. PRs opened later gate the next cycle, except CVE fixes and PRs a maintainer labels |
| Fri 13:00 | **Cutoff.** Once no gating PR is open, opens the version bump PR and asks for approval. PRs merged before the bump PR merges ship in this release; later merges go to the next release |
| Friday evening and the weekend | The bump commit's build deploys to the dev clusters. The train runs the config tests (979) and the dev validation skill |
| Mon 06:00 UTC (Sunday night) | **Release.** Queues 978 pinned to the candidate build, and pushes the release-notes branch. Asks for both 978 approvals: deploy to prod clusters, and `Push_Images`. Once MCR serves all four image tags, opens the release-notes PR and asks for its approval. That PR fills the `<TBD>` image tags and lists PRs that ship in this release but are missing from its notes |
| Mon to Tue | 24-hour soak on the prod CI cluster, then the prod validation skill |
| Tue, early afternoon (never before 06:00) | **Rollout.** Queues 1196 and drafts the SafeFly request, and submits it when `safefly.submit` is on in `config.json` (off until SafeFly confirms that the agent's identity can submit). The email asks you to approve the EV2 request, which starts the canary. A submitted request goes to SafeFly's reviewers; otherwise the email asks you to submit the draft |
| 5–9 days later | 1196's PROD stage finishes, and the sovereign-cloud stages ask for approval |
| After 1196 | Queues Arc rollout 1205 |

- The times are the earliest each step runs. A late step delays the steps after it, and the canary moves a day at a time.
- 978 and 1196 aren't queued on weekends or holidays. They wait for the next business day, 06:00 UTC. The train checks this again, at the current time, right before it queues either one.
- A cutoff on a holiday moves to the previous business day, and prep and the final reminder move with it.
- If nothing was merged since the last release, the cycle is skipped.
- If the previous cycle hasn't queued 978 by the cutoff, the bump PR waits for it.
- To ship on time, approve the bump PR on Friday afternoon, and the 978 deploy to prod clusters on Monday morning.

### Gating PRs

These PRs must be merged, closed or waived before the bump PR opens:
- otelcollector and target allocator upgrades
- MetricsExtension, mdsd and Windows Geneva MA upgrades
- CVE fixes: PRs that cite CVE or GHSA IDs, SRE Agent remediation PRs, and Dependabot security updates (a GHSA or CVE ID in the PR body, or a directory with no version-update entry in `.github/dependabot.yml`)
- all Dependabot PRs to `main`, except ones that only touch the modules `upgrade.sh` regenerates from upstream; the digest asks to close those
- any PR a maintainer labels `release-gating`

Draft PRs never gate. To waive a PR, remove its `release-gating` label; the train doesn't add it back. While a gating PR is open after the cutoff, the train emails daily.

The train merges its own PRs and the gating PRs that bots opened (Dependabot, and the azure-monitor-assistant app behind the otelcollector upgrade workflow and the SRE Agent's PRs), once a person with write access or above has approved the PR's current head commit, none has requested changes, and every check is green. An approval of an earlier commit doesn't count, so after Dependabot or the train pushes to a PR, someone approves it again. Reviews from people without write access don't count. Authors merge their own PRs.

Each PR's author and assignees get one comment per cycle with the cutoff time, on open non-draft PRs to `main`. Gating PRs get a final reminder on Thursday instead. Dependabot PRs have no human owner, so they're only listed in the emails.

**Windows ME/MA packages.** Windows images download the ME and MA packages from GitHub releases, and the train can't upload release files. For each new Windows package, the train creates a draft prerelease, `Prometheus-ME-Windows-<version>` or `Prometheus-MA-Windows-<version>`, and emails the steps: download the package from the msazure `Official` feed, upload it to the draft, and publish the release. The train checks the uploaded file's SHA-256 before it opens the upgrade PR. A package that isn't uploaded and verified within 48 hours of prep, or by the gating freeze if that comes first, moves to the next cycle, which reuses its draft release. The Linux bump, and the other Windows package if it's ready, go ahead.

### Approvals

The train emails each approval as soon as it starts waiting, at any hour, with a link. Then one combined reminder an hour lists every approval still waiting. Reminders go out Mon–Fri 07:00–19:00 PT, not on holidays.

| Pipeline | Approvals |
|---|---|
| 978 release | `Deploy_to_Prod_Clusters` (environment `Prometheus-Manual-Approval`) and `Push_Images` (EV2) |
| 1196 AKS rollout | `PROD_Managed_SDP`, which starts the canary; then FF, MC, USSec, USNat, Bleu and Delos |
| 1205 Arc rollout | PROD, then FF and MC |

- Reminders stop when the approval is granted, the run ends, the cycle is skipped, or the train is stopped.
- A rerun of a stage asks for a new approval, which gets a new email.
- The train drafts a SafeFly request for each 1196 run, and submits it when `safefly.submit` is on. SafeFly reviewers approve it; it doesn't gate the EV2 approval. If submission is off or fails, the rollout email asks you to submit the draft from its link. If drafting failed, the email says how to create the request with the `create-safefly-request` skill.

### Commands

Comment a command on one of the train's issues (the control issue or a tracking issue), at the start of a line. The train ignores commands on other issues, even ones labelled `release-train`. Only users with write access or above can use them, and the train replies to each. If the train can't handle a command yet, for example because it can't read your permission, it retries on later ticks. A pending `/release stop` blocks every automated change until it's handled; any other command is dropped with a reply after a day. Post each command as a new comment: once the train has read a comment posted more than a week after an older one, editing that older comment into a command neither runs it nor stops the train.

| Command | Where | What it does |
|---|---|---|
| `/release stop [--cancel-pending] <reason>` | Control issue or any open tracking issue | Stops the train. See [Stop and resume](#stop-and-resume) |
| `/release resume` | Control issue or any open tracking issue | Resumes it |
| `/release retry` | Tracking issue | Retries the current step: the ME/mdsd/MA upgrade, the bump skill, the candidate build, 979, a validation, 978 or a rollout |
| `/release skip` | Tracking issue | Ends the cycle and closes an unmerged bump PR. If GitHub won't close the PR, the cycle still ends and the reply asks you to close it. Runs already queued keep going; cancel them in ADO if needed. It also works while the train is stopped; the bump PR then stays open for you to close |
| `/release restart` | Tracking issue | Starts the cycle again from the cutoff, with the minor version after `otelcollector/VERSION` on `main`. Use it after an emergency release, or to release a skipped cycle. It releases even when nothing was merged after the last version bump: the new release notes section then has only the four image tags |
| `/release override-validation <reason>` | Tracking issue | Accepts a failed 979 run, or a NOT_READY or UNVERIFIED validation |
| `/release retarget <440 runId>` | Tracking issue | Until 978 is queued: releases another `main` build of this version that contains the bump commit. Its extra PRs are added to the release notes. Refused while a 978, 1196 or 1205 run queued by hand for the current candidate is in progress or has succeeded |

### Stop and resume

Stop the train at any time, for example to ship an emergency release. Either of these works:
- comment `/release stop <reason>` on the control issue or any open tracking issue
- add the `release-train-stopped` label to the control issue or any open tracking issue (the train ignores it on other issues, even ones labelled `release-train`)

A stop halts everything the train does, including approval emails and reminders. One email lists the runs in flight, their pending approvals and the open bot PRs, and says how to cancel an EV2 rollout.

A stop doesn't cancel runs, unless you add `--cancel-pending`. Then the train's 978, 1196 and 1205 runs that are only waiting for an approval are cancelled. Runs that are deploying aren't cancelled: each run is read again right before its cancel is sent, and a run that has started deploying, finished or can't be read by then is left alone.

For a hard stop, where nothing runs at all, comment `/release stop <reason>` first, then pause both scheduled tasks, `release-train-driver` and `release-train-worker`, in the agent portal. Stopping first makes the watchdog email once a day instead of every 6 hours.

A 978 run that the train didn't queue, such as a hotfix, stops the train by itself, even one queued before the train went live if it's still in progress, or one pinned to the candidate of a cycle that's already closed. Runs pinned to an open cycle's candidate are different: once the cycle reaches the step that would queue one (978 after dev validation, 1196 and 1205 after prod validation), the train follows it like its own. One queued before that step stops the train, and after `/release resume` the cycle follows it from that step, unless it was cancelled or failed by then. The train leaves a run alone if it had already failed or been cancelled when the train found it, or, for a held run, before its cycle followed it. If a stage of such a run is rerun, the train handles it again as above.

Resume with `/release resume`, or by removing the label. After a hard stop, resume both scheduled tasks, then comment `/release resume`.

On resume, the train checks for releases made while it was stopped:
- A cycle whose version, or a newer one, already shipped is closed as superseded, at any step; the next cycle runs on schedule. That includes a cycle whose rollout is already queued, unless the release ships a build of the same commit as the cycle's candidate. The train doesn't cancel a superseded cycle's runs: cancel the rollout runs its SUPERSEDED email lists, or they roll the cycle's candidate out after the release.
- Any other cycle continues where it stopped. A cycle at a newer version than the release ships its own candidate after it.
- If the train can't tell which version a run ships, it closes no cycle. If the run replaces one, comment `/release skip` on that cycle's tracking issue; this works while the train is stopped.

To skip a time gate once, ask the agent in a chat to run the runbook's live `tick --force-step <STEP>`; see the [engine README](../../tools/release-train/README.md#command-line).

### Emails

Subjects look like `[prometheus-collector release v7.7.0] FAILED: ...`. Each email says what happened and how to unblock it:

| Email | What to do |
|---|---|
| APPROVAL NEEDED: version bump PR, or release-notes PR | Review and approve; the train merges it once its checks are green |
| APPROVAL NEEDED: `<pipeline> <stage>`, or REMINDER | Approve the gate from the link. For `PROD_Managed_SDP`, the email links the SafeFly request; submit the draft only if the email says the train didn't |
| ACTION REQUIRED: gating PRs, or version bump blocked | Merge or close each listed PR, or remove its `release-gating` label |
| ACTION REQUIRED: version bump PR closed | Reopen it, `/release retry` for a new one, or `/release skip` |
| ACTION REQUIRED: `otelcollector/VERSION` changed under the bump PR | `/release restart` |
| ACTION REQUIRED: no build for the version bump commit | Queue build 440 on `main` for the commit, or `/release retarget <440 runId>` |
| ACTION REQUIRED: couldn't find the build of the version bump commit | More runs were queued on `main` since the merge than the train reads. `/release retarget <440 runId>` with the commit's run or a later main build, or queue build 440 on `main` for the commit |
| ACTION REQUIRED: validation NOT_READY or UNVERIFIED | Follow the steps in the email, then `/release retry`, `/release override-validation <reason>` or `/release retarget <440 runId>` |
| ACTION REQUIRED: release-notes PR closed, or can't fill the image tags | Fill the `<TBD>` image tags in `RELEASENOTES.md` by hand. The release isn't affected |
| ACTION REQUIRED: upload `<asset>` to draft release `<tag>` | Follow the email's steps. The train checks the file's SHA-256 and continues |
| ACTION REQUIRED: `<asset>` on release `<tag>` doesn't match the feed package | Delete that asset from the release, and upload the feed's file again |
| ACTION REQUIRED: Windows ME/MA bump moved to the next cycle | Nothing to do this cycle: the email lists the packages that moved, and the rest of the upgrade goes ahead. Upload them before the next cycle's prep to include them then |
| FAILED: ME/mdsd/MA upgrade step | `/release retry` before the cutoff, or run the `upgrade-me-mdsd` skill by hand |
| FAILED: version bump PR could not be prepared | `/release retry`, or open the bump PR by hand; the train continues once it merges |
| FAILED: candidate build | Rerun the build's failed stages, `/release retarget <440 runId>`, or `/release skip` |
| FAILED: a run or stage of 979, 978, 1196 or 1205 | Fix the cause and rerun the failed stage; the train follows the run. Or `/release retry` for a new run, or `/release skip`. For rollouts, look for an EV2 conflict with an earlier rollout, or a change freeze |
| AT RISK | A milestone was missed; the email gives the projected canary day. Unblock the waiting step |
| SKIPPED: no changes since the last release | Nothing to do. `/release restart` releases anyway, with release notes that list only the image tags |
| SUPERSEDED | Cancel the rollout runs the email lists, if any: they would roll this cycle's release candidate out after the release that superseded it. Otherwise nothing to do; the next cycle ships the changes |
| MISSED | Nothing to do; the next cycle ships the changes |
| STOPPED or RESUMED | Confirmation. STOPPED lists what's in flight |
| ERROR: conductor error | Open the agent thread linked in the email (only the agent's users can read it), and see [Troubleshooting](../../tools/release-train/agent/README.md#13-troubleshooting) |
| `[prometheus-collector release] WATCHDOG: no completed tick for <N>h`, or `heartbeat missing` | Check the scheduled tasks, the monthly AAU limit and the GitHub connection; see [Troubleshooting](../../tools/release-train/agent/README.md#13-troubleshooting). Expected once a day while the tasks are paused after a stop |
| An Azure Monitor alert for failed release-train Logic App runs | Open the workflow's run history; see the [infrastructure README](../../tools/release-train/infra/README.md). Often the Office 365 connection needs authorizing again |
| `[prometheus-collector release] TEST: email delivery` | Sent by `test-email`; nothing to do |

When a skill request expires, after 3 attempts or once its deadline passes, the step's normal failure email says so. `/release retry` makes a new request.

## Release Process

The [automated release train](#automated-release-train) runs the version bump, the 978 release, the release-notes PR and the AKS and Arc rollouts. The rest of this process is still manual, and all of it applies when you release by hand.

- **PR 1**: Bump the version in the VERSION file following semantic versioning.
    - Clean the `.trivyignore` file. Run the scan on the image using the Github Action and add back in the still existing vulnerabilities to the file.
    - Add the latest `addon-token-adapter-linux` and `addon-token-adapter-windows` versions in the values-template.yaml file by checking the version [here](https://msazure.visualstudio.com/CloudNativeCompute/_git/aks-rp?path=%2Fccp%2Fcharts%2Fkube-control-plane%2Ftemplates%2F_images.tpl&_a=contents&version=GBmaster).
    - If you know your PR with the last feature changes will be the last one before the release, you can do this then.
    - **Build 1**: The `values.yaml` and `Chart.yaml` templates for the HELM chart will automatically be replaced with the image tag and the HELM chart version during the CI/CD build.
- **Prod Image Release**: Create a new release in [ADO](https://github-private.visualstudio.com/azure/_build?definitionId=978).
    - Select `Run pipeline` -> `Resources` -> `Azure.prometheus-collector` -> choose the build with the semver you want to release 
    - This pushes the linux, windows, and chart builds to the prod ACR which is synchronized with the prod MCR.
    - It uses the `eastus2euap` region for Managed SDP.
    - Once pushed, you can manually start the `Deploy to prod clusters` stage to deploy the image to our prod clusters. You will need to click approve for that stage in the ADO pipeline view.
- **PR 2**:
  - Get the chart semver or container image tag from the commit used for **Build 1** and update the release notes with the changelog. Link to a similar PR [here](https://github.com/Azure/prometheus-collector/pull/298)
- **PR 3**:
  - After the images have been pushed to the Prod MCR, a PR is automatically created in the [Agent Baker](https://github.com/Azure/AgentBaker/pulls) repo with the title `chore(deps): update ama-metrics`. Approve this PR.
- **PR 4**: Update prometheus-addon image in AKS-RP.
  - Update the image tags in the folder [here](https://msazure.visualstudio.com/CloudNativeCompute/_git/aks-rp?path=/toolkit/versioning/manifests/addon/azure-monitor-metrics)
  - Generate the `_images.tpl` file as described [here](https://msazure.visualstudio.com/CloudNativeCompute/_git/aks-rp?path=/toolkit/versioning/README.md&version=GBmaster&line=51&lineEnd=52&lineStartColumn=1&lineEndColumn=1&lineStyle=plain&_a=contents)
  - Link to similar PR [here](https://msazure.visualstudio.com/DefaultCollection/CloudNativeCompute/_git/aks-rp/pullrequest/8675121)
    - To generate snapshots:
        - [Re-Render Test Snapshots](https://msazure.visualstudio.com/CloudNativeCompute/_git/aks-rp?path=/ccp/charts/tests/addon-adapter-charts&version=GBmaster&_a=contents&anchor=re-render-test-snapshots)
        - [Re-Render Addon Chart Snapshots](https://msazure.visualstudio.com/CloudNativeCompute/_git/aks-rp?path=/ccp/charts/tests/addon-charts/README.md&version=GBmaster&_a=contents)
    - If you create the PR, the pipeline checks will automatically update the snapshots for you.
- **Arc Release**:
  - Ask for our conformance tests to be run in the [Arc Conformance teams channel](https://teams.microsoft.com/l/channel/19%3arlnJ5tIxEMP-Hhe-pRPPp9C6iYQ1CwAelt4zTqyC_NI1%40thread.tacv2/General?groupId=a077ab34-99ea-490c-b204-358d31c24fbe&tenantId=72f988bf-86f1-41af-91ab-2d7cd011db47). Follow the instructions in the [Arc test README](../../otelcollector/test/arc-conformance/README.md#testing-on-the-arc-conformance-matrix).
  - Create an Arc release in [ADO](https://github-private.visualstudio.com/azure/_build?definitionId=1083) after there were no issues with the AKS release.
  - Follow the same steps as the **Image Release**  by selecting `Run pipeline` -> `Resources` -> `Azure.prometheus-collector` -> choose the build with the semver you want to release.
  - Get a SAW approval for the release.
  -  View the rollout in the [here](https://ra.ev2portal.azure.net/#/Prod/3170cdd2-19f0-4027-912b-1027311691a2/Microsoft.Azure.InfrastructureInsights.ContainerInsights.AzureMonitorMetrics.Extension) for our extension ServiceGroup. You must be connected to the VPN.
  - The version will be deployed to the canary regions. It will wait 24 hours and then require a "Manual Promotion to Prod" step. Anyone will need to go to the ev2 portal on their SAW and choose to "End Wait".
  - After this, the new version will be automatically deployed to each region batch every 24 hours.
- **Control Plane Step**
  - **PR 5** Toggle Monitoring clusters for Control Plane image. Link to similar PR [here](https://msazure.visualstudio.com/CloudNativeCompute/_git/aks-rp/pullrequest/11017213?_a=files)
  - Once the deployment complete, verify that the latest candidate image is running on the monitoring metrics clusters using the following dashboard [tile](https://dataexplorer.azure.com/dashboards/2ed37a93-2d75-494c-a072-e34fe60dcdd6?p-_startTime=24hours&p-_endTime=now&tile=3298383e-b7f7-409e-aa6f-8a32cf4ad7e4)
  - Verify data flow for CCP metrics, including for non-default components and metrics only enabled by the configmap in the following sub-steps, via the grafana dashboard using these [dashboards](https://mon-graf-metric-westus-f5hvdcaxc3hjdcdm.wus.grafana.azure.com/dashboards/f/cloud-native/azure-kubernetes-service-monitoring)
      - Verify settings configmap updates take effect for control plane, by applying [test config enabling all ccp targets](https://github.com/Azure/prometheus-collector/blob/main/otelcollector/test/test-cluster-yamls/configmaps/ama-metrics-settings-configmap.yaml)
      - Verify first minimalIngestionProfile scenario by applying [test config enabling all ccp targets, with MIP false, and empty keep list](https://github.com/Azure/prometheus-collector/blob/main/otelcollector/test/test-cluster-yamls/configmaps/controlplane/ama-metrics-settings-configmap-mipfalse-emptykeep.yaml). All the metrics from all targets should have been scraped.
      - Verify second minimalIngestionProfile scenario by applying [test config enabling all ccp targets, with MIP false, and keep list populated](https://github.com/Azure/prometheus-collector/blob/main/otelcollector/test/test-cluster-yamls/configmaps/controlplane/ama-metrics-settings-configmap-mipfalse-emptykeep.yaml). Only the metrics specified in the test config .yaml for each targets' keeplist should be scraped.
  - Post about the candidate image release for the AKS team to update in the [Managed Prometheus (Azure Monitor Metrics addon)](https://teams.microsoft.com/l/channel/19%3Ae9dd234c60824ac5b494dbe3ec7dcb6b%40thread.skype/Managed%20Prometheus%20(Azure%20Monitor%20Metrics%20addon)?groupId=e121dbfd-0ec1-40ea-8af5-26075f6a731b&tenantId=72f988bf-86f1-41af-91ab-2d7cd011db47) teams channel
- **🚀 Remote Write Deployment Steps**
  - **Skip if Not Releasing**  
    - If you’re not releasing a new remote write image, leave the default value as is and skip the following steps.  

  - **Get the Latest Image Tag**  
   - Retrieve the latest image tag from the most recent build in the [Remote Write Release Pipeline](https://msazure.visualstudio.com/InfrastructureInsights/_release?_a=releases&view=mine&definitionId=77).  

  - **Update Prometheus Collector Release**  
   - While creating the [Prometheus Collector Prod Release](https://github-private.visualstudio.com/azure/_release?_a=releases&view=mine&definitionId=79), update the release variables with the new candidate image tag.  

  - **Deploy Remote Write Image**  
   - Click **Deploy** in the `Deploy to Remote Write Clusters` step to release the new remote write image to the monitoring cluster.  

  - **Update Pipeline Variables**  
   - After a successful deployment, update the `RemoteWriteTag` variable in the release pipeline with the new remote write release tag.  
