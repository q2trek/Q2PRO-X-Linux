import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from faq_sources import git_head


class GitHeadTests(unittest.TestCase):
    def test_only_use_the_source_trees_own_head(self):
        with TemporaryDirectory() as tmp, patch.dict(
            os.environ, clear=True, PATH=os.environ["PATH"], GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1", GIT_CEILING_DIRECTORIES=str(Path(tmp).parent)
        ):
            root = Path(tmp)
            archive = root / "unpacked"
            archive.mkdir()
            self.assertEqual(git_head(root), "")
            git = ["git", "-C", tmp]
            subprocess.run([*git, "init", "-q", "--template="], check=True)
            subprocess.run([*git, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                            "commit", "-q", "--allow-empty", "-m", "Packaging"], check=True)
            head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
            self.assertEqual(git_head(root), head)
            with patch.dict(os.environ, PATH=str(archive)):
                self.assertEqual(git_head(root), "")
            self.assertEqual(git_head(archive), "")


if __name__ == "__main__":
    unittest.main()
