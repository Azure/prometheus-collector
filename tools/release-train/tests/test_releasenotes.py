import io
import unittest
import urllib.error
from pathlib import Path

from release_train import releasenotes as rn

SAMPLE = Path(__file__).parent / "fixtures" / "releasenotes" / "RELEASENOTES.sample.md"
REPO = "mcr.microsoft.com/azuremonitor/containerinsights/ciprod/prometheus-collector/images"
TAG = "7.6.0-main-12-10-2026-4dbb8a7f"


def sample() -> str:
    # read_text() normalizes newlines, so the fixture behaves the same under core.autocrlf.
    return SAMPLE.read_text(encoding="utf-8")


def changed_lines(before: str, after: str) -> dict[int, tuple[str, str]]:
    old, new = before.splitlines(), after.splitlines()
    assert len(old) == len(new)
    return {i + 1: (a, b) for i, (a, b) in enumerate(zip(old, new)) if a != b}


class ParseImageTagTests(unittest.TestCase):
    def test_parses_release_and_hotfix_tags(self):
        self.assertEqual(
            rn.parse_image_tag(TAG),
            {"version": "7.6.0", "branch": "main", "date": "12-10-2026", "sha8": "4dbb8a7f"},
        )
        self.assertEqual(rn.parse_image_tag("7.4.1-hotfix-7-4-1-10-23-2026-8e5d8995")["branch"], "hotfix-7-4-1")

    def test_rejects_malformed_tags(self):
        for bad in (
            "",
            "7.6.0-main-12-10-2026",
            "7.6.0-main-12-10-2026-<TBD>",
            "7.6.0-main-12-10-2026-TBD",
            "7.6.0-main-12-10-2026-4DBB8A7F",
            "7.6.0-main-12-10-2026-4dbb8a7",
            "7.6.0-main-12-10-2026-4dbb8a7f-win",
            "7.6-main-12-10-2026-4dbb8a7f",
            "7.6.0-12-10-2026-4dbb8a7f",
            "7.6.0-main-2026-12-10-4dbb8a7f",
            "7.6.0-main-13-10-2026-4dbb8a7f",
            "7.6.0-main-02-30-2026-4dbb8a7f",
            " 7.6.0-main-12-10-2026-4dbb8a7f",
            None,
        ):
            with self.subTest(tag=bad), self.assertRaises(ValueError):
                rn.parse_image_tag(bad)


