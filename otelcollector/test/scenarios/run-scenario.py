#!/usr/bin/env python3
"""Provision owned hosts, test compatible settings sequentially, and retain resources."""

import argparse
import base64
import copy
from contextlib import contextmanager, ExitStack
from datetime import datetime
from functools import cache
import hashlib
import inspect
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from urllib.parse import urlparse, urlsplit
import uuid

import yaml


ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[2]
sys.path.insert(0, str(REPO / ".pipelines/pr-e2e/scan"))
from scan_trivy import resolve_tag

DIGEST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*@sha256:[0-9a-f]{64}$")
FIXTURE_NAMESPACES = (
    "ama-settings-included-similar", "ama-settings-included", "ama-settings-excluded",
    "ama-settings-auth", "candidate-ksm-allowlist",
)
FIXTURE_NAMESPACE_PATTERN = re.compile(
    r"(?<![a-z0-9-])(?:" + "|".join((*FIXTURE_NAMESPACES, "ama-settings-runner")) + r")(?![a-z0-9-])")


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def save(path, value):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def remaining_time(commands, limit):
    remaining = limit if commands.deadline is None else min(limit, commands.deadline - time.monotonic())
    if remaining <= 0:
        raise RuntimeError("Execution time budget exhausted; only cleanup may continue")
    return remaining


def private_evidence_root(evidence, root=None):
    root = root or evidence
    return root.with_name(root.name + "-private") / evidence.relative_to(root)


def resource_path(base, value, boundary):
    result = (Path(base) / value).resolve()
    if not result.is_relative_to(Path(boundary).resolve()) or not result.is_file():
        raise ValueError(f"Resource path must be an existing file inside {boundary}: {value}")
    return result


def compatible(scenario, variant):
    return (set(variant["requires"]["clusterFeatures"]) <= set(scenario["clusterFeatures"])
            and set(variant["platforms"]) <= set(scenario["platforms"]))


def scenario_settings(scenario, variants):
    selected = scenario["settingsVariants"]
    excluded = scenario.get("excludeSettingsVariants", [])
    if selected == ["*"]:
        return [name for name, variant in variants.items()
                if compatible(scenario, variant) and name not in excluded]
    if excluded:
        raise ValueError(f"{scenario['id']}: excludeSettingsVariants requires the wildcard selector")
    if "*" in selected:
        raise ValueError(f"{scenario['id']}: wildcard must be the only settings selector")
    return selected


def catalog(settings):
    document = load(settings / "catalog.json")
    lifecycle = document["lifecycle"]
    reset_configmaps = lifecycle.get("resetConfigMaps")
    settings_configmap = lifecycle.get("settingsConfigMap")
    if (not isinstance(reset_configmaps, list) or not reset_configmaps
            or any(not isinstance(name, str) or not name for name in reset_configmaps)
            or len(set(reset_configmaps)) != len(reset_configmaps)
            or settings_configmap not in reset_configmaps
            or not isinstance(lifecycle.get("namespace"), str) or not lifecycle["namespace"]):
        raise ValueError("Invalid settings reset/restore lifecycle")
    variants = {}
    for row in document["variants"]:
        if row["id"] in variants:
            raise ValueError("Settings variant IDs must be unique")
        variant = dict(row)
        for field in ("configmaps", "customResources"):
            variant[field] = [resource_path(settings / row["id"], p, settings.parents[3])
                              for p in variant.get(field, [])]
        variants[row["id"]] = variant
    return variants, lifecycle


def health_suites():
    template = REPO / "otelcollector/test/testkube/testkube-test-crs.yaml"
    suites = []
    for document in yaml.safe_load_all(template.read_text(encoding="utf-8-sig")):
        if not document or document.get("kind") != "TestWorkflow":
            continue
        name = document.get("metadata", {}).get("name", "")
        commands = [
            shlex.split(line.strip())
            for step in document.get("spec", {}).get("steps", [])
            for line in step.get("shell", "").splitlines()
            if line.strip().startswith("ginkgo run ")
        ]
        if not commands:
            continue
        if (not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name) or len(commands) != 1
                or commands[0][-1] != f"./{name}"):
            raise ValueError(f"Invalid health TestWorkflow/suite definition: {name}")
        suites.append(name)
    if not suites or len(set(suites)) != len(suites):
        raise ValueError("Health TestWorkflow names must be nonempty and unique")
    return suites


def validate_build_images(config):
    containers = config["containerRoles"]
    sources = config["tagSources"]
    required = config["requiredByPlatform"]
    source_roles = {source["component"] for source in sources}
    requirements = (
        {role for roles in required.values() for role in roles}
        | {role for roles in config["requiredOnEveryNode"].values() for role in roles}
        | set(config["requiredInCluster"])
    )
    if (len({(source["component"], source["environment"]) for source in sources}) != len(sources)
            or requirements != source_roles or not set(containers.values()) <= requirements):
        raise ValueError("Build image roles, tag sources, and runtime requirements must agree")


def validate_matrix(document, variants, check_paths=True):
    validate_build_images(document["buildImages"])
    ids = set()
    for row in document["scenarios"]:
        if row["id"] in ids:
            raise ValueError(f"Duplicate scenario: {row['id']}")
        ids.add(row["id"])
        features = set(row["clusterFeatures"])
        if "windows" in row["platforms"] and features & {"cilium", "http-proxy", "kubenet"}:
            raise ValueError(f"{row['id']}: unsupported Windows network combination")
        if ("windows" in row["platforms"]) != ("windows" in features):
            raise ValueError(f"{row['id']}: Windows platform/feature mismatch")
        if check_paths and not row.get("blockedReason"):
            resource_path(ROOT, row["cluster"], ROOT)
        label_filter(row)
        for name in scenario_settings(row, variants):
            if name not in variants or not compatible(row, variants[name]):
                raise ValueError(f"{row['id']}: incompatible or absent settings variant {name}")
            label_filter(row, variants[name])
    # A wildcard exclusion shards variants to another cluster; it must not drop coverage.
    for row in document["scenarios"]:
        for name in row.get("excludeSettingsVariants", []):
            if not any(name in other["settingsVariants"] for other in document["scenarios"]
                       if other is not row and not other.get("blockedReason")):
                raise ValueError(f"{row['id']}: excluded settings variant {name} runs in no other scenario")
    return document


def select_version(document, scenario=None):
    scoped_secrets = scenario is not None and "secrets-watch-enforcement" in scenario["clusterFeatures"]
    rows = [r for r in document.get("values", document.get("orchestrators", []))
            if scoped_secrets or (not r.get("isPreview")
            and "KubernetesOfficial" in r.get("capabilities", {}).get(
                "supportPlan", ["KubernetesOfficial"]))]
    eligible = []
    previews = []
    for row in rows:
        if not scoped_secrets and not (row.get("isDefault") or row.get("default")):
            continue
        versions = row.get("patchVersions", {})
        if not versions and row.get("orchestratorVersion"):
            versions = {row["orchestratorVersion"]: {}}
        for version in versions:
            if re.fullmatch(r"\d+\.\d+\.\d+", version):
                key = tuple(map(int, version.split(".")))
                if not scoped_secrets or key >= (1, 37, 0):
                    eligible.append(key)
                    if scoped_secrets and row.get("isPreview") is True:
                        previews.append(key)
    if not eligible:
        if scoped_secrets:
            raise ValueError("Unsupported scenario: secret watch enforcement requires an explicitly supported "
                             "regional Kubernetes >=1.37 version")
        raise ValueError("Region returned no stable official default Kubernetes version")
    return ".".join(map(str, max(previews or eligible)))


def version_key(version):
    if not re.fullmatch(r"\d+\.\d+\.\d+", version or ""):
        raise ValueError(f"Invalid Kubernetes version: {version}")
    return tuple(map(int, version.split(".")))


def windows_image_compatible(host, image):
    # The approved 2022 collector also supports process isolation on 2025 hosts.
    return (".".join(host.split(".")[:3]), ".".join(image.split(".")[:3])) in {
        ("10.0.17763", "10.0.17763"), ("10.0.20348", "10.0.20348"),
        ("10.0.26100", "10.0.20348"),
    }


def image_mapping(images, platforms, features, pools, image_config):
    identities = set()
    for image in images:
        if not DIGEST.fullmatch(image.get("ref", "")):
            raise ValueError("Every build image must be pinned by sha256 digest")
        if image.get("manifestRef") and not DIGEST.fullmatch(image["manifestRef"]):
            raise ValueError("Build image manifestRef must be digest pinned")
        identity = (image.get("name"), image.get("os"), image.get("arch"), image.get("osVersion"))
        if identity in identities:
            raise ValueError(f"Duplicate build image platform entry: {identity}")
        identities.add(identity)
        if image.get("os") == "windows" and not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", image.get("osVersion", "")):
            raise ValueError("Windows build images require an explicit four-part osVersion")
    required = {(component, system)
                for system in platforms
                for component in image_config["requiredByPlatform"].get(system, [])}
    mapping = {}
    for component, system in required:
        matches = [i for i in images if i["name"] == component and i["os"] == system]
        if not matches or not any(i.get("arch") == "amd64" for i in matches):
            raise ValueError(f"Missing build image {component}/{system}/amd64")
        if system == "linux" and "arm64" in features and not any(i.get("arch") == "arm64" for i in matches):
            raise ValueError(f"Missing build image {component}/linux/arm64")
        refs = {i.get("manifestRef", i["ref"]) for i in matches}
        if len(refs) != 1:
            raise ValueError(f"{component}/{system} needs a common pinned multi-platform manifestRef")
        mapping[(component, system)] = refs.pop()
    families = {"Windows2019": "10.0.17763", "Windows2022": "10.0.20348", "Windows2025": "10.0.26100"}
    for pool in pools:
        if pool["osType"] == "Windows":
            family = families[pool["osSKU"]]
            for component in image_config["requiredByPlatform"].get("windows", []):
                if not any(image["name"] == component and image["os"] == "windows"
                           and image["arch"] == pool["architecture"]
                           and windows_image_compatible(family, image.get("osVersion", ""))
                           for image in images):
                    raise ValueError(
                        f"Missing {component} Windows build image for pool {pool['name']}/{pool['osSKU']}")
    return images, mapping


def pin_workloads(documents, mapping, container_roles):
    documents = [doc for doc in documents if not (
        doc and doc.get("kind") == "DaemonSet" and doc["metadata"]["name"] == "ama-metrics-win-node"
        and ("collector", "windows") not in mapping)]
    found = set()
    for doc in documents:
        if not doc or doc.get("kind") not in {"Deployment", "DaemonSet", "StatefulSet", "Job"}:
            continue
        spec = doc["spec"]["template"]["spec"]
        system = "windows" if doc["metadata"]["name"] == "ama-metrics-win-node" else "linux"
        for container in spec.get("containers", []) + spec.get("initContainers", []):
            component = container_roles.get(container["name"])
            if component:
                key = (component, system)
                if key not in mapping:
                    raise ValueError(f"No build image for {key}")
                container["image"] = mapping[key]
                found.add(key)
    if found != set(mapping):
        raise ValueError(f"Rendered chart did not contain all build components: {set(mapping) - found}")
    return documents


def clean_resource(document):
    result = copy.deepcopy(document)
    result.pop("status", None)
    metadata = result["metadata"]
    for key in ("uid", "resourceVersion", "creationTimestamp", "generation", "managedFields"):
        metadata.pop(key, None)
    annotations = metadata.get("annotations", {})
    annotations.pop("kubectl.kubernetes.io/last-applied-configuration", None)
    if not annotations:
        metadata.pop("annotations", None)
    return result


class CommandTimeout(RuntimeError):
    pass


class Commands:
    def __init__(self, evidence):
        self.evidence = evidence
        evidence.mkdir(parents=True, exist_ok=True)
        history = evidence / "commands.json"
        self.stages = load(history) if history.exists() else []
        self.deadline = None

    def run(self, args, *, cwd=None, env=None, data=None, json_output=False, private=False, timeout_seconds=7200):
        executable = shutil.which(str(args[0]))
        if not executable:
            raise RuntimeError(f"Required executable missing: {args[0]}")
        start = time.monotonic()
        timeout = min(timeout_seconds, self.deadline - start) if self.deadline is not None else timeout_seconds
        if timeout <= 0:
            raise RuntimeError("Execution time budget exhausted; only cleanup may continue")
        try:
            with ExitStack() as stack:
                command_env = env if env is not None else os.environ
                if args[0] == "az" and command_env.get("SCENARIO_AZ_ISOLATE") == "true":
                    profile = stack.enter_context(tempfile.TemporaryDirectory(
                        prefix=".az-command-", dir=command_env["AGENT_TEMPDIRECTORY"]))
                    env = {**command_env, "SCENARIO_AZ_COMMAND_DIR": profile}
                completed = subprocess.run([executable, *map(str, args[1:])], cwd=cwd or REPO,
                                           env=env, input=data, text=True, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired as failure:
            raise CommandTimeout(f"Command timed out: {args[0]} {args[1]}") from failure
        record = {"command": list(map(str, args)), "seconds": round(time.monotonic() - start, 3),
                  "exitCode": completed.returncode}
        self.stages.append(record)
        save(self.evidence / "commands.json", self.stages)
        if not private:
            with (self.evidence / "commands.log").open("a", encoding="utf-8") as log:
                log.write(json.dumps(record) + "\n" + completed.stdout + completed.stderr + "\n")
        if completed.returncode:
            detail = "(private command; output redacted)" if private else completed.stderr[-6000:]
            if private and list(args[:4]) == ["az", "deployment", "group", "create"]:
                diagnostic = completed.stderr
                for name, value in (env or os.environ).items():
                    if value and re.search(r"password|token|secret|key", name, re.IGNORECASE):
                        diagnostic = diagnostic.replace(value, "[REDACTED]")
                (self.evidence / "deployment-error.txt").write_text(diagnostic, encoding="utf-8")
                detail = diagnostic[-6000:]
            raise RuntimeError(f"Command failed ({completed.returncode}): {args[0]} {args[1]}: {detail}")
        return json.loads(completed.stdout) if json_output else completed.stdout


RBAC_MONITORING_DATA_READER = "b0d8363b-8ddd-447d-831f-62ca05bff136"
RBAC_AUTH_RETRY_TIMEOUT = 600


def persistent_identity(scenario):
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", scenario):
        raise ValueError("Invalid persistent scenario identity")
    owner = str(uuid.uuid5(uuid.NAMESPACE_URL, "ama-metrics-persistent:" + scenario))
    return "ama-e2e-persistent-" + scenario, owner


class Host:
    def __init__(self, args, scenario, commands):
        self.args, self.scenario, self.commands = args, scenario, commands
        self.private_evidence = private_evidence_root(args.evidence)
        self.private_evidence.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.kubeconfig = self.private_evidence / "kubeconfig"
        self.receipt_path = args.evidence / "ownership.json"
        self.receipt = None
        self.reused = False
        self.network_probe_name = "scenario-network-probe-" + hashlib.sha256(
            args.run_id.encode("utf-8")).hexdigest()[:16]
        self.created_network_probe_monitor = False
        self.current_kubernetes_version = None

    def az(self, *args, **kwargs):
        return self.commands.run(["az", *args, "--subscription", self.args.subscription,
                                  "--only-show-errors"], **kwargs)

    def deploy_group(self, *args, **kwargs):
        args = list(args)
        name_index = args.index("--name") + 1
        args[name_index] += "-" + uuid.uuid4().hex
        name = args[name_index]
        group = args[args.index("--resource-group") + 1]
        deadline = time.monotonic() + 7200
        if self.commands.deadline is not None:
            deadline = min(deadline, self.commands.deadline)
        options = dict(kwargs, json_output=False, timeout_seconds=600)
        self.az(*args, "--no-wait", **options)
        while time.monotonic() < deadline:
            deployment = self.az("deployment", "group", "show", "--resource-group", group,
                                 "--name", name, json_output=True, private=kwargs.get("private", False),
                                 timeout_seconds=min(120, deadline - time.monotonic()))
            properties = deployment.get("properties") or {}
            state = properties.get("provisioningState")
            if state == "Succeeded":
                return deployment if kwargs.get("json_output") else json.dumps(deployment)
            if state in ("Failed", "Canceled"):
                details = json.dumps(properties.get("error") or {}).casefold()
                if ("microsoft.authorization/roleassignments/write" in details
                        and ("authorizationfailed" in details or "authorization failed" in details)):
                    raise RuntimeError("Deployment failed: AuthorizationFailed on Microsoft.Authorization/roleAssignments/write")
                raise RuntimeError(f"Deployment {name} ended in {state}; inspect Azure deployment operations")
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(15, remaining))
        raise RuntimeError(f"Deployment {name} did not reach a terminal state before the deadline")

    def az_with_rbac_retry(self, *args, **kwargs):
        # Role assignments granted to the runner can take minutes to propagate.
        deploy = self.deploy_group if tuple(args[:3]) == ("deployment", "group", "create") else self.az
        deadline = time.monotonic() + RBAC_AUTH_RETRY_TIMEOUT
        while True:
            try:
                return deploy(*args, **kwargs)
            except RuntimeError as failure:
                message = str(failure).casefold()
                if ("microsoft.authorization/roleassignments/write" not in message
                        or "authorizationfailed" not in message or time.monotonic() >= deadline):
                    raise
            print("Retrying role-assignment authorization failure in 30s", flush=True)
            time.sleep(remaining_time(self.commands, 30))

    def kube(self, *args, **kwargs):
        return self.commands.run([getattr(self.args, "kubectl", "kubectl"),
                                  "--kubeconfig", str(self.kubeconfig), *args], **kwargs)

    def remove_kubeconfig(self):
        if not getattr(self, "workflow_unsettled", False):
            self.kubeconfig.unlink(missing_ok=True)

    def provision(self, env, expected_pools=None):
        if self.receipt_path.exists() or self.kubeconfig.exists():
            raise ValueError("An ownership receipt or kubeconfig already exists; cleanup that execution first")
        name, owner = persistent_identity(self.scenario["id"])
        existing = self.persistent_state(env, expected_pools)
        if existing:
            self.reused = True
            save(self.receipt_path, self.receipt)
            save(self.args.evidence / "deployment.json", existing)
            return existing
        if {"private-api", "ampls", "secrets-watch-enforcement"} & set(self.scenario["clusterFeatures"]):
            raise RuntimeError("This scenario's retained fixture is missing; refusing to recreate it")
        self.receipt = {"subscription": self.args.subscription, "resourceGroup": name,
                        "runId": owner, "scenario": self.scenario["id"], "token": owner}
        save(self.receipt_path, self.receipt)
        if self.az("group", "exists", "--name", name).strip() == "false":
            self.az("group", "create", "--name", name, "--location", self.args.location,
                    "--tags", f"scenario-token={owner}", f"scenario-run={owner}",
                    f"scenario={self.scenario['id']}", "owner=ama-metrics-e2e")
        env = dict(env, SCENARIO_RUN_NAME=owner)
        deploy = self.az_with_rbac_retry
        if "custom-ca" in self.scenario["clusterFeatures"]:
            # The proxy VM mints its CA first; the cluster deployment then trusts it.
            prepared = deploy(
                "deployment", "group", "create", "--resource-group", name,
                "--name", "scenario-proxy-bootstrap", "--parameters", str(ROOT / self.scenario["cluster"]),
                env=dict(env, SCENARIO_PROXY_BOOTSTRAP_ONLY="true"),
                json_output=True, private=True)
            vm = prepared["properties"]["outputs"]["proxyVmName"]["value"]
            command = self.az(
                "vm", "run-command", "show", "--resource-group", name, "--vm-name", vm,
                "--name", "proxy-bootstrap", "--expand", "instanceView", json_output=True, private=True)
            view = command.get("instanceView") or {}
            if view.get("executionState") != "Succeeded" or view.get("exitCode") != 0:
                raise RuntimeError("Proxy CA bootstrap did not complete successfully")
            env = dict(env, SCENARIO_PROXY_BOOTSTRAP_ONLY="false",
                       SCENARIO_PROXY_TRUST_CERTIFICATE=view["output"].strip())
        result = deploy(
            "deployment", "group", "create", "--resource-group", name,
            "--name", "scenario", "--parameters", str(ROOT / self.scenario["cluster"]),
            env=env, json_output=True, private=True)
        outputs = {key: value["value"] for key, value in result["properties"]["outputs"].items()}
        self.receipt["managedGroups"] = sorted({outputs["nodeResourceGroupName"], outputs["amwManagedResourceGroupName"]})
        save(self.receipt_path, self.receipt)
        save(self.args.evidence / "deployment.json", outputs)
        return outputs

    def persistent_state(self, env, expected_pools, supported_versions=None):
        if not expected_pools:
            raise ValueError("Persistent reuse requires the preflighted pool inventory")
        name, owner = persistent_identity(self.scenario["id"])
        if self.az("group", "exists", "--name", name).strip() == "false":
            return None
        self.receipt = {"subscription": self.args.subscription, "resourceGroup": name,
                        "runId": owner, "scenario": self.scenario["id"], "token": owner}

        clusters = self.az("aks", "list", "--resource-group", name, json_output=True)
        if not clusters:
            return None
        if len(clusters) != 1:
            raise ValueError("Persistent resource group must contain exactly one cluster")
        deployments = self.az("deployment", "group", "list", "--resource-group", name, json_output=True)
        candidates = sorted((row for row in deployments
                             if re.fullmatch(r"scenario(?:-[0-9a-f]{32})?", row.get("name", ""))),
                            key=lambda row: row["properties"]["timestamp"])
        if not candidates or candidates[-1]["properties"].get("provisioningState") != "Succeeded":
            raise ValueError("Persistent scenario deployment is missing or not successful")
        deployment = self.az("deployment", "group", "show", "--resource-group", name,
                             "--name", candidates[-1]["name"], json_output=True)
        outputs = {key: value["value"] for key, value in deployment["properties"]["outputs"].items()}
        cluster = self.az("aks", "show", "--resource-group", name, "--name", outputs["clusterName"],
                          json_output=True)
        current_version = cluster.get("kubernetesVersion")
        requested_version = env["SCENARIO_KUBERNETES_VERSION"]
        upgradeable_secret_watch = (
            "secrets-watch-enforcement" in self.scenario["clusterFeatures"]
            and version_key(current_version) < version_key(requested_version))
        verify_secret_watch_version(
            self.scenario, {"kubernetesVersion": requested_version} if upgradeable_secret_watch else cluster)
        if current_version != requested_version and not upgradeable_secret_watch:
            if ("secrets-watch-enforcement" in self.scenario["clusterFeatures"]
                    or current_version not in (supported_versions or set())):
                raise ValueError("Persistent AKS cluster does not match the retained deployment contract")
        self.current_kubernetes_version = current_version
        if (cluster.get("provisioningState") != "Succeeded"
                or (cluster.get("powerState") or {}).get("code") != "Running"):
            raise ValueError("Persistent AKS cluster is not running")
        if "cilium" in self.scenario["clusterFeatures"]:
            verify_cilium_profile(cluster)
        verify_pool_configuration(expected_pools, cluster.get("agentPoolProfiles") or [])
        self.receipt["managedGroups"] = sorted({outputs["nodeResourceGroupName"], outputs["amwManagedResourceGroupName"]})
        return outputs

    def retain(self):
        if self.receipt is None and not self.receipt_path.exists():
            self.remove_kubeconfig()
            return {"retained": False, "reason": "No ownership receipt"}
        try:
            if self.receipt is None:
                self.receipt = load(self.receipt_path)
            group = self.receipt["resourceGroup"]
            if self.az("group", "exists", "--name", group).strip() == "false":
                result = {"retained": False, "resourceGroup": group, "managedResourceGroups": []}
            else:
                managed = self.receipt.get("managedGroups", [])
                inventory = [{"name": name, "resources": self.az(
                    "resource", "list", "--resource-group", name, "--query",
                    "[].{id:id,name:name,type:type,location:location}", json_output=True, private=True)}
                    for name in [group, *managed]]
                result = {
                    "retained": True, "subscription": self.args.subscription, "resourceGroup": group,
                    "runId": getattr(self.args, "run_id", self.receipt.get("runId")),
                    "scenario": self.receipt.get("scenario"), "managedResourceGroups": managed,
                    "inventory": inventory,
                }
            save(self.args.evidence / "retained-resources.json", result)
            return result
        finally:
            self.remove_kubeconfig()

