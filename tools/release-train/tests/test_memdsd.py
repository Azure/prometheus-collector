import copy
import gzip
import hashlib
import json
import unittest
from datetime import date, datetime
from pathlib import Path

from release_train import memdsd

FIXTURES = Path(__file__).parent / "fixtures" / "memdsd"
SETUP_SH = "otelcollector/scripts/setup.sh"
CCPSETUP_SH = "otelcollector/scripts/ccpsetup.sh"
SETUP_PS1 = "otelcollector/build/windows/scripts/setup.ps1"
PMC = "https://packages.microsoft.com/azurelinux/3.0/prod/ms-non-oss/"
FEED = "https://msazure.pkgs.visualstudio.com/_packaging/Official/nuget/v3/flat2/"
CURRENT = {"mdsd": "1.46.1", "metricsext2": "2.2026.1127.1615", "meWindows": "2.2026.1127.1615", "maWindows": "47.15.1"}
TARGET = {"mdsd": "1.47.0", "metricsext2": "2.2026.1211.1000", "meWindows": "2.2026.1211.1000", "maWindows": "47.16.2"}


def pin_files() -> dict[str, str]:
    # The .txt suffix keeps script scanners off the fixtures; read_text() normalizes newlines.
    return {
        SETUP_SH: (FIXTURES / "setup.sh.txt").read_text(encoding="utf-8"),
        CCPSETUP_SH: (FIXTURES / "ccpsetup.sh.txt").read_text(encoding="utf-8"),
        SETUP_PS1: (FIXTURES / "setup.ps1.txt").read_text(encoding="utf-8"),
    }


def primary(arch: str) -> dict:
    return memdsd.parse_primary(gzip.decompress((FIXTURES / f"{arch}-primary.xml.gz").read_bytes()))


def changed_lines(before: str, after: str) -> dict[int, tuple[str, str]]:
    old, new = before.splitlines(), after.splitlines()
    assert len(old) == len(new)
    return {i + 1: (a, b) for i, (a, b) in enumerate(zip(old, new)) if a != b}


class CurrentPinsTests(unittest.TestCase):
    def test_reads_pins_from_real_files(self):
        self.assertEqual(memdsd.current_pins(pin_files()), CURRENT)

    def test_accepts_crlf_short_names_and_checkout_paths(self):
        crlf = {path: text.replace("\n", "\r\n") for path, text in pin_files().items()}
        self.assertEqual(memdsd.current_pins(crlf), CURRENT)
        short = {path.rsplit("/", 1)[1]: text for path, text in pin_files().items()}
        self.assertEqual(memdsd.current_pins(short), CURRENT)
        checkout = {"C:\\repo\\" + path.replace("/", "\\"): text for path, text in pin_files().items()}
        self.assertEqual(memdsd.current_pins(checkout), CURRENT)

    def test_lists_every_problem(self):
        files = pin_files()
        files[CCPSETUP_SH] = files[CCPSETUP_SH].replace("azure-mdsd-1.46.1", "azure-mdsd-1.40.2")
        files[SETUP_SH] = files[SETUP_SH].replace(
            "sudo tdnf install -y metricsext2-2.2026.1127.1615", "# sudo tdnf install -y metricsext2-2.2026.1127.1615"
        )
        files[SETUP_PS1] = files[SETUP_PS1].replace(
            "MdmMetricsExtension.2.2026.1127.1615.nupkg", "MdmMetricsExtension.2.2026.1116.1949.nupkg"
        ).replace("Prometheus-MA-Windows-47-15-1/", "v47.15.1/")
        with self.assertRaises(ValueError) as caught:
            memdsd.current_pins(files)
        problems = str(caught.exception).split("\n- ")[1:]
        self.assertEqual(len(problems), 4, caught.exception)
        self.assertIn("azure-mdsd pins disagree: setup.sh=1.46.1, ccpsetup.sh=1.40.2", problems)
        self.assertIn(f"{SETUP_SH}: no 'tdnf install metricsext2-<version>' pin found", problems)
        self.assertTrue(any("MetricsExtension versions disagree" in p and "2.2026.1116.1949" in p for p in problems))
        self.assertTrue(any("GenevaMonitoringAgent release URL" in p for p in problems))

    def test_rejects_me_release_tag_mismatch(self):
        files = pin_files()
        files[SETUP_PS1] = files[SETUP_PS1].replace("Prometheus-ME-Windows-2-2026-1127-1615", "Prometheus-ME-Windows-2-2026-1116-1949")
        with self.assertRaisesRegex(ValueError, "MetricsExtension versions disagree"):
            memdsd.current_pins(files)

    def test_reports_missing_files(self):
        with self.assertRaises(ValueError) as caught:
            memdsd.current_pins({})
        for path in (SETUP_SH, CCPSETUP_SH, SETUP_PS1):
            self.assertIn(f"{path}: file not provided", str(caught.exception))


