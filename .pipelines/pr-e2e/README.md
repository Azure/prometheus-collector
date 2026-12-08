# Build E2E pipeline

Pipeline 440 builds and pushes images, then scans the collector from that build
and runs the cluster scenarios in
[`otelcollector/test/scenarios`](../../otelcollector/test/scenarios/README.md).
The SRE branch stages are appended through `templates/azure-template-e2e-stages.yml`;
config-tests is not involved. The template's `scenarios` parameter lists the
stage IDs and must match the runnable rows in `matrix.json`.

## Layout

| Folder | Contents |
|---|---|
| `scan/` | Image resolution, Trivy/Qualys scans, and baseline comparisons. |
| `templates/` | Appended SRE stages and cluster scenario steps. |

## How it works

1. Pipeline 440 pushes the collector, target allocator and config-reader images.
   The SRE-only stages run after `Build` succeeds, using the same build ID, commit
   and Build-stage image digests.
2. `VulnerabilityScan` installs Trivy and, in one job, scans the build's
   Linux/amd64 collector child and the released baseline with a shared DB.
   `scan_trivy.py` compares their HIGH/CRITICAL/MEDIUM fixed-only findings;
   `scan_qualys.py` runs CoMET on the same pair and compares Qualys QIDs. Separate
   Windows CoMET jobs compare the WS2019 and WS2022 images with the released ones.
   Open and new findings are reported without failing the comparison; missing
   evidence and scanner errors block it. Scenario stages do not depend on this
   stage. By policy Linux/amd64 findings also count for Linux/arm64, which is not
   independently scanned. Neither scanner proves full image clearance.
3. `run-scenario.py` deploys the resolved images to test clusters and runs the
   Ginkgo suites through TestKube; see the
   [scenarios README](../../otelcollector/test/scenarios/README.md). The three
   private scenarios use `ama-e2e-private-<scenario>` VNet agent pools
   ([setup](private-pools.md)). Published scenario artifacts contain the
   harness's JSON/XML evidence only.
4. `ScenarioApproval` depends on every scenario and scanner stage succeeding and
   aggregates their published artifacts, including scan-to-runtime collector
   digest agreement. A skipped aggregate stage is not approval. No gate approves
   or merges a PR.

## Run locally

```powershell
python .pipelines\pr-e2e\scan\scan_trivy.py --candidate-manifest-digest <sha256:...> --baseline-image <repo@sha256:...> --platform linux/amd64 --output <dir>
```

The offline checks also need the scenario requirements:

```powershell
python -m pip install -r otelcollector\test\scenarios\requirements.txt
python -m pytest .pipelines\pr-e2e
```