def vm_script(host, name, script):
    response = host.az(
        "vm", "run-command", "invoke", "--resource-group", host.receipt["resourceGroup"],
        "--name", name, "--command-id", "RunShellScript", "--scripts", script,
        json_output=True, private=True, timeout_seconds=300)
    streams = []
    for row in response.get("value", []):
        if row.get("code") == "ComponentStatus/StdOut/succeeded":
            streams.append(row["message"])
        elif row.get("code") == "ProvisioningState/succeeded":
            match = re.search(r"\[stdout\]\r?\n(.*?)\r?\n\[stderr\](?:\r?\n|$)",
                              row["message"], re.DOTALL)
            if match:
                streams.append(match[1])
    stdout = "\n".join(streams)
    values = re.findall(r"^SCENARIO_RESULT=(.+)$", stdout, re.MULTILINE)
    if len(values) != 1:
        raise RuntimeError("Owned VM command did not return one successful scenario result")
    return json.loads(values[0])


@cache
def ginkgo_labels(source):
    root = source / "otelcollector/test/ginkgo-e2e"
    text = (root / "utils/constants.go").read_text()
    known = set(re.findall(r'^\s+\w+\s+=\s+"([^"]+)"', text, re.MULTILINE))
    for path in root.rglob("*_test.go"):
        for arguments in re.findall(r"\bLabel\(([^)]*)\)", path.read_text()):
            known.update(re.findall(r'"([^"]+)"', arguments))
    return known


def label_filter(scenario, variant=None):
    known = ginkgo_labels(REPO)
    allowed = set(scenario["ginkgoLabels"])
    if variant:
        labels = variant["ginkgoLabels"]
        if not labels:
            raise ValueError("A settings slot requires explicit Ginkgo labels; empty must not run all tests")
        if set(labels) - known:
            raise ValueError(f"Unknown settings Ginkgo labels: {set(labels) - known}")
        return " || ".join(labels)
    if allowed - known:
        raise ValueError(f"Unknown cluster Ginkgo labels: {allowed - known}")
    denied = sorted(known - allowed)
    return "!(" + " || ".join(denied) + ")" if denied else ""


def settings_workflow(variant):
    template = variant.get("workflow")
    if not template or not re.fullmatch(r"[a-z0-9][a-z0-9-]*\.yaml", template):
        raise ValueError(f"{variant['id']}: an existing ConfigTests workflow template is required")
    path = resource_path(REPO / "otelcollector/test/testkube/config-processing-test-crs",
                         template, REPO)
    names = [doc["metadata"]["name"] for doc in yaml.safe_load_all(path.read_text())
             if doc and doc.get("kind") == "TestWorkflow"]
    common = set(names) & {"configprocessingcommon", "configprocessingcommonv2", "configprocessingmipfalse"}
    if len(common) == 1:
        return template, common.pop()
    if len(names) == 1:
        return template, names[0]
    raise ValueError(f"{variant['id']}: ambiguous workflow template; an explicit case is required")


def workflow_result(destination, workflow):
    result = load(destination / "testkube-results-ConfigTests.json")
    if result.get("status") != "passed" or len(result.get("executions", [])) != 1:
        raise RuntimeError("TestKube result did not explicitly pass for the one submitted execution")
    row = result["executions"][0]
    return {"workflow": workflow, "executionId": row["execution_id"], "status": "passed",
            "artifacts": row["artifact_dir"]}


def render_workflow(source, workflow, sha, image, label_filter=None, expectations=None):
    matches = [
        item for item in yaml.safe_load_all(source)
        if item and item.get("kind") == "TestWorkflow"
        and item.get("metadata", {}).get("name") == workflow
    ]
    if len(matches) != 1:
        raise ValueError("select exactly one existing TestWorkflow by metadata.name")
    document = matches[0]
    spec = document["spec"]
    if "use" in spec:
        raise ValueError("workflow must define its content, steps and pod inline")
    container_defaults = spec.get("container", {})
    spec["content"]["git"]["revision"] = sha
    spec.setdefault("pod", {}).setdefault("nodeSelector", {}).update({
        "kubernetes.io/os": "linux", "kubernetes.io/arch": "amd64",
    })
    spec["pod"].setdefault("labels", {})["azure.workload.identity/use"] = "true"
    spec["pod"]["serviceAccountName"] = "testkube-api-server-tests-job"
    paths = spec["content"]["git"].setdefault("paths", [])
    if "otelcollector/test/scenarios/settings" not in paths:
        paths.append("otelcollector/test/scenarios/settings")
    runs = 0
    for step in spec["steps"]:
        shell = step.get("shell", "")
        lines = shell.splitlines()
        for index, line in enumerate(lines):
            if not line.strip().startswith("ginkgo run "):
                continue
            if "{{" in line or "}}" in line:
                raise ValueError("unsupported workflow template expression")
            args = shlex.split(line)
            suite = args[-1]
            if not re.fullmatch(r"\./[A-Za-z][A-Za-z0-9]*", suite):
                raise ValueError("workflow must select an existing Ginkgo suite")
            options = []
            offset = 2
            while offset < len(args) - 1:
                arg = args[offset]
                if arg in {"--json-report", "--junit-report", "--label-filter"}:
                    value = args[offset + 1]
                    offset += 2
                    if arg == "--label-filter" and label_filter is None:
                        options.extend([arg, value])
                    continue
                if arg.startswith("--label-filter=") and label_filter is not None:
                    offset += 1
                    continue
                if not arg.startswith(("--json-report=", "--junit-report=")) and arg != "--fail-on-empty":
                    options.append(arg)
                offset += 1
            if label_filter is not None:
                if not label_filter.strip():
                    raise ValueError("label override cannot be empty")
                options.extend(["--label-filter", label_filter])
            if suite == "./querymetrics" and "--fail-fast" not in options:
                options.append("--fail-fast")
            options.extend(["--fail-on-empty", "--json-report=/data/reports/ginkgo.json",
                            "--junit-report=/data/reports/junit.xml", "."])
            lines[index] = (
                "go run github.com/onsi/ginkgo/v2/ginkgo@"
                "\"$(go list -m github.com/onsi/ginkgo/v2 | cut -d ' ' -f 2)\" run "
                + shlex.join(options)
            )
            container = dict(container_defaults)
            container.update(step.get("container", {}))
            step["container"] = container
            container["image"] = image
            container["workingDir"] = "/data/repo/otelcollector/test/ginkgo-e2e/" + suite[2:]
            env = container.setdefault("env", [])
            # Node-local Go caches skip ~4 min of module download and compile per execution;
            # the cache is trusted across runs on these dedicated clusters. ponytail: unbounded; prune if disk fills.
            values = {"GOTOOLCHAIN": "local", "GOFLAGS": "-mod=readonly",
                      "GOMODCACHE": "/ama-e2e-gocache/mod", "GOCACHE": "/ama-e2e-gocache/build"}
            container["volumeMounts"] = [mount for mount in container.get("volumeMounts", [])
                                         if mount["name"] != "ama-e2e-gocache"]
            container["volumeMounts"].append({"name": "ama-e2e-gocache", "mountPath": "/ama-e2e-gocache"})
            volumes = spec["pod"].setdefault("volumes", [])
            if not any(volume["name"] == "ama-e2e-gocache" for volume in volumes):
                volumes.append({"name": "ama-e2e-gocache",
                                "hostPath": {"path": "/var/lib/ama-e2e-gocache", "type": "DirectoryOrCreate"}})
            if suite == "./operator":
                values["EXPECT_OPERATOR_HTTPS"] = "true"
            if suite == "./querymetrics":
                values["SCENARIO_PROBE_IMAGE"] = image
            values.update(expectations or {})
            env[:] = [item for item in env if item["name"] not in values]
            env.extend({"name": name, "value": value} for name, value in values.items())
            if suite == "./querymetrics":
                pod_fields = {"SCENARIO_POD_NAME": "metadata.name",
                              "SCENARIO_POD_NAMESPACE": "metadata.namespace",
                              "SCENARIO_POD_UID": "metadata.uid"}
                env[:] = [item for item in env if item["name"] not in pod_fields]
                env.extend({"name": name, "valueFrom": {"fieldRef": {"fieldPath": field}}}
                           for name, field in pod_fields.items())
            runs += 1
        if "go run github.com/onsi/ginkgo/v2/ginkgo@" in "\n".join(lines):
            step["shell"] = "mkdir -p /data/reports\n" + "\n".join(
                line for line in lines if line.strip() != "mkdir -p /data/reports"
            ) + "\n"
    if runs != 1:
        raise ValueError("workflow must contain exactly one Ginkgo invocation")
    spec["steps"] = [step for step in spec["steps"] if "artifacts" not in step]
    spec["steps"].append({
        "name": "Retain Ginkgo evidence", "condition": "always",
        "artifacts": {"workingDir": "/data/reports", "paths": ["**/*"]},
    })
    return document


INTERRUPT = {"depth": 0, "pending": None}


@contextmanager
def defer_interrupt():
    # A cancel sends one TERM; raising mid-restore strands the workflow hold, so raise after cleanup instead.
    INTERRUPT["depth"] += 1
    try:
        yield
    finally:
        INTERRUPT["depth"] -= 1
        pending = None
        if not INTERRUPT["depth"]:
            pending, INTERRUPT["pending"] = INTERRUPT["pending"], None
    if pending:
        raise RuntimeError(f"Scenario interrupted by signal {pending}")


def interrupted(signum, frame):
    if INTERRUPT["depth"]:
        INTERRUPT["pending"] = signum
        return
    raise RuntimeError(f"Scenario interrupted by signal {signum}")


def abort_orphaned_executions(host):
    # A run abandoned before bootstrap_testkube leaves no TestKube to abort.
    if not host.kube("get", "namespace", "testkube", "--ignore-not-found", "-o", "name").strip():
        return
    env = dict(os.environ, KUBECONFIG=str(host.kubeconfig))
    if getattr(host.args, "tools_bin", None):
        env["PATH"] = os.pathsep.join([str(host.args.tools_bin), env.get("PATH", "")])
    terminal = {"passed", "failed", "aborted", "canceled", "cancelled", "timeout", "skipped"}
    deadline = time.monotonic() + 300
    while True:
        executions = host.commands.run([host.args.kubectl, "testkube", "get", "testworkflowexecution",
                                        "--output", "json"], env=env, json_output=True, private=True)
        if not isinstance(executions, list):
            raise RuntimeError("Cannot list TestKube executions; refusing to take over the stale hold")
        active = [execution for execution in executions
                  if (execution.get("result") or {}).get("status") not in terminal]
        if not active:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError("Orphaned TestKube executions still running: "
                               + ", ".join(str(execution.get("id")) for execution in active))
        for execution in active:
            print(f"Aborting orphaned TestKube execution {execution.get('id')} "
                  f"({(execution.get('workflow') or {}).get('name')}, "
                  f"{(execution.get('result') or {}).get('status')})", flush=True)
            try:
                host.commands.run([host.args.kubectl, "testkube", "abort", "testworkflowexecution",
                                   str(execution["id"])], env=env, private=True)
            except RuntimeError as failure:
                print(f"Abort of {execution.get('id')} failed: {failure}; rechecking", flush=True)
        time.sleep(10)


def terminal_execution(result, execution_id, workflow):
    return (isinstance(result, dict) and isinstance(result.get("workflow"), dict)
            and isinstance(result.get("result"), dict)
            and result.get("id") == execution_id and result["workflow"].get("name") == workflow
            and result["result"].get("status") in
            ("passed", "failed", "aborted", "canceled"))


def redact_failure(message, secrets=()):
    # ponytail: pattern redaction plus known env values; a test echoing an unlabeled secret from elsewhere still leaks.
    values = [*secrets, *(value for name, value in os.environ.items()
                          if re.search(r"TOKEN|SECRET|PASSWORD|KEY|CREDENTIAL", name, re.IGNORECASE))]
    for value in sorted({v for v in values if isinstance(v, str) and len(v) >= 4}, key=len, reverse=True):
        message = message.replace(value, "[redacted]")
    message = re.sub(r"(?i)\b([\w.-]*(?:password|passwd|secret|token|key|credential|signature|sig|auth\w*)[\w.-]*)"
                     r"(\s*[=:]\s*)(\"?)(?:bearer\s+)?[^\s\"]+", r"\1\2\3[redacted]", message)
    message = re.sub(r"(?i)\bbearer\s+\S+", "Bearer [redacted]", message)
    message = re.sub(r"\beyJ[\w-]+\.[\w-]+\.[\w-]*", "[redacted]", message)
    message = re.sub(r"://[^/\s@]+@", "://[redacted]@", message)
    message = re.sub(r"\?[^\s\"']+", "?[redacted]", message)
    return " ".join(message.replace("##", "#").split())[:2000]