class VersionTests(unittest.TestCase):
    def test_version_key_orders_numerically_with_prereleases_first(self):
        ordered = ["2.0.215-rc", "2.0.215", "2.0.3911", "2.2018.228.1646", "2.2026.504.842", "2.2026.921.1606", "2.2026.1127.1615"]
        self.assertEqual(sorted(reversed(ordered), key=memdsd.version_key), ordered)
        self.assertEqual(memdsd.version_key("1.0"), memdsd.version_key("1.0.0"))
        self.assertLess(memdsd.version_key("1.0.0-rc.2"), memdsd.version_key("1.0.0-rc.10"))
        self.assertLess(memdsd.version_key("1.0.0-alpha"), memdsd.version_key("1.0.0-alpha.1"))
        for bad in ("", "latest", "1..2", "v1.2", None):
            with self.subTest(version=bad), self.assertRaises(ValueError):
                memdsd.version_key(bad)

    def test_latest_feed_version_ignores_order_prereleases_and_junk(self):
        me = json.loads((FIXTURES / "mdmmetricsextension-index.json").read_text(encoding="utf-8"))["versions"]
        ma = json.loads((FIXTURES / "genevamonitoringagent-index.json").read_text(encoding="utf-8"))["versions"]
        self.assertEqual(memdsd.latest_feed_version(me), "2.2026.1127.1615")
        self.assertEqual(memdsd.latest_feed_version(ma), "47.15.1")
        self.assertEqual(memdsd.latest_feed_version(["2.0.215-rc", "2.0.213", "latest", ""]), "2.0.213")
        self.assertIsNone(memdsd.latest_feed_version(["2.0.215-rc"]))
        self.assertIsNone(memdsd.latest_feed_version([]))

    def test_upgrade_targets_never_downgrades(self):
        latest = {"mdsd": "1.46.0", "metricsext2": "2.2026.1211.1000", "meWindows": "2.2026.921.1606", "maWindows": None}
        self.assertEqual(memdsd.upgrade_targets(CURRENT, latest), {"metricsext2": "2.2026.1211.1000"})
        self.assertEqual(memdsd.upgrade_targets(CURRENT, CURRENT), {})
        self.assertEqual(memdsd.upgrade_targets(CURRENT, {}), {})
        self.assertEqual(memdsd.upgrade_targets(CURRENT, TARGET), TARGET)


class PmcTests(unittest.TestCase):
    def test_parse_repomd_returns_primary_href(self):
        for arch in ("x86_64", "aarch64"):
            digest = hashlib.sha256((FIXTURES / f"{arch}-primary.xml.gz").read_bytes()).hexdigest()
            self.assertEqual(
                memdsd.parse_repomd((FIXTURES / f"{arch}-repomd.xml").read_bytes()),
                f"repodata/{digest}-primary.xml.gz",
            )

    def test_parse_repomd_rejects_missing_or_unsafe_href(self):
        template = (
            '<repomd xmlns="http://linux.duke.edu/metadata/repo"><data type="{kind}">'
            '<location href="{href}"/></data></repomd>'
        )
        for kind, href in (("filelists", "repodata/x-filelists.xml.gz"), ("primary", "https://evil.example/p.xml.gz"),
                           ("primary", "/etc/passwd"), ("primary", "repodata/../../p.xml.gz"), ("primary", "")):
            with self.subTest(kind=kind, href=href), self.assertRaises(ValueError):
                memdsd.parse_repomd(template.format(kind=kind, href=href).encode())

    def test_parse_primary_collects_requested_packages(self):
        x86 = memdsd.parse_primary(
            gzip.decompress((FIXTURES / "x86_64-primary.xml.gz").read_bytes()),
            names=("azure-mdsd", "metricsext2", "auoms", "missing"),
        )
        self.assertEqual(x86["azure-mdsd"], [("1.33.0", "build.main.681"), ("1.44.2", "1586"), ("1.46.1", "1628")])
        self.assertEqual(x86["metricsext2"], [
            ("2.2025.123.2222", "1.azl3"), ("2.2026.504.842", "1.azl3"),
            ("2.2026.1116.1949", "1.azl3"), ("2.2026.1127.1615", "1.azl3"),
        ])
        self.assertEqual(x86["auoms"], [("2.7.0", "146")])
        self.assertEqual(x86["missing"], [])

    def test_latest_common_requires_both_arches(self):
        x86, arm = primary("x86_64"), primary("aarch64")
        self.assertIn(("2.2025.123.2222", "1.azl3"), x86["metricsext2"])
        self.assertNotIn("2.2025.123.2222", [ver for ver, _ in arm["metricsext2"]])
        self.assertEqual(memdsd.latest_common(x86, arm, "azure-mdsd"), "1.46.1")
        self.assertEqual(memdsd.latest_common(x86, arm, "metricsext2"), "2.2026.1127.1615")

        x86_ahead = copy.deepcopy(x86)
        x86_ahead["metricsext2"].append(("2.2026.1211.1000", "1.azl3"))
        self.assertEqual(memdsd.latest_common(x86_ahead, arm, "metricsext2"), "2.2026.1127.1615")
        self.assertIsNone(memdsd.latest_common(x86, {}, "metricsext2"))


