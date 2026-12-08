"""Scan the candidate and released collector with CoMET and compare Qualys QIDs."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from urllib.error import HTTPError
from urllib.request import Request, urlopen


SCANNER = "mcr.microsoft.com/tvm-containers/shavsa/comet:v1-linux-amd64"
WINDOWS_SCANNER = "mcr.microsoft.com/tvm-containers/shavsa/comet:v1-windows-amd64"
WINDOWS_BUILDS = {"2019": "17763", "2022": "20348"}
NOT_COVERED_WINDOWS = "Windows collector images are not scanned by this Linux job; see the Windows CoMET jobs"


REPOSITORY = "mcr.microsoft.com/azuremonitor/containerinsights/cidev/prometheus-collector/images"
LINUX_ARCHITECTURE_POLICY = (
    "Linux/amd64 findings apply to Linux/arm64 by policy; "
    "Linux/arm64 was not independently scanned and equivalence is unverified"
)


def registry_json(kind, reference):
    headers = {"Accept": ", ".join((
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ))}
    request = Request(f"https://{REPOSITORY.split('/', 1)[0]}/v2/"
                      f"{REPOSITORY.split('/', 1)[1]}/{kind}/{reference}", headers=headers)
    with urlopen(request, timeout=60) as response:
        raw = response.read()
    actual = "sha256:" + hashlib.sha256(raw).hexdigest()
    if reference.startswith("sha256:") and actual != reference:
        raise ValueError("Registry bytes do not match the requested digest")
    return json.loads(raw), actual


def resolve_tag(tag):
    if not re.fullmatch(r"(?:[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}|sha256:[0-9a-f]{64})", tag):
        raise ValueError("Expected a published image tag or manifest digest")
    for attempt in range(12):
        try:
            root, digest = registry_json("manifests", tag)
            images = []
            for child in root.get("manifests", [{"digest": digest}]):
                descriptor = child.get("platform", {})
                if (descriptor.get("os") == "unknown"
                        and child.get("annotations", {}).get("vnd.docker.reference.type") == "attestation-manifest"):
                    continue
                if not re.fullmatch(r"sha256:[0-9a-f]{64}", child["digest"]):
                    raise ValueError("Expected immutable child manifest digest")
                manifest = root if child["digest"] == digest else registry_json("manifests", child["digest"])[0]
                config, _ = registry_json("blobs", manifest["config"]["digest"])
                for key in ("os", "architecture"):
                    if key in descriptor and descriptor[key] != config[key]:
                        raise ValueError("Index platform does not match child configuration")
                image = {"ref": REPOSITORY + "@" + child["digest"], "os": config["os"], "arch": config["architecture"]}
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
            time.sleep(15)


def linux_child(tag):
    candidates = [entry for entry in resolve_tag(tag) if entry["os"] == "linux" and entry["arch"] == "amd64"]
    if len(candidates) != 1:
        raise ValueError("Expected exactly one linux/amd64 collector child")
    return candidates[0]["ref"]


def report(directory):
    xml = (directory / "result.xml").read_text(encoding="utf-8-sig")
    if "<!DOCTYPE" in xml.upper() or "<!ENTITY" in xml.upper():
        raise ValueError("XML declarations are not allowed")
    root = ET.fromstring(xml)
    if root.tag != "HOST" or root.findtext("PARTIAL_REPORT_FLAG") != "false":
        raise ValueError("Expected a complete Qualys HOST report")
    if root.findtext("SCA_SCAN_ENABLED") != "true":
        raise ValueError("Qualys SCA coverage is missing")
    metadata = {field: root.findtext(field) for field in
                ("OS", "VULNSIGS_VERSION", "AGENT_MANIFEST_VERSION", "REPORT_GENERATED_DATE")}
    if not all(metadata.values()):
        raise ValueError("Qualys report metadata is missing")
    enrichment = json.loads((directory / "result.json").read_text(encoding="utf-8-sig"))
    if not isinstance(enrichment, dict):
        raise ValueError("Expected a Qualys JSON object")
    flagged = set()
    findings = {}
    vulns = root.findall("VULN")
    for vuln in vulns:
        qid, flags = vuln.findtext("QID"), vuln.findtext("FLAGS")
        if not qid or not re.fullmatch(r"[1-9][0-9]*", qid) or not flags:
            raise ValueError("Malformed Qualys vulnerability")
        flag_set = set(re.split(r"[\s,]+", flags.strip()))
        if not flag_set or flag_set - {"n", "u", "v"}:
            raise ValueError("Malformed Qualys vulnerability flags")
        if "v" in flag_set:
            flagged.add(qid)
            findings[qid] = {
                "resultRawString": vuln.findtext("RESULT") or "",
                "instances": [dict(instance.attrib) for instance in
                              vuln.findall("./INFO/INSTANCE_INFO/INSTANCE")],
                "evidenceSource": "result.xml",
            }
    not_found = {entry.text for entry in root.findall("./VULNS_NOT_FOUND/Q")}
    if any(not qid or not re.fullmatch(r"[1-9][0-9]*", qid) for qid in not_found):
        raise ValueError("Malformed Qualys evaluation")
    if flagged & not_found:
        raise ValueError("A Qualys QID is both flagged and not found")
    enriched = {str(entry["id"]): entry for entry in enrichment.get("vulnerabilities", [])}
    enrichment["vulnerabilities"] = [
        {**enriched.get(qid, {}), "id": qid, "vendor": "Qualys", **findings[qid]}
        for qid in sorted(flagged, key=int)
    ]
    (directory / "result.json").write_text(json.dumps(enrichment, indent=2) + "\n", encoding="utf-8")
    return metadata, flagged, findings


def compare(baseline, candidate, baseline_image, candidate_image, windows_release=None):
    before_meta, before, before_findings = report(baseline)
    after_meta, after, after_findings = report(candidate)
    for field in ("VULNSIGS_VERSION", "AGENT_MANIFEST_VERSION"):
        if before_meta[field] != after_meta[field]:
            raise ValueError(f"Incomparable Qualys knowledge bases: {field}")
    if baseline_image.rsplit("@", 1)[-1] == candidate_image.rsplit("@", 1)[-1] and before != after:
        raise ValueError("The same image produced contradictory Qualys findings")
    rows = []
    for qid in sorted(before | after, key=int):
        if qid in before and qid in after:
            status = "OPEN"
        elif qid in before:
            status = "CLOSED"
        else:
            status = "NEW"
        rows.append({"qid": qid, "status": status})
    statuses = {row["status"] for row in rows}
    verdict = "FINDINGS" if statuses & {"OPEN", "NEW"} else "COMPLETE"
    platform = f"Windows Server {windows_release}/amd64" if windows_release else "Linux/amd64"
    return {
        "scope": f"{platform} collector Qualys QIDs; not full image clearance",
        "notCovered": [] if windows_release else [NOT_COVERED_WINDOWS],
        "scanner": WINDOWS_SCANNER if windows_release else SCANNER,
        "baseline": {"image": baseline_image, "report": before_meta, "findings": before_findings},
        "candidate": {"image": candidate_image, "report": after_meta, "findings": after_findings},
        "policy": "Compare findings from successful scans with matching knowledge bases",
        **({} if windows_release else {"architecturePolicy": LINUX_ARCHITECTURE_POLICY}),
        "verdict": verdict,
        "qids": rows,
    }


DOCKER_RUN_FAILURES = {125: "docker-run", 126: "entrypoint-not-executable", 127: "entrypoint-not-found"}


def oidc_token():
    env = os.environ
    url = (f'{env["SYSTEM_COLLECTIONURI"]}{env["SYSTEM_TEAMPROJECTID"]}/_apis/distributedtask/'
           f'hubs/build/plans/{env["SYSTEM_PLANID"]}/jobs/{env["SYSTEM_JOBID"]}/oidctoken'
           '?api-version=7.1-preview.1')
    request = Request(url, data=b"{}", method="POST", headers={
        "Authorization": "Bearer " + env["SYSTEM_ACCESSTOKEN"],
        "Content-Type": "application/json",
    })
    with urlopen(request, timeout=60) as response:
        token = json.load(response)["oidcToken"]
    if not isinstance(token, str) or not token.strip():
        raise ValueError("Azure DevOps returned an empty CoMET OIDC token")
    return token


def scan(image, directory, volume, windows=False):
    directory.mkdir()
    local_tag = f"qualys-{uuid.uuid4().hex}:scan"
    with tempfile.TemporaryDirectory(prefix="qualys-private-") as private_directory:
        with (Path(private_directory) / "scan.log").open("w", encoding="utf-8") as log:
            subprocess.run(["docker", "pull", image], stdout=log, stderr=subprocess.STDOUT, check=True)
            platform = subprocess.run(
                ["docker", "image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", image],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            expected = "windows/amd64" if windows else "linux/amd64"
            if platform != expected:
                raise ValueError(f"Expected a {expected} image, got {platform}")
            subprocess.run(["docker", "tag", image, local_tag], stdout=log, stderr=subprocess.STDOUT, check=True)
            try:
                token = oidc_token()
                if windows:
                    script = (
                        "$ErrorActionPreference='Stop'; $token=[Console]::In.ReadLine(); "
                        "& C:\\comet\\entrypoint.ps1 scan --verbose --force-manifest-download "
                        "--oidc-token $token --min-severity-results 0 "
                        "--docker-shared-volume $env:COMET_VOLUME --scan-result-path C:\\results "
                        "$env:COMET_IMAGE; exit $LASTEXITCODE"
                    )
                    result = subprocess.run([
                        "docker", "run", "--rm", "--interactive", "--isolation", "process",
                        "--volume", "//./pipe/docker_engine://./pipe/docker_engine",
                        "--volume", f"{directory}:C:\\results", "--volume", f"{volume}:C:\\internal",
                        "--volume", "qualys_binaries_volume:C:\\qualys_binaries",
                        "--env", "EnvStage=prod", "--env", f"COMET_VOLUME={volume}",
                        "--env", f"COMET_IMAGE={local_tag}", "--entrypoint", "powershell.exe",
                        WINDOWS_SCANNER, "-NoProfile", "-NonInteractive", "-Command", script,
                    ], input=token + "\n", text=True, stdout=log,
                        stderr=subprocess.STDOUT, check=False)
                else:
                    # The Linux console table crashed on reported findings.
                    script = ('IFS= read -r token; exec /comet/entrypoint.sh scan --verbose '
                              '--force-manifest-download --oidc-token "$token" --min-severity-results 11 '
                              '--docker-shared-volume "$1" --scan-result-path /results "$2"')
                    result = subprocess.run([
                        "docker", "run", "--rm", "--interactive",
                        "--volume", "/var/run/docker.sock:/var/run/docker.sock",
                        "--volume", f"{directory}:/results", "--volume", f"{volume}:/internal",
                        "--env", "EnvStage=prod", "--entrypoint", "/bin/sh", SCANNER,
                        "-c", script, "comet-auth-stdin", volume, local_tag,
                    ], input=token + "\n", text=True, stdout=log,
                        stderr=subprocess.STDOUT, check=False)
                log.flush()
                diagnostics = (Path(private_directory) / "scan.log").read_text(
                    encoding="utf-8", errors="replace")
                inner_errors = sorted({int(code) for code in re.findall(
                    r"(?i)\bQualys scan exit code:\s*(\d+)\b", diagnostics) if int(code) != 0})
                signals = [code for code, pattern in (
                    ("authentication", r"(?i)unauthori[sz]ed|forbidden|invalid.{0,20}token|authentication.{0,20}fail"),
                    ("manifest-download", r"(?i)(?:manifest.{0,80}(?:fail|error)|(?:fail|error).{0,80}manifest)"),
                    ("qscanutil", r"(?i)qscanutil.{0,80}(?:fail|error|exit)"),
                    ("docker-permission", r"(?i)permission denied|cannot connect to.{0,30}docker"),
                ) if re.search(pattern, diagnostics)]
                scanner = WINDOWS_SCANNER if windows else SCANNER
                digests = subprocess.run(["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", scanner],
                                         capture_output=True, text=True, check=False).stdout.strip()
                metadata = {
                    "image": image, "scanner": scanner, "scannerDigests": digests or "unavailable",
                    "exitCode": result.returncode, "failureSignals": signals,
                }
                if inner_errors or result.returncode not in (0, 1):
                    metadata.update({
                        "failureSource": ("qualys-scan" if inner_errors
                                          else DOCKER_RUN_FAILURES.get(result.returncode, "scanner")),
                        "outputLines": len(diagnostics.splitlines()),
                        "resultFiles": sorted(path.name for path in directory.iterdir()),
                    })
                (directory / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
                if inner_errors or result.returncode not in (0, 1):
                    if inner_errors:
                        raise ValueError(f"Qualys scan failed with exit code(s): {', '.join(map(str, inner_errors))}")
                    raise ValueError(f"CoMET failed with exit code {result.returncode} "
                                     f"(source: {metadata['failureSource']}, {metadata['outputLines']} output lines); "
                                     f"signals: {', '.join(signals) or 'unclassified'}")
                report(directory)
            finally:
                subprocess.run(["docker", "image", "rm", local_tag],
                               stdout=log, stderr=subprocess.STDOUT, check=True)


def cleanup_scan(*volumes, primary_failed=False):
    errors = []
    for volume in volumes:
        try:
            attached = subprocess.run(
                ["docker", "ps", "--all", "--quiet", "--filter", f"volume={volume}"],
                capture_output=True, text=True, check=True,
            ).stdout.split()
            for container in attached:
                subprocess.run(["docker", "rm", "--force", container], stdout=subprocess.DEVNULL, check=True)
            subprocess.run(["docker", "volume", "rm", volume], stdout=subprocess.DEVNULL, check=True)
        except (OSError, subprocess.CalledProcessError) as error:
            errors.append(error)
    if errors:
        if not primary_failed:
            raise ExceptionGroup("CoMET cleanup failed", errors)
        for error in errors:
            print(f"CoMET cleanup failed: {error}", file=sys.stderr, flush=True)


def run_windows(baseline, tag, release, directory):
    images = [image for image in resolve_tag(tag)
              if image["os"] == "windows" and image["arch"] == "amd64"
              and re.fullmatch(r"10\.0\." + WINDOWS_BUILDS[release] + r"\.\d+", image["osVersion"])]
    if len(images) != 1:
        raise ValueError(f"Expected exactly one Windows Server {release} candidate image")
    candidate = images[0]["ref"]
    image_pattern = (r"mcr\.microsoft\.com/azuremonitor/containerinsights/(?:ciprod|cidev)/"
                     r"prometheus-collector/images@sha256:[0-9a-f]{64}")
    if not re.fullmatch(image_pattern, baseline) or not re.fullmatch(image_pattern, candidate):
        raise ValueError("Expected immutable Windows collector images")
    subprocess.run(["docker", "pull", WINDOWS_SCANNER], check=True)
    volume = "qualys-" + uuid.uuid4().hex
    subprocess.run(["docker", "volume", "create", volume], stdout=subprocess.DEVNULL, check=True)
    try:
        scan(baseline, directory / "baseline", volume, windows=True)
        scan(candidate, directory / "candidate", volume, windows=True)
        result = compare(directory / "baseline", directory / "candidate", baseline, candidate, release)
        if any(f"Windows Server {release}" not in result[name]["report"]["OS"]
               for name in ("baseline", "candidate")):
            raise ValueError(f"Expected Windows Server {release} Qualys reports")
        (directory / "comparison.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    except BaseException:
        cleanup_scan(volume, "qualys_binaries_volume", primary_failed=True)
        raise
    cleanup_scan(volume, "qualys_binaries_volume")
    return result


def run(baseline, candidate_tag, directory):
    candidate = linux_child(candidate_tag)
    image_pattern = (r"mcr\.microsoft\.com/azuremonitor/containerinsights/(?:ciprod|cidev)/"
                     r"prometheus-collector/images@sha256:[0-9a-f]{64}")
    if not re.fullmatch(image_pattern, candidate) or not re.fullmatch(image_pattern, baseline):
        raise ValueError("Expected immutable Linux/amd64 collector images")
    subprocess.run(["docker", "pull", SCANNER], check=True)
    volume = "qualys-" + uuid.uuid4().hex
    subprocess.run(["docker", "volume", "create", volume], stdout=subprocess.DEVNULL, check=True)
    try:
        scan(baseline, directory / "baseline", volume)
        scan(candidate, directory / "candidate", volume)
        result = compare(directory / "baseline", directory / "candidate", baseline, candidate)
        if any("windows" in result[name]["report"]["OS"].lower() for name in ("baseline", "candidate")):
            raise ValueError("Expected Linux Qualys reports")
        (directory / "comparison.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    except BaseException:
        cleanup_scan(volume, primary_failed=True)
        raise
    cleanup_scan(volume)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-image", required=True)
    parser.add_argument("--candidate-tag")
    parser.add_argument("--windows-tag")
    parser.add_argument("--windows-release", choices=WINDOWS_BUILDS)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.windows_release:
        if not args.windows_tag or args.candidate_tag:
            parser.error("Windows scans require --windows-tag and no --candidate-tag")
    elif not args.candidate_tag or args.windows_tag:
        parser.error("Linux scans require --candidate-tag and no --windows-tag")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    result = (run_windows(args.baseline_image, args.windows_tag, args.windows_release, output)
              if args.windows_release else run(args.baseline_image, args.candidate_tag, output))
    summary = {"verdict": result["verdict"], "scope": result["scope"],
               "notCovered": result["notCovered"], "comparison": str(output / "comparison.json")}
    if "architecturePolicy" in result:
        summary["architecturePolicy"] = result["architecturePolicy"]
    print(json.dumps(summary, indent=2))
    for row in result["qids"]:
        print(json.dumps(row))
    if not args.windows_release:
        print(f"##vso[task.logissue type=warning]Qualys: {NOT_COVERED_WINDOWS}")
    return {"COMPLETE": 0, "FINDINGS": 0, "BLOCKED": 2}[result["verdict"]]


if __name__ == "__main__":
    raise SystemExit(main())