def public_testkube_reports(private_artifacts, staged_artifacts, *, workflow=None, secrets=()):
    reports = [path for path in private_artifacts.rglob("ginkgo.json") if path.is_file()]
    if len(reports) != 1:
        raise RuntimeError("Expected one Ginkgo report")
    try:
        suites = load(reports[0])
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise RuntimeError("Invalid Ginkgo report") from None
    if not isinstance(suites, list) or not suites or not all(isinstance(suite, dict) for suite in suites):
        raise RuntimeError("Invalid Ginkgo report")
    failures = {"failed", "aborted", "panicked", "interrupted", "timedout"}
    output = ET.Element("testsuites")
    sanitized, passed = [], set()
    reports_passed = True
    for suite in suites:
        name = str(suite.get("SuiteDescription") or "suite")
        reports_passed &= suite.get("SuiteSucceeded") is True
        xml_suite = ET.SubElement(output, "testsuite", {"name": name})
        specs = []
        for spec in suite.get("SpecReports") or []:
            state = str(spec.get("State"))
            groups = [str(text) for text in spec.get("ContainerHierarchyTexts") or []]
            leaf = str(spec.get("LeafNodeText") or spec.get("LeafNodeType") or "spec")
            runtime = spec.get("RunTime") if type(spec.get("RunTime")) is int else 0
            safe = {"State": state, "LeafNodeType": spec.get("LeafNodeType"), "LeafNodeText": leaf,
                    "ContainerHierarchyTexts": groups, "RunTime": runtime}
            case = ET.SubElement(xml_suite, "testcase", {
                "name": " ".join([*groups, leaf]), "classname": name, "status": state,
                "time": f"{runtime / 10**9:.3f}"})
            if state in failures:
                message = redact_failure(str((spec.get("Failure") or {}).get("Message") or "Test failed"), secrets)
                safe["Failure"] = {"Message": message}
                ET.SubElement(case, "failure", {"message": message, "type": state})
                print("Failure: " + message, flush=True)
                reports_passed = False
            elif state in {"skipped", "pending"}:
                ET.SubElement(case, "skipped")
            elif state == "passed" and spec.get("LeafNodeType") == "It":
                passed.add(leaf)
            specs.append(safe)
        sanitized.append({"SuiteDescription": name, "SuiteSucceeded": suite.get("SuiteSucceeded") is True,
                          "SpecReports": specs})
    if workflow == "operator" and not {
            "serves the target allocator port 8080 only on localhost",
            "keeps the liveness probe endpoint reachable on the pod IP in HTTPS mode"} <= passed:
        raise RuntimeError("Operator hardening specs did not both pass")
    staged_artifacts.mkdir(parents=True, exist_ok=True)
    save(staged_artifacts / "ginkgo.json", sanitized)
    (staged_artifacts / "junit.xml").write_text(ET.tostring(output, encoding="unicode"), encoding="utf-8")
    return reports_passed and bool(passed)


def publish_testkube_evidence(destination, workflow, host=None, env=None, *, evidence_root=None):
    private_base = private_evidence_root(destination, evidence_root if host is None else host.args.evidence)
    submissions = list((private_base / "testkube-executions" / "ConfigTests" / workflow).glob("*/submission.json"))
    if len(submissions) != 1:
        raise ValueError(f"Expected one TestKube submission record for {workflow}, found {len(submissions)}")
    case_dir = submissions[0].parent
    submission = load(submissions[0])
    execution_id = submission.get("id")
    execution = load(case_dir / "execution.json")
    if not terminal_execution(execution, execution_id, workflow):
        raise ValueError("Execution evidence does not match the submitted terminal TestKube workflow")
    public_case = destination / "testkube-executions" / "ConfigTests" / workflow / execution_id
    record = {"workflow": workflow, "execution_id": execution_id,
              "status": "passed" if execution["result"]["status"] == "passed" else "failed",
              "artifact_dir": str((public_case / "artifacts").resolve())}
    reports_passed, artifact_error = False, None
    try:
        private_artifacts = case_dir / "artifacts"
        if host is not None:
            # A timed-out launcher may still be writing its original download.
            private_artifacts = case_dir / ("settled-artifacts-" + str(uuid.uuid4()))
            deadline = host.commands.deadline
            host.commands.deadline = time.monotonic() + 300
            try:
                host.commands.run([host.args.kubectl, "testkube", "download", "artifacts", execution_id,
                                   "--download-dir", str(private_artifacts), "--format", "folder"],
                                  env=env, private=True)
            finally:
                host.commands.deadline = deadline
        env_values = [item.get("value") for item in (
            ((submission.get("workflow") or {}).get("spec") or {}).get("container") or {}).get("env") or []
            if isinstance(item, dict)]
        reports_passed = public_testkube_reports(private_artifacts, public_case / "artifacts",
                                                 workflow=workflow, secrets=env_values)
    except (OSError, RuntimeError) as failure:
        artifact_error = failure
    save(public_case / "execution.json", {"id": execution_id, "workflow": {"name": workflow},
                                          "result": {"status": execution["result"]["status"]}})
    save(public_case / "record.json", record)
    result_path = destination / "testkube-results-ConfigTests.json"
    result = load(result_path)
    result["executions"] = [record]
    result["status"] = "passed" if record["status"] == "passed" and reports_passed else "failed"
    result["artifact_status"] = "unavailable" if artifact_error else "available"
    save(result_path, result)
    if artifact_error is not None:
        raise RuntimeError(f"TestKube reports unavailable: {artifact_error}") from artifact_error
    return record


def settle_workflow(host, destination, workflow, env):
    if not (destination / "testkube-submission-started").exists():
        return True
    private_root = private_evidence_root(destination, host.args.evidence) / "testkube-executions" / "ConfigTests"
    submissions = list((private_root / workflow).glob("*/submission.json"))
    if len(submissions) != 1:
        print(f"Cannot establish whether {workflow} was submitted; refusing fixture restoration", flush=True)
        return False
    execution_id = load(submissions[0])["id"]
    execution_file = submissions[0].parent / "execution.json"
    if execution_file.exists() and terminal_execution(load(execution_file), execution_id, workflow):
        return True
    deadline = host.commands.deadline
    try:
        for _ in range(6):
            for command in (["abort", "testworkflowexecution", execution_id],
                            ["get", "testworkflowexecution", execution_id, "--output", "json"]):
                host.commands.deadline = time.monotonic() + 15
                try:
                    result = host.commands.run([host.args.kubectl, "testkube", *command], env=env,
                                               json_output=command[0] == "get", private=True)
                except RuntimeError as failure:
                    print(f"Unable to {command[0]} {execution_id}: {failure}", flush=True)
                    continue
                if command[0] == "get" and terminal_execution(result, execution_id, workflow):
                    save(execution_file, result)
                    return True
            time.sleep(5)
    except RuntimeError as failure:
        print(f"Unable to confirm {execution_id} stopped: {failure}", flush=True)
    finally:
        host.commands.deadline = deadline
    print(f"TestKube execution for {workflow} is not confirmed terminal; refusing fixture restoration", flush=True)
    return False


def cleanup_acns_probes(host):
    selector = (f"ama-metrics.azure.com/scenario-run={uuid.UUID(host.args.run_id)},"
                "ama-metrics.azure.com/acns-probe=dns")
    deadline = host.commands.deadline
    host.commands.deadline = time.monotonic() + 180
    try:
        host.kube("delete", "jobs", "-l", selector, "-n", "testkube", "--ignore-not-found",
                  "--cascade=foreground", "--wait=true", "--timeout=2m")
        for kind in ("jobs", "pods"):
            while True:
                if time.monotonic() >= host.commands.deadline:
                    raise RuntimeError(f"ACNS probe {kind} termination not confirmed")
                remaining = host.kube("get", kind, "-l", selector, "-n", "testkube",
                                      "-o", "json", json_output=True, private=True)
                if not remaining["items"]:
                    break
                time.sleep(min(5, max(0, host.commands.deadline - time.monotonic())))
    finally:
        host.commands.deadline = deadline


def run_suite(host, suite, destination, expression, template="testkube-test-crs.yaml", workflow=None,
              expected_cluster=None):
    workflow = workflow or suite
    destination.mkdir(parents=True, exist_ok=False)
    source_sha = host.args.source_sha
    runner_image = os.environ.get("TEST_RUNNER_IMAGE", "")
    if not DIGEST.fullmatch(runner_image):
        raise ValueError("TEST_RUNNER_IMAGE must be an immutable ACR image digest")
    env = dict(os.environ, TEST_SOURCE_SHA=source_sha, TEST_RUNNER_IMAGE=runner_image,
               GINKGO_LABEL_FILTER=expression,
               AMW_QUERY_ENDPOINT=host.query_endpoint, AZURE_CLIENT_ID=host.query_client_id,
               BUILD_ARTIFACTSTAGINGDIRECTORY=str(destination), KUBECONFIG=str(host.kubeconfig),
               EXPECTED_CLUSTER=expected_cluster or host.cluster_name, EXPECT_OPERATOR_HTTPS="true",
               EXPECT_WINDOWS_EXPORTER=str("windows" in host.scenario["platforms"]).lower(),
               SCENARIO_RUN_ID=str(uuid.UUID(host.args.run_id)))
    paths = []
    if getattr(host.args, "tools_bin", None):
        paths.append(str(host.args.tools_bin))
    if Path(host.args.kubectl).parent != Path("."):
        paths.append(str(Path(host.args.kubectl).parent))
    env["PATH"] = os.pathsep.join([*paths, os.environ.get("PATH", "")])
    target = "scenario-" + str(uuid.uuid4()) + ".yaml"
    generated = REPO / "otelcollector/test/testkube" / target
    if generated.exists():
        raise ValueError("Refusing to overwrite an existing generated workflow")
    unsettled = private_evidence_root(host.args.evidence) / "workflow-unsettled"
    unsettled.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    unsettled.touch()
    host.workflow_unsettled = True
    published = False
    suite_error = None
    try:
        if (not re.fullmatch(r"[a-z0-9][a-z0-9-]*", workflow)
                or not re.fullmatch(r"[A-Za-z0-9_-]+\.yaml", template)
                or not re.fullmatch(r"[A-Za-z0-9_-]+\.yaml", target)):
            raise ValueError("Invalid TestKube workflow name or filename")
        test_dir = REPO / "otelcollector/test"
        template_dir = (test_dir / "testkube/config-processing-test-crs"
                        if template.startswith("testkube-config-test-") else test_dir / "testkube")
        source = resource_path(template_dir, template, test_dir / "testkube")
        expectations = {
            name: env[name] for name in ("EXPECTED_CLUSTER", "AMW_QUERY_ENDPOINT", "AZURE_CLIENT_ID",
                                         "EXPECT_OPERATOR_HTTPS", "EXPECT_WINDOWS_EXPORTER", "SCENARIO_RUN_ID")
            if name in env
        }
        rendered = render_workflow(
            source.read_text(encoding="utf-8"), workflow, source_sha, runner_image,
            expression, expectations)
        generated.write_text(yaml.safe_dump_all([rendered], sort_keys=False), encoding="utf-8")
        result_path = destination / "testkube-results-ConfigTests.json"
        save(result_path, {
            "environment": "ConfigTests", "start_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "status": "running", "test_source_sha": source_sha,
            "runner_image": runner_image, "executions": [],
        })
        cwd = test_dir
        try:
            host.kube("apply", "-f", "./testkube/api-server-permissions.yaml", cwd=cwd, env=env)
            existing = host.kube("get", "-f", f"./testkube/{target}", "--ignore-not-found", "-o", "name",
                                 cwd=cwd, env=env)
            for resource in existing.splitlines():
                if resource:
                    host.kube("annotate", "--namespace", "testkube", resource,
                              "kubectl.kubernetes.io/last-applied-configuration-", cwd=cwd, env=env)
            host.kube("apply", "-f", f"./testkube/{target}", cwd=cwd, env=env)
        except RuntimeError as error:
            raise RuntimeError(f"Failed to apply TestKube workflow: {error}") from error
        (destination / "testkube-submission-started").touch()
        execution_root = (private_evidence_root(destination, host.args.evidence)
                          / "testkube-executions" / "ConfigTests" / workflow)
        execution_root.mkdir(parents=True, exist_ok=True)
        runner = test_dir / "testkube" / "run-testkube-workflow.sh"
        host.commands.run(["bash", str(runner), "--run-existing", f"./testkube/{target}", str(execution_root)],
                          cwd=cwd, env=env, private=True, timeout_seconds=12600)
        publish_testkube_evidence(destination, workflow, evidence_root=host.args.evidence)
        published = True
        result = workflow_result(destination, workflow)
        print("TestKube execution evidence: " + json.dumps(result), flush=True)
        return result
    except (RuntimeError, ValueError) as failure:
        suite_error = (
            f"TestKube suite failed: suite={suite}, workflow={workflow}, evidence={destination}: {failure}"
        )
        raise RuntimeError(suite_error) from failure
    finally:
        try:
            if not settle_workflow(host, destination, workflow, env):
                message = f"TestKube execution for {workflow} is not confirmed stopped"
                raise RuntimeError(f"{suite_error}; {message}" if suite_error else message)
            if (workflow == "querymetrics" and "managed-acns" in host.scenario.get("clusterFeatures", [])
                    and (destination / "testkube-submission-started").exists()):
                try:
                    cleanup_acns_probes(host)
                except (RuntimeError, ValueError, OSError, KeyError) as failure:
                    message = f"ACNS probe cleanup: {failure}"
                    raise RuntimeError(f"{suite_error}; {message}" if suite_error else message) from failure
            host.workflow_unsettled = False
            unsettled.unlink()
            if not published and (destination / "testkube-submission-started").exists():
                try:
                    publish_testkube_evidence(destination, workflow, host, env)
                except (RuntimeError, ValueError, OSError, KeyError) as failure:
                    if suite_error:
                        raise RuntimeError(f"{suite_error}; TestKube evidence: {failure}") from failure
                    raise
        finally:
            if generated.exists():
                generated.unlink()


def enable_otlp_settings(text, lifecycle):
    documents = list(yaml.safe_load_all(text))
    for document in documents:
        if (document and document.get("kind") == "ConfigMap"
                and document["metadata"]["name"] == lifecycle["settingsConfigMap"]
                and document["metadata"].get("namespace") == lifecycle["namespace"]):
            data = document.setdefault("data", {})
            if data.get("schema-version") == "v2":
                cluster = yaml.safe_load(data.get("cluster-metrics", "")) or {}
                cluster["opentelemetry-metrics"] = "enabled = true"
                # The product parser recognizes only literal section headers ending in ": |-".
                data["cluster-metrics"] = "\n".join(
                    f"{name}: |-\n" + "\n".join(f"  {line}" for line in value.splitlines())
                    for name, value in cluster.items())
            else:
                data["opentelemetry-metrics"] = "enabled = true"
    return yaml.safe_dump_all(documents)


def snapshot(host, identities):
    originals = {}
    for kind, name, namespace in identities:
        output = host.kube("get", kind, name, "-n", namespace, "--ignore-not-found", "-o", "json",
                           private=True)
        originals[(kind, name, namespace)] = clean_resource(json.loads(output)) if output.strip() else None
    return originals


def restore(host, originals, preserve_settings=False, settings_identity=None):
    restore_failures = []
    for (kind, name, namespace), original in reversed(list(originals.items())):
        if kind == "Namespace" and original is not None:
            continue
        try:
            if original is None:
                for attempt in range(4):
                    try:
                        host.kube("delete", kind, name, "-n", namespace, "--ignore-not-found")
                        break
                    except RuntimeError as failure:
                        if "ServiceUnavailable" not in str(failure) or attempt == 3:
                            raise
                        delay = 2 ** (attempt + 1)
                        print(f"Retrying settings-slot cleanup after Kubernetes ServiceUnavailable in {delay}s",
                              flush=True)
                        time.sleep(delay)
            elif preserve_settings and (kind, name, namespace) == settings_identity:
                current = host.kube("get", kind, name, "-n", namespace,
                                    "-o", "json", json_output=True, private=True)
                original_with_version = copy.deepcopy(original)
                original_with_version["metadata"]["resourceVersion"] = current["metadata"]["resourceVersion"]
                host.kube("replace", "-f", "-", data=json.dumps(original_with_version), private=True)
            else:
                host.kube("replace", "--force", "-f", "-", data=json.dumps(original), private=True)
            readback = host.kube("get", kind, name, "-n", namespace, "--ignore-not-found",
                                 "-o", "json", private=True)
            actual = clean_resource(json.loads(readback)) if readback.strip() else None
            if actual != original:
                raise RuntimeError(f"Baseline restoration mismatch: {kind}/{name}")
        except (RuntimeError, ValueError, OSError, KeyError) as restore_failure:
            restore_failures.append((kind, name, restore_failure))
    if restore_failures:
        details = "; ".join(f"{kind}/{name}: {failure}" for kind, name, failure in restore_failures)
        raise RuntimeError(f"Restoration failed; no next variant allowed: {details}") from restore_failures[0][2]


