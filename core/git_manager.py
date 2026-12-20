"""
Per-Mod Git Backup & Version Control Engine (`core/git_manager.py`).

Treats every Steam Workshop Mod ID (`<WORKSHOP_MOD_ID>`) as an isolated Git repository
inside `./mod_git_vault/<WORKSHOP_MOD_ID>/`:
  - Initializes repo with local `user.name` / `user.email`, `.gitignore`, and `.gitattributes`
    (`.pack` treated as non-delta binary; `manifest.json` stored as diffable UTF-8 text).
  - Imports untouched Workshop `.pack` with baseline commit:
      `chore(baseline): import original workshop pack [hash:<sha256>]`
  - Tracks upstream Workshop updates on a dedicated `workshop-upstream` branch before
    merging cleanly onto `main` when an author pushes a Workshop update.
  - Commits post-migration `.pack` + updated `manifest.json` on `main`:
      `feat(migrate): update pack to TTW3 target schema [<YYYY-MM-DD>]`
    and creates lightweight Git tag `v<YYYYMMDD-HHMMSS>`.
  - Provides one-click `rollback_mod(mod_id, commit_or_tag)` restoring clean `.pack` to
    the TTW3 `data` folder.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from core.pack_parser import (
    PackInspectionResult,
    compute_file_sha256,
    deploy_pack_to_game_data,
    parse_pack_file,
)

logger = logging.getLogger(__name__)

GIT_USER_NAME = "TTW3 Mod Updater"
GIT_USER_EMAIL = "mod-updater@ttw3.local"
MAIN_BRANCH = "main"
UPSTREAM_BRANCH = "workshop-upstream"
MANIFEST_FILENAME = "manifest.json"
UPSTREAM_STATE_FILENAME = ".upstream_hashes.json"

DEFAULT_GITIGNORE = """# TTW3 Mod Updater temporary files
*.tmp
*.bak
.pfh5_tmp_*
.deploy_tmp_*
_rpfm_work/
__pycache__/
"""

DEFAULT_GITATTRIBUTES = """# Store .pack archives without delta compression for fast binary commits
*.pack binary -delta -merge
# Keep manifest and metadata cleanly diffable in Git
*.json text eol=lf
"""


class GitVaultError(RuntimeError):
    """Raised when an underlying Git operation fails inside a per-mod vault repository."""


@dataclass
class CommitEntry:
    """Lightweight representation of a Git commit in a mod's vault history."""

    commit_hash: str
    short_hash: str
    timestamp_iso: str
    subject: str
    tags: List[str] = field(default_factory=list)


@dataclass
class ModGitStatus:
    """Live Git repository state for a single `<WORKSHOP_MOD_ID>`."""

    mod_id: str
    repo_dir: Path
    initialized: bool = False
    current_commit: str = ""
    short_commit: str = "—"
    current_branch: str = ""
    total_commits: int = 0
    baseline_commit: str = ""
    latest_tag: str = ""
    tags: List[str] = field(default_factory=list)
    upstream_changed: bool = False


def _force_remove_tree(path: Path) -> None:
    """Recursively delete a directory tree on Windows, clearing read-only Git object flags."""
    if not path.exists():
        return

    def _handle_readonly(func, target_path, _exc_info) -> None:  # type: ignore[no-untyped-def]
        os.chmod(target_path, 0o700)
        func(target_path)

    shutil.rmtree(path, onerror=_handle_readonly)


