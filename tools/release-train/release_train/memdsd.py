"""MetricsExtension / mdsd / Windows MA version discovery and pin bumps (stdlib only)."""
from __future__ import annotations

import gzip
import json
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime
from typing import Callable, Iterable, Mapping

Fetch = Callable[..., bytes]

PIN_FILES = {
    "setup.sh": "otelcollector/scripts/setup.sh",
    "ccpsetup.sh": "otelcollector/scripts/ccpsetup.sh",
    "setup.ps1": "otelcollector/build/windows/scripts/setup.ps1",
}
COMPONENTS = ("mdsd", "metricsext2", "meWindows", "maWindows")
RPM_NAMES = {"mdsd": "azure-mdsd", "metricsext2": "metricsext2"}
FEED_IDS = {"meWindows": "mdmmetricsextension", "maWindows": "genevamonitoringagent"}
REHOST_KINDS = {"meWindows": "me", "maWindows": "ma"}

PMC_BASE = "https://packages.microsoft.com/azurelinux/3.0/prod/ms-non-oss/"
PMC_ARCHES = ("x86_64", "aarch64")
FEED_BASE = "https://msazure.pkgs.visualstudio.com/_packaging/Official/nuget/v3/flat2/"
# Entra resource for the Azure DevOps feed bearer token the caller puts in feed_headers.
FEED_TOKEN_RESOURCE = "499b84ac-1321-427f-aa17-267ca6975798"

_NUM = r"\d+(?:\.\d+)+"
_HYPH = r"\d+(?:-\d+)+"
_NUMERIC_RE = re.compile(_NUM)
_VERSION_RE = re.compile(r"(?P<nums>\d+(?:\.\d+)*)(?:[-~](?P<pre>[0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*))?(?:\+[0-9A-Za-z.-]+)?")
_ME_TAG_RE = re.compile(rf"Prometheus-ME-Windows-(?P<tag>{_HYPH})(?![\w-])")
_MA_TAG_RE = re.compile(rf"Prometheus-MA-Windows-(?P<tag>{_HYPH})(?![\w-])")
_ME_URL_RE = re.compile(rf"releases/download/Prometheus-ME-Windows-{_HYPH}/MdmMetricsExtension\.{_NUM}\.nupkg")
_MA_URL_RE = re.compile(rf"releases/download/Prometheus-MA-Windows-{_HYPH}/genevamonitoringagent\.{_NUM}\.zip")
_ME_NAME_RE = re.compile(rf"(?<![\w.])mdmmetricsextension\.(?P<ver>{_NUM})\.(?:nupkg|zip)\b", re.IGNORECASE)
_MA_NAME_RE = re.compile(rf"(?<![\w.])genevamonitoringagent\.(?P<ver>{_NUM})\.zip\b", re.IGNORECASE)
_PS1_SPECS = {
    "me": ("MetricsExtension", _ME_NAME_RE, _ME_TAG_RE, _ME_URL_RE,
           "releases/download/Prometheus-ME-Windows-<ver>/MdmMetricsExtension.<ver>.nupkg"),
    "ma": ("GenevaMonitoringAgent", _MA_NAME_RE, _MA_TAG_RE, _MA_URL_RE,
           "releases/download/Prometheus-MA-Windows-<ver>/genevamonitoringagent.<ver>.zip"),
}
_FEED_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]*")
_FEED_VERSION_RE = re.compile(r"[0-9][0-9a-z.-]*")


def _tdnf_pin_re(package: str, version: str | None = None) -> re.Pattern:
    """`tdnf install ... <package>-<version>` on a non-comment line; ``pre`` is everything up to the version."""
    ver = re.escape(version) if version else _NUM
    return re.compile(
        rf"(?m)^(?P<pre>(?![ \t]*#)[^\n]*?\btdnf\b[^\n]*?\binstall\b[^\n]*?(?<=[ \t]){re.escape(package)}-)"
        rf"(?P<ver>{ver})(?=\s|$)"
    )


def _unique(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(values))


def _find(files: Mapping[str, str], short: str) -> tuple[str | None, str | None]:
    """Look a pin file up by repo path, then by short name, then by any path ending in the repo path."""
    path = PIN_FILES[short]
    normalized = {key: key.replace("\\", "/") for key in files}
    for matches in (
        lambda n: n == path,
        lambda n: n == short,
        lambda n: n.endswith("/" + path),
    ):
        for key, norm in normalized.items():
            if matches(norm):
                return key, files[key]
    return None, None


def _require_numeric(version, what: str) -> str:
    if not isinstance(version, str) or not _NUMERIC_RE.fullmatch(version):
        raise ValueError(f"{what}: expected a dotted numeric version, got {version!r}")
    return version


