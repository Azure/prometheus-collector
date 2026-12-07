# Build E2E pipeline

Pipeline 440 builds and pushes images, then scans the collector from that build
and runs the cluster scenarios in
[`otelcollector/test/scenarios`](../../otelcollector/test/scenarios/README.md).
The SRE branch stages are appended through `templates/azure-template-e2e-stages.yml`;
config-tests is not involved. The template's `scenarios` parameter lists the
stage IDs and must match the runnable rows in `matrix.json`.
For an isolated proxy or default check, queue with `proxyOnly: true` or
`defaultOnly: true` respectively and skip `VulnerabilityScan` and
`ScenarioApproval`. `defaultOnly` runs `default` and `acns`, because default's
settings variants are sharded onto the ACNS cluster (`excludeSettingsVariants` in
`matrix.json`). These do not satisfy full-matrix acceptance; the aggregate
still requires every runnable scenario. If both are true, proxy takes precedence.

## Layout

| Folder | Contents |
|---|---|
| `scan/` | Image resolution, Trivy/Qualys scans, and baseline comparisons. |
| `templates/` | Appended SRE stages and cluster scenario steps. |

## How it works

1. Pipeline 440 pushes the collector, target allocator and config-reader images.
   On SRE branches, the collector's HIGH/CRITICAL/MEDIUM, fixed-only Trivy scan
   emits vulnerability-only JSON, converts that retained result to table output,
   and keeps the full package inventory and DB snapshot for comparison. Secret
   matches are omitted from retained evidence. Other images keep the ordinary
   filtered scan. Retries publish separate artifacts; the scan job's
   output variable selects its artifact through a native pipeline-artifact input.
2. The SRE-only stages run after `Build` succeeds, using the same build ID and commit.
   Stage dependencies enforce Build success; no ADO API lookup or build receipt is
   needed. Cluster jobs and scanners use Build-stage image digests.
3. `scan_trivy.py` compares filtered build-image Trivy findings with the released
   baseline using the same scanner version and DB. Open and new findings are
   reported without failing the comparison; missing evidence and scanner errors
   block it, including a missing OS package scan result. Scenario stages depend
   on `Build` and the runner import, not this scan stage, so the findings do
   not prevent scenario execution.
   Findings in collector binaries owned by the separate OpenTelemetry Collector
   upgrade are reported as deferred. `scan_qualys.py` runs
   CoMET on the same build image and baseline and compares Qualys XML QIDs. Open and
   new QIDs are reported; a finding absent from a successful comparable scan is fixed.
   XML findings fill missing CoMET `result.json` entries without inventing CVE or
   severity enrichment; comparisons retain the XML result and package instances.
   Separate Windows CoMET jobs compare the WS2019 and WS2022 build
   images with the corresponding released images. Both Linux scanners run on
   the Linux/amd64 child only. By policy their findings also count for Linux/arm64;
   arm64 is not independently scanned and equivalence is unverified. This policy
   does not remove arm64 image or scenario runtime requirements. The Linux job
   requests the producer's amd64 Trivy artifact; the Windows jobs still use the
   producer's immutable Windows manifest and require both Windows comparisons.
   The Linux CoMET console threshold of 11 avoids an observed display crash;
   its effect on Linux report completeness has not been independently verified.
   Neither scanner proves full image clearance: ME and mdsd package inventory is not
   copied into the final image, and Qualys language coverage requires validation.
4. `run-scenario.py` deploys the resolved images to test clusters and runs the
   Ginkgo suites through TestKube. Before those stages, the pipeline mirrors the
   latest Ginkgo runner into its ACR and passes its resolved digest to TestKube.
   Long-running scenario tasks refresh their workload-identity session. Azure CLI
   commands use temporary profile snapshots, and refresh restores the selected subscription.
   A single Azure CLI command can still fail if it outlives its initial credentials.
   Private and AMPLS scenarios require pre-existing protected fixtures; private
   scenarios also require direct private API access.
   They do not open SSH ingress. The three private scenarios use matching
   `ama-e2e-private-<scenario>` VNet agent pools ([setup](private-pools.md)). After cancellation, cleanup
   waits for the runner and leaves private files on the agent if it does not
   stop. Stateless agents can discard those files when the job ends; the
   cluster hold must remain until the execution and fixture state are resolved.
   Network probe ServiceMonitors use per-run names; cleanup removes the legacy
   fixed-name test monitor and the monitor created by that execution.
   Published scenario artifacts contain sanitized JSON/XML only; raw YAML,
   rendered manifests, command history, logs, and credential files are excluded.
   Failed container-log assertions report the pod, container, timestamp and an
   allowlisted error category, not the rejected log line. Replica scrape-job and
   ACNS failures include bounded expected/actual diagnostics in the published reports.
   Query failures report an allowlisted error category, not the raw response.
   Raw TestKube responses stay in a private temporary directory. Qualys wrapper
   logs are private, temporary and not published. CoMET failures retain only
   allowlisted diagnostic categories, never raw scanner text. Trivy retains vulnerability results
   only, omitting raw secret matches and scan logs. These controls do not
   guarantee that every secret is absent.
5. `ScenarioApproval` depends on every scenario and scanner stage succeeding.
   The existing scenario runner selects each stage's published attempt and aggregates its artifacts, requiring
   each retained setting and health suite, fresh ingestion, retained resources,
   AMPLS and ME configuration proof where applicable, source/build identity,
   and scan-to-runtime collector digest agreement.
   Windows 2019 is built/scanned but has no retained node pool; its scan is
   bound to the immutable build manifest, not a fictitious runtime.
   Missing scanner evidence or reported coverage/cleanup gaps block review
   readiness; ordinary findings remain visible without becoming scanner errors.
   A skipped aggregate stage is not approval. No gate approves or merges a PR.

Comparison reports retain `candidate` and `baseline` keys. Existing cluster
installation modes and fixture resource names, including `candidate-addon`
and `candidate-*` resources, and the runner ACR repository path remain unchanged.

## Run locally

```powershell
python .pipelines\pr-e2e\scan\scan_trivy.py --producer-scan <downloaded-scan-artifact> --baseline-image <repo@sha256:...> --platform linux/amd64 --output <dir>
```

The offline checks also need the scenario requirements:

```powershell
python -m pip install -r otelcollector\test\scenarios\requirements.txt
python .pipelines\pr-e2e\test_pr_e2e.py
```

Local scan comparison uses an already downloaded artifact; it does not query ADO.
