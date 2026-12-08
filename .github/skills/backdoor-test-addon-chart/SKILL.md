---
name: backdoor-test-addon-chart
description: Backdoor-deploy a prometheus-collector build to an AKS cluster with the addon Helm chart (no AKS-RP release), verify it, and optionally compare high-scale scraping, data completeness, and resource usage against a baseline image. Use when "backdoor test", "backdoor deploy the addon chart", "test a PR image on AKS", "helm install ama-metrics", "scale test prometheus-collector", "check for data drop or perf regression", or "validate a MetricsExtension, mdsd, or MonAgent upgrade on a cluster".
allowed-tools:
  - run_in_terminal
  - read_file
  - edit_file
  - create_file
---

# Backdoor test with the addon chart

A backdoor deployment installs `otelcollector/deploy/addon-chart/azure-monitor-metrics-addon` with Helm on an AKS
cluster after the managed addon is disabled, so the cluster runs a cidev image before AKS-RP ships it. The steps follow
`otelcollector/deploy/addon-chart/Readme.md`; the scripts in this skill automate the parts that are easy to get wrong.

Run `kubectl`, `helm`, read-only `az` commands, and the scripts below against the test cluster without asking.
**Ask the user before you create or delete a resource group, cluster, node pool, or Azure Monitor workspace.**

## Scripts

All paths are relative to the repository root. The skill scripts need PowerShell 7.

| Script | Purpose |
|--------|---------|
| `otelcollector/deploy/addon-chart/azure-monitor-metrics-addon/local_testing_aks.ps1` | Generates `Chart.yaml` and `values.yaml` from the templates |
| `.github/skills/backdoor-test-addon-chart/scripts/recreate-dcr.ps1` | Recreates the DCE, DCR, and DCR association that disabling the addon deletes |
| `.github/skills/backdoor-test-addon-chart/scripts/probe.yaml` | A `probe` pod that `measure-window.ps1` reads the collectors' health endpoints from |
| `.github/skills/backdoor-test-addon-chart/scripts/perf-load.yaml`, `perf-load-windows.yaml` | Scrape load: reference apps and scrape configmaps |
| `.github/skills/backdoor-test-addon-chart/scripts/measure-window.ps1` | Measures one phase (a time window) and writes CSV and JSON files |
| `.github/skills/backdoor-test-addon-chart/scripts/query-amw-window.ps1` | Queries the Azure Monitor workspace for one window; `measure-window.ps1` calls it |
| `.github/skills/backdoor-test-addon-chart/scripts/compare-phases.ps1` | Writes a Markdown report that compares two phases |

## Inputs

- **Candidate image tag**, and a **baseline image tag** if you compare (usually the latest `main` build).
- Subscription, region, and an existing cluster and workspace, or approval to create them.
- Whether Windows needs coverage (needs a Windows node pool).

## Phase 0 — Find the images

The pipeline tags images `<VERSION>-<branch>-<MM-dd-yyyy>-<commit>`: the branch has `/`, `.`, and `_` replaced by `-`,
the date is Pacific time, and the commit is 8 characters. **PR builds use the merge commit that Azure Pipelines builds
(`refs/pull/<n>/merge`), not the PR head commit.** List the tags for a branch:

```powershell
$repo = 'azuremonitor/containerinsights/cidev/prometheus-collector/images'
(Invoke-RestMethod "https://mcr.microsoft.com/v2/$repo/tags/list").tags | Where-Object { $_ -like '*<branch-with-dashes>*' }
```

The chart needs `<tag>`, `<tag>-win`, `<tag>-cfg`, and `<tag>-targetallocator`. The scale test also needs
`<tag>-ref-app-golang` and `<tag>-win-ref-app-golang` from any build. `-win` is a manifest list that is published
after both the LTSC 2019 and LTSC 2022 image jobs finish, so it appears last.

## Phase 1 — Cluster and workspace (skip if you have them)

```powershell
$sub = '<subscription-id>'; $rg = '<resource-group>'; $loc = 'eastus2'; $cluster = '<cluster>'; $kc = "$env:TEMP\<cluster>.kubeconfig"
az group create --subscription $sub -n $rg -l $loc
$amwId = az monitor account create --subscription $sub -g $rg -n '<workspace>' -l $loc --query id -o tsv
az aks create --subscription $sub -g $rg -n $cluster -l $loc --node-count 3 --node-vm-size Standard_D8s_v5 --os-sku AzureLinux `
  --network-plugin azure --network-plugin-mode overlay --enable-managed-identity --enable-aad --enable-azure-rbac `
  --no-ssh-key --windows-admin-username azureuser --windows-admin-password '<password>' `
  --enable-azure-monitor-metrics --azure-monitor-workspace-resource-id $amwId