class DiscoverTests(unittest.TestCase):
    def setUp(self):
        self.responses = {}
        for arch in ("x86_64", "aarch64"):
            gz = (FIXTURES / f"{arch}-primary.xml.gz").read_bytes()
            self.responses[f"{PMC}{arch}/repodata/repomd.xml"] = (FIXTURES / f"{arch}-repomd.xml").read_bytes()
            self.responses[f"{PMC}{arch}/repodata/{hashlib.sha256(gz).hexdigest()}-primary.xml.gz"] = gz
        for feed_id in ("mdmmetricsextension", "genevamonitoringagent"):
            self.responses[f"{FEED}{feed_id}/index.json"] = (FIXTURES / f"{feed_id}-index.json").read_bytes()
        self.calls = []

    def fetch(self, url, headers=None):
        self.calls.append((url, headers))
        return self.responses[url]

    def test_discovers_latest_versions(self):
        headers = {"Authorization": "Bearer test-token"}
        latest = memdsd.discover(self.fetch, feed_headers=headers)
        self.assertEqual(latest, CURRENT)
        self.assertEqual(memdsd.upgrade_targets(CURRENT, latest), {})
        self.assertEqual(sorted(url for url, _ in self.calls), sorted(self.responses))
        for url, sent in self.calls:
            self.assertEqual(sent, headers if url.startswith(FEED) else None, url)

    def test_ignores_newer_rpm_published_for_one_arch_only(self):
        url = next(u for u in self.responses if "x86_64" in u and u.endswith("primary.xml.gz"))
        xml = gzip.decompress(self.responses[url]).decode("utf-8")
        extra = ('<package type="rpm"><name>metricsext2</name><arch>x86_64</arch>'
                 '<version epoch="0" ver="2.2026.1211.1000" rel="1.azl3"/></package>')
        self.responses[url] = gzip.compress(xml.replace("</metadata>", extra + "</metadata>").encode("utf-8"))
        self.assertEqual(memdsd.discover(self.fetch)["metricsext2"], "2.2026.1127.1615")

    def test_errors_propagate(self):
        self.responses[f"{FEED}genevamonitoringagent/index.json"] = b'["47.15.1"]'
        with self.assertRaises(ValueError):
            memdsd.discover(self.fetch)
        del self.responses[f"{FEED}genevamonitoringagent/index.json"]
        with self.assertRaises(KeyError):
            memdsd.discover(self.fetch)


