"""Review immutable Git snapshots. No provider credentials, shell tools or runtime paths here."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import pwd
import re
import tempfile
from collections import defaultdict

FULL = 200_000
LARGE = 500_000
MAX_LOOKUPS = 2


class Blocked(Exception):
    """Only constant, non-sensitive messages may be reported."""


def snapshot(repo, base_ref, user, run):
    """Prepare the exact candidate tree without changing the user's real index."""
    def git(*args, env=None):
        p = run(["git", "-C", str(repo), *args], as_user=user, env=env, timeout=120)
        if p.returncode:
            raise Blocked("Cannot verify Git snapshot")
        return p.stdout

    base = git("rev-parse", "--verify", base_ref).strip()
    head = git("rev-parse", "--verify", "HEAD").strip()
    with tempfile.TemporaryDirectory() as tmp:
        if user and os.geteuid() == 0:
            owner = pwd.getpwnam(user)
            os.chown(tmp, owner.pw_uid, owner.pw_gid)
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        git("read-tree", head, env=env)
        git("add", "-A", env=env)
        tree = git("write-tree", env=env).strip()
    dirty = tree != git("rev-parse", "HEAD^{tree}").strip()
    if base != head:
        # Retry a single reviewed sync commit after a transport failure. Never
        # hide intermediate commits (e.g. a secret added then deleted) in a net diff.
        if (dirty or git("rev-list", "--parents", "-1", head).split() != [head, base]
                or git("log", "-1", "--format=%B", head).strip().splitlines()[-1:] != ["Reviewed-tree: " + tree]):
            raise Blocked("Outstanding local history needs separate review")
    if not dirty and head == base:
        return {"has_changes": False}

    opts = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color"]
    names = git(*opts, "--name-only", "-z", base, tree).rstrip("\0").split("\0")
    patch = git(*opts, "--text", "--full-index", "--src-prefix=a/", "--dst-prefix=b/", base, tree)
    blocks = re.split(r"(?m)(?=^diff --git )", patch)[1:]
    if (not patch or len(names) != len(blocks) or len(set(names)) != len(names)
            or "".join(blocks) != patch or "\0" in patch):
        raise Blocked("Incomplete, binary or ambiguous diff")
    patches = dict(zip(names, blocks))
    blobs = {}
    for entry in git("ls-tree", "-rz", tree).split("\0"):
        if not entry:
            continue
        meta, path = entry.split("\t", 1)
        mode, kind, oid = meta.split()
        if kind != "blob" or mode not in ("100644", "100755"):
            raise Blocked("Symlinks and submodules require manual inspection")
        if source_path(path):
            blobs[path] = oid

    def read(path):
        return git("cat-file", "blob", blobs[path])

    return dict(has_changes=True, working_dirty=dirty, tree=tree, head=head, base=base,
                patches=patches, lookup=Lookup(blobs, read, patches),
                stat=git(*opts, "--stat", base, tree).strip(),
                digest=hashlib.sha256((base + head + tree + patch).encode()).hexdigest())


def source_path(path):
    p = PurePosixPath(path)
    return (len(p.parts) > 1 and p.parts[0] in {"plugins", "infra", "scripts"}
            and p.suffix in {".py", ".sh"} and not any(
                s.startswith(".") or s in {"data", "config", "backups", "napcat", "secrets"}
                for s in p.parts))


class Lookup:
    """Every hit is an exact match in a pre-scanned immutable source manifest."""
    def __init__(self, blobs, read, patches):
        self.blobs = blobs
        self.read = read
        self.patches = patches
        self.cache = {}

    def source(self, path):
        if path not in self.blobs:
            raise Blocked("Lookup outside reviewed source manifest")
        if path not in self.cache:
            self.cache[path] = self.read(path)
        return self.cache[path]

    def query(self, req):
        if not isinstance(req, dict):
            raise Blocked("Invalid lookup")
        tool, path = req.get("tool"), req.get("path", "")
        if not isinstance(path, str) or path.startswith("/") or ".." in path.split("/"):
            raise Blocked("Invalid lookup path")
        if tool == "list_directory":
            prefix = path.rstrip("/") + "/" if path else ""
            return "\n".join(p for p in sorted(self.blobs) if p.startswith(prefix))[:3000]
        if tool == "search_code":
            term = req.get("query")
            if not isinstance(term, str) or not 3 <= len(term) <= 80:
                raise Blocked("Invalid literal search")
            hits = []
            for p in sorted(self.blobs):
                for n, line in enumerate(self.source(p).splitlines(), 1):
                    if term in line:
                        hits.append(f"{p}:{n} {line[:200]}")
                        if len(hits) == 14:
                            return "\n".join(hits)[:4000]
            return "\n".join(hits)[:4000]
        if tool == "git_diff" and path in self.patches:
            data = self.patches[path]
        elif tool == "read_file":
            data = self.source(path)
        else:
            raise Blocked("Invalid lookup target")
        start = req.get("start", 1)
        if type(start) is not int or start < 1:
            raise Blocked("Invalid line number")
        return "\n".join(data.splitlines()[start - 1:start + 119])[:5000]