az aks nodepool add --subscription $sub -g $rg --cluster-name $cluster -n win22 --os-type Windows --os-sku Windows2022 `
  --node-count 1 --node-vm-size Standard_D4s_v5
az aks get-credentials --subscription $sub -g $rg -n $cluster --admin --file $kc
$clusterId = az aks show --subscription $sub -g $rg -n $cluster --query id -o tsv
```

- Some tenants require Microsoft Entra ID integration, so keep `--enable-aad --enable-azure-rbac`. The `--admin`
  credentials work while local accounts are enabled.
- Three `Standard_D8s_v5` nodes handle the scale load below. Skip the Windows pool if you don't need Windows coverage.
- `--enable-azure-monitor-metrics` creates the `aad-msi-auth-token` secret that the backdoor deployment needs.

## Phase 2 — Record values, disable the addon, and recreate the DCR

```powershell
$tokenAdapterTag = (kubectl --kubeconfig $kc get ds ama-metrics-node -n kube-system `
  -o jsonpath="{.spec.template.spec.containers[?(@.name=='addon-token-adapter')].image}").Split(':')[-1]
$k8sVersion = az aks show --subscription $sub -g $rg -n $cluster --query currentKubernetesVersion -o tsv
az aks update --subscription $sub -g $rg -n $cluster --disable-azure-monitor-metrics
kubectl --kubeconfig $kc get secret aad-msi-auth-token -n kube-system   # must still exist
./.github/skills/backdoor-test-addon-chart/scripts/recreate-dcr.ps1 -ClusterResourceId $clusterId -AzureMonitorWorkspaceId $amwId
```

Disabling the addon deletes the data collection endpoint, data collection rule, and DCR association. Without
`recreate-dcr.ps1`, the pods run but no metrics reach the workspace. Run it before you install the chart; running it
while the chart runs causes a gap of several minutes (see Gotchas).

## Phase 3 — Generate, render, and install the chart

Generate the files in a copy of the chart; the generated `Chart.yaml` and `values.yaml` are not git-ignored.

```powershell
$chart = Join-Path $env:TEMP 'ama-metrics-chart'
Remove-Item -Recurse -Force $chart -ErrorAction SilentlyContinue
Copy-Item -Recurse otelcollector/deploy/addon-chart/azure-monitor-metrics-addon $chart
& "$chart/local_testing_aks.ps1" -ImageTag '<tag>' -AKSRegion $loc -AKSResourceId $clusterId `
  -AddonTokenAdapterImageTag $tokenAdapterTag -KubernetesVersion $k8sVersion
helm template ama-metrics $chart --values "$chart/values.yaml" > "$chart.rendered.yaml"
helm upgrade --install ama-metrics $chart --values "$chart/values.yaml" --kubeconfig $kc --wait --timeout 15m
```

- Use the chart from the same commit as the image, because a change can touch templates as well as code.
- **To compare two images, install both from the same chart copy and change only `-ImageTag`.** Otherwise, template
  changes between the commits (for example a kube-state-metrics bump on `main`) show up as differences.
- The Helm release lives in the kubeconfig's current namespace (usually `default`); the objects go to `kube-system`.

## Phase 4 — Verify the deployment

```powershell
kubectl --kubeconfig $kc get pods -n kube-system -o wide | Select-String 'ama-metrics'
kubectl --kubeconfig $kc get pods -n kube-system -o jsonpath="{range .items[*]}{.metadata.name}{'\t'}{range .spec.containers[*]}{.image}{' '}{end}{'\n'}{end}" |
  Select-String 'ama-metrics'
$scripts = './.github/skills/backdoor-test-addon-chart/scripts'
$out = Join-Path $env:TEMP 'backdoor-test'
kubectl --kubeconfig $kc apply -f "$scripts/probe.yaml"
& "$scripts/measure-window.ps1" -Phase verify -OutDir $out -AmwResourceId $amwId `
  -Kubeconfig $kc -WindowMinutes 5 -Jobs kubelet,cadvisor,kube-state-metrics,node -CompletenessMetrics up
