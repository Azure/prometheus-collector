"""Resolve, scan and compare immutable Linux images with Trivy."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.request import Request, urlopen


REPOSITORY = "mcr.microsoft.com/azuremonitor/containerinsights/cidev/prometheus-collector/images"
SEVERITIES = ("HIGH", "CRITICAL", "MEDIUM")
LINUX_ARCHITECTURE_POLICY = (
    "Linux/amd64 findings apply to Linux/arm64 by policy; "
    "Linux/arm64 was not independently scanned and equivalence is unverified"
)


def registry_json(kind, reference, timeout=60):
    headers = {"Accept": ", ".join((
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ))}
    request = Request(f"https://{REPOSITORY.split('/', 1)[0]}/v2/"
                      f"{REPOSITORY.split('/', 1)[1]}/{kind}/{reference}", headers=headers)
    with urlopen(request, timeout=timeout) as response:
        raw = response.read()
    actual = "sha256:" + hashlib.sha256(raw).hexdigest()
    if reference.startswith("sha256:") and actual != reference:
        raise ValueError("Registry bytes do not match the requested digest")
    return json.loads(raw), actual


def resolve_tag(name, tag, deadline=None):
    if not re.fullmatch(r"(?:[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}|sha256:[0-9a-f]{64})", tag):
        raise ValueError("Expected a published image tag or manifest digest")

    def read(kind, reference):
        if deadline is None:
            return registry_json(kind, reference)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("Execution time budget exhausted during image lookup")
        return registry_json(kind, reference, timeout=min(60, remaining))

    for attempt in range(12):
        try:
            root, digest = read("manifests", tag)
            index_ref = REPOSITORY + "@" + digest
            images = []
            for child in root.get("manifests", [{"digest": digest}]):
                descriptor = child.get("platform", {})
                if (descriptor.get("os") == "unknown"
                        and child.get("annotations", {}).get("vnd.docker.reference.type") == "attestation-manifest"):
                    continue
                if not re.fullmatch(r"sha256:[0-9a-f]{64}", child["digest"]):
                    raise ValueError("Expected immutable child manifest digest")
                manifest = root if child["digest"] == digest else read("manifests", child["digest"])[0]
                config, _ = read("blobs", manifest["config"]["digest"])
                for key in ("os", "architecture"):
                    if key in descriptor and descriptor[key] != config[key]:
                        raise ValueError("Index platform does not match child configuration")
                image = {"name": name, "ref": REPOSITORY + "@" + child["digest"],
                         "indexRef": index_ref, "os": config["os"], "arch": config["architecture"]}
                if image["os"] == "windows":
                    image["osVersion"] = config["os.version"]
                    if descriptor.get("os.version") not in (None, image["osVersion"]):
                        raise ValueError("Windows index/config OS version mismatch")
                images.append(image)
            return images
        except HTTPError as error:
            if error.code not in (404, 429, 502, 503, 504) or attempt == 11:
                raise
            print(f"MCR publication unavailable ({error.code}); retrying image lookup", file=sys.stderr, flush=True)
            delay = 15 if deadline is None else min(15, max(0, deadline - time.monotonic()))
            time.sleep(delay)


def utc(value):
    value = value.replace("Z", "+00:00")
    value = re.sub(r"(?<=\.\d{6})\d+", "", value)
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Timestamp must include timezone")
    return parsed.astimezone(timezone.utc)


def run_trivy(command, environment):
    for attempt in range(5):
        result = subprocess.run(command, env=environment, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, check=False)
        print(result.stdout, file=sys.stderr, flush=True)
        if result.returncode == 0 or attempt == 4 or "TOOMANYREQUESTS" not in result.stdout:
            return result.returncode
        print(f"Error: Too many requests to the Trivy server. Retrying ({attempt + 1}/5)",
              file=sys.stderr, flush=True)
        time.sleep(5)


def scan(image, platform, output, cache, skip_db_update=False):
    if not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", image):
        raise ValueError("An immutable child image digest is required")
    if platform not in ("linux/amd64", "linux/arm64"):
        raise ValueError("This discovery lane covers Linux only; not Windows OS/QID clearance")
    trivy = output / "trivy"
    trivy.mkdir(parents=True)
    database_repositories = {"TRIVY_DB_REPOSITORY", "TRIVY_JAVA_DB_REPOSITORY"}
    environment = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith("TRIVY_") or key.upper() in database_repositories
    }
    # The repo's .trivyignore must not hide findings from the comparison.
    command = [
        "trivy", "--cache-dir", str(cache),
        "image", "--image-src", "remote", "--platform", platform,
        "--scanners", "vuln", "--ignorefile", os.devnull,
        "--ignore-unfixed", "--severity", ",".join(SEVERITIES),
        "--format", "json", "--exit-code", "0", "--no-progress",
        "--timeout", "20m", "--output", str(trivy / "result.json"), image,
    ]
    if skip_db_update:
        command.insert(-1, "--skip-db-update")
    exit_code = run_trivy(command, environment)
    metadata = {
        "exitCode": exit_code, "finishedUtc": datetime.now(timezone.utc).isoformat(),
        "requestedRef": image, "platform": platform,
    }
    if not exit_code:
        version = subprocess.run(
            ["trivy", "--cache-dir", str(cache), "--version", "--format", "json"],
            env=environment, capture_output=True, text=True, check=True,
        )
        details = json.loads(version.stdout)
        metadata.update(version=details["Version"], dbUpdatedAt=details["VulnerabilityDB"]["UpdatedAt"])
    (trivy / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    if exit_code:
        raise ValueError(f"Trivy exited {exit_code}; scan metadata retained in {trivy}")


def linux_child(manifest_digest, platform="linux/amd64"):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", manifest_digest):
        raise ValueError("Expected this pipeline's immutable collector manifest digest")
    candidates = [entry for entry in resolve_tag("collector", manifest_digest)
                  if entry["os"] + "/" + entry["arch"] == platform]
    if len(candidates) != 1:
        raise ValueError(f"Expected exactly one {platform} collector child")
    return candidates[0]["ref"]


DEFERRED_TARGETS = frozenset({
    "opt/microsoft/otelcollector/otelcollector",
    "opt/microsoft/otelcollector/prometheusui",
    "opt/promconfigvalidator",
})


def load(directory, now, *, binary_targets=False):
    metadata = json.loads((directory / "trivy" / "metadata.json").read_text(encoding="utf-8-sig"))
    data = json.loads((directory / "trivy" / "result.json").read_text(encoding="utf-8-sig"))
    if metadata["exitCode"] != 0 or metadata["requestedRef"] not in data["Metadata"]["RepoDigests"]:
        raise ValueError("Unbound or unsuccessful Trivy scan")
    vulnerability_results = [item for item in data.get("Results", [])
                             if item.get("Class") in ("os-pkgs", "lang-pkgs")]
    if not any(item["Class"] == "os-pkgs" for item in vulnerability_results):
        raise ValueError("Trivy evidence has no OS package scan result")
    for result in vulnerability_results:
        if result.get("Class") == "os-pkgs":
            os = data["Metadata"]["OS"]
            # Trivy embeds the changing image ref in OS targets, unlike binary paths.
            result["Target"] = f'os:{os["Family"]} {os["Name"]}'
    findings = [
        {"lane": metadata["platform"], "digest": metadata["requestedRef"].split("@")[1],
         "scanner": "trivy", "id": vuln["VulnerabilityID"], "package": vuln["PkgName"],
         "installed": vuln["InstalledVersion"], "fixed": vuln.get("FixedVersion") or None,
         "path": (item["Target"] if binary_targets and item.get("Type") == "gobinary"
                  else vuln.get("PkgPath") or item["Target"]), "evidence": None,
         **({"binaryTarget": item["Target"]} if binary_targets and item.get("Type") == "gobinary" else {}),
         "severity": vuln["Severity"], "cves": None, "enrichment": "supplemental",
         "fixAvailable": bool(vuln.get("FixedVersion"))}
        for item in vulnerability_results for vuln in item.get("Vulnerabilities") or []
    ]
    timestamps = [utc(metadata[field]) for field in ("dbUpdatedAt", "finishedUtc")]
    if any(timestamp > now + timedelta(minutes=5) for timestamp in timestamps):
        raise ValueError("Future database or scan timestamp")
    if min(timestamps) < now - timedelta(hours=24):
        raise ValueError("Stale database or scan")
    return metadata, data, findings


def compare(baseline, candidate, now=None):
    now = now or datetime.now(timezone.utc)
    before_meta, _, previous = load(baseline, now, binary_targets=True)
    after_meta, _, current = load(candidate, now, binary_targets=True)
    for field in ("version", "dbUpdatedAt", "platform"):
        if before_meta[field] != after_meta[field]:
            raise ValueError(f"Incomparable Trivy evidence: {field}")
    if before_meta["platform"] != "linux/amd64":
        raise ValueError("This comparison requires native linux/amd64 Trivy evidence")

    def identity(finding):
        return tuple(finding.get(field) for field in ("lane", "scanner", "id", "package", "path", "binaryTarget"))

    def deferred(finding):
        return finding.get("binaryTarget") in DEFERRED_TARGETS

    candidate_by_identity = {identity(finding): finding for finding in current}
    baseline_by_identity = {identity(finding) for finding in previous}
    baseline_findings = []
    for finding in previous:
        candidate_finding = candidate_by_identity.get(identity(finding))
        status = "OPEN" if candidate_finding else "CLOSED"
        if status == "OPEN" and deferred(candidate_finding):
            status = "DEFERRED"
        baseline_findings.append({
            "finding": finding,
            "candidateFinding": candidate_finding,
            "status": status,
        })

    new_findings = [dict(finding, status="DEFERRED" if deferred(finding) else "NEW")
                    for finding in current if identity(finding) not in baseline_by_identity]
    statuses = {row["status"] for row in baseline_findings + new_findings}
    verdict = "FINDINGS" if statuses & {"NEW", "OPEN"} else "PASS"
    return {
        "schemaVersion": 1,
        "scope": "Linux/amd64 collector HIGH/CRITICAL/MEDIUM findings with fixes; not full image clearance",
        "baseline": before_meta, "candidate": after_meta,
        "findingPolicy": "Only HIGH/CRITICAL/MEDIUM findings with fixes are compared; exact deferred targets are reported as DEFERRED; open/new findings are reported as FINDINGS",
        "deferredTargets": sorted(DEFERRED_TARGETS),
        "baselineFindingCount": len(baseline_findings),
        "baselineFindings": baseline_findings,
        "supportedCoverage": ["Trivy vulnerability scan of the ama-metrics collector linux/amd64 child"],
        "architecturePolicy": LINUX_ARCHITECTURE_POLICY,
        "unsupportedCoverage": [
            "Collector Windows images",
            "Target allocator and config-reader images",
            "Trivy evidence alone does not establish Qualys QID closure",
        ],
        "verdict": verdict,
        "newFindings": new_findings,
        "unresolvedFindings": [row for row in baseline_findings if row["status"] != "CLOSED"],
        "remainingFindings": current,
    }


def run_comparison(baseline, candidate_manifest_digest, platform, output):
    if not re.fullmatch(
            r"mcr\.microsoft\.com/azuremonitor/containerinsights/(?:ciprod|cidev)/prometheus-collector/images@sha256:[0-9a-f]{64}",
            baseline):
        raise ValueError("Expected an immutable released ama-metrics baseline child")
    if platform != "linux/amd64":
        raise ValueError("The comparison covers the Linux amd64 collector only")
    candidate = linux_child(candidate_manifest_digest, platform)
    output.mkdir(parents=True, exist_ok=False)
    with TemporaryDirectory(prefix="trivy-cache-") as cache:
        # Both scans share one cache so the baseline reuses the candidate's DB.
        scan(candidate, platform, output / "candidate", Path(cache))
        scan(baseline, platform, output / "baseline", Path(cache), skip_db_update=True)
    result = compare(output / "baseline", output / "candidate")
    with (output / "comparison.json").open("x", encoding="utf-8") as file:
        json.dump(result, file, indent=2)
        file.write("\n")
    return result


def print_comparison(result, output):
    summary = {"verdict": result["verdict"], "scope": result["scope"], "findingPolicy": result["findingPolicy"],
               "comparison": str(output / "comparison.json")}
    if "architecturePolicy" in result:
        summary["architecturePolicy"] = result["architecturePolicy"]
    print(json.dumps(summary, indent=2))
    fields = ("id", "package", "path", "digest", "installed", "fixed", "severity")
    reasons = {"OPEN": "finding remains in candidate", "CLOSED": "finding absent from candidate",
               "DEFERRED": "finding deferred to the separately managed Collector upgrade",
               "NEW": "new candidate finding"}

    def public_finding(finding):
        if finding is None:
            return None
        return {key: value if isinstance(value, str) else "[non-string field omitted]"
                for key in fields if (value := finding.get(key)) is not None}

    def log_row(label, row):
        print(label + " " + json.dumps(row, ensure_ascii=True))

    log_row("SCAN_IMAGES", {"baseline": result["baseline"]["requestedRef"],
                            "candidate": result["candidate"]["requestedRef"]})
    for row in result["baselineFindings"]:
        public = {"status": row["status"], "reason": reasons[row["status"]],
                  "baseline": public_finding(row["finding"]), "candidate": public_finding(row["candidateFinding"])}
        log_row("SCAN_COMPARISON", public)
    for finding in result["newFindings"]:
        status = finding["status"]
        public = {"status": status, "reason": reasons[status], "candidate": public_finding(finding)}
        log_row("SCAN_COMPARISON", public)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-image", required=True, help="Released collector child digest")
    parser.add_argument("--candidate-manifest-digest", required=True, help="This run's collector manifest digest")
    parser.add_argument("--platform", required=True, choices=["linux/amd64", "linux/arm64"])
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    output = args.output.resolve()
    result = run_comparison(args.baseline_image, args.candidate_manifest_digest, args.platform, output)
    return print_comparison(result, output)


if __name__ == "__main__":
    raise SystemExit(main())