class FillReleaseTests(unittest.TestCase):
    def test_fills_sha_and_fixes_build_date_without_touching_header(self):
        text = sample()
        new, count = rn.fill_release(text, TAG)
        self.assertEqual(count, 4)
        self.assertEqual(changed_lines(text, new), {
            4: (f"* Linux image - `{REPO}:7.6.0-main-12-08-2026-<TBD>`",
                f"* Linux image - `{REPO}:7.6.0-main-12-10-2026-4dbb8a7f`"),
            5: (f"* Windows image - `{REPO}:7.6.0-main-12-08-2026-<TBD>-win`",
                f"* Windows image - `{REPO}:7.6.0-main-12-10-2026-4dbb8a7f-win`"),
            6: (f"* TA image - `{REPO}:7.6.0-main-12-08-2026-<TBD>-targetallocator`",
                f"* TA image - `{REPO}:7.6.0-main-12-10-2026-4dbb8a7f-targetallocator`"),
            7: (f"* cfg sidecar image - `{REPO}:7.6.0-main-12-08-2026-<TBD>-cfg`",
                f"* cfg sidecar image - `{REPO}:7.6.0-main-12-10-2026-4dbb8a7f-cfg`"),
        })
        self.assertEqual(new.splitlines()[2], "## Release 12-08-2026")
        for ref in rn.expected_image_refs(TAG):
            self.assertIn(f"`{ref}`", new)

    def test_is_idempotent(self):
        once, _ = rn.fill_release(sample(), TAG)
        self.assertEqual(rn.fill_release(once, TAG), (once, 0))

    def test_other_versions_are_untouched(self):
        text = sample()
        new, _ = rn.fill_release(text, TAG)
        self.assertEqual(sorted(changed_lines(text, new)), [4, 5, 6, 7])
        self.assertEqual(rn.tbd_versions(new), ["7.5.0", "6.18.0"])
        self.assertEqual(rn.fill_release(text, "7.7.0-main-12-10-2026-4dbb8a7f"), (text, 0))

    def test_fills_bare_tbd_placeholders(self):
        text = sample()
        new, count = rn.fill_release(text, "6.18.0-main-06-20-2025-0123abcd")
        self.assertEqual(count, 4)
        changes = changed_lines(text, new)
        self.assertEqual(sorted(changes), [67, 68, 69, 70])
        self.assertEqual(changes[67][1], f"* Linux image - `{REPO}:6.18.0-main-06-20-2025-0123abcd`")
        self.assertEqual(changes[70][1], f"* cfg sidecar image - `{REPO}:6.18.0-main-06-20-2025-0123abcd-cfg`")
        self.assertEqual(new.splitlines()[64], "## Release 06-19-2025")

    def test_preserves_crlf_and_missing_trailing_newline(self):
        lf = sample()
        expected, _ = rn.fill_release(lf, TAG)
        crlf = lf.replace("\n", "\r\n")
        new, count = rn.fill_release(crlf, TAG)
        self.assertEqual(count, 4)
        self.assertEqual(new, expected.replace("\n", "\r\n"))
        self.assertNotIn("\n", new.replace("\r\n", ""))

        trimmed = lf.rstrip("\n")
        new, _ = rn.fill_release(trimmed, TAG)
        self.assertEqual(new, expected.rstrip("\n"))

    def test_never_overwrites_an_already_published_tag(self):
        filled, _ = rn.fill_release(sample(), TAG)
        self.assertEqual(rn.fill_release(filled, "7.6.0-main-12-12-2026-aaaaaaaa"), (filled, 0))

    def test_only_placeholder_image_lines_change(self):
        text = (
            "## Release 12-08-2026\n"
            f"## `{REPO}:7.6.0-main-12-08-2026-<TBD>`\n"
            "  + bump to 7.6.0-main-12-08-2026-<TBD>\n"
            "* Linux image - `mcr.microsoft.com/azuremonitor/containerinsights/cidev/prometheus-collector/images:7.6.0-main-12-08-2026-<TBD>`\n"
            f"* Linux image - `{REPO}:7.6.0-main-12-08-2026-<TBD>-arm`\n"
            f"* Linux image - `{REPO}:7.6.0-main-12-08-2026-<TBD>`\n"
        )
        new, count = rn.fill_release(text, TAG)
        self.assertEqual(count, 1)
        self.assertEqual(changed_lines(text, new), {
            6: (f"* Linux image - `{REPO}:7.6.0-main-12-08-2026-<TBD>`", f"* Linux image - `{REPO}:{TAG}`"),
        })

    def test_refuses_placeholders_spread_over_several_sections(self):
        line = f"* Linux image - `{REPO}:7.6.0-main-12-08-2026-<TBD>`\n"
        text = "## Release 12-08-2026\n" + line + "\n## Release 11-24-2026\n" + line
        with self.assertRaises(ValueError):
            rn.fill_release(text, TAG)

    def test_rejects_invalid_tag(self):
        with self.assertRaises(ValueError):
            rn.fill_release(sample(), "7.6.0-main-12-10-2026-<TBD>")