```

Pass when:

- Every `ama-metrics*` pod is Running and Ready with no restarts, and the collector containers run the new tag.
- `verify/versions.csv` lists the MetricsExtension, mdsd, and MonAgent versions that the change should ship.
- `verify/me.csv` has `processed_count` equal to `sent_count` and zero drop counters.
- `verify/health.csv` has `otelcol_export_failures_total` 0 and `timeseries_sent_per_minute` close to
  `timeseries_received_per_minute`.
- `verify/amw.json` has every target up and every `up` series with all of its samples.
- `verify/logsummary.csv` and `verify/loghits.txt` show no new errors.

## Phase 5 — Scale and regression comparison (optional)

1. **Apply the load.** `perf-load.yaml` runs 4 reference-app pods with 80,000 series each, scraped every 30 seconds
   by the ReplicaSet. `perf-load-windows.yaml` runs 1 Windows pod with about 20,000 series, scraped by the Windows
   DaemonSet. Together the workspace sees about 354,000 active series and 700,000–840,000 events per minute. The default
   workspace limit is about 1,000,000 events per minute, so request an increase before you scale the load further. The
   load's configmaps replace any custom scrape configuration. The settings configmap below also sends the collectors'
   own health metrics to the workspace, which `query-amw-window.ps1` reports. Configmap changes restart the collector
   containers, so apply them before the warm-up.

   ```powershell
   $refAppTag = '<tag>'   # any build with -ref-app-golang and -win-ref-app-golang images
   (Get-Content otelcollector/configmaps/ama-metrics-settings-configmap.yaml -Raw).Replace(
     'prometheuscollectorhealth = false', 'prometheuscollectorhealth = true') | kubectl --kubeconfig $kc apply -f -
   (Get-Content "$scripts/perf-load.yaml" -Raw).Replace('${REF_APP_TAG}', $refAppTag) | kubectl --kubeconfig $kc apply -f -
   (Get-Content "$scripts/perf-load-windows.yaml" -Raw).Replace('${REF_APP_TAG}', $refAppTag) | kubectl --kubeconfig $kc apply -f -
   ```

2. **Measure the baseline.** Install the baseline tag (Phase 3), verify it (Phase 4), and wait 15 minutes. Then run:

   ```powershell
   & "$scripts/measure-window.ps1" -Phase baseline -OutDir $out -AmwResourceId $amwId -Kubeconfig $kc
   ```

   The window is 30 minutes from the next full minute. The script waits 5 minutes after the window before it queries
   the workspace. To learn the run-to-run noise on this cluster, measure a second window (`-Phase baseline2`) and
   compare it with the first.

3. **Measure the candidate.** When the baseline run prints `container logs:`, only the workspace query is left, so you
   can upgrade. Rerun `local_testing_aks.ps1` in the same chart copy with the candidate tag, run `helm upgrade`, verify,
   and check that each ReplicaSet replica scrapes the same share of the load as in the baseline (see Gotchas). Wait
   15 minutes, then run `measure-window.ps1 -Phase candidate`.

4. **Compare.**

   ```powershell
   & "$scripts/compare-phases.ps1" -BaselineDir "$out/baseline" -CandidateDir "$out/candidate" -OutFile "$out/report.md"
   ```

`measure-window.ps1` writes these files to `<OutDir>/<Phase>/`:

| File | Content |
|------|---------|
| `window.json` | Phase, window start and end, scrape jobs |
| `pods.csv` | Image, readiness, restarts, and last termination reason per container at the start and end |
| `top.csv` | `kubectl top` per container every 30 seconds |
| `proc.csv` | CPU seconds and RSS per process at the start and end of the window |
| `health.csv` | Collector health metrics from port 2234 at the start and end |
| `versions.csv` | Running MetricsExtension, mdsd, and MonAgent versions |
| `me.csv`, `melog/` | MetricsExtension debug log for the window: samples processed and sent, upload requests and payload bytes, drop counters, warnings, errors |
| `uploads.csv` | MetricsExtension upload requests, samples, and payload bytes per pod and minute |
| `logsummary.csv`, `loghits.txt` | Container log lines in the window and the lines that match error patterns |
| `amw.json`, `amwplat.csv` | Samples per series, target `up`, scrape statistics, and workspace platform metrics, with drops split by reason |
| `state.log` | Node and pod state during the window |

The report's checks:

- MetricsExtension drop counters (`EtwEventsDropped`, `EtwEventsLost`, `AggregatedMetricsDropped`) stay 0, with no
  queue-limit flags, and MetricsExtension sends every sample it processes.
- The workspace `EventsDropped` and `TimeSeriesSamplesDropped` metrics are 0 or have no points. The report lists the
  drop reasons; for `Duplicate` drops, see Gotchas.
- Every checked series has every expected sample (window length divided by scrape interval), and every target stays up.
- No container restarts during the window.
- Ingestion volume is within 5% of the baseline, which confirms both phases ran the same load.
- Each ReplicaSet pod's sample rate is within 10% of the matching baseline pod's (both sorted), so per-pod numbers
  are comparable.
- CPU and memory means are within 10% of the baseline. Before you call a `REVIEW` item a regression, compare it with
  the baseline-to-baseline noise.

## Phase 6 — Clean up

```powershell
kubectl --kubeconfig $kc delete namespace perf-test
kubectl --kubeconfig $kc delete configmap ama-metrics-settings-configmap ama-metrics-prometheus-config ama-metrics-prometheus-config-node-windows -n kube-system
helm uninstall ama-metrics --kubeconfig $kc
Remove-Item -Recurse -Force $chart, "$chart.rendered.yaml"
```

Then either re-enable the managed addon (`az aks update ... --enable-azure-monitor-metrics`) or, with the user's
approval, delete the resource group.

## Gotchas

- The pipeline truncates long tags before it adds suffixes: to 105 characters before `-win`, 112 before
  `-targetallocator`, and 124 before `-cfg`. The chart template appends the suffixes to the full tag, so for long branch
  names set `ImageTagWin`, `ImageTagTargetAllocator`, and `ImageTagCfgReader` in `values.yaml` by hand.
- `measure-window.ps1` reads Linux process data through an ephemeral debug container (`procsnap*`) that targets the
  `prometheus-collector` container. Ephemeral containers can't be removed; they stay until the pod is replaced.
- The target allocator assigns scrape targets to the ReplicaSet pods by consistent hashing of the pod names, so after
  a rollout one replica can scrape 3 of the 4 reference apps while the baseline had 2 and 2. Before you start the
  candidate window, read `timeseries_received_per_minute` from each replica
  (`kubectl exec -n perf-test probe -- wget -qO- http://<pod-ip>:2234/metrics`). If the split differs from the
  baseline, run `kubectl rollout restart deployment/ama-metrics -n kube-system` to get new pod names, and check again.
