# Contributing

This project welcomes contributions and suggestions. Most contributions require you to
agree to a Contributor License Agreement (CLA) declaring that you have the right to,
and actually do, grant us the rights to use your contribution. For details, visit
https://cla.microsoft.com.

When you submit a pull request, a CLA-bot will automatically determine whether you need
to provide a CLA and decorate the PR appropriately (e.g., label, comment). Simply follow the
instructions provided by the bot. You will only need to do this once across all repositories using our CLA.

This project has adopted the [Microsoft Open Source Code of Conduct](https://opensource.microsoft.com/codeofconduct/).
For more information see the [Code of Conduct FAQ](https://opensource.microsoft.com/codeofconduct/faq/)
or contact [opencode@microsoft.com](mailto:opencode@microsoft.com) with any additional questions or comments.

## Test Images

After creating a PR, the pipeline will build the images with the tag as the name of the build in the following format:
- Linux: `0.0.0-{branch}-{date}-{commit}`
- Windows: `0.0.0-{branch}-{date}-{commit}-win`
- Config Reader: `0.0.0-{branch}-{date}-{commit}-cfg`
- Target Allocator: `0.0.0-{branch}-{date}-{commit}-targetallocator`

These values can be substituted into the [values.yaml](./otelcollector/deploy/addon-chart/azure-monitor-metrics-addon/values-template.yaml) and deployed on your cluster. Follow the instructions to deploy through the backdoor [here](./otelcollector/deploy/addon-chart/Readme.md).

## Container vulnerability scans

The build pipeline runs standalone [CoMET](https://aka.ms/CoMET) against the final
signed Windows LTSC 2019 and LTSC 2022 collector images, and the Linux collector,
CCP, configuration reader, and target allocator images. The `CoMET_Linux_Matrix`
job discovers Linux platforms from the published multi-platform manifests rather
than maintaining a separate list of image/architecture combinations. Each child
image is scanned by digest and pulled for its explicit platform; scanning only a
multi-platform tag would otherwise select a single variant.

The `CoMET_Windows` and `CoMET_Linux` jobs authenticate using the job's Azure DevOps
OIDC token, obtained with `System.AccessToken`. They reuse the existing ACR
credentials to pull images; no additional service connection or certificate is
required. Windows scanning requires a Windows Docker daemon and Hyper-V. Linux
scanning runs the amd64 scanner and requires Docker's overlay2 storage driver for
full OS and language vulnerability coverage, including Ruby.

Download the `comet-<image>-<platform>` pipeline artifacts for the JSON/XML
vulnerability reports and `scan-metadata.json`, which records the target and
scanner image IDs/digests, requested platform, and scanner exit code. Reports and
metadata are published even when a scan fails. During the initial rollout,
vulnerability findings (CoMET exit code 1) generate a warning, not a build failure.
Authentication, Docker, scanner, unsupported-platform, and missing-report errors
fail the scan job and prevent the Deploy stage from running. The existing Trivy
scans remain unchanged.

This is additive standalone scanning, not a migration to the 1ES container paved
path. Extending 1ES templates does not automatically scan images built by scripted
Docker commands, and integrated CoMET currently supports Linux only.