class BumpPinsTests(unittest.TestCase):
    def test_bumps_exactly_the_pin_lines(self):
        files = pin_files()
        out = memdsd.bump_pins(files, CURRENT, TARGET)
        self.assertEqual(set(out), {SETUP_SH, CCPSETUP_SH, SETUP_PS1})
        self.assertEqual(changed_lines(files[SETUP_SH], out[SETUP_SH]), {
            38: ("sudo tdnf install -y azure-mdsd-1.46.1", "sudo tdnf install -y azure-mdsd-1.47.0"),
            49: ("sudo tdnf install -y metricsext2-2.2026.1127.1615", "sudo tdnf install -y metricsext2-2.2026.1211.1000"),
        })
        self.assertEqual(changed_lines(files[CCPSETUP_SH], out[CCPSETUP_SH]), {
            30: ("sudo tdnf install -y azure-mdsd-1.46.1", "sudo tdnf install -y azure-mdsd-1.47.0"),
            38: ("sudo tdnf install -y metricsext2-2.2026.1127.1615", "sudo tdnf install -y metricsext2-2.2026.1211.1000"),
        })
        ps1 = changed_lines(files[SETUP_PS1], out[SETUP_PS1])
        self.assertEqual(sorted(ps1), [25, 26, 28, 29, 112])
        self.assertEqual(ps1[25][1], r"    $metricsExtensionPackage = '\installation\ME\mdmmetricsextension.2.2026.1211.1000.nupkg'")
        self.assertEqual(
            ps1[26][1],
            '    Invoke-WebRequest -Uri "https://github.com/Azure/prometheus-collector/releases/download/'
            'Prometheus-ME-Windows-2-2026-1211-1000/MdmMetricsExtension.2.2026.1211.1000.nupkg" '
            "-OutFile $metricsExtensionPackage -ErrorAction Stop",
        )
        self.assertEqual(
            ps1[28][1],
            r"    Move-Item -LiteralPath $metricsExtensionPackage -Destination '\installation\ME\mdmmetricsextension.2.2026.1211.1000.zip' -ErrorAction Stop",
        )
        self.assertEqual(
            ps1[29][1],
            "    Expand-Archive -Path /installation/ME/mdmmetricsextension.2.2026.1211.1000.zip -Destination /installation/ME/ -ErrorAction Stop",
        )
        self.assertEqual(
            ps1[112][1],
            "    $genevamonitoringagentUri = 'https://github.com/Azure/prometheus-collector/releases/download/"
            "Prometheus-MA-Windows-47-16-2/genevamonitoringagent.47.16.2.zip'",
        )
        self.assertEqual(memdsd.current_pins({**files, **out}), TARGET)

    def test_partial_target_touches_only_needed_files(self):
        files = pin_files()
        out = memdsd.bump_pins(files, CURRENT, {"maWindows": "47.16.2", "mdsd": None, "meWindows": "2.2026.1127.1615"})
        self.assertEqual(list(out), [SETUP_PS1])
        self.assertEqual(sorted(changed_lines(files[SETUP_PS1], out[SETUP_PS1])), [112])
        linux_only = {SETUP_SH: files[SETUP_SH], CCPSETUP_SH: files[CCPSETUP_SH]}
        self.assertEqual(set(memdsd.bump_pins(linux_only, CURRENT, {"mdsd": "1.47.0"})), {SETUP_SH, CCPSETUP_SH})
        self.assertEqual(memdsd.bump_pins(files, CURRENT, CURRENT), {})

    def test_preserves_crlf(self):
        lf_out = memdsd.bump_pins(pin_files(), CURRENT, TARGET)
        crlf = {path: text.replace("\n", "\r\n") for path, text in pin_files().items()}
        crlf_out = memdsd.bump_pins(crlf, CURRENT, TARGET)
        self.assertEqual(crlf_out, {path: text.replace("\n", "\r\n") for path, text in lf_out.items()})

    def test_raises_when_an_expected_occurrence_is_missing(self):
        files = pin_files()
        with self.assertRaisesRegex(ValueError, "azure-mdsd-1.45.0"):
            memdsd.bump_pins(files, {**CURRENT, "mdsd": "1.45.0"}, {"mdsd": "1.47.0"})
        ccp_unpinned = {**files, CCPSETUP_SH: files[CCPSETUP_SH].replace("metricsext2-2.2026.1127.1615", "metricsext2")}
        with self.assertRaisesRegex(ValueError, "ccpsetup.sh"):
            memdsd.bump_pins(ccp_unpinned, CURRENT, {"metricsext2": "2.2026.1211.1000"})
        old_scheme = {**files, SETUP_PS1: files[SETUP_PS1].replace(
            "Prometheus-ME-Windows-2-2026-1127-1615", "v6.25.0-main-02-26-2026-12118731")}
        with self.assertRaisesRegex(ValueError, "Prometheus-ME-Windows"):
            memdsd.bump_pins(old_scheme, CURRENT, {"meWindows": "2.2026.1211.1000"})
        no_lowercase = {**files, SETUP_PS1: files[SETUP_PS1].replace(
            "mdmmetricsextension.2.2026.1127.1615", "metricsextension.2.2026.1127.1615")}
        with self.assertRaisesRegex(ValueError, "mdmmetricsextension"):
            memdsd.bump_pins(no_lowercase, CURRENT, {"meWindows": "2.2026.1211.1000"})
        with self.assertRaisesRegex(ValueError, "file not provided"):
            memdsd.bump_pins({SETUP_SH: files[SETUP_SH]}, CURRENT, {"mdsd": "1.47.0"})

    def test_rejects_unknown_components_and_bad_versions(self):
        files = pin_files()
        for target in ({"ksm": "2.20.0"}, {"mdsd": "1.47.0-rc"}, {"maWindows": "47.16.2 "}):
            with self.subTest(target=target), self.assertRaises(ValueError):
                memdsd.bump_pins(files, CURRENT, target)