class TbdVersionsTests(unittest.TestCase):
    def test_sample_versions_newest_first(self):
        self.assertEqual(rn.tbd_versions(sample()), ["7.6.0", "7.5.0", "6.18.0"])

    def test_orders_numerically_and_deduplicates(self):
        text = "".join(
            f"* Linux image - `{REPO}:{tag}`\n"
            for tag in (
                "7.9.0-main-01-05-2027-<TBD>",
                "7.10.0-main-01-19-2027-<TBD>",
                "7.10.0-main-01-19-2027-<TBD>-win",
                "6.18.0-main-06-19-2025-TBD-cfg",
                "7.11.0-main-02-02-2027-0123abcd",
            )
        )
        self.assertEqual(rn.tbd_versions(text), ["7.10.0", "7.9.0", "6.18.0"])
        self.assertEqual(rn.tbd_versions(""), [])


class HeaderDateTests(unittest.TestCase):
    def test_tbd_date_reads_the_placeholder_build_date(self):
        text = sample()
        self.assertEqual(rn.tbd_date(text, "7.6.0"), "12-08-2026")
        self.assertEqual(rn.tbd_date(text, "6.18.0"), "06-19-2025")
        self.assertIsNone(rn.tbd_date(text, "7.7.0"))
        filled, _ = rn.fill_release(text, TAG)
        self.assertIsNone(rn.tbd_date(filled, "7.6.0"))

        mixed = text.replace("7.6.0-main-12-08-2026-<TBD>-cfg", "7.6.0-main-12-09-2026-<TBD>-cfg")
        with self.assertRaises(ValueError):
            rn.tbd_date(mixed, "7.6.0")

    def test_header_follows_the_filled_build_date(self):
        filled, _ = rn.fill_release(sample(), TAG)
        new, changed = rn.set_header_date(filled, "7.6.0", "12-08-2026", "12-10-2026")
        self.assertTrue(changed)
        self.assertEqual(changed_lines(filled, new), {3: ("## Release 12-08-2026", "## Release 12-10-2026")})
        self.assertEqual(rn.set_header_date(new, "7.6.0", "12-08-2026", "12-10-2026"), (new, False))

        crlf = filled.replace("\n", "\r\n")
        self.assertEqual(
            rn.set_header_date(crlf, "7.6.0", "12-08-2026", "12-10-2026"),
            (new.replace("\n", "\r\n"), True),
        )

    def test_leaves_hand_edited_or_unknown_sections_alone(self):
        filled, _ = rn.fill_release(sample(), TAG)
        edited = filled.replace("## Release 12-08-2026", "## Release 12-09-2026")
        self.assertEqual(rn.set_header_date(edited, "7.6.0", "12-08-2026", "12-10-2026"), (edited, False))
        self.assertEqual(rn.set_header_date(filled, "7.7.0", "12-08-2026", "12-10-2026"), (filled, False))
        self.assertEqual(rn.set_header_date(filled, "7.6.0", "12-08-2026", "12-08-2026"), (filled, False))
        with self.assertRaises(ValueError):
            rn.set_header_date(filled, "7.6.0", "12-08-2026", "2026-12-10")

        line = f"* Linux image - `{REPO}:{TAG}`\n"
        split = "## Release 12-08-2026\n" + line + "## Release 11-24-2026\n" + line
        with self.assertRaises(ValueError):
            rn.set_header_date(split, "7.6.0", "12-08-2026", "12-10-2026")