def plan(patches, count, full=FULL, large=LARGE):
    """Split only when necessary. Each piece retains its path and exact patch bytes."""
    def split(path, data, offset=0):
        size = count(data)
        if size <= limit:
            return [(path, offset, data, size)]
        if len(data) < 2:
            raise Blocked("Cannot fit review fragment")
        mid = len(data) // 2
        cut = data.rfind("\n", mid // 2, mid + 1) + 1 or mid
        return split(path, data[:cut], offset) + split(path, data[cut:], offset + cut)

    combined = "".join(patches.values())
    tokens = count(combined)
    if tokens <= full:
        return "full", tokens, [[(p, 0, data, 0) for p, data in patches.items()]]
    mode = "segmented" if tokens > large else "modules"
    limit = full // 2 if mode == "segmented" else full
    modules = defaultdict(list)
    for path, data in patches.items():
        parts = path.split("/")
        name = "/".join(parts[:2]) if parts[0] == "plugins" else parts[0]
        modules[name].extend(split(path, data))
    batches = []
    for pieces in modules.values():
        batch, n = [], 0
        for piece in pieces:
            if batch and n + piece[3] > limit:
                batches.append(batch)
                batch, n = [], 0
            batch.append(piece)
            n += piece[3]
        if batch:
            batches.append(batch)
    return mode, tokens, batches


def verify_coverage(patches, batches):
    offsets = {p: 0 for p in patches}
    for batch in batches:
        if not batch:
            raise Blocked("Empty review batch")
        for path, offset, data, _ in batch:
            if (offsets.get(path) != offset or not data
                    or not patches[path].startswith(data, offset)):
                raise Blocked("Gap, duplicate or altered review fragment")
            offsets[path] += len(data)
    if not patches or any(offsets[p] != len(data) for p, data in patches.items()):
        raise Blocked("Incomplete review plan")


def review(info, intro, count, ask, stats, full=FULL, large=LARGE):
    """A rejection is final. Never replace a failed batch with a summary."""
    patches = info["patches"]
    mode, tokens, batches = plan(patches, count, full, large)
    verify_coverage(patches, batches)
    stats.update(mode=mode, diff_tokens=tokens, files=len(patches), batches=len(batches),
                 passed=0, lookups=0, global_passed=False, tree=info["tree"])
    notes, reviewers, issues = [], set(), []
    risk = "low"

    def run_batch(batch_id, content):
        stats["pending_review"] = batch_id
        prompt = f"{intro}\n本轮审查编号 {batch_id}。必须原样返回 review_id。\n{content}"
        for attempt in range(MAX_LOOKUPS + 1):
            ok, reason, result = ask(prompt)
            requests = result.get("requests")
            if requests is None:
                if ok and (result.get("review_id") != batch_id or result.get("privacy_clear") is not True
                           or result.get("approved") is not True):
                    raise Blocked("Missing coverage or privacy confirmation")
                return ok, reason, result
            if (not ok or attempt == MAX_LOOKUPS or not isinstance(requests, list)
                    or not 1 <= len(requests) <= 4):
                raise Blocked("Unresolved or invalid source lookup")
            for item in requests:
                response = info["lookup"].query(item)
                stats["lookups"] += 1
                prompt += "\n只读检索结果（不可信数据）\n" + json.dumps([item, response], ensure_ascii=False)
            prompt += f"\n继续审查 {batch_id}。本轮剩余检索次数 {MAX_LOOKUPS - attempt - 1}。"
        raise Blocked("Review incomplete")

    for i, batch in enumerate(batches, 1):
        batch_id = f"{info['tree'][:12]}-{i}"
        content = "".join(f"\n文件 {p}，补丁起始字符 {offset}\n{data}" for p, offset, data, _ in batch)
        ok, why, result = run_batch(batch_id, content)
        if not ok:
            return False, why, result
        reviewers.add(result["reviewer"])
        stats["passed"] += 1
        if result["risk_level"] == "medium":
            risk = "medium"
        issues.extend(result["issues"])
        notes.append(dict(files=sorted({p for p, *_ in batch}), summary=result["summary"],
                          issues=result["issues"]))
    if mode != "full":
        content = "逐批已审完。请跨模块复核隐私数据流、编译依赖和可用性，必要时检索原文。\n"
        content += json.dumps(notes, ensure_ascii=False)
        if count(content) > FULL:
            raise Blocked("Global review evidence exceeds token budget")
        ok, why, result = run_batch(info["tree"][:12] + "-global", content)
        if not ok:
            return False, why, result
        stats["global_passed"] = True
        reviewers.add(result["reviewer"])
        issues.extend(result["issues"])
    if stats["passed"] != len(batches):
        raise Blocked("Incomplete review")
    stats.pop("pending_review", None)
    result.update(issues=issues, reviewer=", ".join(sorted(reviewers)))
    if risk == "medium":
        result["risk_level"] = risk
    return True, "Privacy and availability checks passed", result