class NamingTests(unittest.TestCase):
    def test_rehost_names(self):
        self.assertEqual(memdsd.rehost_names("me", "2.2026.1127.1615"), {
            "tag": "Prometheus-ME-Windows-2-2026-1127-1615",
            "asset": "MdmMetricsExtension.2.2026.1127.1615.nupkg",
            "feedId": "mdmmetricsextension",
        })
        self.assertEqual(memdsd.rehost_names("ma", "47.15.1"), {
            "tag": "Prometheus-MA-Windows-47-15-1",
            "asset": "genevamonitoringagent.47.15.1.zip",
            "feedId": "genevamonitoringagent",
        })
        ps1 = pin_files()[SETUP_PS1]
        for kind, version in (("me", CURRENT["meWindows"]), ("ma", CURRENT["maWindows"])):
            names = memdsd.rehost_names(kind, version)
            self.assertIn(f"/releases/download/{names['tag']}/{names['asset']}", ps1)
        for kind, version in (("mdsd", "1.46.1"), ("me", "2.0.215-rc"), ("ma", "")):
            with self.subTest(kind=kind, version=version), self.assertRaises(ValueError):
                memdsd.rehost_names(kind, version)

    def test_feed_package_url(self):
        self.assertEqual(
            memdsd.feed_package_url("mdmmetricsextension", "2.2026.1127.1615"),
            FEED + "mdmmetricsextension/2.2026.1127.1615/mdmmetricsextension.2.2026.1127.1615.nupkg",
        )
        self.assertEqual(
            memdsd.feed_package_url("GenevaMonitoringAgent", "47.15.1"),
            FEED + "genevamonitoringagent/47.15.1/genevamonitoringagent.47.15.1.nupkg",
        )
        with self.assertRaises(ValueError):
            memdsd.feed_package_url("../evil", "1.0.0")

    def test_branch_name(self):
        expected = "bot/me-mdsd-upgrade-2026-12-10"
        for value in ("2026-12-10", date(2026, 12, 10), datetime(2026, 12, 10, 9, 30), "2026-12-10T09:30:00-08:00"):
            with self.subTest(value=value):
                self.assertEqual(memdsd.branch_name(value), expected)
        with self.assertRaises(ValueError):
            memdsd.branch_name("12/10/2026")

    def test_pr_title(self):
        before = {"mdsd": "1.44.2", "metricsext2": "2.2026.1116.1949", "meWindows": "2.2026.1116.1949", "maWindows": "47.14.2"}
        title = memdsd.pr_title(before, CURRENT)
        self.assertEqual(
            title,
            "fix(deps): upgrade MetricsExtension to 2.2026.1127.1615 (Linux and Windows), mdsd to 1.46.1 "
            "and Windows MA to 47.15.1",
        )
        pr_1832 = ("[Generated by SRE Agent] fix(deps): upgrade MetricsExtension to 2.2026.1127.1615 (Linux and Windows), "
                   "mdsd to 1.46.1 and Windows MA to 47.15.1 for embedded zlib/OpenSSL CVEs")
        self.assertIn(title, pr_1832)
        self.assertEqual(memdsd.pr_title(CURRENT, {"mdsd": "1.47.0"}), "fix(deps): upgrade mdsd to 1.47.0")
        self.assertEqual(
            memdsd.pr_title(CURRENT, {"mdsd": "1.47.0", "maWindows": "47.16.2", "meWindows": CURRENT["meWindows"]}),
            "fix(deps): upgrade mdsd to 1.47.0 and Windows MA to 47.16.2",
        )
        self.assertEqual(
            memdsd.pr_title(CURRENT, {"metricsext2": "2.2026.1211.1000", "meWindows": "2.2026.1212.900"}),
            "fix(deps): upgrade MetricsExtension to 2.2026.1211.1000 (Linux) and MetricsExtension to 2.2026.1212.900 (Windows)",
        )
        with self.assertRaises(ValueError):
            memdsd.pr_title(CURRENT, CURRENT)


if __name__ == "__main__":
    unittest.main()