def _ps1_version(text: str, kind: str, problems: list[str]) -> str | None:
    label, name_re, tag_re, url_re, url_hint = _PS1_SPECS[kind]
    path = PIN_FILES["setup.ps1"]
    names = _unique(m["ver"] for m in name_re.finditer(text))
    tags = _unique(m["tag"] for m in tag_re.finditer(text))
    versions = _unique(names + [tag.replace("-", ".") for tag in tags])
    ok = True
    if not url_re.search(text):
        problems.append(f"{path}: {label} release URL {url_hint} not found")
        ok = False
    if len(versions) > 1:
        problems.append(
            f"{path}: {label} versions disagree: package names {', '.join(names) or '-'} "
            f"vs release tags {', '.join(tags) or '-'}"
        )
        ok = False
    return versions[0] if ok and versions else None


def current_pins(files: Mapping[str, str]) -> dict[str, str]:
    """Read the mdsd / metricsext2 / Windows ME / Windows MA pins; raise ValueError listing every problem."""
    problems: list[str] = []
    linux: dict[tuple[str, str], str] = {}
    for short in ("setup.sh", "ccpsetup.sh"):
        key, text = _find(files, short)
        if key is None:
            problems.append(f"{PIN_FILES[short]}: file not provided")
            continue
        for component, package in RPM_NAMES.items():
            found = _unique(m["ver"] for m in _tdnf_pin_re(package).finditer(text))
            if not found:
                problems.append(f"{PIN_FILES[short]}: no 'tdnf install {package}-<version>' pin found")
            elif len(found) > 1:
                problems.append(f"{PIN_FILES[short]}: conflicting {package} pins {', '.join(found)}")
            else:
                linux[(short, component)] = found[0]

    pins: dict[str, str] = {}
    for component, package in RPM_NAMES.items():
        main, ccp = linux.get(("setup.sh", component)), linux.get(("ccpsetup.sh", component))
        if main and ccp and main != ccp:
            problems.append(f"{package} pins disagree: setup.sh={main}, ccpsetup.sh={ccp}")
        elif main and ccp:
            pins[component] = main

    key, text = _find(files, "setup.ps1")
    if key is None:
        problems.append(f"{PIN_FILES['setup.ps1']}: file not provided")
    else:
        me = _ps1_version(text, "me", problems)
        ma = _ps1_version(text, "ma", problems)
        if me:
            pins["meWindows"] = me
        if ma:
            pins["maWindows"] = ma

    if problems:
        raise ValueError("invalid version pins:\n- " + "\n- ".join(problems))
    return {component: pins[component] for component in COMPONENTS}


def version_key(version: str) -> tuple:
    """Sortable key: numeric components (trailing zeros ignored); a prerelease sorts before its release."""
    match = _VERSION_RE.fullmatch(version) if isinstance(version, str) else None
    if match is None:
        raise ValueError(f"unparseable version {version!r}")
    nums = [int(part) for part in match["nums"].split(".")]
    while len(nums) > 1 and nums[-1] == 0:
        nums.pop()
    if match["pre"] is None:
        return (tuple(nums), 1, ())
    ids = tuple(
        (0, int(ident), "") if ident.isdigit() else (1, 0, ident)
        for ident in re.split(r"[.-]", match["pre"])
    )
    return (tuple(nums), 0, ids)


def _stable_key(version) -> tuple | None:
    try:
        key = version_key(version)
    except ValueError:
        return None
    return key if key[1] == 1 else None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(element: ET.Element, name: str) -> ET.Element | None:
    return next((child for child in element if _local(child.tag) == name), None)


def parse_repomd(xml_bytes: bytes) -> str:
    """The relative href of the primary metadata in a repomd.xml."""
    root = ET.fromstring(xml_bytes)
    for data in root:
        if _local(data.tag) != "data" or data.get("type") != "primary":
            continue
        location = _child(data, "location")
        href = location.get("href") if location is not None else None
        if not href or "://" in href or href.startswith("/") or "\\" in href or ".." in href.split("/"):
            raise ValueError(f"unexpected primary location href {href!r}")
        return href
    raise ValueError("repomd.xml has no primary metadata entry")


