"""Installer regressions, confined to temporary directories."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

if __package__:
    from .test_repo import REPO_ROOT, _find_bash
else:
    from test_repo import REPO_ROOT, _find_bash


SKILL = "eddyy-skill-orchestrator"
BASH = _find_bash()


@unittest.skipUnless(BASH, "bash not available")
class InstallerIntegrityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.base = self.root / "skill collection"
        self.dest = self.base / SKILL

    def install(self, *targets, script=REPO_ROOT / "install.sh", before=""):
        args = [BASH, "-c", before + '\nsource "$@"', "installer", script.as_posix(), "--no-scan"]
        for target in targets:
            args.extend(["--target", target.as_posix()])
        return subprocess.run(args, cwd=self.root, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=30)

    def test_refuse_unrelated_destinations_before_any_swap(self):
        first = self.root / "first"
        self.dest.mkdir(parents=True)
        for manifest in (None, "---\nname: unrelated\n---\n", f"---\nname: {SKILL}\n"):
            with self.subTest(manifest=manifest):
                if manifest:
                    (self.dest / "SKILL.md").write_text(manifest, encoding="utf-8")
                result = self.install(first, self.base)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertFalse((first / SKILL).exists())
                self.assertFalse(list(self.dest.glob("*.new-*")))
                self.assertFalse(list(self.base.glob("*.old-*")))

    def test_upgrade_preserves_a_quoted_crlf_manifest(self):
        self.dest.mkdir(parents=True)
        original = f'---\r\nname: "{SKILL}"\r\n---\r\n'.encode()
        (self.dest / "SKILL.md").write_bytes(original)
        result = self.install(self.base)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([p.read_bytes() for p in self.base.glob("*.old-*/SKILL.md")], [original])
        self.assertEqual((self.dest / "SKILL.md").read_bytes(), (REPO_ROOT / "SKILL.md").read_bytes())

    def test_repeated_target_aliases_do_not_back_up_a_new_install(self):
        result = self.install(self.base, self.base / ".." / self.base.name)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.dest / "SKILL.md").is_file())
        self.assertFalse(list(self.base.glob("*.old-*")))
        self.assertIn("Installed into 1 location", result.stdout)

    def test_do_not_move_the_source_checkout(self):
        self.dest.mkdir(parents=True)
        for name in ("install.sh", "SKILL.md"):
            shutil.copyfile(REPO_ROOT / name, self.dest / name)
        result = self.install(self.base, script=self.dest / "install.sh")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertTrue((self.dest / "install.sh").is_file())

    def test_invalid_new_manifest_leaves_installed_copy_in_place(self):
        first = self.install(self.base)
        self.assertEqual(first.returncode, 0, first.stderr)
        script = self.root / "install.sh"
        shutil.copyfile(REPO_ROOT / "install.sh", script)
        (self.root / "SKILL.md").write_text(f"---\nname: {SKILL}\n", encoding="utf-8")
        result = self.install(self.base, script=script)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertFalse(list(self.base.glob("*.old-*")))
        self.assertEqual((self.dest / "SKILL.md").read_bytes(), (REPO_ROOT / "SKILL.md").read_bytes())

    @unittest.skipIf(os.name == "nt", "symlinks may require Windows developer mode")
    def test_symlink_destination_does_not_write_into_linked_folder(self):
        self.base.mkdir()
        other = self.root / "external"
        other.mkdir()
        self.dest.symlink_to(other, target_is_directory=True)
        result = self.install(self.base)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(list(other.iterdir()), [])
        self.assertTrue(self.dest.is_symlink())

    def test_failed_activation_restores_the_previous_install(self):
        first = self.install(self.base)
        self.assertEqual(first.returncode, 0, first.stderr)
        marker = self.dest / "previous-version"
        marker.touch()
        # Only the final move of a staged installation fails.
        result = self.install(self.base, before="""
mv() {
    case "$*" in *".new-"*) return 42 ;; esac
    command mv "$@"
}
""")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertTrue(marker.is_file(), result.stderr)
        self.assertTrue((self.dest / "SKILL.md").is_file())
        self.assertTrue(list(self.base.glob("*.new-*/SKILL.md")))
        self.assertNotIn("[ok]", result.stdout)
