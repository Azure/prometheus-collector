"""Patches produced by skill runs: the diff guardrail and byte-exact application."""
import os
import shutil
import unittest
from unittest import mock

from release_train import skills
from tests.fakes import unified_patch

ALLOWED = ["otelcollector/VERSION", "RELEASENOTES.md", "otelcollector/build/"]


def header_only(path: str, header: str) -> str:
    return f"diff --git a/{path} b/{path}\n{header}\n"


class GuardrailTests(unittest.TestCase):
    def test_allowed_files_and_directories_pass(self):
        patch = (unified_patch("otelcollector/VERSION", "7.6.0\n", "7.7.0\n")
                 + unified_patch("otelcollector/build/linux/Dockerfile", "FROM a\n", "FROM b\n"))
        self.assertEqual(skills.check_guardrail(patch, ALLOWED), [])

    def test_rejects_paths_outside_the_allowed_set(self):
        for path in (".github/workflows/release.yml", "otelcollector/VERSION.bak", "otelcollector/buildx/Dockerfile",
                     "otelcollector/../RELEASENOTES.md", "/RELEASENOTES.md"):
            with self.subTest(path=path):
                self.assertTrue(skills.check_guardrail(unified_patch(path, "a\n", "b\n"), ALLOWED))

    def test_rejects_binary_mode_rename_delete_and_symlink_changes(self):
        for header in ("GIT binary patch", "old mode 100644\nnew mode 100755", "deleted file mode 100644",
                       "new file mode 120000", "similarity index 90%\nrename from RELEASENOTES.md",
                       "copy from RELEASENOTES.md"):
            with self.subTest(header=header.splitlines()[0]):
                problems = skills.check_guardrail(header_only("RELEASENOTES.md", header), ALLOWED)
                self.assertTrue(any("forbidden" in p for p in problems), problems)

    def test_rejects_a_patch_without_changes(self):
        self.assertEqual(skills.check_guardrail("", ALLOWED), ["patch contains no file changes"])


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class ApplyPatchTests(unittest.TestCase):
    def test_keeps_lf_line_endings_when_git_config_sets_autocrlf(self):
        # Git for Windows sets core.autocrlf=true in its system config; force it on every platform.
        env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.autocrlf", "GIT_CONFIG_VALUE_0": "true"}
        old = "# Release notes\n\n## Release 12-08-2026\n* a change\n"
        new = "# Release notes\n\n## Release 01-08-2027\n* another change\n\n## Release 12-08-2026\n* a change\n"
        with mock.patch.dict(os.environ, env):
            out = skills.apply_patch(unified_patch("RELEASENOTES.md", old, new), {"RELEASENOTES.md": old})
        self.assertEqual(out, {"RELEASENOTES.md": new})

    def test_a_patch_made_against_other_contents_fails(self):
        patch = unified_patch("otelcollector/VERSION", "7.5.0\n", "7.7.0\n")
        with self.assertRaises(skills.PatchError):
            skills.apply_patch(patch, {"otelcollector/VERSION": "7.6.0\n"})


if __name__ == "__main__":
    unittest.main()