- In the first minutes after it starts, the Windows MetricsExtension can drop a few samples whose value is NaN or
  infinite. Its log then says `Raw metrics data were dropped because the metric value is not finite`, and the
  heartbeat shows `EtwEventsDropped` above 0 for one interval. Images from `main` do the same, so start the window after
  the warm-up.
- `mdsd -V` prints the version to stderr.
- The MetricsExtension version comes from the `Metric Extension is started. Version` line of its debug log. If the log
  has rotated, the version is blank; check the image instead.
- The Windows collector container is not a HostProcess container, so `Get-Process` lists only the container's
  processes, including Windows system processes, which the report leaves out.
- Workspace PromQL queries need exactly one metric name per selector. Wait about 5 minutes after a window ends before
  you query it.
- The workspace's per-minute `EventsPerMinuteIngested` can swing by 30% or more from minute to minute under a steady
  load, and its peaks can be higher than anything MetricsExtension uploaded in a minute. To compare burstiness between
  phases, use the report's "samples uploaded per minute" row, which comes from MetricsExtension's own upload log lines.
- About 10 `TimeSeriesSamplesDropped` per minute with reason `Duplicate`, starting right after a rollout, come from the
  `prometheus_collector_health` job that Phase 5 turns on (it's off by default), not from the load. Each DaemonSet pod
  and one ReplicaSet pod scrape their own `127.0.0.1:2234`, and the job's `up` and `scrape_*` series have no pod label,
  so they all write the same 5 series. The workspace stores whole-second timestamps, so when two pods' scrape offsets
  fall into the same second, one pod's samples are dropped as duplicates. The offsets depend on the pod names, so
  `main` images do the same. `count_over_time(up{job="prometheus_collector_health"}[10m])` is 20 times the number of
  pods that scrape the job, and 20 lower for each collision. Restart the ReplicaSet to get new offsets, and check
  again before the window.
- If you run `recreate-dcr.ps1` while the chart runs, the new DCE and DCR get new ingestion endpoints and IDs. Each
  collector container restarts by itself once mdsd (Linux) or MonAgent (Windows) fetches the new DCR and rewrites
  `TokenConfig.json`; the termination message says `mdsd config changed` or `DCR/DCE updated`. Until then, the pod
  keeps publishing to the deleted DCE, which can fail. In a test, the containers restarted up to 7 minutes after the
  script, and one ReplicaSet pod's targets had a 7-minute gap. Wait until every `prometheus-collector` container has
  restarted once before you measure.
- Calls to the API server can time out now and then; the scripts retry them.
- The backdoor test doesn't cover the control plane (`-ccp`) image.