def verify_ksm_settings(host, original):
    original = original or {}
    config = original.get("data", {}).get("ksm-config")
    binary_config = original.get("binaryData", {}).get("ksm-config")
    if config is not None and binary_config is not None:
        raise ValueError("KSM config appears in both data and binaryData")
    contents = (config.encode("utf-8") if config is not None else
                base64.b64decode(binary_config, validate=True) if binary_config is not None else None)
    expected = (int.from_bytes(hashlib.md5(contents, usedforsecurity=False).digest()[:6], "little")
                if contents is not None else None)

    def wait_for_config():
        consecutive = 0
        for attempt in range(8):
            pods = host.kube("get", "pods", "-n", "kube-system", "-l", "app.kubernetes.io/name=ama-metrics-ksm",
                             "-o", "json", json_output=True, private=True)["items"]
            pods = [pod for pod in pods if not pod["metadata"].get("deletionTimestamp")]
            if len(pods) == 1 and any(item["name"] == "ama-metrics-ksm" and item.get("ready")
                                      for item in pods[0]["status"].get("containerStatuses", [])):
                name = pods[0]["metadata"]["name"]
                metrics = host.kube("get", "--raw",
                                    f"/api/v1/namespaces/kube-system/pods/{name}:8081/proxy/metrics", private=True)
                values = {}
                for line in metrics.splitlines():
                    if 'filename="/etc/config/settings/ksm-config"' in line and 'type="config"' in line:
                        parts = line.split()
                        if len(parts) == 2:
                            values[parts[0].split("{", 1)[0]] = float(parts[1])
                match = "kube_state_metrics_build_info{" in metrics and values.get("kube_state_metrics_config_hash") == expected
                if expected is not None:
                    match = match and values.get("kube_state_metrics_last_config_reload_successful") == 1
                else:
                    logs = host.kube("logs", name, "-n", "kube-system", "-c", "ama-metrics-ksm", private=True)
                    match = (match and not values and
                             "stat /etc/config/settings/ksm-config: no such file or directory" in logs and
                             "Restarting: kube-state-metrics" not in logs)
                consecutive = consecutive + 1 if match else 0
                if consecutive == 2:
                    return True
            else:
                consecutive = 0
            if attempt < 7:
                time.sleep(15)
        return False

    if not wait_for_config():
        host.kube("rollout", "restart", "deployment/ama-metrics-ksm", "-n", "kube-system")
        host.kube("rollout", "status", "deployment/ama-metrics-ksm", "-n", "kube-system", "--timeout=5m")
        if not wait_for_config():
            raise RuntimeError("KSM did not load the restored settings")


def restart_collectors(host):
    allocator = "deployment/ama-metrics-operator-targets"
    host.kube("rollout", "restart", allocator, "-n", "kube-system")
    host.kube("rollout", "status", allocator, "-n", "kube-system", "--timeout=15m")
    # /health-ta consumes a certificate-change marker; check the listener without calling it.
    health = (
        "curl -sS --noproxy '*' --max-time 5 http://127.0.0.1:8081/ >/dev/null && "
        "curl -fsS --noproxy '*' --max-time 5 http://127.0.0.1:8080/metrics >/dev/null && "
        "test ! -s /opt/inotifyoutput.txt && "
        "test ! -s /opt/inotifyoutput-server-cert-secret.txt && "
        "test ! -s /opt/inotifyoutput-ca-cert-secret.txt && "
        "test ! -s /opt/inotifyoutput-ta-server-cert-secret.txt"
    )
    service = (
        'if [ "$OPERATOR_TARGETS_HTTPS_ENABLED" = "true" ]; then '
        "curl -fsS --noproxy '*' --max-time 5 "
        "--cacert /etc/operator-targets/client/certs/ca.crt "
        "--cert /etc/operator-targets/client/certs/client.crt "
        "--key /etc/operator-targets/client/certs/client.key "
        "https://ama-metrics-operator-targets.kube-system.svc.cluster.local:443/scrape_configs >/dev/null; "
        "else curl -fsS --noproxy '*' --max-time 5 "
        "http://ama-metrics-operator-targets.kube-system.svc.cluster.local:80/scrape_configs >/dev/null; fi"
    )

    def wait_for_allocator(check_collectors):
        def collector_pods():
            pods = host.kube("get", "pods", "-n", "kube-system", "-l", "rsName=ama-metrics",
                             "-o", "json", json_output=True, private=True)["items"]
            identities = {}
            for pod in pods:
                metadata = pod["metadata"]
                if metadata.get("deletionTimestamp"):
                    continue
                container = next((item for item in pod.get("status", {}).get("containerStatuses", [])
                                  if item["name"] == "prometheus-collector"), {})
                if (not metadata.get("uid") or not container.get("containerID") or not container.get("ready")
                        or "running" not in container.get("state", {})):
                    raise RuntimeError(f"Collector {metadata['name']} is not running and ready")
                identities[metadata["name"]] = (metadata["uid"], container["containerID"])
            if not identities:
                raise RuntimeError("No collector pods available to check the allocator service")
            return identities

        run_deadline = host.commands.deadline
        deadline = time.monotonic() + 300
        if run_deadline is not None:
            deadline = min(deadline, run_deadline)
        host.commands.deadline = deadline
        last_failure = None
        try:
            while True:
                try:
                    if check_collectors:
                        collectors = collector_pods()
                        for pod in collectors:
                            host.kube("exec", pod, "-n", "kube-system", "-c", "prometheus-collector",
                                      "--pod-running-timeout=15s", "--request-timeout=30s",
                                      "--", "sh", "-c", service)
                        if collector_pods() != collectors:
                            raise RuntimeError("Collector identities changed during allocator service checks")
                    else:
                        host.kube("exec", allocator, "-n", "kube-system", "-c", "config-reader",
                                  "--pod-running-timeout=15s", "--request-timeout=30s",
                                  "--", "sh", "-c", f"{health} && {service}")
                    if time.monotonic() >= deadline:
                        raise RuntimeError("Readiness deadline expired")
                    return
                except RuntimeError as failure:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        detail = failure
                        if last_failure and str(failure).startswith(
                                ("Execution time budget exhausted", "Command timed out:")):
                            detail = f"{last_failure}; final probe: {failure}"
                        raise RuntimeError(
                            f"Target allocator health or service was not ready within 5 minutes: {detail}"
                        ) from failure
                    last_failure = failure
                    print("Waiting for target allocator health and collector service access", flush=True)
                    time.sleep(min(5, remaining))
        finally:
            host.commands.deadline = run_deadline

    wait_for_allocator(False)

    resources = ["deployment/ama-metrics", "daemonset/ama-metrics-node"]
    if "windows" in host.scenario["platforms"]:
        resources.append("daemonset/ama-metrics-win-node")
    for resource in resources:
        host.kube("rollout", "restart", resource, "-n", "kube-system")
    for resource in resources:
        timeout = "20m" if resource == "daemonset/ama-metrics-win-node" else "15m"
        host.kube("rollout", "status", resource, "-n", "kube-system", f"--timeout={timeout}")
    wait_for_allocator(True)


def configure_istio_deployment(host, name, original, enabled):
    deployment = host.kube("get", "deployment", name, "-n", "kube-system", "-o", "json",
                           json_output=True, private=True)
    spec = deployment["spec"]["template"]["spec"]
    original_spec = original["spec"]["template"]["spec"]
    token = "mcp-metrics-ama-metrics-token"
    mount_path = "/var/run/secrets/ama-metrics"
    endpoint = "https://fake-istiod.example.com"
    changes = [
        (spec, original_spec, "volumes", "name", token, {
            "name": token,
            "projected": {"defaultMode": 420, "sources": [{"serviceAccountToken": {
                "path": "token", "expirationSeconds": 3600, "audience": endpoint + ":443",
            }}]},
        }),
    ]
    containers = {item["name"]: item for item in spec["containers"]}
    original_containers = {item["name"]: item for item in original_spec["containers"]}
    for container_name in (("prometheus-collector",) if name == "ama-metrics"
                           else ("targetallocator", "config-reader")):
        container = containers[container_name]
        original_container = original_containers[container_name]
        changes.append((container, original_container, "volumeMounts", "mountPath", mount_path,
                        {"name": token, "mountPath": mount_path, "readOnly": True}))
        if container_name != "targetallocator":
            changes.append((container, original_container, "env", "name", "MESH_MEMBER_METRICS_FQDN",
                            {"name": "MESH_MEMBER_METRICS_FQDN", "value": endpoint}))

    changed = False
    for current, baseline, field, key, value, injected in changes:
        items = current.get(field, [])
        before = [item for item in baseline.get(field, []) if item.get(key) == value]
        matches = [index for index, item in enumerate(items) if item.get(key) == value]
        if len(before) > 1 or len(matches) > 1:
            raise RuntimeError(f"Ambiguous Istio fixture {field} in deployment/{name}")
        old = before[0] if before else None
        actual = items[matches[0]] if matches else None
        if actual != old and actual != injected:
            raise RuntimeError(f"Istio fixture {field} changed unexpectedly in deployment/{name}")
        desired = injected if enabled else old
        if actual == desired:
            continue
        changed = True
        if matches:
            if desired is None:
                del items[matches[0]]
                if not items and field not in baseline:
                    current.pop(field, None)
            else:
                items[matches[0]] = copy.deepcopy(desired)
        else:
            current.setdefault(field, []).append(copy.deepcopy(desired))
    if changed:
        host.kube("replace", "-f", "-", data=json.dumps(deployment), private=True)
    return changed


def settings_slot(host, variant, lifecycle):
    template, workflow = settings_workflow(variant)
    expression = label_filter(host.scenario, variant)
    save(host.args.evidence / variant["id"] / "selection.json", {
        "template": template, "workflow": workflow, "ginkgoLabelFilter": expression,
    })
    sources = {path: path.read_text(encoding="utf-8-sig")
               for path in variant["configmaps"] + variant["customResources"]}
    suffix = "-" + uuid.UUID(host.args.run_id).hex
    sources = {path: FIXTURE_NAMESPACE_PATTERN.sub(lambda match: match[0] + suffix, text)
               for path, text in sources.items()}
    preserve_settings = {"ampls", "http-proxy"} <= set(host.scenario["clusterFeatures"])
    settings_identity = ("ConfigMap", lifecycle["settingsConfigMap"], lifecycle["namespace"])
    if preserve_settings:
        sources = {path: enable_otlp_settings(text, lifecycle) for path, text in sources.items()}

    def replace_settings(document):
        current = host.kube("get", *settings_identity[:2], "-n", settings_identity[2],
                            "-o", "json", json_output=True, private=True)
        document["metadata"]["resourceVersion"] = current["metadata"]["resourceVersion"]
        host.kube("replace", "-f", "-", data=json.dumps(document), private=True)

    documents = [doc for text in sources.values() for doc in yaml.safe_load_all(text) if doc]
    identities = [("ConfigMap", name, lifecycle["namespace"]) for name in lifecycle["resetConfigMaps"]]
    for doc in documents:
        identity = (doc["kind"], doc["metadata"]["name"],
                    doc["metadata"].get("namespace", "default"))
        if identity not in identities:
            identities.append(identity)
    originals = snapshot(host, identities)
    ksm_config_touched = (
        any("ksm-config" in (originals.get(settings_identity) or {}).get(field, {})
            for field in ("data", "binaryData"))
        or any(
            (doc["kind"], doc["metadata"]["name"], doc["metadata"].get("namespace", "default"))
            == settings_identity and any("ksm-config" in doc.get(field, {}) for field in ("data", "binaryData"))
            for doc in documents
        )
    )
    namespaces = {doc["metadata"]["name"] for doc in documents if doc["kind"] == "Namespace"}
    if not namespaces <= {name + suffix for name in FIXTURE_NAMESPACES}:
        raise ValueError("Fixture namespace is not run-scoped")
    istio_deployments = {}
    if variant["id"] == "controlplane-istio":
        for name in ("ama-metrics-operator-targets", "ama-metrics"):
            istio_deployments[name] = host.kube("get", "deployment", name, "-n", "kube-system", "-o", "json",
                                                json_output=True, private=True)
    error = None
    try:
        for name in lifecycle["resetConfigMaps"]:
            if preserve_settings and name == settings_identity[1]:
                continue
            host.kube("delete", "configmap", name, "-n", lifecycle["namespace"], "--ignore-not-found")
        for text in sources.values():
            resources = [doc for doc in yaml.safe_load_all(text) if doc]
            if preserve_settings:
                for doc in list(resources):
                    if (doc["kind"], doc["metadata"]["name"], doc["metadata"].get("namespace")) == settings_identity:
                        replace_settings(doc)
                        resources.remove(doc)
            if resources:
                host.kube("apply", "-f", "-", data=yaml.safe_dump_all(resources, sort_keys=False), private=True)
        for name, original in istio_deployments.items():
            configure_istio_deployment(host, name, original, True)
        restart_collectors(host)
        result = run_suite(host, "configprocessing",
                           host.args.evidence / variant["id"] / "configprocessing",
                           expression, template=template, workflow=workflow)
        if set(variant["ginkgoLabels"]) & {"config-processing-customer-settings-v1",
                                         "config-processing-customer-settings-v2"}:
            query_labels = "cluster-identity"
            if {"managed-acns", "cilium"} <= set(host.scenario["clusterFeatures"]):
                query_labels += " || managed-acns-cilium"
            result["aliasIngestion"] = run_suite(
                host, "querymetrics", host.args.evidence / variant["id"] / "alias-ingestion",
                query_labels, expected_cluster="Customer_Config_POC",
            )
        if variant["id"] == "collector-controls":
            result["ksmAllowlist"] = run_suite(
                host, "querymetrics", host.args.evidence / variant["id"] / "ksm-allowlist",
                "ksm-allowlist",
            )
        if variant["id"] == "windows":
            result["nodeConfigMapIngestion"] = run_suite(
                host, "querymetrics", host.args.evidence / variant["id"] / "node-configmap-ingestion",
                "config-processing-settings-node-config-map",
            )
        return result
    except (RuntimeError, ValueError) as failure:
        error = failure
        raise
    finally:
        with defer_interrupt():
            run_deadline = host.commands.deadline
            host.commands.deadline = time.monotonic() + 600
            try:
                if getattr(host, "workflow_unsettled", False):
                    raise RuntimeError("TestKube execution not confirmed stopped; fixture restoration is unsafe")
                cleanup_failures = []
                if "config-processing-scenario-deny-fs-access" in variant["ginkgoLabels"]:
                    try:
                        host.kube("delete", "servicemonitors.azmonitoring.coreos.com,podmonitors.azmonitoring.coreos.com",
                                  "-n", "default", "-l",
                                  f"ama-metrics.azure.com/scenario-run={uuid.UUID(host.args.run_id)}",
                                  "--ignore-not-found", "--wait=true", "--timeout=5m")
                    except (RuntimeError, ValueError, OSError, KeyError) as failure:
                        cleanup_failures.append(f"Monitor cleanup failed: {failure}")
                try:
                    restore(host, originals, preserve_settings, settings_identity)
                    if ksm_config_touched:
                        verify_ksm_settings(host, originals.get(settings_identity))
                except (RuntimeError, ValueError, OSError, KeyError) as failure:
                    cleanup_failures.append(f"Restoration failed: {failure}")
                for name, original in reversed(list(istio_deployments.items())):
                    try:
                        if configure_istio_deployment(host, name, original, False):
                            host.kube("rollout", "status", f"deployment/{name}", "-n", "kube-system", "--timeout=5m")
                    except (RuntimeError, ValueError, OSError, KeyError) as failure:
                        cleanup_failures.append(f"Istio fixture restoration failed: {failure}")
                if cleanup_failures:
                    raise RuntimeError("; ".join(cleanup_failures))
            except (RuntimeError, ValueError, OSError, KeyError) as restore_failure:
                raise RuntimeError(f"Original: {error}; {restore_failure}") from restore_failure
            finally:
                host.commands.deadline = run_deadline


def render_chart(commands, evidence, outputs, source_sha, mapping, container_roles, otlp=False):
    source = REPO / "otelcollector/deploy/addon-chart/azure-monitor-metrics-addon"
    rendered = evidence / "chart-source"
    shutil.copytree(source, rendered)
    chart_text = (source / "Chart-template.yaml").read_text()
    chart = yaml.safe_load(re.sub(r"\$\{(\w+)\}", lambda m: {
        "HELM_CHART_NAME": "ama-metrics", "HELM_SEMVER": "0.1.0",
        "IMAGE_TAG": "candidate-" + source_sha[:12],
        "MCR_REGISTRY": "mcr.microsoft.com", "MCR_REPOSITORY_HELM_DEPENDENCIES": "",
    }[m[1]], chart_text))
    chart.pop("dependencies", None)
    (rendered / "Chart.yaml").write_text(yaml.safe_dump(chart))
    values = (source / "values-template.yaml").read_text()
    replacements = {
        "IMAGE_TAG": "candidate-" + source_sha[:12],
        "MCR_REPOSITORY": "/azuremonitor/containerinsights/cidev/prometheus-collector/images",
        "ARC_EXTENSION": "false", "INCLUDE_DEPENDENT_CHARTS": "false",
        "AKS_REGION": outputs["location"], "AKS_RESOURCE_ID": outputs["clusterId"],
        "ARC_RESOURCE_ID": "", "ARC_REGION": "",
    }
    values = re.sub(r"\$\{(\w+)\}", lambda m: replacements[m[1]], values)
    values = yaml.safe_load(values)
    values["global"]["commonGlobals"]["Versions"]["Kubernetes"] = outputs["kubernetesVersion"]
    if otlp:
        values["AppmonitoringAgent"]["isOpenTelemetryMetricsEnabled"] = True
    (rendered / "values.yaml").write_text(yaml.safe_dump(values, sort_keys=False))
    raw = commands.run(["helm", "template", "ama-metrics", str(rendered),
                        "--namespace", "kube-system"], private=True)
    documents = pin_workloads(list(yaml.safe_load_all(raw)), mapping, container_roles)
    if outputs.get("proxyEndpoint"):
        configure_proxy(documents, outputs)
    target = evidence / "rendered-chart"
    (target / "templates").mkdir(parents=True)
    (target / "files").mkdir()
    (target / "Chart.yaml").write_text(yaml.safe_dump(chart))
    (target / "files/manifests.yaml").write_text(yaml.safe_dump_all(documents))
    (target / "templates/resources.yaml").write_text('{{ .Files.Get "files/manifests.yaml" }}\n')
    return target


def wait_for_aks(host, cluster, predicate, description):
    deadline = time.monotonic() + 7200
    if host.commands.deadline is not None:
        deadline = min(deadline, host.commands.deadline)
    while time.monotonic() < deadline:
        current = host.az("aks", "show", "--resource-group", host.receipt["resourceGroup"],
                          "--name", cluster, json_output=True, private=True,
                          timeout_seconds=min(120, deadline - time.monotonic()))
        state = current.get("provisioningState")
        if state in ("Failed", "Canceled"):
            raise RuntimeError(f"{description} ended in {state}")
        if state == "Succeeded" and predicate(current):
            return current
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(15, remaining))
    raise RuntimeError(f"{description} did not reach the requested state before the deadline")