class ModGitManager:
    """Manages isolated per-mod Git repositories inside `vault_root/<WORKSHOP_MOD_ID>/`."""

    def __init__(self, vault_root: Path | str = "./mod_git_vault") -> None:
        self.vault_root = Path(vault_root).resolve()
        self.vault_root.mkdir(parents=True, exist_ok=True)
        self._verify_git_available()

    @staticmethod
    def _verify_git_available() -> None:
        try:
            subprocess.run(
                ["git", "--version"],
                check=True,
                capture_output=True,
                text=True,
                creationflags=_win_no_window_flag(),
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise GitVaultError(
                "Git executable not found in PATH. Please install Git (https://git-scm.com/)."
            ) from exc

    def mod_repo_dir(self, mod_id: str) -> Path:
        safe_id = str(mod_id).strip()
        if not safe_id or "/" in safe_id or "\\" in safe_id or safe_id in {".", ".."}:
            raise ValueError(f"Invalid Workshop Mod ID: {mod_id!r}")
        return self.vault_root / safe_id

    def _run_git(
        self,
        repo_dir: Path,
        args: List[str],
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        cmd = ["git", *args]
        result = subprocess.run(
            cmd,
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_win_no_window_flag(),
        )
        if check and result.returncode != 0:
            stderr = (result.stderr or result.stdout or "").strip()
            raise GitVaultError(f"Git command `{' '.join(cmd)}` failed in {repo_dir}: {stderr}")
        return result

    def is_initialized(self, mod_id: str) -> bool:
        repo_dir = self.mod_repo_dir(mod_id)
        return (repo_dir / ".git").is_dir()

    def _read_packed_refs(self, git_dir: Path) -> Tuple[Dict[str, str], List[Tuple[str, str]]]:
        """Parse `.git/packed-refs` into `(ref_map, tags)` when present."""
        packed = git_dir / "packed-refs"
        ref_map: Dict[str, str] = {}
        tags: List[Tuple[str, str]] = []
        if not packed.is_file():
            return ref_map, tags
        try:
            for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
                s = line.strip()
                if not s or s.startswith("#") or s.startswith("^"):
                    continue
                parts = s.split(" ", 1)
                if len(parts) != 2:
                    continue
                sha, ref_name = parts
                if len(sha) == 40:
                    ref_map[ref_name] = sha
                    if ref_name.startswith("refs/tags/"):
                        tags.append((ref_name[len("refs/tags/") :], sha))
        except OSError:
            pass
        return ref_map, tags

    def _get_status_fast(self, repo_dir: Path, mod_id: str) -> Optional[ModGitStatus]:
        """
        Read current Git status directly from `.git/` files without spawning `git.exe`.
        Returns `None` if the repository layout is unusual and should fall back to subprocess `git`.
        """
        git_dir = repo_dir / ".git"
        head_file = git_dir / "HEAD"
        if not head_file.is_file():
            return None

        try:
            head_raw = head_file.read_text(encoding="utf-8", errors="replace").strip()
            if not head_raw:
                return None

            packed_map: Dict[str, str] = {}
            packed_tags: List[Tuple[str, str]] = []
            packed_loaded = False

            if head_raw.startswith("ref: "):
                ref_name = head_raw[5:].strip()
                branch = (
                    ref_name[len("refs/heads/") :]
                    if ref_name.startswith("refs/heads/")
                    else ref_name
                )
                ref_file = git_dir / Path(*ref_name.split("/"))
                if ref_file.is_file():
                    full_hash = ref_file.read_text(encoding="utf-8", errors="replace").strip()
                else:
                    packed_map, packed_tags = self._read_packed_refs(git_dir)
                    packed_loaded = True
                    full_hash = packed_map.get(ref_name, "")
                if len(full_hash) != 40:
                    return None
            else:
                if len(head_raw) != 40:
                    return None
                full_hash = head_raw
                branch = "HEAD"

            # Collect tags sorted by mtime descending (matches `--sort=-creatordate` for lightweight tags)
            tag_items: List[Tuple[float, str]] = []
            seen_tags: set[str] = set()
            tags_dir = git_dir / "refs" / "tags"
            if tags_dir.is_dir():
                for tag_path in tags_dir.rglob("*"):
                    if tag_path.is_file():
                        rel_name = tag_path.relative_to(tags_dir).as_posix()
                        try:
                            mtime = tag_path.stat().st_mtime
                        except OSError:
                            mtime = 0.0
                        tag_items.append((mtime, rel_name))
                        seen_tags.add(rel_name)

            if not packed_loaded and (git_dir / "packed-refs").is_file():
                _pm, packed_tags = self._read_packed_refs(git_dir)
                packed_loaded = True
            for tag_name, _sha in packed_tags:
                if tag_name not in seen_tags:
                    tag_items.append((0.0, tag_name))
                    seen_tags.add(tag_name)

            tag_items.sort(key=lambda item: (item[0], item[1]), reverse=True)
            tags = [name for _m, name in tag_items]

            # Count commits and find root baseline from reflogs (fallback to subprocess if missing)
            log_head = git_dir / "logs" / "HEAD"
            if not log_head.is_file():
                return None

            seen_commits: set[str] = set()
            baseline = ""
            # Scan HEAD log + all branch logs so `--all` count matches `git rev-list --count --all`
            log_files: List[Path] = [log_head]
            heads_log_dir = git_dir / "logs" / "refs" / "heads"
            if heads_log_dir.is_dir():
                for lf in heads_log_dir.rglob("*"):
                    if lf.is_file():
                        log_files.append(lf)

            for lf in log_files:
                for line in lf.read_text(encoding="utf-8", errors="replace").splitlines():
                    parts = line.split(" ", 2)
                    if len(parts) < 2:
                        continue
                    old_sha, new_sha = parts[0], parts[1]
                    if len(new_sha) == 40 and not new_sha.startswith("0000000000"):
                        seen_commits.add(new_sha)
                        if old_sha == "0" * 40 and not baseline:
                            baseline = new_sha

            if not seen_commits:
                return None
            # For detached HEAD after rollback, make sure current HEAD is included
            seen_commits.add(full_hash)

            return ModGitStatus(
                mod_id=mod_id,
                repo_dir=repo_dir,
                initialized=True,
                current_commit=full_hash,
                short_commit=full_hash[:7],
                current_branch=branch,
                total_commits=len(seen_commits),
                baseline_commit=baseline or full_hash,
                latest_tag=tags[0] if tags else "",
                tags=tags,
            )
        except Exception:  # noqa: BLE001
            return None

    def get_status(self, mod_id: str) -> ModGitStatus:
        """Inspect current commit hash, commit count, branch, and tags for `mod_id`."""
        repo_dir = self.mod_repo_dir(mod_id)
        if not (repo_dir / ".git").is_dir():
            return ModGitStatus(mod_id=mod_id, repo_dir=repo_dir, initialized=False)

        fast = self._get_status_fast(repo_dir, mod_id)
        if fast is not None:
            return fast

        head_res = self._run_git(repo_dir, ["rev-parse", "HEAD"], check=False)
        if head_res.returncode != 0:
            return ModGitStatus(mod_id=mod_id, repo_dir=repo_dir, initialized=True)

        full_hash = head_res.stdout.strip()
        short_hash = full_hash[:7]

        branch_res = self._run_git(repo_dir, ["rev-parse", "--abbrev-ref", "HEAD"], check=False)
        branch = branch_res.stdout.strip() if branch_res.returncode == 0 else "HEAD"

        count_res = self._run_git(repo_dir, ["rev-list", "--count", "--all"], check=False)
        if count_res.returncode != 0:
            count_res = self._run_git(repo_dir, ["rev-list", "--count", "HEAD"], check=False)
        total_commits = int(count_res.stdout.strip() or "0") if count_res.returncode == 0 else 0

        root_res = self._run_git(repo_dir, ["rev-list", "--max-parents=0", "HEAD"], check=False)
        baseline = (
            root_res.stdout.strip().splitlines()[0]
            if root_res.returncode == 0 and root_res.stdout.strip()
            else full_hash
        )

        tags_res = self._run_git(
            repo_dir, ["tag", "--list", "--sort=-creatordate"], check=False
        )
        tags = (
            [t.strip() for t in tags_res.stdout.splitlines() if t.strip()]
            if tags_res.returncode == 0
            else []
        )

        return ModGitStatus(
            mod_id=mod_id,
            repo_dir=repo_dir,
            initialized=True,
            current_commit=full_hash,
            short_commit=short_hash,
            current_branch=branch,
            total_commits=total_commits,
            baseline_commit=baseline,
            latest_tag=tags[0] if tags else "",
            tags=tags,
        )

    def list_commits(self, mod_id: str, limit: int = 30) -> List[CommitEntry]:
        """Return recent commit history (with attached tags) for rollback selection in GUI/CLI."""
        repo_dir = self.mod_repo_dir(mod_id)
        if not (repo_dir / ".git").is_dir():
            return []

        res = self._run_git(
            repo_dir,
            [
                "log",
                "--all",
                f"-n{limit}",
                "--date=iso-strict",
                "--pretty=format:%H%x09%h%x09%ad%x09%D%x09%s",
            ],
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return []

        entries: List[CommitEntry] = []
        for line in res.stdout.splitlines():
            parts = line.split("\t", 4)
            if len(parts) < 5:
                continue
            full_h, short_h, date_iso, refs_raw, subject = parts
            commit_tags: List[str] = []
            for token in refs_raw.split(","):
                tok = token.strip()
                if tok.startswith("tag: "):
                    commit_tags.append(tok[len("tag: ") :].strip())
            entries.append(
                CommitEntry(
                    commit_hash=full_h,
                    short_hash=short_h,
                    timestamp_iso=date_iso,
                    subject=subject,
                    tags=commit_tags,
                )
            )
        return entries

    def _write_manifest(self, repo_dir: Path, mod_id: str) -> Dict[str, object]:
        """
        Inspect all `.pack` files currently in `repo_dir` and write a deterministic,
        Git-diffable `manifest.json` detailing headers, internal DB tables, schema versions,
        and SHA-256 hashes.
        """
        pack_files = sorted(
            p for p in repo_dir.glob("*.pack") if not p.name.startswith(".pfh5_tmp_")
        )
        packs_manifest: List[Dict[str, object]] = []
        for p_file in pack_files:
            inspected = parse_pack_file(
                p_file,
                workshop_mod_id=mod_id,
                compute_pack_hash=True,
                inspect_db_headers=True,
            )
            packs_manifest.append(inspected.to_manifest_dict())

        manifest_doc: Dict[str, object] = {
            "schema_manifest_version": 1,
            "workshop_mod_id": mod_id,
            "packs": packs_manifest,
        }
        manifest_path = repo_dir / MANIFEST_FILENAME
        manifest_path.write_text(
            json.dumps(manifest_doc, indent=2, sort_keys=False) + "\n",
            encoding="utf-8",
        )
        return manifest_doc

    def _read_upstream_hashes(self, repo_dir: Path) -> Dict[str, str]:
        state_file = repo_dir / UPSTREAM_STATE_FILENAME
        if not state_file.is_file():
            return {}
        try:
            data = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
        except Exception:  # noqa: BLE001
            pass
        return {}

    def _write_upstream_hashes(self, repo_dir: Path, hashes: Dict[str, str]) -> None:
        state_file = repo_dir / UPSTREAM_STATE_FILENAME
        state_file.write_text(
            json.dumps(hashes, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def ensure_baseline_or_sync_upstream(
        self,
        mod_id: str,
        workshop_pack_paths: List[Path] | Path,
        recreate_tree: bool = True,
    ) -> Tuple[Path, ModGitStatus, bool]:
        """
        Initialize or cleanly recreate the per-mod Git repository for a batch update run.

        Compact Usable-History Policy (`recreate_tree=True`, default for Batch Update):
          - Checks whether the Steam Workshop `.pack` hash changed since the previous run.
          - Rebuilds the mod's `.git` repository cleanly from scratch (reclaiming all obsolete
            binary `.pack` blobs immediately and clearing any stale `.git/*.lock` files) with:
              * Commit 1 (`baseline` on `main` & `workshop-upstream`):
                `chore(baseline): import original workshop pack [hash:<sha256>]`
          - Subsequent `commit_migrated_mod()` adds Commit 2 (`feat(migrate)` + tag), keeping
            every mod's vault strictly at **2 usable commits** (`baseline` -> `updated`).
          - Resolving a `Manual Review` later appends **Commit 3** on top of Commit 2 without
            calling `ensure_baseline_or_sync_upstream()`, preserving the 3rd commit until the
            next Batch Update recreates the clean 2-commit tree.

        Returns `(repo_dir, git_status, upstream_was_updated)`.
        """
        packs = (
            [Path(workshop_pack_paths)]
            if isinstance(workshop_pack_paths, (str, Path))
            else [Path(p) for p in workshop_pack_paths]
        )
        if not packs:
            raise ValueError(f"No Workshop .pack paths supplied for mod {mod_id}")

        repo_dir = self.mod_repo_dir(mod_id)
        repo_dir.mkdir(parents=True, exist_ok=True)

        incoming_hashes: Dict[str, str] = {
            p.name: compute_file_sha256(p) for p in sorted(packs, key=lambda item: item.name)
        }
        primary_hash = next(iter(incoming_hashes.values()))

        had_existing_repo = (repo_dir / ".git").is_dir()
        upstream_was_updated = False
        if had_existing_repo:
            self._clear_stale_git_locks(repo_dir)
            recorded_hashes = self._read_upstream_hashes_from_branch(
                repo_dir
            ) or self._read_upstream_hashes(repo_dir)
            if recorded_hashes and recorded_hashes != incoming_hashes:
                upstream_was_updated = True

        if not had_existing_repo or recreate_tree:
            # Recreate a pristine Git repository so no obsolete commits or multi-GB blobs accumulate
            if had_existing_repo:
                _force_remove_tree(repo_dir / ".git")
                # Remove any stale pack files from previous layouts that are no longer in Workshop
                incoming_names = {p.name for p in packs}
                for old_pack in repo_dir.glob("*.pack"):
                    if old_pack.name not in incoming_names:
                        old_pack.unlink(missing_ok=True)

            init_res = self._run_git(repo_dir, ["init", "-b", MAIN_BRANCH], check=False)
            if init_res.returncode != 0:
                self._run_git(repo_dir, ["init"])
                self._run_git(
                    repo_dir, ["symbolic-ref", "HEAD", f"refs/heads/{MAIN_BRANCH}"]
                )

            self._write_local_git_config(repo_dir)

            (repo_dir / ".gitignore").write_text(DEFAULT_GITIGNORE, encoding="utf-8")
            (repo_dir / ".gitattributes").write_text(DEFAULT_GITATTRIBUTES, encoding="utf-8")

            for src_pack in packs:
                shutil.copy2(src_pack, repo_dir / src_pack.name)

            self._write_upstream_hashes(repo_dir, incoming_hashes)
            self._write_manifest(repo_dir, mod_id)

            self._run_git(repo_dir, ["add", "-A"])
            commit_msg = f"chore(baseline): import original workshop pack [hash:{primary_hash}]"
            self._run_git(repo_dir, ["commit", "-m", commit_msg])
            self._run_git(repo_dir, ["branch", "-f", UPSTREAM_BRANCH, MAIN_BRANCH])

            status = self.get_status(mod_id)
            status.upstream_changed = upstream_was_updated
            return repo_dir, status, upstream_was_updated

        # Non-recreating fallback path (if caller explicitly passes recreate_tree=False)
        self._ensure_branch_checked_out(repo_dir, MAIN_BRANCH)
        for src_pack in packs:
            shutil.copy2(src_pack, repo_dir / src_pack.name)
        status = self.get_status(mod_id)
        status.upstream_changed = upstream_was_updated
        return repo_dir, status, upstream_was_updated

    def _write_local_git_config(self, repo_dir: Path) -> None:
        """
        Write per-repo Git config directly to `.git/config`, avoiding 5 sequential
        `git config` subprocess spawns per repository.
        """
        cfg_path = repo_dir / ".git" / "config"
        if not cfg_path.is_file():
            self._run_git(repo_dir, ["config", "user.name", GIT_USER_NAME])
            self._run_git(repo_dir, ["config", "user.email", GIT_USER_EMAIL])
            self._run_git(repo_dir, ["config", "core.autocrlf", "false"])
            self._run_git(repo_dir, ["config", "core.compression", "0"])
            self._run_git(repo_dir, ["config", "gc.auto", "0"])
            return

        existing = cfg_path.read_text(encoding="utf-8", errors="replace")
        # Append deterministic overrides (Git uses last-value-wins for duplicate keys)
        patch = (
            "\n[core]\n"
            "\tautocrlf = false\n"
            "\tcompression = 0\n"
            "[gc]\n"
            "\tauto = 0\n"
            "[user]\n"
            f"\tname = {GIT_USER_NAME}\n"
            f"\temail = {GIT_USER_EMAIL}\n"
        )
        cfg_path.write_text(existing.rstrip() + "\n" + patch, encoding="utf-8")

    def _read_upstream_hashes_from_branch(self, repo_dir: Path) -> Dict[str, str]:
        res = self._run_git(
            repo_dir,
            ["show", f"{UPSTREAM_BRANCH}:{UPSTREAM_STATE_FILENAME}"],
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return {}
        try:
            data = json.loads(res.stdout)
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
        except Exception:  # noqa: BLE001
            pass
        return {}

    def _clear_stale_git_locks(self, repo_dir: Path) -> List[Path]:
        """
        Remove orphaned `.git/*.lock` files (such as a 0-byte `index.lock` left behind by an
        earlier interrupted or OOM'd Git process). Only deletes lock files that are unlocked
        by the OS (no active `git.exe` holding an open handle).
        """
        git_dir = repo_dir / ".git"
        if not git_dir.is_dir():
            return []

        removed: List[Path] = []
        candidates = list(git_dir.glob("*.lock")) + list((git_dir / "refs").rglob("*.lock"))
        for lock_file in candidates:
            if not lock_file.is_file():
                continue
            try:
                lock_file.unlink()
                removed.append(lock_file)
                logger.warning("Removed stale Git lock file: %s", lock_file)
            except OSError as exc:
                logger.warning("Could not remove active Git lock %s: %s", lock_file, exc)
        return removed

    def _ensure_branch_checked_out(self, repo_dir: Path, branch_name: str) -> None:
        """Clean any leftover working tree edits and ensure `branch_name` is active."""
        self._clear_stale_git_locks(repo_dir)
        cur_ref = self._run_git(repo_dir, ["symbolic-ref", "-q", "HEAD"], check=False)
        already_on_branch = cur_ref.returncode == 0 and cur_ref.stdout.strip() == f"refs/heads/{branch_name}"
        if already_on_branch:
            # Fast path: already on target branch — avoid rewriting multi-GB .pack files on disk
            self._run_git(repo_dir, ["clean", "-fd"], check=False)
            return

        self._run_git(repo_dir, ["reset", "--hard"], check=False)
        self._run_git(repo_dir, ["clean", "-fd"], check=False)
        branch_exists = (
            self._run_git(
                repo_dir, ["show-ref", "--verify", f"refs/heads/{branch_name}"], check=False
            ).returncode
            == 0
        )
        if branch_exists:
            self._run_git(repo_dir, ["checkout", "-f", branch_name])
        else:
            self._run_git(repo_dir, ["checkout", "-B", branch_name])

    def commit_migrated_mod(
        self,
        mod_id: str,
        now: Optional[dt.datetime] = None,
    ) -> Tuple[ModGitStatus, str, bool]:
        """
        Regenerate diffable `manifest.json`, commit migrated `.pack` + manifest to `main`:
          `feat(migrate): update pack to TTW3 target schema [<YYYY-MM-DD>]`
        and create lightweight Git tag `v<YYYYMMDD-HHMMSS>`.

        Returns `(updated_git_status, created_tag_or_latest, committed_new_changes)`.
        """
        repo_dir = self.mod_repo_dir(mod_id)
        if not (repo_dir / ".git").is_dir():
            raise GitVaultError(f"Vault repository not initialized for mod {mod_id}")

        ts = now or dt.datetime.now()
        date_str = ts.strftime("%Y-%m-%d")
        base_tag = f"v{ts.strftime('%Y%m%d-%H%M%S')}"

        self._write_manifest(repo_dir, mod_id)
        self._run_git(repo_dir, ["add", "-A"])

        porcelain = self._run_git(repo_dir, ["status", "--porcelain"]).stdout.strip()
        if not porcelain:
            status = self.get_status(mod_id)
            return status, status.latest_tag, False

        commit_msg = f"feat(migrate): update pack to TTW3 target schema [{date_str}]"
        self._run_git(repo_dir, ["commit", "-m", commit_msg])

        tag_name = self._create_unique_tag(repo_dir, base_tag)
        status = self.get_status(mod_id)
        return status, tag_name, True

    def _create_unique_tag(self, repo_dir: Path, base_tag: str) -> str:
        existing_res = self._run_git(repo_dir, ["tag", "--list"], check=False)
        existing = {
            line.strip() for line in existing_res.stdout.splitlines() if line.strip()
        }
        candidate = base_tag
        suffix = 1
        while candidate in existing:
            candidate = f"{base_tag}-{suffix}"
            suffix += 1
        self._run_git(repo_dir, ["tag", candidate])
        return candidate

    def get_manifest_diff(self, mod_id: str) -> str:
        """
        Return the plain-text Git diff of `manifest.json` between the previous/baseline
        commit and `HEAD` for display in the GUI's Migration Changes Summary screen.
        """
        repo_dir = self.mod_repo_dir(mod_id)
        if not (repo_dir / ".git").is_dir():
            return ""
        for rev_range in ("HEAD~1..HEAD",):
            res = self._run_git(
                repo_dir, ["diff", rev_range, "--", MANIFEST_FILENAME], check=False
            )
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip()
        status = self.get_status(mod_id)
        if status.baseline_commit and status.baseline_commit != status.current_commit:
            res = self._run_git(
                repo_dir,
                ["diff", status.baseline_commit, "HEAD", "--", MANIFEST_FILENAME],
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip()
        return "No manifest.json diff recorded between baseline and current HEAD."

    def rollback_mod(
        self,
        mod_id: str,
        commit_or_tag: Optional[str] = None,
        game_data_dir: Optional[Path | str] = None,
        workshop_dir: Optional[Path | str] = None,
    ) -> Tuple[ModGitStatus, List[Path]]:
        """
        One-Click Rollback:
          Checks out the requested commit/tag (supports `"baseline"`, `"previous"`, `<tag>`,
          or `<commit_sha>`; defaults to `"baseline"` if unspecified or only 1-2 commits exist,
          or `"HEAD~1"` when requested) and restores the clean `.pack`(s) to the TTW3 `data` folder
          as `@updated_<original_name>.pack`.

        Returns `(updated_git_status, list_of_deployed_pack_paths)`.
        """
        repo_dir = self.mod_repo_dir(mod_id)
        if not (repo_dir / ".git").is_dir():
            raise GitVaultError(f"No Git vault repository found for mod {mod_id}")

        current_status = self.get_status(mod_id)
        target_spec = (commit_or_tag or "baseline").strip()

        if target_spec.lower() == "baseline":
            resolved_ref = current_status.baseline_commit or "HEAD"
        elif target_spec.lower() in {"previous", "prev"}:
            prev_check = self._run_git(repo_dir, ["rev-parse", "--verify", "HEAD~1"], check=False)
            resolved_ref = (
                prev_check.stdout.strip()
                if prev_check.returncode == 0
                else (current_status.baseline_commit or "HEAD")
            )
        else:
            verify = self._run_git(
                repo_dir, ["rev-parse", "--verify", f"{target_spec}^{{commit}}"], check=False
            )
            if verify.returncode != 0:
                raise GitVaultError(
                    f"Unknown commit or tag {target_spec!r} in mod {mod_id} repository"
                )
            resolved_ref = verify.stdout.strip()

        # Discard any uncommitted temp edits and move `main` cleanly to the restored commit
        # (or detach if checking out an ancestor? Moving `main` with `checkout -f <ref>` detaches
        # HEAD so the full branch history on `main` stays 100% intact and visible in `git log --all`!)
        self._clear_stale_git_locks(repo_dir)
        self._run_git(repo_dir, ["reset", "--hard"], check=False)
        self._run_git(repo_dir, ["clean", "-fd"], check=False)
        self._run_git(repo_dir, ["checkout", "-f", resolved_ref])

        deployed_paths: List[Path] = []
        if game_data_dir is not None:
            for pack_file in sorted(repo_dir.glob("*.pack")):
                if pack_file.name.startswith(".pfh5_tmp_"):
                    continue
                deployed = deploy_pack_to_game_data(
                    vault_pack_path=pack_file,
                    game_data_dir=game_data_dir,
                    workshop_dir=workshop_dir,
                )
                deployed_paths.append(deployed)

        return self.get_status(mod_id), deployed_paths


def _win_no_window_flag() -> int:
    """Suppress transient console window flashes when running Git from the GUI on Windows."""
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
