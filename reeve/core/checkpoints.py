"""Shadow checkpoints: automatic git snapshots before file-mutating actions.

One shared, content-addressed git store under the state home; git never
lands in the owner's project — the store is driven entirely through the
``GIT_DIR`` + ``GIT_WORK_TREE`` + ``GIT_INDEX_FILE`` environment, with a
per-project ref (``refs/ckpt-<dirhash>``) and a per-project index file.
Identical blobs dedupe across projects and turns.

The loop takes at most one snapshot per directory per turn
(``new_turn()`` resets the dedup) right before an executed
write/edit or a destructive terminal command; reads and benign
commands cost nothing. ``restore`` brings checkpoint contents back —
files created after the snapshot are kept (an honest, non-destructive
rollback of everything the checkpoint knew about).

A rollback is itself undoable: the CLI snapshots the working copy right
before restoring and names the hash to return to. Before asking, it shows
what the restore would write over and which of those files the agent
never wrote (a ledger of the agent's own writes) — the owner's hand edits
are the ones worth a second look.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

_TAKEN_AT = "taken-at"
_DEFAULT_EXCLUDES = (".venv", "node_modules", "__pycache__")
# How many agent-written paths the per-project ledger remembers.
_LEDGER_CAP = 2000

# Heuristic: does this terminal command look like it modifies/deletes files?
# (overwrite redirects included; appends are not destructive)
_DESTRUCTIVE_RE = re.compile(
    r"(?:^|\s|&&|\|\||;|`)(?:"
    r"rm\s|rmdir\s|mv\s|cp\s|install\s|truncate\s|dd\s|shred\s|sed\s+-i|"
    r"git\s+(?:reset|clean|checkout)\s)"
)
_OVERWRITE_RE = re.compile(r"[^>]>[^>]|^>[^>]")


def is_destructive_command(cmd: str) -> bool:
    return bool(cmd) and bool(_DESTRUCTIVE_RE.search(cmd) or _OVERWRITE_RE.search(cmd))


def _dir_hash(workdir: str) -> str:
    return hashlib.sha256(workdir.encode("utf-8")).hexdigest()[:16]


def _count_files(root: Path, limit: int) -> int:
    """File count under root, aborting early once over the limit."""
    total = 0
    for dirpath, dirnames, filenames in os.walk(root):
        total += len(filenames)
        if total > limit:
            return total
        dirnames[:] = [d for d in dirnames if d not in (".git",)]
    return total


class CheckpointManager:
    """Owns the shadow store; the loop drives it, the CLI inspects it."""

    def __init__(
        self,
        *,
        store: Path,
        max_snapshots: int = 20,
        max_total_size_mb: int = 500,
        max_file_size_mb: int = 10,
        max_files: int = 50000,
        exclude: list[str] | tuple[str, ...] = _DEFAULT_EXCLUDES,
    ) -> None:
        self._store = Path(store)
        self._max_snapshots = max(1, int(max_snapshots))
        self._max_total_bytes = max(1, int(max_total_size_mb)) * 1024 * 1024
        self._max_file_bytes = max(0, int(max_file_size_mb)) * 1024 * 1024
        self._max_files = max(100, int(max_files))
        self._exclude = tuple(exclude) or _DEFAULT_EXCLUDES
        self._checkpointed_dirs: set[str] = set()

    # ------------------------------------------------------------ lifecycle

    def new_turn(self) -> None:
        """Reset per-turn dedup (called at the start of every turn)."""
        self._checkpointed_dirs.clear()

    @property
    def snapshot_cap(self) -> int:
        """Snapshots kept per project (doctor and CLI read these)."""
        return self._max_snapshots

    @property
    def store_cap_mb(self) -> int:
        """The store's total size cap in MiB."""
        return self._max_total_bytes // (1024 * 1024)

    @property
    def path(self) -> Path:
        return self._store

    def unsupported_reason(self) -> str | None:
        """Why checkpoints cannot work here (None = fine)."""
        if not shutil.which("git"):
            return "git не найден в PATH — теневые снимки недоступны"
        return None

    # --------------------------------------------------------------- public

    def ensure_checkpoint(self, workdir: str | Path, reason: str) -> bool:
        """Snapshot the directory once per turn (best-effort: any git
        trouble is swallowed — a checkpoint is a safety net, not a
        dependency; a broken net must not break the turn)."""
        if not self.enabled():
            return False
        wd = str(Path(workdir).resolve())
        if wd in self._checkpointed_dirs:
            return False
        self._checkpointed_dirs.add(wd)
        try:
            return self._take(wd, reason)
        except (OSError, subprocess.SubprocessError):
            return False

    def enabled(self) -> bool:
        return self.unsupported_reason() is None

    def _ref(self, wd: str) -> str:
        return f"refs/ckpt-{_dir_hash(wd)}"

    def _git_env(self, wd: str, index_file: Path | None = None) -> dict[str, str]:
        """The git environment for the shadow store (GIT_DIR there, work tree here)."""
        env = dict(os.environ)
        env.update({
            "GIT_DIR": str(self._store),
            "GIT_WORK_TREE": wd,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "reeve", "GIT_AUTHOR_EMAIL": "reeve@local",
            "GIT_COMMITTER_NAME": "reeve", "GIT_COMMITTER_EMAIL": "reeve@local",
        })
        if index_file is not None:
            env["GIT_INDEX_FILE"] = str(index_file)
        else:
            env.pop("GIT_INDEX_FILE", None)
        return env

    def _run(
        self, args: list[str], wd: str, *, index_file: Path | None = None,
    ) -> tuple[int, str, str]:
        proc = subprocess.run(
            ["git", *args], env=self._git_env(wd, index_file), cwd=wd,
            capture_output=True, text=True, timeout=120,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()

    def _run_bytes(self, args: list[str], wd: str) -> tuple[int, bytes, str]:
        """Like _run, but stdout stays bytes (a blob must not become text)."""
        proc = subprocess.run(
            ["git", *args], env=self._git_env(wd), cwd=wd,
            capture_output=True, timeout=120,
        )
        return proc.returncode, proc.stdout, proc.stderr.decode("utf-8", errors="replace").strip()

    def _run_clean(self, args: list[str]) -> tuple[int, str, str]:
        """Git without the shadow-store env (store creation cannot have
        GIT_DIR/GIT_WORK_TREE already pointed at it)."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        proc = subprocess.run(["git", *args], env=env,
                              capture_output=True, text=True, timeout=120)
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()

    def _take(self, wd: str, reason: str) -> bool:
        self._store.mkdir(parents=True, exist_ok=True)
        if not (self._store / "HEAD").exists():
            code, _, err = self._run_clean(["init", "--bare", "--quiet", str(self._store)])
            if code != 0:
                return False
        if _count_files(Path(wd), self._max_files) > self._max_files:
            return False

        digest = _dir_hash(wd)
        ref = self._ref(wd)
        index_file = self._store / "indices" / f"{digest}.idx"
        index_file.parent.mkdir(parents=True, exist_ok=True)

        code, tip, _ = self._run(["rev-parse", "--verify", f"{ref}^{{commit}}"], wd)
        has_tip = code == 0 and bool(tip)
        if has_tip:
            self._run(["read-tree", tip], wd, index_file=index_file)
        else:
            try:
                index_file.unlink()
            except OSError:
                pass

        # Stage everything minus the excluded noise: the excludes ride as
        # a shadow ignores file (core.excludesFile) — naming them as
        # pathspecs trips git's "paths are ignored" advice when the
        # project's own .gitignore already ignores them. Oversized single
        # files are dropped from the index afterwards.
        excludes_file = self._store / "excludes"
        patterns = []
        for pattern in self._exclude:
            clean = pattern.strip().strip("/")
            if clean:
                patterns.append(f"{clean}/")
        excludes_file.write_text("\n".join(patterns) + "\n", encoding="utf-8")
        add_args = ["-c", f"core.excludesFile={excludes_file}", "add", "-A", "--", "."]
        code, _, _err = self._run(add_args, wd, index_file=index_file)
        if code != 0:
            return False
        if self._max_file_bytes > 0:
            self._drop_oversize(wd, index_file)

        if has_tip:
            code, _, _ = self._run(["diff-index", "--cached", "--quiet", tip], wd,
                                   index_file=index_file)
            if code == 0:
                return False  # nothing changed since the last snapshot
        else:
            code, out, _ = self._run(["ls-files", "--cached"], wd, index_file=index_file)
            if code == 0 and not out:
                return False  # empty tree, nothing worth a snapshot

        code, tree, _ = self._run(["write-tree"], wd, index_file=index_file)
        if code != 0:
            return False
        message = f"{reason}\n\n{_TAKEN_AT}: {time.time():.6f}"
        commit_args = ["commit-tree", tree, "-m", message]
        if has_tip:
            commit_args = ["commit-tree", tree, "-p", tip, "-m", message]
        code, sha, _ = self._run(commit_args, wd, index_file=index_file)
        if code != 0 or not sha:
            return False
        update = ["update-ref", ref, sha] + ([tip] if has_tip else [])
        code, _, _ = self._run(update, wd)
        if code != 0:
            return False
        self._prune(wd, ref)
        return True

    def _drop_oversize(self, wd: str, index_file: Path) -> None:
        code, out, _ = self._run(["ls-files", "-z", "--cached"], wd, index_file=index_file)
        if code != 0:
            return
        root = Path(wd)
        for name in out.split("\0"):
            if not name:
                continue
            try:
                if (root / name).stat().st_size > self._max_file_bytes:
                    self._run(["update-index", "--force-remove", "--", name],
                              wd, index_file=index_file)
            except OSError:
                continue

    def _prune(self, wd: str, ref: str) -> None:
        # Per-project cap: the newest N survive — the chain is rewritten
        # (a parent chain cannot be cut, only rebuilt).
        code, count, _ = self._run(["rev-list", "--count", ref], wd)
        if code == 0 and count.isdigit() and int(count) > self._max_snapshots:
            self._rewrite_keep(wd, ref, self._max_snapshots)
        # Store-wide cap: one round — the oldest snapshot of every
        # project goes, then the objects are reclaimed at once.
        if self._store_size() <= self._max_total_bytes:
            return
        code, refs, _ = self._run(["for-each-ref", "--format=%(refname)", "refs/ckpt-*"], wd)
        if code != 0:
            return
        for name in refs.split():
            code2, shas, _ = self._run(["rev-list", name], wd)
            if code2 == 0 and len(shas.split()) > 1:
                self._rewrite_keep(wd, name, len(shas.split()) - 1)
        self._run(["gc", "--quiet", "--prune=now"], wd)

    def _rewrite_keep(self, wd: str, ref: str, keep_count: int) -> None:
        """Rebuild the ref onto a fresh chain holding only the newest
        `keep_count` snapshots (trees re-committed, messages kept; the
        taken-at trailer preserves the original times). Any git trouble
        leaves the ref untouched."""
        code, shas, _ = self._run(["rev-list", ref], wd)
        if code != 0:
            return
        commits = shas.split()
        if len(commits) <= keep_count:
            return
        keep = list(reversed(commits[:keep_count]))  # newest N, oldest first
        parent = None
        for sha in keep:
            code, meta, _ = self._run(["log", "-1", "--format=%T%n%B", sha], wd)
            if code != 0 or "\n" not in meta:
                return
            tree, message = meta.split("\n", 1)
            args = ["commit-tree", tree, "-m", message]
            if parent is not None:
                args += ["-p", parent]
            code, new_sha, _ = self._run(args, wd)
            if code != 0 or not new_sha:
                return
            parent = new_sha
        # Compare-and-swap: never overwrite a tip written since we read
        # (rev-list is newest-first — the current tip is commits[0]).
        self._run(["update-ref", ref, parent, commits[0]], wd)

    def _store_size(self) -> int:
        total = 0
        for dirpath, _dirnames, filenames in os.walk(self._store):
            for name in filenames:
                try:
                    total += (Path(dirpath) / name).stat().st_size
                except OSError:
                    continue
        return total

    # ------------------------------------------------------------ inspection

    def list_checkpoints(self, workdir: str | Path, limit: int = 50) -> list[dict[str, Any]]:
        """Newest first: [{hash, reason, taken_at}]. Empty when none."""
        wd = str(Path(workdir).resolve())
        if not self.enabled():
            return []
        code, out, _ = self._run(
            ["log", "--format=%H%x1f%ct%x1f%B", "-n", str(limit), self._ref(wd)], wd)
        if code != 0 or not out:
            return []
        rows: list[dict[str, Any]] = []
        for block in out.split("\n\n"):
            parts = block.split("\x1f")
            if len(parts) != 3:
                continue
            sha, commit_ts, body = parts
            lines = [ln for ln in body.splitlines() if ln.strip()]
            reason = lines[0] if lines else ""
            # The taken-at trailer carries the ORIGINAL take time — it
            # survives the prune rewrite, the commit date does not.
            taken = commit_ts
            for ln in lines:
                if ln.startswith(f"{_TAKEN_AT}:"):
                    try:
                        taken = ln.split(":", 1)[1].strip()
                    except ValueError:
                        pass
            try:
                when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(taken)))
            except (ValueError, OSError):
                continue
            rows.append({"hash": sha, "reason": reason, "taken_at": when})
        return rows

    def pending_overwrite(self, workdir: str | Path, commit: str) -> list[str] | None:
        """The files a whole-tree restore would write over or bring back:
        snapshot files that differ from the working copy or are gone.

        None when git could not tell — the caller then says so instead of
        showing an empty list as if nothing would change.
        """
        wd = str(Path(workdir).resolve())
        probe = self._store / "indices" / f"{_dir_hash(wd)}.probe.idx"
        code, _, _ = self._run(["read-tree", commit], wd, index_file=probe)
        if code != 0:
            return None
        # diff against the commit with the probe index: changed and
        # deleted files — not the untouched ones, not the later additions.
        code, out, _ = self._run(["diff", "--name-only", "-z", commit], wd, index_file=probe)
        if code != 0:
            return None
        return sorted(name for name in out.split("\0") if name)

    def snapshot_before_restore(self, workdir: str | Path, commit: str) -> str | None:
        """A fresh snapshot right before a rollback, so that the rollback
        itself can be rolled back.

        Returns the hash to return to — only when the tip really holds
        the working copy as it is now (an unchanged tree makes no new
        snapshot, and that older tip is then exactly right). None means
        the net failed: the caller says the rollback is one-way.
        """
        wd = str(Path(workdir).resolve())
        self._checkpointed_dirs.discard(wd)
        self.ensure_checkpoint(wd, f"before rollback to {commit[:12]}")
        code, tip, _ = self._run(["rev-parse", "--verify", "-q", self._ref(wd)], wd)
        if code != 0 or not tip or self.pending_overwrite(wd, tip) != []:
            return None
        return tip

    # ---------------------------------------------------------- agent writes

    def _ledger_path(self, wd: str) -> Path:
        return self._store / "ledgers" / f"{_dir_hash(wd)}.json"

    def note_agent_write(self, workdir: str | Path, path: str | Path | None) -> None:
        """Remember a file the agent's own tools wrote (best-effort).

        The ledger lets a rollback tell the owner's hand edits from the
        agent's: a file not in it was never written by the agent here.
        """
        if not path:
            return
        wd = Path(workdir).resolve()
        try:
            target = Path(path) if Path(path).is_absolute() else wd / path
            name = target.resolve().relative_to(wd).as_posix()
        except (OSError, ValueError):
            return  # outside the working folder: not this project's business
        try:
            files = self._read_ledger(str(wd))
            if name in files:
                files.remove(name)
            files.append(name)
            path_ = self._ledger_path(str(wd))
            path_.parent.mkdir(parents=True, exist_ok=True)
            tmp = path_.with_suffix(".tmp")
            tmp.write_text(json.dumps(files[-_LEDGER_CAP:]), encoding="utf-8")
            os.replace(tmp, path_)
        except OSError:
            return

    def agent_written(self, workdir: str | Path) -> set[str]:
        """The files the agent wrote in this directory (empty = none known)."""
        return set(self._read_ledger(str(Path(workdir).resolve())))

    def _read_ledger(self, wd: str) -> list[str]:
        try:
            data = json.loads(self._ledger_path(wd).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        return [item for item in data if isinstance(item, str)] if isinstance(data, list) else []

    def restore(self, workdir: str | Path, commit: str, path: str | None = None,
                only: list[str] | None = None) -> dict[str, Any]:
        """Bring checkpoint contents back into the directory.

        Whole-tree restore writes every file the checkpoint holds over
        the working copy; files created after the snapshot stay (the
        owner deletes those themselves — restore never deletes).
        `only` narrows a whole-tree restore to the named files — the
        rest of the working copy is left exactly as it is.
        """
        wd = str(Path(workdir).resolve())
        if not self.enabled():
            return {"ok": False, "error": self.unsupported_reason()}
        code, kind, err = self._run(["cat-file", "-t", commit], wd)
        if code != 0 or kind != "commit":
            return {"ok": False, "error": f"Снимок «{commit}» не найден"}
        if path is None:
            index_file = self._store / "indices" / f"{_dir_hash(wd)}.idx"
            code, _, err = self._run(["read-tree", commit], wd,
                                     index_file=index_file)
            if code != 0:
                return {"ok": False, "error": err or "read-tree не удался"}
            if only is not None:
                return self._checkout(wd, index_file, only)
            code, _, err = self._run(["checkout-index", "-a", "-f"], wd, index_file=index_file)
            if code != 0:
                return {"ok": False, "error": err or "checkout-index не удался"}
            return {"ok": True, "restored": "все файлы снимка"}
        rel = Path(path)
        root = Path(wd)
        target = (root / rel).resolve() if not rel.is_absolute() else rel.resolve()
        try:
            target.relative_to(root)
        except ValueError:
            return {"ok": False, "error": "Путь вне рабочей папки"}
        code, blob, err = self._run_bytes(["show", f"{commit}:{rel.as_posix()}"], wd)
        if code != 0:
            return {"ok": False, "error": f"В снимке нет файла «{path}»"}
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blob)  # bytes, not text: a binary file restores as it was
        return {"ok": True, "restored": str(target)}

    def _checkout(self, wd: str, index_file: Path, names: list[str]) -> dict[str, Any]:
        """Write back just the named files (batched: a long list would
        overflow the command line)."""
        done = 0
        for start in range(0, len(names), 100):
            batch = names[start:start + 100]
            code, _, err = self._run(["checkout-index", "-f", "--", *batch], wd,
                                     index_file=index_file)
            if code != 0:
                return {"ok": False, "error": err or "checkout-index не удался"}
            done += len(batch)
        return {"ok": True, "restored": f"файлов: {done}", "count": done}


def build_checkpoints(settings: Any) -> CheckpointManager | None:
    """The loop's manager from config (None when disabled or unusable)."""
    cfg = getattr(settings.config, "checkpoints", None)
    if cfg is None or not cfg.enabled:
        return None
    store = settings.resolve_storage_path().parent / "checkpoints" / "store"
    manager = CheckpointManager(
        store=store,
        max_snapshots=cfg.max_snapshots,
        max_total_size_mb=cfg.max_total_size_mb,
        max_file_size_mb=cfg.max_file_size_mb,
        max_files=cfg.max_files,
        exclude=cfg.exclude,
    )
    return manager if manager.enabled() else None