class SectionTests(unittest.TestCase):
    def test_section_spans_header_to_next_release(self):
        text = sample()
        lines = text.splitlines()
        self.assertEqual(rn.section(text, "7.6.0"), "\n".join(lines[2:28]))
        filled, _ = rn.fill_release(text, TAG)
        self.assertTrue(rn.section(filled, "7.6.0").startswith("## Release 12-08-2026\n* Linux image"))
        self.assertIsNone(rn.section(text, "7.7.0"))

        line = f"* Linux image - `{REPO}:{TAG}`\n"
        self.assertIsNone(rn.section("## Release 12-08-2026\n" + line + "## Release 11-24-2026\n" + line, "7.6.0"))

    def test_add_entries_appends_to_the_images_bullet_and_skips_listed_urls(self):
        text = sample()
        pr = "https://github.com/Azure/prometheus-collector/pull/"
        new, added = rn.add_entries(text, "7.6.0", [
            ("fix: late  change\n(second line)", pr + "1860"),
            ("duplicate", pr + "1815"),
            ("same url twice", pr + "1860"),
            ("no url", ""),
            ("prefix of a listed PR", pr + "18"),
        ])
        self.assertEqual(added, 2)
        old_lines, new_lines = text.splitlines(), new.splitlines()
        self.assertEqual(new_lines[:22], old_lines[:22])
        self.assertEqual(new_lines[22:24], [f"  + fix: late change (second line) ({pr}1860)",
                                            f"  + prefix of a listed PR ({pr}18)"])
        self.assertEqual(new_lines[24:], old_lines[22:])
        self.assertEqual(rn.add_entries(new, "7.6.0", [("again", pr + "1860")]), (new, 0))

    def test_add_entries_adds_a_missing_bullet_and_keeps_crlf(self):
        line = f"* Linux image - `{REPO}:{TAG}`\r\n"
        text = "## Release 12-10-2026\r\n" + line + "\r\n* Pipeline/Docs/Templates Updates:\r\n  + ci (u0)"
        new, added = rn.add_entries(text, "7.6.0", [("feat: x", "u1")])
        self.assertEqual(added, 1)
        self.assertEqual(new, "## Release 12-10-2026\r\n" + line + "* AKS and Arc Container Images :\r\n"
                              "  + feat: x (u1)\r\n\r\n* Pipeline/Docs/Templates Updates:\r\n  + ci (u0)")
        with self.assertRaises(ValueError):
            rn.add_entries(text, "7.7.0", [("feat: x", "u1")])


class McrTests(unittest.TestCase):
    def test_expected_refs_and_manifest_urls(self):
        self.assertEqual(rn.expected_image_refs(TAG), [
            f"{REPO}:{TAG}", f"{REPO}:{TAG}-win", f"{REPO}:{TAG}-targetallocator", f"{REPO}:{TAG}-cfg",
        ])
        self.assertEqual(
            rn.manifest_url(TAG, "-win"),
            "https://mcr.microsoft.com/v2/azuremonitor/containerinsights/ciprod/prometheus-collector/images/manifests/"
            "7.6.0-main-12-10-2026-4dbb8a7f-win",
        )
        self.assertTrue(rn.manifest_url(TAG).endswith("/manifests/" + TAG))
        with self.assertRaises(ValueError):
            rn.manifest_url(TAG, "-arm")
        with self.assertRaises(ValueError):
            rn.expected_image_refs("latest")

    def test_mcr_tags_present_treats_fetch_errors_as_missing(self):
        calls = []

        def fetch(url, headers=None):
            calls.append((url, headers))
            if url.endswith("-win"):
                # Python 3.9 can't close an HTTPError created without a body stream.
                not_found = urllib.error.HTTPError(url, 404, "Not Found", None, io.BytesIO())
                self.addCleanup(not_found.close)
                raise not_found
            if url.endswith("-cfg"):
                raise TimeoutError("timed out")
            return b"{}"

        self.assertEqual(
            rn.mcr_tags_present(TAG, fetch),
            {"": True, "-win": False, "-targetallocator": True, "-cfg": False},
        )
        self.assertEqual([url for url, _ in calls], [rn.manifest_url(TAG, s) for s in ("", "-win", "-targetallocator", "-cfg")])
        for _, headers in calls:
            for media_type in (
                "application/vnd.oci.image.index.v1+json",
                "application/vnd.docker.distribution.manifest.list.v2+json",
                "application/vnd.docker.distribution.manifest.v2+json",
                "application/vnd.oci.image.manifest.v1+json",
            ):
                self.assertIn(media_type, headers["Accept"])


if __name__ == "__main__":
    unittest.main()