def configure_ampls_cluster_proxy(host, outputs):
    group = host.receipt["resourceGroup"]
    cluster = outputs["clusterName"]
    profile = host.az("aks", "show", "--resource-group", group, "--name", cluster,
                      json_output=True, private=True).get("httpProxyConfig") or {}
    if profile.get("enabled") is False or profile.get("httpProxy") != outputs["proxyEndpoint"] or \
            profile.get("httpsProxy") != outputs["proxyEndpoint"] or not isinstance(profile.get("noProxy"), list):
        raise ValueError("Retained cluster proxy configuration does not match the owned proxy")
    endpoints = []
    for key in ("dceConfigurationEndpoint", "dceMetricsIngestionEndpoint", "queryEndpoint"):
        parsed = urlsplit(outputs[key])
        if parsed.scheme != "https" or not parsed.hostname or not re.fullmatch(r"[a-zA-Z0-9.-]+", parsed.hostname):
            raise ValueError(f"Invalid private monitoring endpoint: {key}")
        endpoints.append(parsed.hostname)
    if not endpoints[0].endswith(".handler.control.monitor.azure.com"):
        raise ValueError("Unexpected AMCS configuration endpoint")
    bypass = list(dict.fromkeys([*profile["noProxy"], "handler.control.monitor.azure.com",
                                ".handler.control.monitor.azure.com", *endpoints]))
    if bypass != profile["noProxy"]:
        config = {key: profile[key] for key in ("httpProxy", "httpsProxy", "trustedCa") if profile.get(key)}
        config["noProxy"] = bypass
        with tempfile.TemporaryDirectory(prefix="ama-proxy-config-") as directory:
            path = Path(directory) / "proxy.json"
            save(path, config)
            host.az("aks", "update", "--resource-group", group, "--name", cluster,
                    "--http-proxy-config", str(path), "--no-wait", private=True, timeout_seconds=600)
        updated = wait_for_aks(
            host, cluster,
            lambda row: set(bypass).issubset(set((row.get("httpProxyConfig") or {}).get("noProxy") or [])),
            "AKS proxy update")
        profile = updated.get("httpProxyConfig") or {}
    if not set(bypass).issubset(set(profile.get("noProxy") or [])):
        raise RuntimeError("AKS did not retain the required private endpoint proxy exclusions")
    outputs["proxyNoProxy"] = profile["noProxy"]
    outputs["proxyNoProxyCsv"] = ",".join(profile["noProxy"])
    save(host.args.evidence / "deployment.json", outputs)


def configure_proxy(documents, outputs):
    endpoint = outputs["proxyEndpoint"]
    exclusions = outputs["proxyNoProxyCsv"]
    if endpoint != "http://10.226.0.4:3128" or not exclusions or "*" in exclusions:
        raise ValueError("Proxy adapter requires the owned endpoint and scoped NO_PROXY")
    certificate = outputs.get("proxyTrustedCa")
    if certificate:
        certificate = base64.b64decode(certificate, validate=True).decode("ascii")
        if not certificate.startswith("-----BEGIN CERTIFICATE-----"):
            raise ValueError("Proxy trust must be a public PEM certificate")
        documents.append({
            "apiVersion": "v1", "kind": "Secret",
            "metadata": {"name": "scenario-proxy-ca", "namespace": "kube-system"},
            "stringData": {"proxy-cert.crt": certificate},
        })
        documents.append({
            "apiVersion": "v1", "kind": "ConfigMap",
            "metadata": {"name": "scenario-me-config-overrides", "namespace": "kube-system"},
            "data": {
                name: json.dumps(dict(load(REPO / "otelcollector/metricextension" / name),
                                      validateCertificates=2))
                for name in ("me.config", "me_ds.config")
            },
        })
    collectors = 0
    for document in documents:
        if document.get("kind") not in {"Deployment", "DaemonSet"}:
            continue
        spec = document["spec"]["template"]["spec"]
        for container in spec["containers"]:
            if container["name"] != "prometheus-collector":
                continue
            collectors += 1
            environment = {
                "HTTP_PROXY": endpoint, "http_proxy": endpoint,
                "HTTPS_PROXY": endpoint, "https_proxy": endpoint,
                "NO_PROXY": exclusions, "no_proxy": exclusions,
            }
            container["env"] = [entry for entry in container.get("env", [])
                                if entry["name"] not in environment]
            container["env"].extend({"name": name, "value": value}
                                    for name, value in environment.items())
            if certificate:
                config_file = "me.config" if document["kind"] == "Deployment" else "me_ds.config"
                container.setdefault("volumeMounts", []).extend([
                    {"name": "scenario-proxy-ca", "mountPath": "/anchors/proxy", "readOnly": True},
                    {"name": "scenario-me-config-overrides", "mountPath": f"/usr/sbin/{config_file}",
                     "subPath": config_file, "readOnly": True},
                ])
        if certificate and any(c["name"] == "prometheus-collector" for c in spec["containers"]):
            spec.setdefault("volumes", []).extend([
                {"name": "scenario-proxy-ca", "secret": {"secretName": "scenario-proxy-ca"}},
                {"name": "scenario-me-config-overrides",
                 "configMap": {"name": "scenario-me-config-overrides"}},
            ])
    if collectors < 2:
        raise ValueError("Proxy adapter did not find both replica and node collectors")


def proxy_routes(log, started, collector_ips, ingestion_hostname, bypass_ips, require_post=False):
    connects, posts = [], []
    for line in log.splitlines():
        fields = line.split()
        if len(fields) != 6:
            raise RuntimeError("Unexpected owned Squid route log format")
        timestamp, source, method, destination, status, hierarchy = fields
        if float(timestamp) < started or source not in collector_ips:
            continue
        if destination in bypass_ips:
            raise RuntimeError("NO_PROXY target appeared in the collector's proxy route log")
        if destination != ingestion_hostname or status != "200" or not hierarchy.startswith("HIER_DIRECT/"):
            continue
        route = {"timestamp": float(timestamp), "source": source, "destination": destination,
                 "method": method, "status": int(status)}
        if method == "POST":
            posts.append(route)
        elif method == "CONNECT":
            connects.append(route)
    routes = posts if require_post else connects + posts
    if not routes:
        raise RuntimeError("No matching fresh collector-to-ingestion route in the owned proxy log")
    return routes


def wait_for_proxy_routes(read_log, started, collector_ips, ingestion_hostname, bypass_ips, require_post=False):
    deadline = time.monotonic() + 120
    while True:
        try:
            return proxy_routes(read_log(), started, collector_ips, ingestion_hostname, bypass_ips,
                                require_post=require_post)
        except RuntimeError as error:
            if str(error) != "No matching fresh collector-to-ingestion route in the owned proxy log":
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(5, remaining))


def verify_me_configuration(host, proof, started):
    immutable_id = proof["immutableDcrId"]
    if not re.fullmatch(r"dcr-[0-9a-f]{32}", immutable_id):
        raise RuntimeError("ME configuration proof requires the independently verified immutable DCR ID")
    pods = host.kube("get", "pods", "-n", "kube-system", "-o", "json", json_output=True, private=True)["items"]
    command = r'''set -eu
enabled=false; mdsd=0; me=0
for proc in /proc/[0-9]*; do
  name=$(cat "$proc/comm" 2>/dev/null) || continue
  case "$name" in
    mdsd) mdsd=$((mdsd + 1));;
    MetricsExtensio*)
      me=$((me + 1))
      tr '\0' '\n' < "$proc/environ" | grep -qx 'AZMON_FULL_OTLP_ENABLED=true' && enabled=true;;
  esac
done
printf '%s mdsd=%s me=%s\n' "$enabled" "$mdsd" "$me"
stat -c '%Y %s' "/etc/mdsd.d/config-cache/me/dcrs/$1" 2>/dev/null || printf 'configuration-missing\n'
'''
    observed = []
    for pod in pods:
        if not any(c["name"] == "prometheus-collector" for c in pod["spec"]["containers"]):
            continue
        status = next(c for c in pod["status"]["containerStatuses"] if c["name"] == "prometheus-collector")
        container_started = datetime.fromisoformat(
            status["state"]["running"]["startedAt"].replace("Z", "+00:00")).timestamp()
        if not status["ready"] or container_started < started:
            raise RuntimeError("ME configuration proof requires a fresh ready collector")
        for _ in range(60):
            lines = host.kube("exec", pod["metadata"]["name"], "-n", "kube-system", "-c", "prometheus-collector",
                              "--", "sh", "-c", command, "me-configuration-proof", immutable_id,
                              private=True).splitlines()
            if lines[:1] == ["true mdsd=0 me=1"] and lines[1:] != ["configuration-missing"]:
                break
            time.sleep(remaining_time(host.commands, 5))
        else:
            raise RuntimeError(f"AMPLS_ME_CONFIGURATION pod={pod['metadata']['name']}: {lines}")
        modified, size = map(int, lines[1].split())
        if modified < int(container_started) or size <= 0:
            raise RuntimeError("ME configuration cache must be freshly downloaded, not inherited")
        observed.append({"pod": pod["metadata"]["name"], "configurationModified": modified,
                         "configurationBytes": size})
    if len(observed) < 2:
        raise RuntimeError("ME configuration proof requires replica and node collectors")
    result = {"status": "PASS", "immutableDcrId": immutable_id, "collectors": observed}
    print("AMPLS_ME_CONFIGURATION " + json.dumps(result), flush=True)
    return result


def network_probe_monitor(host, marker):
    monitor = {
        "apiVersion": "azmonitoring.coreos.com/v1", "kind": "ServiceMonitor",
        "metadata": {"name": host.network_probe_name, "namespace": "default"},
        "spec": {"selector": {"matchLabels": {"app": "prometheus-reference-app"}},
                 "endpoints": [{"port": "weather-app", "interval": "15s",
                                "proxyFromEnvironment": True,
                                # Own job: metricRelabelings skip `up`, which would join the reference-service job.
                                "relabelings": [{"action": "replace", "targetLabel": "job",
                                                 "replacement": host.network_probe_name}],
                                "metricRelabelings": [
                                    {"action": "keep", "sourceLabels": ["__name__"], "regex": "myapp_temperature"},
                                    {"action": "replace", "targetLabel": "scenario_run", "replacement": marker},
                                ]}]},
    }
    resource = "servicemonitors.azmonitoring.coreos.com"
    existing = host.kube("get", resource, host.network_probe_name, "-n", "default",
                         "--ignore-not-found", "-o", "name").strip()
    if existing and not host.created_network_probe_monitor:
        raise RuntimeError("Run-specific proxy-from-environment scrape monitor already exists; refusing to overwrite")
    if host.created_network_probe_monitor:
        host.kube("apply", "-f", "-", data=yaml.safe_dump(monitor))
    else:
        host.kube("create", "-f", "-", data=yaml.safe_dump(monitor))
        host.created_network_probe_monitor = True
    observed = host.kube("get", resource, host.network_probe_name, "-n", "default",
                         "-o", "json", json_output=True, private=True)
    if observed["spec"] != monitor["spec"]:
        raise RuntimeError("Run-specific proxy-from-environment scrape monitor did not read back")


def verify_proxy(host, outputs, started, phase="default", ampls_proof=None):
    if phase not in {"default", "trusted-ca"}:
        raise ValueError("Unknown proxy proof phase")
    if "ampls" in host.scenario["clusterFeatures"] and ampls_proof is None:
        raise ValueError("AMPLS proxy proof requires verified private-link evidence")
    pods = host.kube("get", "pods", "-n", "kube-system", "-o", "json",
                     json_output=True, private=True)["items"]
    sources = set()
    for pod in pods:
        if not any(c["name"] == "prometheus-collector" for c in pod["spec"]["containers"]):
            continue
        environment = host.kube(
            "exec", pod["metadata"]["name"], "-n", "kube-system", "-c", "prometheus-collector",
            "--", "sh", "-c", 'printf "%s\\n%s\\n%s\\n" "$HTTP_PROXY" "$HTTPS_PROXY" "$NO_PROXY"',
            private=True)
        expected = [outputs["proxyEndpoint"], outputs["proxyEndpoint"], outputs["proxyNoProxyCsv"]]
        if environment.splitlines() != expected:
            raise RuntimeError("Running collector does not have the explicit proxy/NO_PROXY environment")
        sources.update((pod["status"]["podIP"], pod["status"]["hostIP"]))
    if not sources:
        raise RuntimeError("No running collector source addresses for proxy proof")
    references = host.kube("get", "pods", "-n", "default", "-l", "app=prometheus-reference-app",
                           "-o", "json", json_output=True, private=True)["items"]
    bypass = {pod["status"]["podIP"] for pod in references}
    if not bypass:
        raise RuntimeError("No reference scrape endpoint for NO_PROXY proof")
    endpoint = outputs["dceMetricsIngestionEndpoint"]
    if "ampls" in host.scenario["clusterFeatures"]:
        bypass.update(ip for platform in ampls_proof["privateDns"].values()
                      for row in platform.values() for ip in row["addresses"])
        bypass.update(host for host in ampls_proof["hosts"].values() if host)
        endpoint = "https://management.azure.com/metadata/endpoints?api-version=2020-06-01"
        host.kube("exec", "deployment/ama-metrics", "-n", "kube-system", "-c", "prometheus-collector",
                  "--", "curl", "--fail", "--silent", "--show-error", "--connect-timeout", "10",
                  "--max-time", "30", "--output", "/dev/null", endpoint)
    for attempt in range(3):
        try:
            host.kube("exec", "deployment/ama-metrics", "-n", "kube-system", "-c", "prometheus-collector",
                      "--", "sh", "-c",
                      'set +e; curl --noproxy "*" --connect-timeout 10 --max-time 15 -sS -o /dev/null "$1"; '
                      'result=$?; test "$result" -eq 7 || test "$result" -eq 28',
                      "direct-egress-denial", endpoint)
            break
        except RuntimeError as error:
            if not str(error).startswith("Command failed (137):") or attempt == 2:
                raise
            print("Retrying interrupted direct-egress denial probe after exec exit 137 in 5s", flush=True)
            time.sleep(remaining_time(host.commands, 5))
    require_post = phase == "trusted-ca"
    script = ("python3 - <<'PY'\nimport json, time\nfrom pathlib import Path\n"
              + inspect.getsource(proxy_routes) + "\n" + inspect.getsource(wait_for_proxy_routes)
              + "\ntry:\n"
              + "    routes = wait_for_proxy_routes(lambda: Path('/var/log/squid/access.log').read_text(), "
              + f"{started!r}, "
              + f"{sources!r}, {urlparse(endpoint).hostname!r}, {bypass!r}, "
              + f"require_post={require_post!r})\n"
              + "    result = {'status': 'PASS', 'successfulRequests': len(routes), "
              + "'first': routes[0], 'last': routes[-1], 'noProxyRoutes': 0}\n"
              + "except (RuntimeError, ValueError) as error:\n"
              + "    result = {'status': 'FAIL', 'error': str(error)}\n"
              + "print('SCENARIO_RESULT=' + json.dumps(result))\nPY")
    result = vm_script(host, outputs["proxyVmName"], script)
    if result.get("status") != "PASS":
        raise RuntimeError("Collector proxy route proof failed: " + result.get("error", "missing result"))
    result.update(phase=phase, directWebDenied=True,
                  scrapeProxyFromEnvironment=True,
                  bypassTargets=sorted(bypass), logSource="complete owned Squid access.log")
    result["publicDependencyHostname" if "ampls" in host.scenario["clusterFeatures"]
           else "ingestionHostname"] = urlparse(endpoint).hostname
    name = "proxy-proof.json" if phase == "default" else f"proxy-{phase}-proof.json"
    save(host.args.evidence / name, result)
    print(f"Collector {phase} proxy proof: " + json.dumps(result), flush=True)
    return result


def audit_images(host, images, image_config):
    deadline = time.monotonic() + 60
    while True:
        nodes = host.kube("get", "nodes", "-o", "json", json_output=True, private=True)["items"]
        node_info = {n["metadata"]["name"]: n["status"]["nodeInfo"] for n in nodes}
        pods = host.kube("get", "pods", "-n", "kube-system", "-o", "json",
                         json_output=True, private=True)["items"]
        evidence = []
        found = set()
        pending = None
        for pod in pods:
            node = pod["spec"].get("nodeName")
            if node not in node_info:
                continue
            info = node_info[node]
            statuses = {c["name"]: c for c in pod.get("status", {}).get("containerStatuses", [])}
            for container in pod["spec"]["containers"]:
                component = image_config["containerRoles"].get(container["name"])
                if component is None:
                    continue
                identity = f"{pod['metadata']['name']}/{container['name']}"
                if pod["metadata"].get("deletionTimestamp"):
                    pending = pending or identity
                    continue
                candidates = [i for i in images if i["name"] == component
                              and i["os"] == info["operatingSystem"] and i["arch"] == info["architecture"]]
                if info["operatingSystem"] == "windows":
                    candidates = [i for i in candidates if i.get("osVersion")
                                  and windows_image_compatible(info["kernelVersion"], i["osVersion"])]
                matching = [i for i in candidates if container["image"] in {i["ref"], i.get("manifestRef")}]
                status = statuses.get(container["name"], {})
                runtime = status.get("imageID", "")
                runtime_matches = any(
                    any(runtime.endswith(ref.split("@")[1]) for ref in (i["ref"], i.get("manifestRef")) if ref)
                    for i in matching)
                if not candidates or not matching or (runtime and not runtime_matches):
                    raise RuntimeError(f"Missing, unready or wrong build imageID: {identity}")
                if not status.get("ready"):
                    pending = pending or identity
                    continue
                if not runtime_matches:
                    raise RuntimeError(f"Missing, unready or wrong build imageID: {identity}")
                found.add((component, info["operatingSystem"], node))
                evidence.append({"pod": pod["metadata"]["name"], "node": node, "component": component,
                                 "os": info["operatingSystem"], "arch": info["architecture"],
                                 "kernel": info["kernelVersion"], "image": container["image"],
                                 "imageID": runtime})
        if pending:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Missing, unready or wrong build imageID: {pending}")
            time.sleep(remaining_time(host.commands, 2))
            continue
        for node, info in node_info.items():
            system = info["operatingSystem"].lower()
            for component in image_config["requiredOnEveryNode"].get(system, []):
                if (component, info["operatingSystem"], node) not in found:
                    raise RuntimeError(f"No verified build image for {component} on node {node}")
        for component in image_config["requiredInCluster"]:
            if not any(row["component"] == component for row in evidence):
                raise RuntimeError(f"No verified build image for {component}")
        if not node_info:
            raise RuntimeError("No nodes observed")
        return evidence


