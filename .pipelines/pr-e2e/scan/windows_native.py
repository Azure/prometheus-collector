"""Report Windows ME and monitoring-agent component associations."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.error import URLError


FILES = {
    "metricsextension": r"C:\opt\metricextension\MetricsExtension\MetricsExtension.Native.exe",
    "zlib": r"C:\opt\metricextension\MetricsExtension\zlib1.dll",
    "c-ares": r"C:\opt\metricextension\MetricsExtension\cares.dll",
    "openssl": r"C:\opt\metricextension\MetricsExtension\libssl-3-x64.dll",
    "monitoring-agent": r"C:\opt\genevamonitoringagent\genevamonitoringagent\Monitoring\Agent\MonAgentLauncher.exe",
    "agent-lock": r"C:\opt\genevamonitoringagent\genevamonitoringagent\Monitoring\Agent\Extensions\AMACoreAgent\packages.lock.json",
}
CPE = {"zlib": ("zlib", "zlib"), "c-ares": ("c-ares_project", "c-ares"),
       "openssl": ("openssl", "openssl")}
OSV = "https://api.osv.dev/v1/query"


def command(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout.strip()


def image_files(image, local_id, directory):
    if not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", image):
        raise ValueError("An immutable Windows image digest is required")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", local_id):
        raise ValueError("An immutable local image ID is required")
    manifest = json.loads(command("docker", "manifest", "inspect", image))
    if not isinstance(manifest, dict) or manifest.get("config", {}).get("digest") != local_id:
        raise ValueError("Local image ID does not match the pushed image manifest")
    inspect = json.loads(command("docker", "image", "inspect", local_id))
    if (len(inspect) != 1 or inspect[0].get("Id") != local_id
            or inspect[0].get("Os") != "windows" or inspect[0].get("Architecture") != "amd64"):
        raise ValueError("Windows local image ID or platform could not be verified")
    container = command("docker", "create", "--isolation=hyperv", local_id)
    if not re.fullmatch(r"[0-9a-f]{64}", container):
        raise ValueError("Invalid Docker container identifier")
    try:
        details = json.loads(command("docker", "inspect", container))
        if len(details) != 1 or details[0].get("Image") != inspect[0].get("Id"):
            raise ValueError("Container does not match the inspected image")
        for name, path in FILES.items():
            command("docker", "cp", f"{container}:{path}", str(directory / name))
    finally:
        command("docker", "rm", container)


def file_version(path):
    script = ("$v=(Get-Item -LiteralPath $env:NATIVE_FILE -ErrorAction Stop).VersionInfo;"
              "if (!$v.FileVersion) { throw 'No file version' };"
              "$p=@($v.FileMajorPart,$v.FileMinorPart,$v.FileBuildPart,$v.FilePrivatePart);"
              "if ($p[3] -eq 0) { $p=$p[0..2] }; $p -join '.'")
    version = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                             env={**os.environ, "NATIVE_FILE": str(path)}, check=True, capture_output=True,
                             text=True).stdout.strip()
    if not re.fullmatch(r"\d+(?:\.\d+){2,3}", version):
        raise ValueError(f"Invalid PE version for {path.name}")
    return version


def nuget_matches(lock, fetch):
    data = json.loads(lock.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("dependencies"), dict):
        raise ValueError("Invalid monitoring agent dependency lock")
    packages = set()
    for dependencies in data["dependencies"].values():
        if not isinstance(dependencies, dict):
            raise ValueError("Invalid monitoring agent dependency group")
        for name, entry in dependencies.items():
            if not isinstance(entry, dict):
                raise ValueError(f"Invalid NuGet dependency {name}")
            if entry.get("type") == "Project":
                continue
            version = entry.get("resolved")
            if not isinstance(version, str) or not version:
                raise ValueError(f"Missing NuGet version for {name}")
            packages.add((name, version))
    if not packages:
        raise ValueError("Monitoring agent dependency lock is empty")
    entries = sorted(packages)
    queries = [{"package": {"ecosystem": "NuGet", "name": name}, "version": version}
               for name, version in entries]
    data = json.loads(fetch(OSV + "batch", {"queries": queries}))
    if not isinstance(data, dict) or not isinstance(data.get("results"), list) or len(data["results"]) != len(entries):
        raise ValueError("Invalid OSV batch response")
    matches = []
    for (name, version), query, result in zip(entries, queries, data["results"]):
        if not isinstance(result, dict):
            raise ValueError("Invalid OSV batch result")
        tokens = set()
        while True:
            vulnerabilities = result.get("vulns", [])
            if not isinstance(vulnerabilities, list):
                raise ValueError("Invalid OSV vulnerability list")
            for vuln in vulnerabilities:
                if (not isinstance(vuln, dict) or not isinstance(vuln.get("id"), str)
                        or not re.fullmatch(r"[A-Za-z0-9._-]+", vuln["id"])):
                    raise ValueError("Invalid OSV vulnerability ID")
                detail = json.loads(fetch("https://api.osv.dev/v1/vulns/" + vuln["id"]))
                if not isinstance(detail, dict) or not isinstance(detail.get("aliases", []), list):
                    raise ValueError("Invalid OSV vulnerability details")
                ids = {x for x in [vuln["id"], *detail.get("aliases", [])]
                       if isinstance(x, str) and re.fullmatch(r"CVE-\d{4}-\d+", x)}
                for advisory in sorted(ids or {vuln["id"]}):
                    matches.append((name, version, advisory))
            token = result.get("next_page_token")
            if not token:
                break
            if not isinstance(token, str) or token in tokens:
                raise ValueError("Invalid OSV continuation token")
            tokens.add(token)
            result = json.loads(fetch(OSV, {**query, "page_token": token}))
            if not isinstance(result, dict):
                raise ValueError("Invalid OSV continuation response")
    return entries, matches


def evaluate(image, directory, fetch, nvd, file_version=file_version):
    report = {"image": image, "platform": "windows/amd64", "verdict": "BLOCKED",
              "coverage": "Selected Windows DLL CPEs and monitoring agent build-level NuGet lock; not exhaustive",
              "packages": {}}
    for name in ("metricsextension", "monitoring-agent"):
        file = directory / name
        report["packages"][name] = {
            "version": file_version(file), "sha256": hashlib.sha256(file.read_bytes()).hexdigest(),
            "needsNewVersion": "unknown", "verdict": "BLOCKED", "candidates": [],
            "componentChecks": [],
            "gap": ("Associated versions do not establish linked code or backports; "
                    "native and producer inventory coverage is incomplete"),
        }
    me = report["packages"]["metricsextension"]
    for component, (vendor, product) in CPE.items():
        try:
            version = file_version(directory / component)
            matches = nvd(vendor, product, version)
            me["componentChecks"].append({"component": component, "version": version, "source": "NVD CPE",
                                          "sha256": hashlib.sha256((directory / component).read_bytes()).hexdigest(),
                                          "records": len(matches)})
            me["candidates"].extend({"component": component, "upstreamVersion": version, "advisory": cve,
                                     "source": "NVD CPE", "classification": "POTENTIAL_ASSOCIATION",
                                     "reason": "NVD CPE query association; applicability and backports unverified"}
                                    for cve in matches)
        except (OSError, ValueError, subprocess.SubprocessError, URLError) as error:
            me.setdefault("queryErrors", []).append(f"{component}: {error}")
    agent = report["packages"]["monitoring-agent"]
    try:
        packages, matches = nuget_matches(directory / "agent-lock", fetch)
        agent["componentChecks"].append({"component": "NuGet lock", "source": "OSV NuGet",
                                         "packages": len(packages), "records": len(matches)})
        agent["candidates"].extend({"component": name, "upstreamVersion": version, "advisory": cve,
                                     "source": "OSV NuGet", "classification": "POTENTIAL_ASSOCIATION",
                                     "reason": "Shipped build lock association; executable linkage and backports unverified"}
                                    for name, version, cve in matches)
    except (OSError, ValueError, KeyError, TypeError, URLError) as error:
        agent.setdefault("queryErrors", []).append(f"NuGet lock: {error}")
    return report
