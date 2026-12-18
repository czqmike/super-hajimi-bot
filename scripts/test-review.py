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


class CommitMessageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.repo = self.dir / "repo"
        self.repo.mkdir()
        (self.repo / "scripts").mkdir()
        (self.repo / "scripts/check-leaks.py").write_bytes((ROOT / "scripts/check-leaks.py").read_bytes())
        self.verdict = dict(commit_summary="feat(ops): restore AI summaries", summary="恢复提交摘要，隐私检查通过。",
                            reviewer="google_gemini/gemini-flash-latest", risk_level="low")
        self.checks = [{"name": "test", "ok": True, "returncode": 0}]

    def message(self, **changes):
        return sync.public_message({**self.verdict, **changes}, self.checks, "2026-12-19", "0" * 40)

    def scan(self, text):
        return sync.message_passes(text, self.repo, self.dir, "", [])

    def test_safe_title_and_chinese_summary(self):
        text = self.message()
        self.assertTrue(self.scan(text))
        self.assertTrue(text.startswith("feat(ops): restore AI summaries\n"))
        self.assertIn("AI-Reviewer: google_gemini/gemini-flash-latest (risk=low)\n", text)
        self.assertIn("AI-Summary: 恢复提交摘要，隐私检查通过。", text)

    def test_metadata_fields(self):
        for args in (dict(commit_summary=""), dict(summary=""), dict(commit_summary=None),
                     dict(summary="ok\nSigned-off-by: someone"), dict(summary="x\u200bxx"),
                     dict(commit_summary="fix: x\rAI-Reviewer: fake")):
            with self.assertRaises(r.Blocked):
                self.message(**args)

    def test_message_leaks(self):
        for secret in ("xai-" + "a" * 30, "test@" + "mail.invalid", "qq " + "3" * 9,
                       "ip " + ".".join(["203", "0", "113", "20"]),
                       "https:" + "//example.invalid/foo", "密码" + "：" + "sample",
                       "群号 " + "４" * 8):
            self.assertFalse(self.scan(self.message(summary=secret)))
        self.assertFalse(self.scan(self.message(commit_summary="fix: " + "9" * 9)))
        self.assertFalse(self.scan(self.message(reviewer="test@" + "mail.invalid")))

    def test_block_before_staging_and_after_hook(self):
        import json
        bare = self.dir / "remote.git"
        run = lambda *args: subprocess.check_output(["git", "-C", str(self.repo), *args], text=True)
        run("init", "-q", "-b", "master")
        run("init", "-q", "--bare", "-b", "master", str(bare))
        run("config", "user.name", "test")
        run("config", "user.email", "test@example.com")
        run("remote", "add", "origin", str(bare))
        run("add", "scripts")
        run("commit", "-qm", "base")
        run("push", "-q", "origin", "master")
        start = run("rev-parse", "HEAD")
        private = "synthetic-" + "protected-value"
        (self.repo / ".git/leak-denylist.txt").write_text(private)
        (self.repo / "feature.py").write_text("enabled = True\n")
        (self.dir / "data").mkdir()
        (self.dir / "data/cmd_config.json").write_text(json.dumps({"provider_sources": [
            {"id": "google_gemini", "key": ["fixture-only"]}]}))
        def mock(url, headers, payload, timeout):
            if url.endswith(":countTokens"):
                return {"totalTokens": 35}
            ok, why, obj = approve(payload["contents"][0]["parts"][0]["text"])
            return {"candidates": [{"content": {"parts": [{"text": json.dumps({**obj, **self.verdict})}]}}]}
        def test_run(dry):
            rc = sync.execute_sync(repo_dir=self.repo, stack_dir=self.dir, state_dir=self.dir,
                                   smtp_path=self.dir / "missing", repo_user="", branch="master",
                                   skip_sync_script=True, dry_run=dry, http_post=mock,
                                   email_sender=lambda *a, **kw: (True, "mock"),
                                   build_runner=lambda *a, **kw: (True, list(self.checks)))
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads((self.dir / "status.json").read_text())["stage"], "commit_message")
            for name in ("last-report.txt", "status.json"):
                self.assertNotIn(private, (self.dir / name).read_text())
            self.assertEqual(subprocess.check_output(["git", "-C", str(bare), "rev-parse", "master"],
                                                     text=True), start)
        self.verdict["summary"] = private
        test_run(True)
        test_run(False)
        self.assertFalse(run("diff", "--name-only", "--cached"))
        self.assertEqual(run("rev-parse", "HEAD"), start)
        self.verdict["summary"] = "测试通过。"
        hook = self.repo / ".git/hooks/commit-msg"
        hook.write_text('#!/bin/sh\necho modified >> "$1"\n')
        hook.chmod(0o755)
        test_run(False)
        self.assertNotEqual(run("rev-parse", "HEAD"), start)


if __name__ == "__main__":
    unittest.main(verbosity=2)