def verify_pool_configuration(expected, actual):
    observed = {pool["name"]: {key.casefold(): value for key, value in pool.items()} for pool in actual}
    if set(observed) != {pool["name"] for pool in expected}:
        raise RuntimeError("Deployed pool names do not match the compiled inventory")
    for pool in expected:
        row = observed[pool["name"]]
        fields = {"ostype": pool["osType"], "ossku": pool["osSKU"], "vmsize": pool["vmSize"],
                  "mode": pool["mode"], "enablefips": pool["fips"], "count": pool["count"]}
        if any(row.get(key) != value for key, value in fields.items()):
            raise RuntimeError(f"Deployed pool properties disagree with compiled inventory: {pool['name']}")
    return observed


def verify_pool_inventory(expected, actual, nodes):
    verify_pool_configuration(expected, actual)
    for pool in expected:
        members = [node for node in nodes
                   if node["metadata"]["labels"].get("kubernetes.azure.com/agentpool") == pool["name"]]
        if not members or any(
                node["status"]["nodeInfo"]["architecture"] != pool["architecture"]
                or node["status"]["nodeInfo"]["operatingSystem"] != pool["osType"].lower() for node in members):
            raise RuntimeError(f"Missing nodes or incorrect node platform in pool: {pool['name']}")


def mark_health_monitors(monitors, marker):
    target_marker = str(uuid.UUID(marker))
    marked = 0
    for monitor in monitors:
        if not monitor or monitor.get("kind") not in {"PodMonitor", "ServiceMonitor"}:
            continue
        for field in ("endpoints", "podMetricsEndpoints"):
            for endpoint in monitor["spec"].get(field, []):
                rules = endpoint.get("metricRelabelings", [])
                keep = [rule for rule in rules if rule.get("action") == "keep"
                        and rule.get("sourceLabels") == ["__name__"] and rule.get("regex") == "up"]
                if len(keep) != 1:
                    raise ValueError("Reference monitor must keep up before adding the fresh ingestion metric")
                keep[0]["regex"] = "up|myapp_temperature"
                rules.append({"action": "replace", "targetLabel": "scenario_run", "replacement": marker})
                if monitor["kind"] == "ServiceMonitor":
                    # Target relabeling also marks synthetic `up`; metric relabeling does not.
                    endpoint.setdefault("relabelings", []).append({
                        "action": "replace", "targetLabel": "scenario_run", "replacement": target_marker,
                    })
                marked += 1
    if not marked:
        raise ValueError("No reference-monitor endpoint was marked for fresh ingestion proof")
    return monitors


def verify_ingestion(host, outputs, started):
    token = host.commands.run(["az", "account", "get-access-token", "--resource",
                               "https://prometheus.monitor.azure.com", "--query", "accessToken",
                               "-o", "tsv"], private=True).strip()
    if not token:
        raise RuntimeError("Azure CLI returned no AMW query token")
    marker = host.args.run_id
    labels = f'scenario_run="{marker}"'
    if host.created_network_probe_monitor:
        labels += f',job="{host.network_probe_name}"'
    query = f'min(timestamp(myapp_temperature{{{labels}}}))'
    script = 'IFS= read -r token; exec curl --fail-with-body --silent --show-error --max-time 60 -H "Authorization: Bearer $token" --get --data-urlencode "$1" "$2"'
    last_error = "No fresh run-specific sample"
    for attempt in range(30):
        try:
            response = host.kube("exec", "-i", "deployment/ama-metrics", "-n", "kube-system",
                                 "-c", "prometheus-collector", "--", "sh", "-c", script,
                                 "scenario-query", "query=" + query,
                                 outputs["queryEndpoint"].rstrip("/") + "/api/v1/query",
                                 data=token + "\n", private=True, json_output=True)
            results = response.get("data", {}).get("result", [])
            if (response.get("status") != "success"
                    or response.get("data", {}).get("resultType") != "vector" or len(results) != 1):
                raise RuntimeError("AMW did not return one successful run-specific result")
            observed = float(results[0]["value"][1])
            if not math.isfinite(observed) or not started <= observed <= time.time() + 60:
                raise RuntimeError("AMW sample is absent, stale or from the future")
            evidence = {"status": "fresh", "marker": marker, "sampleTimestamp": observed,
                        "probeStarted": started, "query": query, "attempts": attempt + 1,
                        "queryOrigin": "Linux collector pod", "endpoint": outputs["queryEndpoint"]}
            save(host.args.evidence / "ingestion.json", evidence)
            print("Collector ingestion proof: " + json.dumps(evidence), flush=True)
            return evidence
        except RuntimeError as failure:
            last_error = str(failure)
            if host.commands.deadline is not None and time.monotonic() + 10 >= host.commands.deadline:
                break
            if attempt < 29:
                time.sleep(10)
    raise RuntimeError(f"Fresh collector ingestion was not verified: {last_error}")


def update_resource(host, resource, version, path, desired):
    deadline = time.monotonic() + 7200
    if host.commands.deadline is not None:
        deadline = min(deadline, host.commands.deadline)

    def show():
        return host.az("resource", "show", "--ids", resource, "--api-version", version,
                       json_output=True, private=True, timeout_seconds=min(120, deadline - time.monotonic()))

    def value(row):
        current = row.get("properties") or {}
        for key in path.split("."):
            current = current.get(key) if isinstance(current, dict) else None
        return current

    current = show()
    if value(current) == desired and (current.get("properties") or {}).get("provisioningState") == "Succeeded":
        return
    if value(current) != desired:
        if (current.get("properties") or {}).get("provisioningState") != "Succeeded":
            raise RuntimeError("Resource is not ready for update")
        literal = str(desired).lower() if isinstance(desired, bool) else str(desired)
        try:
            host.az("resource", "update", "--ids", resource, "--api-version", version,
                    "--set", f"properties.{path}={literal}", private=True, timeout_seconds=120)
        except CommandTimeout:
            print("Resource update submission timed out; checking the requested state without resubmitting",
                  flush=True)
    while time.monotonic() < deadline:
        current = show()
        state = (current.get("properties") or {}).get("provisioningState")
        if state in ("Failed", "Canceled"):
            raise RuntimeError(f"Resource update ended in {state}")
        if state == "Succeeded" and value(current) == desired:
            return
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(15, remaining))
    raise RuntimeError("Resource update did not reach the requested state before the deadline")


def initialize_ampls(host, outputs, enabled):
    if host.reused:
        return
    # AKS CLI disable deletes DCRs/DCRAs still owned by this private-link fixture.
    if enabled is True:
        update_resource(host, outputs["clusterId"], "2024-10-01", "azureMonitorProfile.metrics.enabled", False)
    update_resource(host, outputs["dceId"], "2023-03-11", "networkAcls.publicNetworkAccess", "Disabled")
    for association, field, target in (
            ("ruleAssociationId", "dataCollectionRuleId", "dcrId"),
            ("configurationAssociationId", "dataCollectionEndpointId", "dceId")):
        host.az("rest", "--method", "put", "--url",
                f"https://management.azure.com{outputs[association]}?api-version=2023-03-11",
                "--body", json.dumps({"properties": {field: outputs[target]}}))


def verify_ampls_private_dns(host, hosts):
    pods = host.kube("get", "pods", "-n", "kube-system", "-o", "json",
                     json_output=True, private=True)["items"]
    selected = {}
    for pod in pods:
        labels = pod["metadata"].get("labels", {})
        kind = ("linux" if labels.get("rsName") == "ama-metrics"
                else "windows" if labels.get("dsName") == "ama-metrics-win-node" else None)
        if kind and pod.get("status", {}).get("phase") == "Running":
            selected.setdefault(kind, pod["metadata"]["name"])
    if set(selected) != set(host.scenario["platforms"]):
        raise RuntimeError("AMPLS DNS proof requires a running collector on each selected platform")
    observed = {}
    for platform, pod in selected.items():
        observed[platform] = {}
        for kind, hostname in hosts.items():
            if not hostname or not re.fullmatch(r"[a-zA-Z0-9.-]+", hostname):
                raise RuntimeError("AMPLS endpoint hostname is missing or invalid")
            if platform == "windows":
                command = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                           f"[System.Net.Dns]::GetHostAddresses('{hostname}') | "
                           "ForEach-Object { $_.IPAddressToString }"]
                addresses = host.kube("exec", pod, "-n", "kube-system", "-c",
                                      "prometheus-collector", "--", *command).split()
            else:
                answer = host.kube("exec", pod, "-n", "kube-system", "-c",
                                   "prometheus-collector", "--", "/usr/sbin/busybox", "nslookup", hostname)
                # Ignore the DNS server's address, which precedes the first answer name.
                addresses = re.findall(r"^Address(?: \d+)?:\s*(\S+)", answer.split("Name:", 1)[-1],
                                       re.MULTILINE) if "Name:" in answer else []
            if not addresses or any(not ipaddress.ip_address(ip).is_private for ip in addresses):
                raise RuntimeError(f"AMPLS {platform} {kind} DNS does not resolve to a private endpoint")
            observed[platform][kind] = {"host": hostname, "addresses": sorted(set(addresses))}
    return observed


def verify_ampls(host, outputs):
    hosts = {
        "configuration": urlsplit(outputs["dceConfigurationEndpoint"]).hostname,
        "ingestion": urlsplit(outputs["dceMetricsIngestionEndpoint"]).hostname,
        "query": urlsplit(outputs["queryEndpoint"]).hostname,
    }
    proof = {"status": "verified", "hosts": hosts, "privateDns": verify_ampls_private_dns(host, hosts),
             "immutableDcrId": host.az("resource", "show", "--ids", outputs["dcrId"],
                                       json_output=True)["properties"]["immutableId"]}
    save(host.args.evidence / "ampls.json", proof)
    print("AMPLS_PROOF " + json.dumps(proof), flush=True)
    return proof



def verify_ca_validation(host):
    collectors = [
        pod for pod in host.kube("get", "pods", "-n", "kube-system", "-o", "json",
                                 json_output=True, private=True)["items"]
        if any(container["name"] == "prometheus-collector" for container in pod["spec"]["containers"])
    ]
    if not collectors:
        raise RuntimeError("No running collector pods to verify the MetricsExtension override")
    for pod in collectors:
        owners = {owner.get("kind") for owner in pod["metadata"].get("ownerReferences", [])}
        config_file = "me.config" if "ReplicaSet" in owners else "me_ds.config"
        config = host.kube("exec", pod["metadata"]["name"], "-n", "kube-system", "-c", "prometheus-collector",
                           "--", "cat", f"/usr/sbin/{config_file}", private=True)
        if json.loads(config).get("validateCertificates") != 2:
            raise RuntimeError("MetricsExtension proxy certificate validation override is not active")
    return {"status": "PASS", "validateCertificates": 2, "collectors": len(collectors)}


def compiled_parameters(args, scenario, commands, version):
    env = deployment_env(args, version, proxy="private-api" in scenario["clusterFeatures"],
                         deadline=commands.deadline)
    envelope = commands.run(["az", "bicep", "build-params", "--file", str(ROOT / scenario["cluster"]),
                             "--stdout"], env=env, json_output=True, private=True)
    template = (json.loads(envelope["templateJson"]) if envelope.get("templateJson") else
                commands.run(["az", "bicep", "build", "--file", str(ROOT / "clusters/aks.bicep"),
                              "--stdout"], env=env, json_output=True, private=True))
    values = {name: definition["defaultValue"] for name, definition in template["parameters"].items()
              if "defaultValue" in definition}
    values.update({name: definition["value"]
                   for name, definition in json.loads(envelope["parametersJson"])["parameters"].items()})
    return values


def verify_secret_watch_version(scenario, cluster, expected=None):
    if "secrets-watch-enforcement" in scenario["clusterFeatures"]:
        actual = cluster.get("kubernetesVersion")
        try:
            supported = version_key(actual) >= (1, 37, 0)
        except ValueError:
            supported = False
        if not supported:
            raise ValueError("Secret-watch cluster must run Kubernetes >=1.37")
        if expected is not None and actual != expected:
            raise ValueError(f"Secret-watch cluster must run the selected Kubernetes {expected}")


def verify_pool_parameters(parameters, scenario, version):
    pools = parameters["nodePools"]
    if not pools or {pool["osType"].lower() for pool in pools} != set(scenario["platforms"]):
        raise ValueError("Compiled pool platforms do not match the scenario")
    for feature, observed in (("arm64", any(p["architecture"] == "arm64" for p in pools)),
                              ("fips", any(p["fips"] for p in pools))):
        if (feature in scenario["clusterFeatures"]) != observed:
            raise ValueError(f"Compiled pools disagree with scenario feature: {feature}")
    for pool in pools:
        sku = pool["osSKU"]
        minor = tuple(map(int, version.split(".")[:2]))
        if ((sku == "Windows2022" and minor >= (1, 37))
                or (sku == "Windows2019" and minor >= (1, 33))):
            raise ValueError(f"{sku} unsupported with selected Kubernetes {version}; no downgrade")
        if type(pool["count"]) is not int or pool["count"] < 1:
            raise ValueError("Compiled pools require positive counts")


def active_subscription(commands, requested=None):
    subscription = commands.run(["az", "account", "show", "--query", "id", "-o", "tsv"],
                                 private=True).strip()
    try:
        uuid.UUID(subscription)
    except ValueError as error:
        raise ValueError("Azure CLI did not return an active subscription ID") from error
    if requested and requested.casefold() != subscription.casefold():
        raise ValueError("Requested subscription does not match the active Azure CLI subscription")
    return subscription


def preflight(args, scenario, commands):
    versions = commands.run(["az", "aks", "get-versions", "--subscription", args.subscription,
                             "--location", args.location, "--only-show-errors", "-o", "json"],
                            json_output=True)
    version = select_version(versions, scenario)
    if "secrets-watch-enforcement" in scenario["clusterFeatures"]:
        print(f"Resolved latest regional AKS version for {args.location}: Kubernetes {version}", flush=True)
    parameters = compiled_parameters(args, scenario, commands, version)
    supported_versions = set()
    for row in versions.get("values", versions.get("orchestrators", [])):
        if (row.get("isPreview") or "KubernetesOfficial" not in row.get("capabilities", {}).get(
                "supportPlan", ["KubernetesOfficial"])):
            continue
        patches = row.get("patchVersions") or {row.get("orchestratorVersion", ""): {}}
        supported_versions.update(patch for patch, details in patches.items()
                                  if re.fullmatch(r"\d+\.\d+\.\d+", patch)
                                  and not (details or {}).get("isPreview"))
    retained = Host(args, scenario, commands)
    existing = bool(retained.persistent_state(
        {"SCENARIO_KUBERNETES_VERSION": version}, parameters["nodePools"], supported_versions))
    if "secrets-watch-enforcement" in scenario["clusterFeatures"] and not existing:
        raise ValueError("The retained secret-watch cluster is missing; refusing to recreate it")
    upgrade_plan = None
    if (existing and "secrets-watch-enforcement" in scenario["clusterFeatures"]
            and retained.current_kubernetes_version != version):
        upgrade_plan = {"action": "aks-upgrade-in-place", "from": retained.current_kubernetes_version,
                        "to": version}
    elif existing:
        version = retained.current_kubernetes_version
    verify_pool_parameters(parameters, scenario, version)
    result = {"scenario": scenario["id"], "subscription": args.subscription, "location": args.location,
              "kubernetesVersion": version, "upgradeChannel": "stable", "expectedPools": parameters["nodePools"],
              "existing": existing}
    if "secrets-watch-enforcement" in scenario["clusterFeatures"]:
        result["upgradePlan"] = upgrade_plan
    save(args.evidence / "preflight.json", result)
    return result


def deployment_env(args, version, proxy=False, deadline=None):
    env = dict(os.environ, SCENARIO_RUN_NAME=args.run_id, SCENARIO_LOCATION=args.location,
               SCENARIO_KUBERNETES_VERSION=version, SCENARIO_OWNER="ama-metrics-e2e",
               SCENARIO_WINDOWS_PASSWORD=secrets.token_urlsafe(32) + "!aA1")
    if proxy:
        executable = shutil.which("ssh-keygen")
        if not executable:
            raise RuntimeError("ssh-keygen is required to mint an owned private/proxy VM public key")
        with tempfile.TemporaryDirectory(prefix="ama-proxy-key-") as directory:
            key = Path(directory) / "key"
            timeout = 60 if deadline is None else min(60, deadline - time.monotonic())
            if timeout <= 0:
                raise RuntimeError("Execution time budget exhausted before proxy key generation")
            subprocess.run([executable, "-q", "-t", "rsa", "-b", "3072", "-N", "", "-C", "ama-metrics-e2e",
                            "-f", str(key)], capture_output=True, check=True, timeout=timeout)
            env["SCENARIO_PROXY_SSH_PUBLIC_KEY"] = key.with_suffix(".pub").read_text().strip()
    return env


def prepare_testkube(args, commands):
    if not args.testkube_version or not re.fullmatch(r"\d+\.\d+\.\d+", args.testkube_version):
        raise ValueError("--testkube-version must be an explicit chart version before provisioning")
    destination = args.evidence / "testkube-chart"
    destination.mkdir()
    commands.run(["helm", "pull", "testkube", "--repo", "https://kubeshop.github.io/helm-charts",
                  "--version", args.testkube_version, "--destination", str(destination)])
    package = destination / f"testkube-{args.testkube_version}.tgz"
    metadata = yaml.safe_load(commands.run(["helm", "show", "chart", str(package)]))
    if metadata["version"] != args.testkube_version:
        raise ValueError("Downloaded TestKube chart version does not match the requested version")
    account = commands.run(["az", "account", "show", "--subscription", args.subscription],
                           json_output=True, private=True)
    user = account["user"]
    if user["type"] not in {"user", "servicePrincipal"}:
        raise ValueError(f"Unsupported Azure CLI identity type: {user['type']}")
    lookup = ["az", "ad", "signed-in-user", "show"] if user["type"] == "user" else [
        "az", "ad", "sp", "show", "--id", user["name"]]
    principal = commands.run([*lookup, "--query", "id", "-o", "tsv"], private=True).strip()
    uuid.UUID(principal)
    return package, principal, "User" if user["type"] == "user" else "ServicePrincipal"


def verify_cilium_profile(cluster):
    network = cluster.get("networkProfile") or {}
    advanced = network.get("advancedNetworking") or {}
    if (network.get("networkPlugin") != "azure"
            or network.get("networkDataplane") != "cilium"
            or advanced.get("enabled") is not True
            or (advanced.get("observability") or {}).get("enabled") is not True
            or (advanced.get("security") or {}).get("enabled") is not True):
        raise RuntimeError("AKS must report the managed Cilium ACNS dataplane, observability and security enabled")