def parse_primary(xml_bytes: bytes, names: Iterable[str] = ("azure-mdsd", "metricsext2")) -> dict[str, list[tuple[str, str]]]:
    """``{name: [(ver, rel), ...]}`` for the requested rpm package names, in document order."""
    found: dict[str, list[tuple[str, str]]] = {name: [] for name in names}
    root = ET.fromstring(xml_bytes)
    for package in root:
        if _local(package.tag) != "package" or package.get("type", "rpm") != "rpm":
            continue
        name_el, version_el = _child(package, "name"), _child(package, "version")
        name = (name_el.text or "").strip() if name_el is not None else ""
        if name not in found or version_el is None or not version_el.get("ver"):
            continue
        entry = (version_el.get("ver"), version_el.get("rel", ""))
        if entry not in found[name]:
            found[name].append(entry)
    return found


def latest_common(x86: Mapping[str, list], arm: Mapping[str, list], name: str) -> str | None:
    """Newest stable ``ver`` of ``name`` published for both x86_64 and aarch64, or None."""
    common = {ver for ver, _ in x86.get(name, ())} & {ver for ver, _ in arm.get(name, ())}
    keyed = [(key, ver) for ver in common if (key := _stable_key(ver)) is not None]
    return max(keyed)[1] if keyed else None


def latest_feed_version(versions: Iterable[str]) -> str | None:
    """Numerically greatest stable version of an (unsorted) NuGet flat-container version list, or None."""
    keyed = [(key, ver) for ver in versions if (key := _stable_key(ver)) is not None]
    return max(keyed)[1] if keyed else None


def feed_index_url(feed_id: str) -> str:
    feed_id = feed_id.lower()
    if not _FEED_ID_RE.fullmatch(feed_id):
        raise ValueError(f"invalid feed package id {feed_id!r}")
    return f"{FEED_BASE}{feed_id}/index.json"


def feed_package_url(feed_id: str, version: str) -> str:
    feed_id, version = feed_id.lower(), version.lower()
    if not _FEED_ID_RE.fullmatch(feed_id) or not _FEED_VERSION_RE.fullmatch(version):
        raise ValueError(f"invalid feed package {feed_id!r} version {version!r}")
    return f"{FEED_BASE}{feed_id}/{version}/{feed_id}.{version}.nupkg"


def _primary_xml(data: bytes, href: str) -> bytes:
    if data[:2] == b"\x1f\x8b":
        return gzip.decompress(data)
    if data.lstrip(b"\xef\xbb\xbf \t\r\n")[:1] == b"<":
        return data
    raise ValueError(f"unsupported primary metadata encoding for {href}")


def discover(fetch: Fetch, feed_headers: Mapping[str, str] | None = None) -> dict[str, str | None]:
    """Newest available mdsd / metricsext2 (PMC, both arches) and Windows ME / MA (msazure Official feed).

    ``feed_headers`` (e.g. an Entra bearer token) are sent to the feed only, never to PMC.
    Fetch errors propagate so a partial result can never skew Linux and Windows.
    """
    primaries = {}
    for arch in PMC_ARCHES:
        base = f"{PMC_BASE}{arch}/"
        href = parse_repomd(fetch(base + "repodata/repomd.xml"))
        primaries[arch] = parse_primary(_primary_xml(fetch(base + href), href), names=RPM_NAMES.values())
    latest: dict[str, str | None] = {
        component: latest_common(primaries["x86_64"], primaries["aarch64"], package)
        for component, package in RPM_NAMES.items()
    }
    for component, feed_id in FEED_IDS.items():
        url = feed_index_url(feed_id)
        index = json.loads(fetch(url, headers=dict(feed_headers) if feed_headers else None))
        versions = index.get("versions") if isinstance(index, dict) else None
        if not isinstance(versions, list):
            raise ValueError(f"{url}: expected a JSON object with a 'versions' list")
        latest[component] = latest_feed_version(versions)
    return {component: latest[component] for component in COMPONENTS}


def upgrade_targets(current: Mapping[str, str], latest: Mapping[str, str | None]) -> dict[str, str]:
    """Components whose latest version is strictly newer than the current pin (never a downgrade)."""
    targets = {}
    for component in COMPONENTS:
        new = latest.get(component)
        if not new:
            continue
        old = current.get(component)
        if not old:
            raise ValueError(f"no current pin for {component}")
        if version_key(new) > version_key(old):
            targets[component] = new
    return targets


def rehost_names(kind: str, version: str) -> dict[str, str]:
    """GitHub release tag / asset name used to rehost a Windows ME ("me") or MA ("ma") package."""
    _require_numeric(version, f"{kind} version")
    hyphenated = version.replace(".", "-")
    if kind == "me":
        return {
            "tag": f"Prometheus-ME-Windows-{hyphenated}",
            "asset": f"MdmMetricsExtension.{version}.nupkg",
            "feedId": FEED_IDS["meWindows"],
        }
    if kind == "ma":
        return {
            "tag": f"Prometheus-MA-Windows-{hyphenated}",
            "asset": f"genevamonitoringagent.{version}.zip",
            "feedId": FEED_IDS["maWindows"],
        }
    raise ValueError(f"unknown rehost kind {kind!r}; expected 'me' or 'ma'")


