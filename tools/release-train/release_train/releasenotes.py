"""RELEASENOTES.md image-tag filling and MCR tag verification (stdlib only)."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Callable

Fetch = Callable[..., bytes]

IMAGE_REPO = "mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-collector/images"
SUFFIXES = ("", "-win", "-targetallocator", "-cfg")
MANIFEST_ACCEPT = ", ".join((
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
))

_REGISTRY, _REPOSITORY = IMAGE_REPO.split("/", 1)
_VERSION = r"(?P<version>\d+\.\d+\.\d+)"
_BRANCH = r"(?P<branch>[0-9A-Za-z][0-9A-Za-z_.-]*?)"
_DATE = r"(?P<date>\d{2}-\d{2}-\d{4})"
_TAG_RE = re.compile(rf"{_VERSION}-{_BRANCH}-{_DATE}-(?P<sha8>[0-9a-f]{{8}})")
_SUFFIX_ALT = "|".join(re.escape(s) for s in SUFFIXES if s)
_TBD_TAG_RE = re.compile(rf"{_VERSION}-{_BRANCH}-{_DATE}-(?:<TBD>|TBD)(?P<suffix>{_SUFFIX_ALT})?")
_IMAGE_REF_RE = re.compile(re.escape(IMAGE_REPO) + r":(?P<tag>[^\s`]+)")
_HEADER_RE = re.compile(r" {0,3}#{1,6}(?=[ \t\r\n]|$)")
_RELEASE_HEADER_RE = re.compile(r"(?P<head> {0,3}#{1,6}[ \t]+Release[ \t]+)(?P<date>\d{2}-\d{2}-\d{4})(?P<tail>[ \t]*)")


def parse_image_tag(tag: str) -> dict[str, str]:
    """Split a release image tag like 7.6.0-main-12-10-2026-4dbb8a7f into version/branch/date/sha8."""
    if not isinstance(tag, str):
        raise ValueError(f"image tag must be a string, got {type(tag).__name__}")
    match = _TAG_RE.fullmatch(tag)
    if match is None:
        raise ValueError(f"not a release image tag (<version>-<branch>-MM-DD-YYYY-<sha8>): {tag!r}")
    try:
        datetime.strptime(match["date"], "%m-%d-%Y")
    except ValueError:
        raise ValueError(f"invalid build date {match['date']!r} in image tag {tag!r}") from None
    return match.groupdict()


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _tbd_refs(line: str):
    for ref in _IMAGE_REF_RE.finditer(line):
        tbd = _TBD_TAG_RE.fullmatch(ref["tag"])
        if tbd is not None:
            yield ref, tbd


def tbd_versions(text: str) -> list[str]:
    """Versions that still have a TBD image tag placeholder, newest first."""
    versions = {
        tbd["version"]
        for line in text.splitlines()
        if not _HEADER_RE.match(line)
        for _, tbd in _tbd_refs(line)
    }
    return sorted(versions, key=_version_tuple, reverse=True)


def fill_release(text: str, tag: str) -> tuple[str, int]:
    """Fill the TBD image tags of ``tag``'s version with the real tag.

    Only placeholder lines are rewritten (sha8, build date and branch come from ``tag``; the
    suffix is kept). Tags that already carry a real sha are never overwritten, so later builds
    of the same version cannot clobber a published tag. Line endings are preserved byte-for-byte.
    Raises ValueError if the version's placeholders span more than one release section.
    """
    parsed = parse_image_tag(tag)

    def fill(ref: re.Match) -> str:
        tbd = _TBD_TAG_RE.fullmatch(ref["tag"])
        if tbd is None or tbd["version"] != parsed["version"]:
            return ref[0]
        return f"{IMAGE_REPO}:{tag}{tbd['suffix'] or ''}"

    lines = text.splitlines(keepends=True)
    section, sections, changed = 0, set(), 0
    for index, line in enumerate(lines):
        if _HEADER_RE.match(line):
            section += 1
            continue
        new_line = _IMAGE_REF_RE.sub(fill, line)
        if new_line != line:
            lines[index] = new_line
            sections.add(section)
            changed += 1
    if len(sections) > 1:
        raise ValueError(
            f"TBD image tags for {parsed['version']} appear in {len(sections)} release sections; "
            "fix RELEASENOTES.md by hand"
        )
    return ("".join(lines), changed) if changed else (text, 0)


def tbd_date(text: str, version: str) -> str | None:
    """Build date (MM-DD-YYYY) written in ``version``'s TBD image tags, or None if it has none."""
    dates = {
        tbd["date"]
        for line in text.splitlines()
        if not _HEADER_RE.match(line)
        for _, tbd in _tbd_refs(line)
        if tbd["version"] == version
    }
    if len(dates) > 1:
        raise ValueError(f"TBD image tags for {version} carry different dates: {sorted(dates)}")
    return dates.pop() if dates else None


def _image_versions(line: str) -> set[str]:
    versions = set()
    for ref in _IMAGE_REF_RE.finditer(line):
        match = _TBD_TAG_RE.fullmatch(ref["tag"]) or _TAG_RE.match(ref["tag"])
        if match is not None:
            versions.add(match["version"])
    return versions