def upgrade_retained_secret_watch(host, outputs, plan):
    if ("secrets-watch-enforcement" not in host.scenario["clusterFeatures"]
            or plan.get("action") != "aks-upgrade-in-place"):
        raise ValueError("Unsupported retained-cluster upgrade plan")
    current = host.current_kubernetes_version
    target = plan.get("to")
    if current == target:
        return
    if (current != plan.get("from") or version_key(current) >= version_key(target)
            or version_key(target) < (1, 37, 0)):
        raise ValueError("Retained secret-watch cluster changed after admission; refusing upgrade")
    print(f"Upgrading retained {host.scenario['id']} AKS cluster in place: {current} -> {target}", flush=True)
    host.az("aks", "upgrade", "--resource-group", host.receipt["resourceGroup"],
            "--name", outputs["clusterName"], "--kubernetes-version", target, "--yes", "--no-wait",
            private=True, timeout_seconds=600)
    wait_for_aks(
        host, outputs["clusterName"],
        lambda cluster: (cluster.get("kubernetesVersion") == target
                         and cluster.get("currentKubernetesVersion") == target
                         and (cluster.get("powerState") or {}).get("code") == "Running"
                         and bool(cluster.get("agentPoolProfiles"))
                         and all(pool.get("currentOrchestratorVersion") == target
                                 and pool.get("provisioningState") == "Succeeded"
                                 for pool in cluster["agentPoolProfiles"])),
        "Retained secret-watch AKS upgrade")
    host.current_kubernetes_version = target


def bootstrap_testkube(host, outputs, package, principal, principal_type, expected_version=None):
    group = host.receipt["resourceGroup"]
    identity = host.az("identity", "create", "--resource-group", group,
                       "--name", "ama-e2e-tests", json_output=True)
    # This subscription also has a broader custom role with the same display name.
    role = RBAC_MONITORING_DATA_READER
    # The fresh private-query probe forwards the caller's token into the collector pod.
    for object_id, kind in ((identity["principalId"], "ServicePrincipal"), (principal, principal_type)):
        assignments = host.az("role", "assignment", "list", "--assignee-object-id", object_id,
                              "--fill-principal-name", "false", "--scope", outputs["workspaceId"],
                              json_output=True, private=True)
        if not any(row.get("scope", "").casefold() == outputs["workspaceId"].casefold()
                   and row.get("principalId", "").casefold() == object_id.casefold()
                   and row.get("roleDefinitionId", "").rsplit("/", 1)[-1].casefold() == role
                   and not row.get("condition") for row in assignments):
            assign = host.az_with_rbac_retry if kind == "ServicePrincipal" else host.az
            assign("role", "assignment", "create", "--assignee-object-id", object_id,
                   "--assignee-principal-type", kind, "--role", role, "--scope", outputs["workspaceId"])
    cluster = host.az("aks", "show", "--resource-group", group, "--name", outputs["clusterName"],
                      json_output=True, private=True)
    verify_secret_watch_version(host.scenario, cluster, expected_version)
    if "managed-acns" in host.scenario["clusterFeatures"]:
        advanced = ((cluster.get("networkProfile") or {}).get("advancedNetworking") or {})
        if (advanced.get("enabled") is not True
                or (advanced.get("observability") or {}).get("enabled") is not True):
            raise RuntimeError("AKS must report managed advanced networking and observability enabled")
        if "cilium" in host.scenario["clusterFeatures"]:
            verify_cilium_profile(cluster)
            host.kube("rollout", "status", "daemonset/cilium", "-n", "kube-system", "--timeout=10m")
    issuer = (cluster.get("oidcIssuerProfile") or {}).get("issuerUrl")
    if not issuer or not (cluster.get("securityProfile", {}).get("workloadIdentity") or {}).get("enabled"):
        raise RuntimeError("The host must enable OIDC and workload identity")
    host.az("identity", "federated-credential", "create", "--resource-group", group,
            "--identity-name", identity["name"], "--name", "testkube",
            "--issuer", issuer, "--subject", "system:serviceaccount:testkube:testkube-api-server-tests-job",
            "--audience", "api://AzureADTokenExchange")
    workflow_values = None
    proxy = cluster.get("httpProxyConfig") or {}
    if proxy.get("enabled") is not False and (proxy.get("httpProxy") or proxy.get("httpsProxy")):
        for endpoint in (proxy.get("httpProxy"), proxy.get("httpsProxy")):
            if endpoint:
                try:
                    parsed = urlsplit(endpoint)
                    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                            or parsed.username is not None or parsed.password is not None
                            or parsed.query or parsed.fragment or parsed.path not in {"", "/"}):
                        raise ValueError
                except ValueError:
                    raise ValueError("Inline TestKube defaults require credential-free HTTP(S) proxy endpoints") from None
        bypass = proxy.get("effectiveNoProxy")
        if bypass is None:
            # Core CLI can omit read-only fields; use the raw ARM response.
            raw_cluster = host.az("rest", "--method", "get", "--url",
                                  cluster["id"] + "?api-version=2026-09-01",
                                  json_output=True, private=True)
            bypass = ((raw_cluster.get("properties") or {}).get("httpProxyConfig") or {}).get("effectiveNoProxy")
        if bypass is None:
            raise ValueError("AKS effectiveNoProxy is required to preserve injected bypass defaults")
        # AKS admission can omit clone init containers; workflow defaults reach them.
        environment = [
            {"name": name, "value": value}
            for key, value in (
                ("HTTP_PROXY", proxy.get("httpProxy")),
                ("HTTPS_PROXY", proxy.get("httpsProxy") or proxy.get("httpProxy")),
                ("NO_PROXY", ",".join([*bypass, "testkube-api-server:8089"])),
            ) if value is not None
            for name in (key, key.lower())
        ]
        workflow_values = yaml.safe_dump({"global": {"testWorkflows": {"globalTemplate": {
            "enabled": True, "inline": True, "spec": {"container": {"env": environment}},
        }}}})
    host.commands.run(["helm", "upgrade", "--install", "testkube", str(package),
                      "--kubeconfig", str(host.kubeconfig), "--namespace", "testkube",
                      "--create-namespace", "--values", str(REPO / "otelcollector/test/testkube/values.yaml"),
                      *(["--values", "-"] if workflow_values is not None else []),
                      # Match the cluster's .svc/.cluster.local bypasses without replacing proxy environment.
                      "--set-string", "testkube-api.storage.endpoint=testkube-minio-service-testkube.testkube.svc.cluster.local:9000",
                      "--set-string", "testkube-api.minio.image.registry=ciosstestimageacrmirror.azurecr.io",
                      "--set-string", "testkube-api.minio.image.repository=thirdparty/testkube/minio",
                      "--set-string", "testkube-api.minio.image.digest=sha256:a0a65125d2fca907e213ec2381f43d7ad792f166a2d44050571850f87f0f24fd",
                      "--set", "testkube-api.minio.podSecurityContext.fsGroup=1001",
                      "--set", "mongodb.nodeAffinityPreset.type=hard",
                      "--set-string", "mongodb.nodeAffinityPreset.key=kubernetes.azure.com/agentpool",
                      "--set-string", "mongodb.nodeAffinityPreset.values[0]=system",
                      "--set", "mongodb.updateStrategy.type=Recreate",
                      "--set-string", "global.testWorkflows.builtinTemplatesInstaller.nodeSelector.kubernetes\\.io/os=linux",
                      "--wait", "--timeout", "20m"], data=workflow_values, private=True)
    host.kube("annotate", "serviceaccount", "testkube-api-server-tests-job", "-n", "testkube",
              f"azure.workload.identity/client-id={identity['clientId']}", "--overwrite")
    host.kube("apply", "-f", str(REPO / "otelcollector/test/testkube/api-server-permissions.yaml"))
    deployments = host.kube("get", "deployments", "-n", "testkube", "-o", "json",
                            json_output=True, private=True)["items"]
    if not deployments:
        raise RuntimeError("TestKube has no deployments")
    for deployment in deployments:
        host.kube("rollout", "status", "deployment/" + deployment["metadata"]["name"],
                  "-n", "testkube", "--timeout=15m")
    # API readiness stays green after bucket initialization exhausts its retries.
    # Replay startup only after MinIO is ready, including on retained clusters.
    host.kube("rollout", "restart", "deployment/testkube-api-server", "-n", "testkube")
    host.kube("rollout", "status", "deployment/testkube-api-server", "-n", "testkube", "--timeout=15m")
    workflows = host.kube("api-resources", "--api-group=testworkflows.testkube.io", "--no-headers")
    if not re.search(r"^testworkflows\s", workflows, re.MULTILINE):
        raise RuntimeError("TestKube workflow API was not installed")
    if "cilium" in host.scenario["clusterFeatures"]:
        # Cilium emits DNS metrics only for inspected DNS traffic; preserve all other egress.
        policy = {
            "apiVersion": "cilium.io/v2", "kind": "CiliumNetworkPolicy",
            "metadata": {"name": "candidate-acns-dns", "namespace": "testkube"},
            "spec": {
                "endpointSelector": {"matchLabels": {"azure.workload.identity/use": "true"}},
                "egress": [
                    {"toPorts": [{"ports": [{"port": "53", "protocol": "ANY"}],
                                  "rules": {"dns": [{"matchPattern": "*"}]}}]},
                    {"toPorts": [{"ports": [
                        {"port": "1", "endPort": 52, "protocol": "ANY"},
                        {"port": "54", "endPort": 65535, "protocol": "ANY"},
                    ]}]},
                ],
            },
        }
        host.kube("apply", "-f", "-", data=json.dumps(policy))
    host.query_client_id = identity["clientId"]
    host.query_endpoint = outputs["queryEndpoint"]
    host.cluster_name = outputs["clusterName"]
    return cluster


def resolve_build_images(args, image_config, deadline=None):
    images = []
    for source in image_config["tagSources"]:
        component = source["component"]
        variable = source["environment"]
        digest = os.environ.get(variable, "")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError(f"{variable} must be the immutable producer manifest digest")
        resolved = resolve_tag(component, digest, deadline) if deadline is not None else resolve_tag(component, digest)
        if any(image.get("indexRef", "").rsplit("@", 1)[-1] != digest for image in resolved):
            raise ValueError(f"{variable} resolved a different producer manifest")
        images.extend(resolved)
    for image in images:
        image["manifestRef"] = image["indexRef"]
    save(args.evidence / "images.json", images)
    return images


def cleanup_reference_apps(host):
    resource = "servicemonitors.azmonitoring.coreos.com"
    host.kube("delete", resource, "scenario-network-probe", "-n", "default",
              "--ignore-not-found", "--wait=true", "--timeout=5m")
    fixtures = [
        "otelcollector/test/test-cluster-yamls/customresources/prometheus-reference-app.yaml",
        "internal/referenceapp/prometheus-reference-app.yaml",
    ]
    if "windows" in host.scenario["platforms"]:
        fixtures.append("internal/referenceapp/win-prometheus-reference-app.yaml")
    for fixture in fixtures:
        host.kube("delete", "-f", str(REPO / fixture), "-n", "default",
                  "--ignore-not-found", "--wait=true", "--timeout=5m")
    if "windows" in host.scenario["platforms"]:
        host.kube("delete", "daemonset/windows-exporter", "configmap/windows-exporter-config", "-n", "monitoring",
                  "--ignore-not-found", "--wait=true", "--timeout=5m")
        if getattr(host, "created_monitoring", False):
            host.kube("delete", "namespace", "monitoring", "--ignore-not-found", "--wait=true", "--timeout=5m")
    if "otlp" in host.scenario["clusterFeatures"]:
        host.kube("delete", "service", "candidate-otlp", "-n", "kube-system",
                  "--ignore-not-found", "--wait=true", "--timeout=5m")
    if (set(host.scenario["clusterFeatures"]) & {"private-api", "ampls"}
            and host.created_network_probe_monitor):
        host.kube("delete", resource, host.network_probe_name, "-n", "default",
                  "--ignore-not-found", "--wait=true", "--timeout=5m")
        remaining = host.kube("get", resource, host.network_probe_name, "-n", "default",
                              "--ignore-not-found", "-o", "name").strip()
        if remaining:
            raise RuntimeError("Run-specific network probe monitor was not removed")
        host.created_network_probe_monitor = False


def apply_reference_app(host, windows=False):
    name = "win-prometheus-reference-app" if windows else "prometheus-reference-app"
    source = REPO / f"internal/referenceapp/{name}.yaml"
    documents = list(yaml.safe_load_all(source.read_text()))
    pod = documents[0]["spec"]["template"]["spec"]
    if windows:
        go = next(container for container in pod["containers"] if container["name"] == f"{name}-golang")
        next(variable for variable in go["env"] if variable["name"] == "RUN_PERF_TEST")["value"] = "false"
    else:
        python = next(container for container in pod["containers"]
                      if container["name"] == "prometheus-reference-app-python")
        pod["containers"].remove(python)
        # The Go app also binds this port; start the Python sidecar first.
        python["restartPolicy"] = "Always"
        python["startupProbe"] = {
            "tcpSocket": {"port": python["ports"][0]["containerPort"]},
            "periodSeconds": 1,
            "failureThreshold": 60,
        }
        pod.setdefault("initContainers", []).append(python)
    host.kube("apply", "-f", "-", data=yaml.safe_dump_all(documents))
    host.kube("rollout", "status", f"deployment/{name}", "--timeout=10m")


def install_windows_exporter(host):
    if not host.kube("get", "namespace", "monitoring", "--ignore-not-found", "-o", "name").strip():
        host.kube("create", "namespace", "monitoring")
        host.created_monitoring = True
    host.kube("apply", "-f", str(REPO / "internal/windowsExporterInstaller/windows-exporter-daemonset.yaml"))
    host.kube("rollout", "status", "daemonset/windows-exporter", "-n", "monitoring", "--timeout=10m")


