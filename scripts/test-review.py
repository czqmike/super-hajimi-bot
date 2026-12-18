"""Offline tests. All credentials, repositories and reviewer responses are synthetic."""
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "infra/systemd"))
import hajimi_review as r

spec = importlib.util.spec_from_file_location("sync", ROOT / "infra/systemd/hajimi-git-sync.py")
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)


def approve(prompt):
    return True, "ok", {"review_id": re.search(r"本轮审查编号 ([^。]+)", prompt)[1],
                        "privacy_clear": True, "approved": True, "summary": "OK",
                        "issues": [], "risk_level": "low", "reviewer": "mock"}


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.patches = {"plugins/a/a.py": "a" * 70, "plugins/b/b.py": "b" * 70}
        self.lookup = r.Lookup({"plugins/a/a.py": "x"}, lambda p: "def safe(): pass", self.patches)
        self.info = dict(lookup=self.lookup, patches=self.patches, tree="abcdef" * 6)
        self.stats = {}

    def run_review(self, ask=approve):
        return r.review(self.info, "test", len, ask, self.stats, 100, 250)

    def test_thresholds(self):
        for n, expected in [(200000, "full"), (200001, "modules"), (500000, "modules"), (500001, "segmented")]:
            data = {"x": "中" * n}
            mode, total, batches = r.plan(data, len)
            self.assertEqual((mode, total), (expected, n))
            r.verify_coverage(data, batches)
            self.assertTrue(all(sum(b[3] for b in batch) <= 200000 for batch in batches))

    def test_module_global(self):
        self.assertTrue(self.run_review()[0])
        self.assertEqual(self.stats["passed"], 2)
        self.assertTrue(self.stats["global_passed"])

    def test_segmented(self):
        self.patches["plugins/a/a.py"] = "long line\n" * 45
        self.assertTrue(self.run_review()[0])
        self.assertEqual(self.stats["mode"], "segmented")
        self.assertGreater(self.stats["passed"], 5)

    def test_coverage(self):
        batches = r.plan(self.patches, len, 100, 250)[2]
        for bad in [batches[:-1], batches * 2, [], [[]], [[("unknown", 0, "x", 1)]]]:
            with self.assertRaises(r.Blocked):
                r.verify_coverage(self.patches, bad)

    def test_no_override(self):
        for idpart in ("-2。", "-global。"):
            def ask(p):
                if idpart in p:
                    return False, "rejected", {}
                return approve(p)
            self.assertFalse(self.run_review(ask)[0])
            self.assertFalse(self.stats["global_passed"])

    def test_no_empty_approval(self):
        for field in ("review_id", "privacy_clear"):
            def bad(p):
                ok, why, obj = approve(p)
                del obj[field]
                return ok, why, obj
            with self.assertRaises(r.Blocked):
                self.run_review(bad)

    def test_lookup(self):
        path = "plugins/a/a.py"
        def ask(p):
            if "只读检索结果" not in p:
                return True, "", {"requests": [{"tool": "read_file", "path": path},
                    {"tool": "list_directory", "path": "plugins/a"},
                    {"tool": "search_code", "query": "safe"},
                    {"tool": "git_diff", "path": path}]}
            self.assertIn("def safe()", p)
            return approve(p)
        self.assertTrue(self.run_review(ask)[0])
        self.assertEqual(self.stats["lookups"], 12)

    def test_no_escape(self):
        for path in ("/etc/passwd", "../other.py", "plugins/a/../../private", ".git/config",
                     "plugins/unknown.py", "data/cmd_config.json"):
            with self.assertRaises(r.Blocked):
                self.lookup.query(dict(tool="read_file", path=path))
        with self.assertRaises(r.Blocked):
            self.lookup.query(dict(tool="shell"))
        with self.assertRaises(r.Blocked):
            self.run_review(lambda p: (True, "", {"requests": [{"tool": "list_directory"}]}))

    def test_token_count(self):
        fake = [{"kind": "gemini", "api_base": "https://example.invalid", "api_key": "", "model": "mock"}]
        count = sync.token_counter(fake, lambda *a, **kw: {"totalTokens": 123}, self.stats)
        self.assertEqual(count("x" * 155801), 123)
        failed = sync.token_counter(fake, lambda *a, **kw: {}, self.stats)
        self.assertEqual(failed("中文"), 6)

    def test_staged_and_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            def git(*args):
                return subprocess.check_output(["git", "-C", td, *args])
            git("init", "-q", "-b", "master")
            git("-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "base")
            file = repo / "new.py"
            secret = "xai-" + "z" * 40
            file.write_text(secret)
            git("add", "new.py")
            tree = git("write-tree").decode().strip()
            file.write_text("safe")
            for args in (["--staged"], ["--tree", tree]):
                result = subprocess.run([sys.executable, str(ROOT / "scripts/check-leaks.py"), *args],
                                        env=dict(os.environ, HAJIMI_SCAN_REPO=td, STACK_DIR=td),
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 1)
                self.assertIn("other_key", result.stderr)
                self.assertNotIn(secret, result.stderr)
            self.assertEqual(git("write-tree").decode().strip(), tree)
            info = r.snapshot(repo, "HEAD", "", sync.run_cmd)
            file.write_text("updated")
            self.assertNotEqual(info["digest"], r.snapshot(repo, "HEAD", "", sync.run_cmd)["digest"])
            self.assertEqual(git("write-tree").decode().strip(), tree)
            (repo / "link.py").symlink_to("new.py")
            with self.assertRaises(r.Blocked):
                r.snapshot(repo, "HEAD", "", sync.run_cmd)


if __name__ == "__main__":
    unittest.main(verbosity=2)
