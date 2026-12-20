# Azure Monitor managed service for Prometheus remote write

## Release 12-08-2026
* Image - `mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-remote-write/images:prom-remotewrite-20261207.1`
* Change log -
  * Upgrade Go from 1.25.13 to 1.27.4.
  * Update golang.org/x/crypto from v0.55.0 to v0.59.0 and golang.org/x/net from v0.58.0 to v0.63.0.
  * Update golang.org/x/sys from v0.47.0 to v0.50.0 and golang.org/x/text from v0.41.0 to v0.44.0.
  * Fail container builds when vulnerability scanning finds fixable medium-, high-, or critical-severity vulnerabilities.
* Fixed CVEs:
    - [CVE-2026-94448](https://avd.aquasec.com/nvd/cve-2026-94448) - Incorrect context tracking between consecutive expressions in `html/template`.
    - [CVE-2026-97030](https://avd.aquasec.com/nvd/cve-2026-97030) - Incorrect handling of JavaScript regular expressions after `yield` in `html/template`.
    - [CVE-2026-78659](https://avd.aquasec.com/nvd/cve-2026-78659) - HTTP/2 server memory exhaustion through Trailer headers in `net/http` and `golang.org/x/net/http2`.
    - [CVE-2026-56857](https://avd.aquasec.com/nvd/cve-2026-56857) - `os.Root.Mkdir` and `os.Root.MkdirAll` can follow Windows junctions outside the root. Windows-only and not applicable to this Linux image.
    - [CVE-2026-56866](https://avd.aquasec.com/nvd/cve-2026-56866) - HTTP/1 client connection desynchronization after a rejected CONNECT request in `net/http`.
    - [CVE-2026-97031](https://avd.aquasec.com/nvd/cve-2026-97031) - Malformed ECH outer extension references are accepted in `crypto/tls`.
    - [CVE-2026-94440](https://avd.aquasec.com/nvd/cve-2026-94440) - MIME header parsing can bypass memory limits in `mime/multipart` and `net/textproto`.
    - [CVE-2026-78667](https://avd.aquasec.com/nvd/cve-2026-78667) - Missing size limits when parsing Range headers in `net/http`.
    - [CVE-2026-78660](https://avd.aquasec.com/nvd/cve-2026-78660) - HTTP/2 clients accept malformed framing-related headers in `net/http` and `golang.org/x/net/http2`.
    - [CVE-2026-78669](https://avd.aquasec.com/nvd/cve-2026-78669) - Repeated HTTP/2 initial-window changes can cause excessive CPU use in `net/http` and `golang.org/x/net/http2`.
    - [CVE-2026-78663](https://avd.aquasec.com/nvd/cve-2026-78663) - Incorrect HTTP/2 server flow-control refunds in `net/http` and `golang.org/x/net/http2`.
    - [CVE-2026-94439](https://avd.aquasec.com/nvd/cve-2026-94439) - HTTP/1 server connection desynchronization after a successful CONNECT response in `net/http`.
    - [CVE-2026-97032](https://avd.aquasec.com/nvd/cve-2026-97032) - HTTP/2 servers can crash because of an HPACK encoder race in `net/http` and `golang.org/x/net/http2`.
    - [CVE-2026-111943](https://avd.aquasec.com/nvd/cve-2026-111943) - Add distrust for compromised intermediate certificates in `crypto/x509`.
    - [CVE-2026-97054](https://avd.aquasec.com/nvd/cve-2026-97054) - HTTP/1 servers can crash because of a MaxBytesReader header race in `net/http`.
    - [CVE-2026-78661](https://avd.aquasec.com/nvd/cve-2026-78661) - Quadratic text-node coalescing in `golang.org/x/net/html`.
    - [CVE-2026-97045](https://avd.aquasec.com/nvd/cve-2026-97045) - Incorrect namespace handling when rendering raw text in `golang.org/x/net/html`.
    - [CVE-2026-78662](https://avd.aquasec.com/nvd/cve-2026-78662) - SSH undecided-channel deadlocks can cause denial of service in `golang.org/x/crypto/ssh`.
    - [CVE-2026-56855](https://avd.aquasec.com/nvd/cve-2026-56855) - SSH established-channel deadlocks can cause denial of service in `golang.org/x/crypto/ssh`.

## Release 08-25-2026
* Image - `mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-remote-write/images:prom-remotewrite-20260825.2`
* Change log -
  * Dependency bump only; no Go toolchain change (remains 1.25.13). Both x/ advisories below live in golang.org/x/* modules rather than the Go stdlib, so the earlier 1.25.10 -> 1.25.13 upgrade did not cover them.
  * golang.org/x/text v0.3.8 -> v0.41.0. The effective build version was pinned to v0.3.8 by a `replace` directive that overrode the `require` line, so the exposure was older than the manifest suggested.
  * golang.org/x/net v0.55.0 -> v0.58.0, golang.org/x/sys v0.15.0 -> v0.47.0, golang.org/x/crypto v0.52.0 -> v0.55.0 (crypto realigned to match the resolved module graph; no CVE of its own).
* Fixed CVEs:
    - [CVE-2026-56852](https://avd.aquasec.com/nvd/cve-2026-56852) - `golang.org/x/text` infinite loop on invalid input, leading to denial of service (fixed in x/text v0.39.0).
    - [CVE-2026-46600](https://avd.aquasec.com/nvd/cve-2026-46600) - `golang.org/x/net/dns/dnsmessage` panic when parsing an invalid SVCB or HTTPS resource record (fixed in x/net v0.56.0). The stdlib range for this CVE begins at Go 1.26.0, so the 1.25.13 toolchain was not affected.
    - [CVE-2026-39824](https://avd.aquasec.com/nvd/cve-2026-39824) - `golang.org/x/sys/windows` integer overflow in NewNTUnicodeString (fixed in x/sys v0.44.0). Windows-only and not reachable from this Linux image, cleared to keep dependency scans clean.

## Release 08-13-2026
* Image - `mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-remote-write/images:prom-remotewrite-20260813.1`
* Change log -
  * golang upgrade 1.25.10 -> 1.25.13 (4 Go stdlib CVE fixes)
  * Correction: CVE-2026-42504 was listed under the 07-29-2026 release, but that fix shipped in Go 1.25.11, not 1.25.10. It is genuinely fixed as of this release.
* Fixed CVEs:
    - [CVE-2026-42504](https://avd.aquasec.com/nvd/cve-2026-42504) - `mime` quadratic complexity in WordDecoder.DecodeHeader, leading to denial of service (fixed in Go 1.25.11).
    - [CVE-2026-42507](https://avd.aquasec.com/nvd/cve-2026-42507) - `net/textproto` arbitrary inputs are included in errors without any escaping (fixed in Go 1.25.11).
    - [CVE-2026-27145](https://avd.aquasec.com/nvd/cve-2026-27145) - `crypto/x509` inefficient candidate hostname parsing, leading to denial of service (fixed in Go 1.25.11).
    - [CVE-2026-39822](https://avd.aquasec.com/nvd/cve-2026-39822) - `os` Root escape via symlink plus trailing slash, breaking os.Root sandbox isolation (fixed in Go 1.25.12).

## Release 07-29-2026
* Image - `mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-remote-write/images:prom-remotewrite-20260729.1`
* Change log -
  * golang upgrade 1.25.9 -> 1.25.10 (7 Go stdlib/toolchain CVE fixes)
* Fixed CVEs:
    - [CVE-2026-42499](https://avd.aquasec.com/nvd/cve-2026-42499) — `net/mail` quadratic string concatenation in consumePhrase, leading to denial of service.
    - [CVE-2026-39836](https://avd.aquasec.com/nvd/cve-2026-39836) — `net` panic in Dial and LookupPort when handling a NUL byte on Windows.
    - [CVE-2026-39820](https://avd.aquasec.com/nvd/cve-2026-39820) — `net/mail` quadratic string concatenation in consumeComment, leading to denial of service.
    - [CVE-2026-33811](https://avd.aquasec.com/nvd/cve-2026-33811) — `net` crash when handling a long CNAME response.
    - [CVE-2026-42501](https://avd.aquasec.com/nvd/cve-2026-42501) — `cmd/go` a malicious module proxy can bypass the checksum database.
    - [CVE-2026-42504](https://avd.aquasec.com/nvd/cve-2026-42504) — `mime` quadratic complexity in WordDecoder.DecodeHeader, leading to denial of service.
    - [CVE-2026-33814](https://avd.aquasec.com/nvd/cve-2026-33814) — `net/http2` infinite loop when given a bad SETTINGS_MAX_FRAME_SIZE.

## Release 07-13-2026
* Image - `mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-remote-write/images:prom-remotewrite-20260713.1`
* Change log -
  * Bump `golang.org/x/crypto` from v0.45.0 to v0.52.0 to fix 13 CVEs (7 Critical, 2 High, 4 Medium).
* Fixed CVEs:
    - [CVE-2026-39830](https://avd.aquasec.com/nvd/cve-2026-39830) — `golang.org/x/crypto` vulnerability (Critical).
    - [CVE-2026-39831](https://avd.aquasec.com/nvd/cve-2026-39831) — `golang.org/x/crypto` vulnerability (Critical).
    - [CVE-2026-39832](https://avd.aquasec.com/nvd/cve-2026-39832) — `golang.org/x/crypto` vulnerability (Critical).
    - [CVE-2026-39833](https://avd.aquasec.com/nvd/cve-2026-39833) — `golang.org/x/crypto` vulnerability (Critical).
    - [CVE-2026-39834](https://avd.aquasec.com/nvd/cve-2026-39834) — `golang.org/x/crypto` vulnerability (Critical).
    - [CVE-2026-42508](https://avd.aquasec.com/nvd/cve-2026-42508) — `golang.org/x/crypto` vulnerability (Critical).
    - [CVE-2026-46595](https://avd.aquasec.com/nvd/cve-2026-46595) — `golang.org/x/crypto` vulnerability (Critical).
    - [CVE-2026-39829](https://avd.aquasec.com/nvd/cve-2026-39829) — `golang.org/x/crypto` vulnerability (High).
    - [CVE-2026-46597](https://avd.aquasec.com/nvd/cve-2026-46597) — `golang.org/x/crypto` vulnerability (High).
    - [CVE-2026-39827](https://avd.aquasec.com/nvd/cve-2026-39827) — `golang.org/x/crypto` vulnerability (Medium).
    - [CVE-2026-39828](https://avd.aquasec.com/nvd/cve-2026-39828) — `golang.org/x/crypto` vulnerability (Medium).
    - [CVE-2026-39835](https://avd.aquasec.com/nvd/cve-2026-39835) — `golang.org/x/crypto` vulnerability (Medium).
    - [CVE-2026-46598](https://avd.aquasec.com/nvd/cve-2026-46598) — `golang.org/x/crypto` vulnerability (Medium).

## Release 07-06-2026
* Image - `mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-remote-write/images:prom-remotewrite-20260706.1`
* Change log -
  * Bump `golang.org/x/net` from v0.38.0 to v0.55.0 to fix CVE-2026-25680.
* Fixed CVEs:
    - [CVE-2026-25680](https://avd.aquasec.com/nvd/cve-2026-25680) — `golang.org/x/net` HTML parsing can consume excessive CPU time, leading to denial of service.

## Release 06-19-2026
* Image - `mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-remote-write/images:prom-remotewrite-20260619.1`
* Change log -
  * Fix Azure China (Mooncake) authentication: pin the modern Microsoft Entra authority host (`login.partner.microsoftonline.cn`) for `CLOUD=AzureChina` so `ClientCertificateCredential` OIDC issuer validation succeeds with the updated azidentity/MSAL SDK.

## Release 04-14-2026
* Image - `mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-remote-write/images:prom-remotewrite-20260414.1`
* Change log -
  * golang upgrade 1.25.7 -> 1.25.9 (6 Go stdlib CVE fixes)
* Fixed CVEs:
    - [GO-2026-4864](https://pkg.go.dev/vuln/GO-2026-4864) — `os.Root.Chmod` on Linux can follow symlinks outside the root via race condition.
    - [GO-2026-4865](https://pkg.go.dev/vuln/GO-2026-4865) — `html/template` JS template literal escaping issues leading to potential XSS.
    - [GO-2026-4869](https://pkg.go.dev/vuln/GO-2026-4869) — Security fix in the `go` command and compiler.
    - [GO-2026-4870](https://pkg.go.dev/vuln/GO-2026-4870) — Security fix in `archive/tar` and `crypto/tls`.
    - [GO-2026-4946](https://pkg.go.dev/vuln/GO-2026-4946) — `crypto/x509` certificate policy validation can cause denial of service.
    - [GO-2026-4947](https://pkg.go.dev/vuln/GO-2026-4947) — Security fix in `html/template` and `os` packages.

## Release 02-23-2026
* Image - `mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-remote-write/images:prom-remotewrite-20260226.1`
* Change log -
  * golang upgrade 1.25.3 -> 1.25.7
  * fix: use safe DefaultAzureCredential with RequireAzureTokenCredentials option

## Release 10-30-2025
* Image - `mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-remote-write/images:prom-remotewrite-20251030.1`
* Change log -
  * golang upgrade 1.24.6 -> 1.25.3 (multiple CVE's fixed as part of this upgrade)
* Fixed CVEs:
    - [CVE-2025-47912](https://avd.aquasec.com/nvd/cve-2025-47912) — The `Parse` function permits values other than IPv6 addresses to be included.
    - [CVE-2025-58183](https://avd.aquasec.com/nvd/cve-2025-58183) — `tar.Reader` does not set a maximum size on the number of sparse entries.
    - [CVE-2025-58185](https://avd.aquasec.com/nvd/cve-2025-58185) — Parsing a maliciously crafted DER payload could allocate large amounts of memory.
    - [CVE-2025-58186](https://avd.aquasec.com/nvd/cve-2025-58186) — Despite HTTP headers having a default limit of 1MB, the number of headers is not constrained.
    - [CVE-2025-58187](https://avd.aquasec.com/nvd/cve-2025-58187) — Name constraint checking algorithm could incorrectly allow invalid certificates.
    - [CVE-2025-58188](https://avd.aquasec.com/nvd/cve-2025-58188) — Validating certificate chains with DSA public keys could cause excessive resource consumption.
    - [CVE-2025-58189](https://avd.aquasec.com/nvd/cve-2025-58189) — `Conn.Handshake` errors during ALPN negotiation may expose sensitive information.

## Release 08-14-2025
* Image - `mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-remote-write/images:prom-remotewrite-20250814.1`
* Change log -
  * Updated base image `cbl-mariner/distroless/minimal` to latest security-patched version
  * Fixed Microsoft Container Registry (MCR) repo and source name in build/release pipelines
  * Various pipeline and build configuration fixes (ACR repo targeting, branch name inclusion, service tree path adjustments)
  * Upgraded golang from 1.23.x to 1.24.6 for CVE resolution
* CVE fixes
  - CVE-2025-47907

## Release 03-26-2025
* Image - `mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-remote-write/images:prom-remotewrite-20250326.1`
* Change log -
* CVE fixes
   - CVE-2025-22870
   - CVE-2025-30204

## Release 02-14-2025
* Image - `mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-remote-write/images:prom-remotewrite-20250214.1`
* Change log -
* CVE fixes
   - CVE-2024-45339
   - CVE-2019-11254
* golang upgrade - 1.225 -> 1.23.6

## Release 01-06-2025
* Image - `mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-remote-write/images:prom-remotewrite-20250106.1`
* Change log -
* CVE fixes

## Release 06-17-2024
* Image - `mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-remote-write/images:prom-remotewrite-20240617.1`
* Change log -
* CVE fixes
* golang update from 1.21.9 to 1.22.4