def execute(args, scenario, variants, lifecycle, image_config, suites, commands):
    if commands.deadline is None:
        commands.deadline = time.monotonic() + args.max_run_seconds
    features = set(scenario["clusterFeatures"])
    ampls = "ampls" in features
    ampls_proxy = ampls and "http-proxy" in features
    otlp = "otlp" in features
    enable_otlp = ampls_proxy or otlp
    managed_acns_cilium = {"managed-acns", "cilium"} <= features
    secret_watch = "secrets-watch-enforcement" in features
    args.source_sha = os.environ["BUILD_SOURCEVERSION"]
    source = args.source_sha
    build_images = resolve_build_images(args, image_config, commands.deadline)
    selected_settings = scenario_settings(scenario, variants)
    for name in selected_settings:
        variant = variants[name]
        label_filter(scenario, variant)
    label_filter(scenario)
    resolved = preflight(args, scenario, commands)
    images, mapping = image_mapping(build_images, scenario["platforms"],
                                    scenario["clusterFeatures"], resolved["expectedPools"], image_config)
    testkube = prepare_testkube(args, commands)
    env = deployment_env(args, resolved["kubernetesVersion"], proxy="private-api" in scenario["clusterFeatures"],
                         deadline=commands.deadline)
    host = Host(args, scenario, commands)
    outcome = {"scenario": scenario["id"], "runId": args.run_id, "buildId": os.environ["BUILD_BUILDID"],
               "executionEngine": "testkube",
               "sourceSha": source, "status": "RUNNING", "settings": {}}
    reference_apps_ready = False
    baseline = None
    try:
        outputs = host.provision(env, resolved["expectedPools"])
        resolved["existing"] = host.reused
        group, cluster = host.receipt["resourceGroup"], outputs["clusterName"]
        host.az("aks", "get-credentials", "--resource-group", group, "--name", cluster,
                "--file", str(host.kubeconfig), "--admin", private=True)
        abort_orphaned_executions(host)
        if secret_watch:
            if resolved.get("upgradePlan"):
                upgrade_retained_secret_watch(host, outputs, resolved["upgradePlan"])
        if ampls_proxy:
            configure_ampls_cluster_proxy(host, outputs)
        host.kube("wait", "nodes", "--all", "--for=condition=Ready", "--timeout=20m")
        state = bootstrap_testkube(host, outputs, *testkube, expected_version=resolved["kubernetesVersion"])
        nodes = host.kube("get", "nodes", "-o", "json", json_output=True, private=True)["items"]
        verify_pool_inventory(resolved["expectedPools"], state["agentPoolProfiles"], nodes)
        handoff = not resolved["existing"] or (managed_acns_cilium
            and ((state.get("azureMonitorProfile") or {}).get("metrics") or {}).get("enabled") is True)
        enable_addon = not resolved["existing"]
        if (ampls and not host.reused) or (
                not ampls and "http-proxy" in features and "custom-ca" not in features):
            managed_enabled = bool(((state.get("azureMonitorProfile") or {}).get("metrics") or {}).get("enabled"))
            needs_token = not host.kube("get", "secret/aad-msi-auth-token", "-n", "kube-system",
                                       "--ignore-not-found", "-o", "name", private=True).strip()
            enable_addon = needs_token and not managed_enabled
            handoff = needs_token or managed_enabled
        if enable_addon:
            host.az("aks", "update", "--resource-group", group, "--name", cluster,
                    "--enable-azure-monitor-metrics", "--azure-monitor-workspace-resource-id", outputs["workspaceId"],
                    "--no-wait", timeout_seconds=600)
            wait_for_aks(host, cluster, lambda row: (
                ((row.get("azureMonitorProfile") or {}).get("metrics") or {}).get("enabled") is True),
                "AKS metrics addon enablement")
        if not (ampls and host.reused):
            host.kube("wait", "--for=create", "secret/aad-msi-auth-token",
                      "-n", "kube-system", "--timeout=15m", private=True)
        if ampls and not host.reused:
            initialize_ampls(host, outputs, handoff)
        elif handoff:
            if managed_acns_cilium:
                # CLI addon disable deletes the DCR/DCRAs still owned by this fixture.
                update_resource(host, outputs["clusterId"], "2024-10-01", "azureMonitorProfile.metrics.enabled", False)
            else:
                host.az("aks", "update", "--resource-group", group, "--name", cluster,
                        "--disable-azure-monitor-metrics", "--no-wait", timeout_seconds=600)
                wait_for_aks(host, cluster, lambda row: (
                    ((row.get("azureMonitorProfile") or {}).get("metrics") or {}).get("enabled") is False),
                    "AKS metrics addon disablement")
        if managed_acns_cilium:
            association_url = f"https://management.azure.com{outputs['ruleAssociationId']}?api-version=2023-03-11"
            host.az("rest", "--method", "put", "--url", association_url,
                    "--body", json.dumps({"properties": {"dataCollectionRuleId": outputs["dcrId"]}}))

        state = host.az("aks", "show", "--resource-group", group, "--name", cluster, json_output=True)
        outputs["kubernetesVersion"] = state["kubernetesVersion"]
        verify_secret_watch_version(scenario, state, resolved["kubernetesVersion"])
        if managed_acns_cilium:
            verify_cilium_profile(state)
        if ((state.get("azureMonitorProfile") or {}).get("metrics") or {}).get("enabled"):
            raise RuntimeError("Managed addon is still enabled; refusing competing Helm ownership")
        if handoff:
            deadline = time.monotonic() + 600
            managed = {"ama-metrics", "ama-metrics-node", "ama-metrics-win-node",
                       "ama-metrics-operator-targets", "ama-metrics-ksm"}
            while True:
                remaining = host.kube("get", "deployments,daemonsets", "-n", "kube-system",
                                      "-o", "json", json_output=True, private=True)["items"]
                if not any(resource["metadata"]["name"] in managed for resource in remaining):
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError("Managed addon workloads remain; refusing competing Helm ownership")
                time.sleep(remaining_time(commands, 10))
        baseline = snapshot(host, [("ConfigMap", name, lifecycle["namespace"])
                                   for name in lifecycle["resetConfigMaps"]])
        if enable_otlp:
            settings = enable_otlp_settings(
                (REPO / "otelcollector/test/test-cluster-yamls/configmaps/ama-metrics-settings-configmap.yaml")
                .read_text(), lifecycle)
            host.kube("apply", "-f", "-", data=settings, private=True)
        chart = render_chart(commands, args.evidence, outputs, source, mapping, image_config["containerRoles"],
                             otlp=enable_otlp)
        commands.run(["helm", "upgrade", "--install", "ama-metrics", str(chart),
                      "--kubeconfig", str(host.kubeconfig), "--namespace", "kube-system",
                      "--wait", "--timeout", "20m"])
        for resource in ("deployment/ama-metrics", "deployment/ama-metrics-operator-targets", "daemonset/ama-metrics-node"):
            host.kube("rollout", "status", resource, "-n", "kube-system", "--timeout=15m")
        if "windows" in scenario["platforms"]:
            host.kube("rollout", "status", "daemonset/ama-metrics-win-node", "-n", "kube-system", "--timeout=20m")
        reference_apps_ready = True
        cleanup_reference_apps(host)
        if "windows" in scenario["platforms"] and ampls:
            install_windows_exporter(host)
        save(args.evidence / "images-before.json", audit_images(host, images, image_config))
        if ampls:
            outcome["ampls"] = verify_ampls(host, outputs)
        if ampls_proxy:
            proxy_started = time.time()
            warm = verify_me_configuration(host, outcome["ampls"], 0)
            for resource in ("deployment/ama-metrics", "daemonset/ama-metrics-node"):
                host.kube("rollout", "restart", resource, "-n", "kube-system")
                host.kube("rollout", "status", resource, "-n", "kube-system", "--timeout=15m")
            for pod in warm["collectors"]:
                host.kube("wait", "--for=delete", f"pod/{pod['pod']}", "-n", "kube-system", "--timeout=5m")
            outcome["meConfiguration"] = verify_me_configuration(host, outcome["ampls"], proxy_started)
        if managed_acns_cilium:
            apply_reference_app(host)
        for name in selected_settings:
            outcome["settings"][name] = settings_slot(host, variants[name], lifecycle)
        if "windows" in scenario["platforms"] and not ampls:
            install_windows_exporter(host)
        # Health suites depend on the repository's existing reference-app scrape fixtures.
        for name in ("ama-metrics-prometheus-config-configmap.yaml",
                     "ama-metrics-prometheus-config-node-configmap.yaml",
                     "ama-metrics-prometheus-config-node-windows-configmap.yaml",
                     "ama-metrics-settings-configmap.yaml"):
            if enable_otlp and name == "ama-metrics-settings-configmap.yaml":
                continue
            host.kube("apply", "-f", str(REPO / "otelcollector/test/test-cluster-yamls/configmaps" / name))
        apply_reference_app(host)
        if "windows" in scenario["platforms"]:
            apply_reference_app(host, windows=True)
        monitors = list(yaml.safe_load_all(
            (REPO / "otelcollector/test/test-cluster-yamls/customresources/prometheus-reference-app.yaml").read_text()))
        probe_started = time.time()
        host.kube("apply", "-f", "-", data=yaml.safe_dump_all(
            mark_health_monitors(monitors, args.run_id)), private=True)
        restart_collectors(host)
        health_started = time.time()
        outcome["suites"] = {}
        for suite in suites:
            outcome["suites"][suite] = run_suite(host, suite, args.evidence / "health" / suite,
                                                label_filter(scenario))
        if otlp:
            service = {
                "apiVersion": "v1", "kind": "Service",
                "metadata": {"name": "candidate-otlp", "namespace": "kube-system"},
                "spec": {"selector": {"dsName": "ama-metrics-node"},
                         "ports": [{"port": 56681, "targetPort": 56681}]},
            }
            host.kube("apply", "-f", "-", data=json.dumps(service), private=True)
            outcome["suites"]["otlp"] = run_suite(
                host, "querymetrics", args.evidence / "health" / "otlp", "scenario-otlp")
        if enable_otlp:
            outcome["suites"]["otlp-processes"] = run_suite(
                host, "containerstatus", args.evidence / "health" / "otlp-processes", "otlp && !windows")
        if "private-api" in scenario["clusterFeatures"] or ampls:
            probe_started = time.time()
            network_probe_monitor(host, args.run_id)
        if "http-proxy" in scenario["clusterFeatures"] and not ampls_proxy:
            phase = "trusted-ca" if "custom-ca" in scenario["clusterFeatures"] else "default"
            route_started = probe_started if phase == "trusted-ca" else health_started
            outcome["proxy"] = verify_proxy(host, outputs, route_started, phase)
        outcome["ingestion"] = verify_ingestion(host, outputs, probe_started)
        if ampls:
            print("AMPLS_PRIVATE_INGESTION " + json.dumps(outcome["ingestion"]), flush=True)
        if ampls_proxy:
            outcome["proxy"] = verify_proxy(
                host, outputs, proxy_started, ampls_proof=outcome.get("ampls"))
        if "custom-ca" in scenario["clusterFeatures"]:
            outcome["ca"] = verify_ca_validation(host)
        save(args.evidence / "images-after.json", audit_images(host, images, image_config))
        outcome["status"] = "TESTS_PASSED"
    except (RuntimeError, ValueError, KeyError, OSError, ET.ParseError, yaml.YAMLError) as failure:
        outcome.update(status="FAIL", error=str(failure))
        raise
    finally:
        with defer_interrupt():
            commands.deadline = None
            try:
                if getattr(host, "workflow_unsettled", False):
                    raise RuntimeError("TestKube execution not confirmed stopped; fixture restoration is unsafe")
                try:
                    if baseline is not None:
                        commands.deadline = time.monotonic() + 600
                        try:
                            restore(host, baseline, preserve_settings=ampls_proxy,
                                    settings_identity=("ConfigMap", lifecycle["settingsConfigMap"],
                                                       lifecycle["namespace"]))
                            verify_ksm_settings(host, baseline.get(("ConfigMap", lifecycle["settingsConfigMap"],
                                                                     lifecycle["namespace"])))
                        finally:
                            commands.deadline = None
                finally:
                    if reference_apps_ready:
                        cleanup_reference_apps(host)

            except (RuntimeError, ValueError, OSError, KeyError) as failure:
                outcome.update(status="FAIL", fixtureCleanupError=str(failure))
                if outcome.get("error"):
                    raise RuntimeError(f"{outcome['error']}; fixture cleanup: {failure}") from failure
                raise
            finally:
                try:
                    outcome["resources"] = host.retain()
                    if outcome["status"] == "TESTS_PASSED":
                        if not outcome["resources"].get("retained"):
                            raise RuntimeError("Successful tests but retained resource inventory is incomplete")
                        outcome["status"] = "PASS"
                except (RuntimeError, ValueError, OSError, KeyError) as failure:
                    outcome.update(status="FAIL", retentionError=str(failure))
                    raise
                finally:
                    save(args.evidence / "result.json", outcome)
    return outcome


def aggregate(args):
    from scan_trivy import LINUX_ARCHITECTURE_POLICY

    variants, _ = catalog(args.settings_root)
    matrix = validate_matrix(load(args.matrix), variants)
    report = {"buildId": args.build_id, "sourceSha": args.source_sha,
              "status": "BLOCKED", "approval": "not-performed", "merge": "not-performed",
              "linuxArchitecturePolicy": LINUX_ARCHITECTURE_POLICY,
              "scenarioErrors": [], "scanEvidenceGaps": [], "vulnerabilityFindings": []}
    if not re.fullmatch(r"[1-9][0-9]*", args.build_id or "") or not re.fullmatch(
            r"[0-9a-f]{40,64}", args.source_sha or ""):
        raise ValueError("Aggregate requires the current build ID and exact source SHA")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", args.windows_manifest_digest or ""):
        raise ValueError("Aggregate requires the immutable Windows build manifest")
    windows_images = {image["ref"]: image["indexRef"] for image in resolve_tag("collector", args.windows_manifest_digest)
                      if image["os"] == "windows" and image["arch"] == "amd64"}
    observed_images = set()
    observed_linux = []
    for row in matrix["scenarios"]:
        if row.get("blockedReason"):
            continue
        name = row["id"]
        try:
            variable = "EXPECTED_ATTEMPT_" + name.replace("-", "_").upper()
            attempt = os.environ.get(variable, "")
            if not re.fullmatch(
                    rf"{re.escape(args.build_id)}-{re.escape(name)}-[1-9][0-9]*-[1-9][0-9]*", attempt):
                raise ValueError("Missing or invalid authoritative scenario attempt")
            evidence = args.evidence / ("scenario-e2e-" + attempt)
            if not evidence.is_dir():
                raise ValueError("Authoritative scenario artifact is missing")
            result = load(evidence / "result.json")
            if (result.get("scenario") != name or result.get("status") != "PASS"
                    or result.get("sourceSha") != args.source_sha or str(result.get("buildId")) != args.build_id):
                raise ValueError("Scenario did not pass for this build and source")
            if set(result["settings"]) != set(scenario_settings(row, variants)):
                raise ValueError("Incomplete settings coverage")
            features = set(row["clusterFeatures"])
            expected_suites = set(health_suites())
            if "otlp" in features:
                expected_suites.add("otlp")
            if "otlp" in features or {"ampls", "http-proxy"} <= features:
                expected_suites.add("otlp-processes")
            if set(result["suites"]) != expected_suites:
                raise ValueError("Incomplete health suite coverage")
            if any(execution.get("status") != "passed"
                   for execution in [*result["settings"].values(), *result["suites"].values()]):
                raise ValueError("Missing passed TestKube execution")
            if (result["ingestion"].get("status") != "fresh" or result["ingestion"].get("marker") != result.get("runId")
                    or result["resources"].get("retained") is not True):
                raise ValueError("Fresh ingestion or retained resource evidence is missing")
            if "ampls" in features and (result.get("ampls") or {}).get("status") != "verified":
                raise ValueError("AMPLS private-link evidence is missing")
            if {"ampls", "http-proxy"} <= features and (result.get("meConfiguration") or {}).get("status") != "PASS":
                raise ValueError("AMPLS proxy ME configuration evidence is missing")
            resolved_images = load(evidence / "images.json")
            for phase in ("before", "after"):
                images = load(evidence / f"images-{phase}.json")
                if not images:
                    raise ValueError("Runtime image evidence is incomplete")
                observed_images.update((image["imageID"], image.get("kernel", ""))
                                       for image in images if image.get("component") == "collector")
                linux = [image for image in images if image.get("component") == "collector"
                         and image.get("os") == "linux" and image.get("arch") == "amd64"]
                observed_linux.append({
                    resolved["ref"] for resolved in resolved_images
                    if resolved.get("name") == "collector" and resolved.get("os") == "linux"
                    and resolved.get("arch") == "amd64" and DIGEST.fullmatch(resolved.get("ref", ""))
                    and linux and all(
                        any(isinstance(ref, str) and DIGEST.fullmatch(ref)
                            and image["imageID"].endswith(ref.rsplit("@", 1)[-1])
                            for ref in (resolved.get("ref"), resolved.get("indexRef")))
                        for image in linux)
                })
        except (ValueError, OSError, KeyError) as failure:
            report["scenarioErrors"].append({"scenario": name, "error": str(failure)})
    required = (
        ("Linux/amd64 collector HIGH/CRITICAL/MEDIUM findings with fixes; not full image clearance",
         "SCAN_ARTIFACT_LINUX", "vulnerability-scan", "scans/comparison.json"),
        ("Linux/amd64 collector Qualys QIDs; not full image clearance",
         "SCAN_ARTIFACT_LINUX", "vulnerability-scan", "qualys/comparison.json"),
        ("Windows Server 2019/amd64 collector Qualys QIDs; not full image clearance",
         "SCAN_ARTIFACT_WS2019", "vulnerability-windows", "comparison.json"),
        ("Windows Server 2022/amd64 collector Qualys QIDs; not full image clearance",
         "SCAN_ARTIFACT_WS2022", "vulnerability-windows", "comparison.json"),
    )
    for scope, variable, prefix, relative in required:
        artifact = os.environ.get(variable, "")
        pattern = (rf"{prefix}-{re.escape(args.build_id)}-[1-9][0-9]*-[1-9][0-9]*-"
                   r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
        try:
            if not re.fullmatch(pattern, artifact):
                raise ValueError("Missing or invalid authoritative scan artifact")
            comparison = load(args.evidence / artifact / relative)
            if not isinstance(comparison, dict) or comparison.get("scope") != scope:
                raise ValueError("Scan comparison has the wrong scope")
        except (ValueError, OSError, KeyError):
            report["scanEvidenceGaps"].append(scope)
            continue
        candidate = comparison.get("candidate")
        image = (candidate.get("image", candidate.get("requestedRef", ""))
                 if isinstance(candidate, dict) else "")
        if (comparison.get("verdict") not in {"PASS", "COMPLETE", "FINDINGS"}
                or not DIGEST.fullmatch(image)
                or (scope.startswith("Windows Server ") and image not in windows_images)
                or (scope.startswith("Linux/") and
                    (not observed_linux or any(image not in refs for refs in observed_linux)))
                or (scope.startswith("Windows Server 2022/")
                # Kubelet reports the shared index digest; only a WS2022-kernel runtime proves this child ran.
                and not any(windows_image_compatible(kernel, "10.0.20348")
                            and runtime.endswith(ref.rsplit("@", 1)[-1])
                            for runtime, kernel in observed_images
                            for ref in (image, windows_images[image])))):
            report["scanEvidenceGaps"].append(scope)
        elif comparison["verdict"] == "FINDINGS":
            report["vulnerabilityFindings"].append(scope)
    if not report["scenarioErrors"] and not report["scanEvidenceGaps"]:
        report["status"] = "ELIGIBLE_FOR_HUMAN_REVIEW"
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(report, output, indent=2)
        output.write("\n")
    print(json.dumps(report))
    return int(report["status"] == "BLOCKED")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("validate", "preflight", "run", "aggregate"))
    parser.add_argument("--matrix", type=Path, default=ROOT / "matrix.json")
    parser.add_argument("--settings-root", type=Path, default=ROOT / "settings")
    parser.add_argument("--scenario", default="default")
    parser.add_argument("--subscription")
    parser.add_argument("--location")
    parser.add_argument("--run-id", default=str(uuid.uuid4()))
    parser.add_argument("--testkube-version", help="Explicit TestKube Helm chart version; required for run")
    parser.add_argument("--kubectl", default="kubectl", help="kubectl executable name or absolute path")
    parser.add_argument("--tools-bin", type=Path, help="Directory containing scoped TestKube CLI/jq executables")
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--build-id")
    parser.add_argument("--source-sha")
    parser.add_argument("--windows-manifest-digest")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--max-run-seconds", type=int, default=14400)
    args = parser.parse_args(argv)
    if args.action == "aggregate":
        if args.output is None:
            parser.error("Aggregate requires --output")
        return aggregate(args)
    if args.action == "run":
        if os.environ.get("ENVIRONMENT_NAME") != f"Prometheus-Collector-{args.scenario}":
            raise ValueError(f"Cluster scenarios require the Prometheus-Collector-{args.scenario} deployment environment")
        if args.matrix.resolve() != ROOT / "matrix.json" or args.settings_root.resolve() != ROOT / "settings":
            raise ValueError("Scenario matrix and settings must come from this checkout")
    args.evidence = args.evidence.resolve()
    uuid.UUID(args.run_id)
    if args.max_run_seconds <= 0:
        raise ValueError("max-run-seconds must be positive")
    commands = Commands(args.evidence)
    if args.action == "run":
        commands.deadline = time.monotonic() + args.max_run_seconds
    if args.action in {"preflight", "run"}:
        args.subscription = active_subscription(commands, args.subscription)
    variants, lifecycle = catalog(args.settings_root.resolve())
    matrix = validate_matrix(load(args.matrix), variants)
    suites = health_suites()
    if args.action == "validate":
        save(args.evidence / "validation.json", {
            "scenarios": len(matrix["scenarios"]), "variants": list(variants), "healthSuites": suites})
        return 0

    scenario = next((s for s in matrix["scenarios"] if s["id"] == args.scenario), None)
    if not scenario:
        raise ValueError(f"Unknown scenario: {args.scenario}")
    if scenario.get("blockedReason"):
        raise ValueError(f"BLOCKED: {scenario['blockedReason']}")
    if args.location is None:
        args.location = scenario["location"]
    if args.action == "preflight":
        preflight(args, scenario, commands)
    else:
        previous = {number: signal.signal(number, interrupted) for number in (signal.SIGINT, signal.SIGTERM)}
        try:
            execute(args, scenario, variants, lifecycle, matrix["buildImages"], suites, commands)
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, RuntimeError, KeyError, OSError, ET.ParseError, yaml.YAMLError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(1)
