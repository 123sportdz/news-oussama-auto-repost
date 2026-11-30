"""Tests for multi-project mode: one install, many projects."""
import importlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src import paths as paths_mod
from src import projects as projects_mod


class ProjectRootTest(unittest.TestCase):
    def setUp(self):
        self._orig_env = os.environ.get("NEWS_OUSSAMA_PROJECT")
        self.tmp = tempfile.TemporaryDirectory()
        self.projects_dir = Path(self.tmp.name) / "projects"
        (self.projects_dir / "alpha").mkdir(parents=True)

    def tearDown(self):
        if self._orig_env is None:
            os.environ.pop("NEWS_OUSSAMA_PROJECT", None)
        else:
            os.environ["NEWS_OUSSAMA_PROJECT"] = self._orig_env
        self.tmp.cleanup()

    def test_unset_means_repo_root(self):
        os.environ.pop("NEWS_OUSSAMA_PROJECT", None)
        self.assertEqual(paths_mod.project_root(), paths_mod.REPO_ROOT)
        self.assertEqual(paths_mod.project_name(), "")

    def test_named_project_resolves_under_projects(self):
        with mock.patch.object(paths_mod, "PROJECTS_DIR",
                               self.projects_dir):
            os.environ["NEWS_OUSSAMA_PROJECT"] = "alpha"
            self.assertEqual(paths_mod.project_root(),
                             self.projects_dir / "alpha")
            self.assertEqual(paths_mod.project_name(), "alpha")

    def test_missing_project_fails_fast(self):
        with mock.patch.object(paths_mod, "PROJECTS_DIR",
                               self.projects_dir):
            os.environ["NEWS_OUSSAMA_PROJECT"] = "ghost"
            with self.assertRaises(SystemExit):
                paths_mod.project_root()


class NewProjectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.projects_dir = Path(self.tmp.name) / "projects"
        self.projects_dir.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_new_project_scaffolds_config_state_and_env(self):
        root = projects_mod.new_project("beta", self.projects_dir)
        self.assertTrue((root / "config.yaml").is_file())
        self.assertTrue((root / ".env").is_file())
        self.assertTrue((root / "README.md").is_file())
        self.assertTrue((root / "state" / "downloads").is_dir())
        # the scaffold config loads and has the new project name in it
        import yaml
        cfg = yaml.safe_load((root / "config.yaml").read_text())
        self.assertEqual(cfg["settings"]["publish"]["mode"], "draft")
        self.assertIn("beta", (root / "config.yaml").read_text())
        # no publish history or tokens leak into a new project
        self.assertFalse((root / "state" / "seen.json").exists())
        self.assertNotIn("EAAN", (root / ".env").read_text())

    def test_new_project_refuses_duplicate_and_bad_name(self):
        projects_mod.new_project("beta", self.projects_dir)
        with self.assertRaises(SystemExit):
            projects_mod.new_project("beta", self.projects_dir)
        for bad in ("", "../escape", "has space", "a/b"):
            with self.assertRaises(SystemExit, msg=bad):
                projects_mod.new_project(bad, self.projects_dir)

    def test_list_projects(self):
        projects_mod.new_project("beta", self.projects_dir)
        projects_mod.new_project("gamma", self.projects_dir)
        listed = projects_mod.list_projects(self.projects_dir)
        self.assertEqual([p["name"] for p in listed], ["beta", "gamma"])
        self.assertTrue(all(p["has_env"] for p in listed))
        self.assertEqual(listed[0]["sources"], 1)
        self.assertEqual(listed[0]["sources_enabled"], 0)


class ConfigHonoursProjectTest(unittest.TestCase):
    def test_config_path_moves_under_the_project(self):
        from src import config as config_mod
        tmp = tempfile.TemporaryDirectory()
        try:
            projects_dir = Path(tmp.name) / "projects"
            project = projects_dir / "delta"
            (project / "state").mkdir(parents=True)
            (project / "config.yaml").write_text(
                "settings:\n  check_every_minutes: 30\n"
                "sources: []\ndestinations: []\n", encoding="utf-8")
            orig_env = os.environ.get("NEWS_OUSSAMA_PROJECT")
            orig_projects_dir = paths_mod.PROJECTS_DIR
            os.environ["NEWS_OUSSAMA_PROJECT"] = "delta"
            paths_mod.PROJECTS_DIR = projects_dir
            try:
                importlib.reload(config_mod)
                self.assertEqual(config_mod.CONFIG_PATH,
                                 project / "config.yaml")
                cfg = config_mod.load_config()
                self.assertEqual(cfg["settings"]["check_every_minutes"], 30)
            finally:
                if orig_env is None:
                    os.environ.pop("NEWS_OUSSAMA_PROJECT", None)
                else:
                    os.environ["NEWS_OUSSAMA_PROJECT"] = orig_env
                paths_mod.PROJECTS_DIR = orig_projects_dir
                importlib.reload(config_mod)
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