def _bump_ps1(text: str, kind: str, old: str, new: str) -> str:
    path = PIN_FILES["setup.ps1"]
    old_names, new_names = rehost_names(kind, old), rehost_names(kind, new)
    tag_re = re.compile(re.escape(old_names["tag"]) + r"(?![\w-])")
    required = {old_names["tag"]: tag_re}
    if kind == "me":
        for literal in (f"MdmMetricsExtension.{old}.", f"mdmmetricsextension.{old}."):
            required[literal] = re.compile(re.escape(literal))
    else:
        literal = f"genevamonitoringagent.{old}.zip"
        required[literal] = re.compile(re.escape(literal), re.IGNORECASE)
    missing = [literal for literal, pattern in required.items() if not pattern.search(text)]
    if missing:
        raise ValueError(f"{path}: expected {kind.upper()} {old} occurrences not found: {', '.join(missing)}")
    text = tag_re.sub(lambda _: new_names["tag"], text)
    # Bounded so 2.0.21 never matches inside 12.0.21, 2.0.210 or 2.0.21.4.
    return re.sub(rf"(?<!\d)(?<!\d\.){re.escape(old)}(?!\.?\d)", lambda _: new, text)


def bump_pins(files: Mapping[str, str], current: Mapping[str, str], target: Mapping[str, str | None]) -> dict[str, str]:
    """Rewrite the pins from ``current`` to ``target``; returns ``{key: new_text}`` for changed files only."""
    changes: dict[str, tuple[str, str]] = {}
    for component, new in target.items():
        if component not in COMPONENTS:
            raise ValueError(f"unknown component {component!r}")
        if not new:
            continue
        old = _require_numeric(current.get(component), f"current {component}")
        _require_numeric(new, f"target {component}")
        if new != old:
            changes[component] = (old, new)

    texts: dict[str, str] = {}

    def load(short: str) -> str:
        key, text = _find(files, short)
        if key is None:
            raise ValueError(f"{PIN_FILES[short]}: file not provided")
        texts.setdefault(key, text)
        return key

    for component, package in RPM_NAMES.items():
        if component not in changes:
            continue
        old, new = changes[component]
        for short in ("setup.sh", "ccpsetup.sh"):
            key = load(short)
            texts[key], count = _tdnf_pin_re(package, old).subn(lambda m: m["pre"] + new, texts[key])
            if not count:
                raise ValueError(f"{PIN_FILES[short]}: 'tdnf install {package}-{old}' not found")

    for component, kind in REHOST_KINDS.items():
        if component in changes:
            key = load("setup.ps1")
            texts[key] = _bump_ps1(texts[key], kind, *changes[component])

    return {key: text for key, text in texts.items() if text != files[key]}


def branch_name(date_iso) -> str:
    """``bot/me-mdsd-upgrade-YYYY-MM-DD`` from a date, datetime or ISO-8601 string."""
    if isinstance(date_iso, datetime):
        day = date_iso.date()
    elif isinstance(date_iso, date):
        day = date_iso
    elif isinstance(date_iso, str):
        try:
            day = date.fromisoformat(date_iso)
        except ValueError:
            day = datetime.fromisoformat(date_iso).date()
    else:
        raise ValueError(f"expected a date or ISO-8601 string, got {date_iso!r}")
    return f"bot/me-mdsd-upgrade-{day.isoformat()}"


def _join(parts: list[str]) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def pr_title(current: Mapping[str, str], target: Mapping[str, str | None]) -> str:
    """PR title in the style of #1832, naming only the components that change."""
    changed = {c: target[c] for c in COMPONENTS if target.get(c) and target.get(c) != current.get(c)}
    parts = []
    linux_me, windows_me = changed.get("metricsext2"), changed.get("meWindows")
    if linux_me and linux_me == windows_me:
        parts.append(f"MetricsExtension to {linux_me} (Linux and Windows)")
    else:
        if linux_me:
            parts.append(f"MetricsExtension to {linux_me} (Linux)")
        if windows_me:
            parts.append(f"MetricsExtension to {windows_me} (Windows)")
    if "mdsd" in changed:
        parts.append(f"mdsd to {changed['mdsd']}")
    if "maWindows" in changed:
        parts.append(f"Windows MA to {changed['maWindows']}")
    if not parts:
        raise ValueError("no component versions change")
    return "fix(deps): upgrade " + _join(parts)