def set_header_date(text: str, version: str, old_date: str, new_date: str) -> tuple[str, bool]:
    """Rewrite ``## Release <old_date>`` to ``new_date`` for the section holding ``version``'s images.

    The header only changes while it still carries ``old_date`` (the date the placeholder tags
    were written with), so a hand-edited header is never overwritten. Line endings are kept.
    """
    for value in (old_date, new_date):
        datetime.strptime(value, "%m-%d-%Y")
    lines = text.splitlines(keepends=True)
    header, sections = None, set()
    for index, line in enumerate(lines):
        if _HEADER_RE.match(line):
            header = index
        elif header is not None and version in _image_versions(line):
            sections.add(header)
    if len(sections) != 1:
        if sections:
            raise ValueError(f"image tags for {version} appear in {len(sections)} release sections")
        return text, False
    index = sections.pop()
    body = lines[index].rstrip("\r\n")
    match = _RELEASE_HEADER_RE.fullmatch(body)
    if match is None or match["date"] != old_date or old_date == new_date:
        return text, False
    lines[index] = f"{match['head']}{new_date}{match['tail']}{lines[index][len(body):]}"
    return "".join(lines), True


_IMAGES_BULLET_RE = re.compile(r"[ \t]*\*[ \t]*AKS and Arc Container Images[ \t]*:?[ \t]*", re.IGNORECASE)
_ENTRY_RE = re.compile(r"[ \t]+\+[ \t]")
IMAGES_BULLET = "* AKS and Arc Container Images :"


def _section_bounds(lines: list[str], version: str) -> tuple[int, int] | None:
    """(header index, end index) of the release section holding ``version``'s image tags, or None.

    Raises ValueError if the version's image tags appear in more than one section.
    """
    header, found = None, set()
    for index, line in enumerate(lines):
        if _HEADER_RE.match(line):
            header = index
        elif header is not None and version in _image_versions(line):
            found.add(header)
    if not found:
        return None
    if len(found) > 1:
        raise ValueError(f"image tags for {version} appear in {len(found)} release sections")
    start = found.pop()
    end = next((i for i in range(start + 1, len(lines)) if _HEADER_RE.match(lines[i])), len(lines))
    return start, end


def section(text: str, version: str) -> str | None:
    """The release section (header included) holding ``version``'s image tags; None if missing or ambiguous."""
    lines = text.splitlines(keepends=True)
    try:
        bounds = _section_bounds(lines, version)
    except ValueError:
        return None
    return "".join(lines[bounds[0]:bounds[1]]).strip() if bounds else None


def add_entries(text: str, version: str, entries) -> tuple[str, int]:
    """List ``(title, url)`` entries under ``* AKS and Arc Container Images :`` in ``version``'s section.

    Entries go after the bullet's last ``  + `` line; a missing bullet is added after the image lines.
    URLs already in the section are skipped. Line endings are kept. Raises ValueError without a section.
    """
    lines = text.splitlines(keepends=True)
    bounds = _section_bounds(lines, version)
    if bounds is None:
        raise ValueError(f"no release section has v{version} image tags")
    start, end = bounds
    newline = "\r\n" if lines[start].endswith("\r\n") else "\n"
    existing = "".join(lines[start:end])
    new, urls = [], set()
    for title, url in entries:
        url = (url or "").strip()
        if not url or url in urls or re.search(re.escape(url) + r"(?![\w/])", existing):
            continue
        urls.add(url)
        new.append(f"  + {' '.join(str(title or '').split())} ({url}){newline}")
    if not new:
        return text, 0
    bullet = next((i for i in range(start + 1, end) if _IMAGES_BULLET_RE.fullmatch(lines[i].rstrip("\r\n"))), None)
    if bullet is None:
        images = [i for i in range(start + 1, end) if version in _image_versions(lines[i])]
        at = images[-1] + 1
        new.insert(0, IMAGES_BULLET + newline)
    else:
        at = bullet + 1
        while at < end and _ENTRY_RE.match(lines[at]):
            at += 1
    if not lines[at - 1].endswith(("\n", "\r")):
        lines[at - 1] += newline
    lines[at:at] = new
    return "".join(lines), len(urls)


def expected_image_refs(tag: str) -> list[str]:
    """The Linux, Windows, target-allocator and cfg-sidecar image references for ``tag``."""
    parse_image_tag(tag)
    return [f"{IMAGE_REPO}:{tag}{suffix}" for suffix in SUFFIXES]


def manifest_url(tag: str, suffix: str = "") -> str:
    parse_image_tag(tag)
    if suffix not in SUFFIXES:
        raise ValueError(f"unknown image suffix {suffix!r}; expected one of {SUFFIXES}")
    return f"https://{_REGISTRY}/v2/{_REPOSITORY}/manifests/{tag}{suffix}"


def mcr_tags_present(tag: str, fetch: Fetch) -> dict[str, bool]:
    """Probe the MCR manifest of every image suffix; any fetch error counts as absent."""
    present = {}
    for suffix in SUFFIXES:
        url = manifest_url(tag, suffix)
        try:
            fetch(url, headers={"Accept": MANIFEST_ACCEPT})
        except Exception:
            present[suffix] = False
        else:
            present[suffix] = True
    return present
