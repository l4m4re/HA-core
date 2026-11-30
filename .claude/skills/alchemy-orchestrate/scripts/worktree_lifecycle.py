#!/usr/bin/env python3
"""Track Alchemy-owned Git worktrees and remove only integrated, clean ones."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


RUN_SCHEMA = "alchemy-worktree-run/1"
WORKTREE_SCHEMA = "alchemy-worktree/1"
PACKAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
THREAD_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,128}$")


class LifecycleError(Exception):
    """A fail-closed lifecycle input or Git-state error."""


def _git(root: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and result.returncode:
        detail = result.stderr.strip().splitlines()
        message = detail[-1] if detail else "Git command failed"
        raise LifecycleError(message)
    return result


def _repo_root(value: str) -> Path:
    candidate = Path(value).resolve()
    result = _git(candidate, ["rev-parse", "--show-toplevel"])
    return Path(result.stdout.strip()).resolve()


def _common_dir(root: Path) -> Path:
    value = _git(root, ["rev-parse", "--git-common-dir"]).stdout.strip()
    common = Path(value)
    if not common.is_absolute():
        common = root / common
    return common.resolve()


def _codex_thread_identity(git_dir: Path) -> dict[str, int | str] | None:
    metadata_path = git_dir / "codex-thread.json"
    if not metadata_path.exists() and not metadata_path.is_symlink():
        return None
    if not metadata_path.is_file():
        raise LifecycleError("Codex worktree ownership metadata is not a regular file")
    try:
        metadata_target = metadata_path.resolve(strict=True)
        metadata = json.loads(metadata_target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise LifecycleError("Codex worktree ownership metadata is unreadable") from exc
    if not isinstance(metadata, dict):
        raise LifecycleError("Codex worktree ownership metadata is invalid")
    owner = metadata.get("ownerThreadId")
    if metadata.get("version") != 1 or not isinstance(owner, str) or not owner.strip():
        raise LifecycleError("Codex worktree ownership metadata is invalid")
    target_stat = metadata_target.stat()
    path_stat = metadata_path.lstat()
    return {
        "codex_thread_id": owner,
        "codex_metadata_target": str(metadata_target),
        "codex_metadata_device": target_stat.st_dev,
        "codex_metadata_inode": target_stat.st_ino,
        "codex_metadata_ctime_ns": target_stat.st_ctime_ns,
        "codex_metadata_link_device": path_stat.st_dev,
        "codex_metadata_link_inode": path_stat.st_ino,
        "codex_metadata_link_ctime_ns": path_stat.st_ctime_ns,
    }


def _worktree_identity(root: Path) -> dict[str, int | str]:
    value = _git(root, ["rev-parse", "--git-dir"]).stdout.strip()
    git_dir = Path(value)
    if not git_dir.is_absolute():
        git_dir = root / git_dir
    git_dir = git_dir.resolve(strict=True)
    pointer_path = git_dir / "gitdir"
    if pointer_path.is_symlink() or not pointer_path.is_file():
        raise LifecycleError("linked worktree has no safe Git identity pointer")
    try:
        pointer = pointer_path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as exc:
        raise LifecycleError("cannot read linked worktree identity pointer") from exc
    linked_git_file = Path(pointer)
    if not linked_git_file.is_absolute():
        linked_git_file = git_dir / linked_git_file
    linked_git_file = linked_git_file.resolve(strict=True)
    expected_git_file = (root / ".git").resolve(strict=True)
    if linked_git_file != expected_git_file:
        raise LifecycleError("Git identity pointer does not match the registered worktree path")
    stat = pointer_path.stat()
    identity: dict[str, int | str] = {
        "common_dir": str(_common_dir(root)),
        "git_dir": str(git_dir),
        "gitdir_file": pointer,
        "gitdir_file_device": stat.st_dev,
        "gitdir_file_inode": stat.st_ino,
        "gitdir_file_ctime_ns": stat.st_ctime_ns,
    }
    codex_identity = _codex_thread_identity(git_dir)
    if codex_identity is not None:
        identity.update(codex_identity)
    return identity


def _run_dir(root: Path, value: str) -> Path:
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = root / candidate
    if candidate.is_symlink():
        raise LifecycleError("run directory cannot be a symbolic link")
    candidate = candidate.resolve()
    if candidate == root or not candidate.is_relative_to(root):
        raise LifecycleError("run directory must resolve inside the repository")
    return candidate


def _ensure_ignored(root: Path, run_dir: Path) -> None:
    probe = (run_dir / "worktrees" / ".alchemy-worktree-state-probe").relative_to(root)
    result = _git(root, ["check-ignore", "--quiet", "--no-index", "--", str(probe)], check=False)
    if result.returncode != 0:
        raise LifecycleError("run directory is not Git-ignored; initialize the Alchemy state directory first")


def _worktree_entries(root: Path) -> list[dict[str, str | None]]:
    result = subprocess.run(
        ["git", "-C", str(root), "worktree", "list", "--porcelain", "-z"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode:
        detail = os.fsdecode(result.stderr).strip().splitlines()
        raise LifecycleError(detail[-1] if detail else "git worktree list failed")

    entries: list[dict[str, str | None]] = []
    current: dict[str, str | None] = {}
    for raw in result.stdout.split(b"\0"):
        if not raw:
            if current:
                if not current.get("path"):
                    raise LifecycleError("Git returned a worktree record without a path")
                entries.append(current)
                current = {}
            continue
        key, separator, value = raw.partition(b" ")
        if not separator:
            continue
        name = os.fsdecode(key)
        decoded = os.fsdecode(value)
        if name == "worktree":
            current["path"] = str(Path(decoded).resolve())
        elif name in {"branch", "HEAD"}:
            current["branch" if name == "branch" else "head"] = decoded
    if current:
        if not current.get("path"):
            raise LifecycleError("Git returned a worktree record without a path")
        entries.append(current)
    return entries


def _timestamp() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _read_json(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise LifecycleError(f"state file is missing or unsafe: {path.name}")
    if path.stat().st_size > 1_000_000:
        raise LifecycleError(f"state file is too large: {path.name}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise LifecycleError(f"cannot read valid JSON state from {path.name}") from exc
    if not isinstance(value, dict):
        raise LifecycleError(f"state file must contain an object: {path.name}")
    return value


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise LifecycleError(f"refusing symbolic-link state file: {path.name}")
    payload = json.dumps(value, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    temp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as temp:
            temp_name = temp.name
            temp.write(payload)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp_name, path)
    except OSError as exc:
        raise LifecycleError(f"cannot update state file {path.name}") from exc
    finally:
        if temp_name and os.path.exists(temp_name):
            try:
                os.unlink(temp_name)
            except OSError:
                pass


def _run_state_path(run_dir: Path) -> Path:
    return run_dir / "worktrees.json"


def _load_run(root: Path, run_dir: Path) -> dict[str, Any]:
    _ensure_ignored(root, run_dir)
    state = _read_json(_run_state_path(run_dir))
    if state.get("schema") != RUN_SCHEMA:
        raise LifecycleError("unsupported or missing Alchemy worktree run schema")
    if state.get("run_id") != run_dir.name:
        raise LifecycleError("run directory does not match its recorded run ID")
    if state.get("repository") != str(_common_dir(root)):
        raise LifecycleError("run state belongs to a different Git repository")
    if not isinstance(state.get("baseline_paths"), list) or not all(
        isinstance(path, str) for path in state["baseline_paths"]
    ):
        raise LifecycleError("run state has invalid baseline worktree paths")
    return state


def _record_dir(run_dir: Path) -> Path:
    return run_dir / "worktrees"


def _record_path(run_dir: Path, package: str, attempt: int) -> Path:
    if not PACKAGE_RE.fullmatch(package):
        raise LifecycleError("package ID must contain only letters, digits, dot, underscore, or hyphen")
    if attempt < 1:
        raise LifecycleError("attempt must be a positive integer")
    return _record_dir(run_dir) / f"{package}-{attempt}.json"


def _load_records(run_dir: Path) -> list[dict[str, Any]]:
    directory = _record_dir(run_dir)
    if directory.is_symlink():
        raise LifecycleError("worktree state directory cannot be a symbolic link")
    if not directory.exists():
        return []
    records: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        record = _read_json(path)
        if record.get("schema") != WORKTREE_SCHEMA:
            raise LifecycleError(f"unsupported or missing worktree schema in {path.name}")
        if record.get("run_id") != run_dir.name:
            raise LifecycleError(f"worktree record belongs to another run: {path.name}")
        if (
            not isinstance(record.get("package"), str)
            or not PACKAGE_RE.fullmatch(record["package"])
            or not isinstance(record.get("attempt"), int)
            or isinstance(record.get("attempt"), bool)
            or record["attempt"] < 1
            or record.get("origin") not in {"runtime", "agent-git", "codex"}
            or not isinstance(record.get("path"), str)
            or record.get("state") not in {
            "registered", "retained", "cleanup_pending", "removed", "absent", "missing"
            }
        ):
            raise LifecycleError(f"invalid worktree record: {path.name}")
        identity = record.get("identity")
        if identity is not None and (
            not isinstance(identity, dict)
            or not isinstance(identity.get("common_dir"), str)
            or not isinstance(identity.get("git_dir"), str)
            or not isinstance(identity.get("gitdir_file"), str)
            or any(
                not isinstance(identity.get(key), int) or isinstance(identity.get(key), bool)
                for key in (
                    "gitdir_file_device", "gitdir_file_inode", "gitdir_file_ctime_ns",
                    "codex_metadata_device", "codex_metadata_inode", "codex_metadata_ctime_ns",
                    "codex_metadata_link_device", "codex_metadata_link_inode", "codex_metadata_link_ctime_ns",
                )
                if key in identity
            )
            or ("codex_thread_id" in identity and not isinstance(identity.get("codex_thread_id"), str))
            or ("codex_metadata_target" in identity and not isinstance(identity.get("codex_metadata_target"), str))
        ):
            raise LifecycleError(f"invalid worktree identity in {path.name}")
        records.append(record)
    return records


def begin(root: Path, run_dir: Path) -> dict[str, Any]:
    if not RUN_ID_RE.fullmatch(run_dir.name):
        raise LifecycleError("run ID must contain only letters, digits, dot, underscore, or hyphen")
    _ensure_ignored(root, run_dir)
    state_path = _run_state_path(run_dir)
    if state_path.exists():
        state = _load_run(root, run_dir)
        _load_records(run_dir)
        return {
            "state": "already_started",
            "run_id": state["run_id"],
            "baseline_count": len(state["baseline_paths"]),
        }

    entries = _worktree_entries(root)
    state = {
        "schema": RUN_SCHEMA,
        "run_id": run_dir.name,
        "repository": str(_common_dir(root)),
        "base_commit": _git(root, ["rev-parse", "HEAD"]).stdout.strip(),
        "started_at": _timestamp(),
        "baseline_paths": sorted({str(entry["path"]) for entry in entries if entry.get("path")}),
    }
    run_dir.mkdir(parents=True, exist_ok=True)
    _write_json(state_path, state)
    return {
        "state": "started",
        "run_id": state["run_id"],
        "baseline_count": len(state["baseline_paths"]),
    }


def _absolute_worktree_path(root: Path, value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = root / path
    return path.resolve()


def register(
    root: Path,
    run_dir: Path,
    package: str,
    attempt: int,
    value: str | None,
    origin: str,
    expected_head: str,
    thread_id: str | None = None,
) -> dict[str, Any]:
    run = _load_run(root, run_dir)
    record_path = _record_path(run_dir, package, attempt)
    if not COMMIT_RE.fullmatch(expected_head):
        raise LifecycleError("expected head must be a hexadecimal commit ID")
    expected = _full_commit(root, expected_head)
    if origin not in {"runtime", "agent-git", "codex"}:
        raise LifecycleError("origin must be runtime, agent-git, or codex")
    if thread_id is not None and not THREAD_ID_RE.fullmatch(thread_id):
        raise LifecycleError("Codex agent ID is invalid")
    if origin == "codex" and thread_id is None:
        return {
            "state": "uncertain",
            "package": package,
            "attempt": attempt,
            "reason": "Codex agent ID from the spawn result is required to verify worktree ownership; preserved",
        }
    if origin != "codex" and thread_id is not None:
        raise LifecycleError("--thread-id is only valid with --origin codex")

    baseline = set(run["baseline_paths"])
    existing = _load_records(run_dir)
    if value is None:
        if origin != "codex":
            return {
                "state": "uncertain",
                "package": package,
                "attempt": attempt,
                "reason": "worktree path was omitted and runtime ownership cannot be established; preserved",
            }
        current_head = _git(root, ["rev-parse", "HEAD"]).stdout.strip()
        if expected.lower() == current_head.lower():
            return {
                "state": "not_found",
                "package": package,
                "attempt": attempt,
                "reason": "accepted hand-off HEAD adds no commit over the integration baseline; no Codex worktree will be inferred",
            }
        entries = _worktree_entries(root)
        matches = [
            entry for entry in entries
            if entry.get("path") not in baseline
            and isinstance(entry.get("head"), str)
            and entry["head"].lower() == expected.lower()
        ]
        uncertain: list[str] = []
        candidates: list[dict[str, str | None]] = []
        for entry in matches:
            candidate_path = Path(str(entry["path"]))
            previous = next((record for record in existing if record["path"] == str(candidate_path)), None)
            if previous is not None and (previous["package"], previous["attempt"]) != (package, attempt):
                if previous["state"] in {"removed", "absent", "missing"}:
                    uncertain.append(f"{candidate_path}: path was used by a previous package attempt")
                continue
            try:
                if not candidate_path.exists():
                    raise LifecycleError("candidate path no longer exists")
                if _common_dir(candidate_path) != Path(run["repository"]).resolve():
                    raise LifecycleError("candidate belongs to a different Git repository")
                candidate_identity = _worktree_identity(candidate_path)
                if candidate_identity.get("codex_thread_id") != thread_id:
                    continue
                if _git(candidate_path, ["rev-parse", "HEAD"]).stdout.strip().lower() != expected.lower():
                    raise LifecycleError("candidate HEAD changed during registration")
            except (LifecycleError, OSError) as exc:
                uncertain.append(f"{candidate_path}: {exc}")
                continue
            candidates.append(entry)
        if uncertain:
            return {
                "state": "uncertain",
                "package": package,
                "attempt": attempt,
                "reason": "a matching worktree could not be verified; no worktree was registered",
                "candidates": uncertain,
            }
        if not candidates:
            return {
                "state": "not_found",
                "package": package,
                "attempt": attempt,
                "reason": "no new Codex worktree owned by the spawned agent matches the accepted hand-off HEAD; no cleanup will run",
            }
        if len(candidates) > 1:
            return {
                "state": "ambiguous",
                "package": package,
                "attempt": attempt,
                "reason": "multiple new worktrees match the accepted hand-off HEAD; none was registered",
                "candidates": [entry["path"] for entry in candidates],
            }
        value = str(candidates[0]["path"])

    requested_path = _absolute_worktree_path(root, value)
    if str(requested_path) in baseline:
        raise LifecycleError("refusing to register a worktree that existed before this run")

    for record in existing:
        if record["path"] == str(requested_path) and record_path.name != f"{record['package']}-{record['attempt']}.json":
            return {
                "state": "uncertain",
                "package": package,
                "attempt": attempt,
                "path": str(requested_path),
                "reason": "worktree path is already recorded to another package attempt; preserved",
            }

    if record_path.exists():
        previous = _read_json(record_path)
        if (
            previous.get("schema") != WORKTREE_SCHEMA
            or previous.get("package") != package
            or previous.get("attempt") != attempt
            or previous.get("origin") != origin
            or previous.get("path") != str(requested_path)
        ):
            raise LifecycleError("package attempt already has a different or finalized worktree record")
        if previous.get("state") in {"removed", "absent", "missing"}:
            return {
                "state": "uncertain",
                "package": package,
                "attempt": attempt,
                "path": str(requested_path),
                "reason": "package attempt already has a terminal worktree record; preserved",
            }
        previous_head = previous.get("head_commit")
        if not isinstance(previous_head, str) or previous_head.lower() != expected.lower():
            raise LifecycleError("package attempt is already bound to a different worktree HEAD")
        if requested_path.exists():
            entry = next(
                (item for item in _worktree_entries(root) if item.get("path") == str(requested_path)),
                None,
            )
            identity = previous.get("identity")
            try:
                verified = (
                    entry is not None
                    and isinstance(identity, dict)
                    and _worktree_identity(requested_path) == identity
                    and entry.get("branch") == previous.get("branch")
                    and _git(requested_path, ["rev-parse", "HEAD"]).stdout.strip() == previous_head
                )
            except (LifecycleError, OSError):
                verified = False
            if not verified:
                return {
                    "state": "uncertain",
                    "package": package,
                    "attempt": attempt,
                    "path": str(requested_path),
                    "reason": "existing package worktree identity or state changed; preserved",
                }
        return {"state": previous["state"], "package": package, "attempt": attempt, "path": str(requested_path)}

    if not requested_path.exists():
        record = {
            "schema": WORKTREE_SCHEMA,
            "run_id": run_dir.name,
            "package": package,
            "attempt": attempt,
            "origin": origin,
            "path": str(requested_path),
            "branch": None,
            "head_commit": expected,
            "state": "absent",
            "reason": "runtime removed the worktree before registration; no action taken",
            "updated_at": _timestamp(),
        }
        _write_json(record_path, record)
        return {"state": "absent", "package": package, "attempt": attempt}

    entries = _worktree_entries(root)
    entry = next((item for item in entries if item.get("path") == str(requested_path)), None)
    if entry is None:
        raise LifecycleError("path is not a registered Git worktree")
    worktree_root = requested_path
    if _common_dir(worktree_root) != Path(run["repository"]).resolve():
        raise LifecycleError("worktree belongs to a different Git repository")
    head = _git(worktree_root, ["rev-parse", "HEAD"]).stdout.strip()
    if head.lower() != expected.lower():
        raise LifecycleError("worktree HEAD does not match the package hand-off")

    identity = _worktree_identity(worktree_root)
    if origin == "codex" and identity.get("codex_thread_id") != thread_id:
        return {
            "state": "uncertain",
            "package": package,
            "attempt": attempt,
            "path": str(requested_path),
            "reason": "Codex worktree ownership metadata does not match the spawned agent; preserved",
        }

    record = {
        "schema": WORKTREE_SCHEMA,
        "run_id": run_dir.name,
        "package": package,
        "attempt": attempt,
        "origin": origin,
        "path": str(requested_path),
        "branch": entry.get("branch"),
        "head_commit": head,
        "identity": identity,
        "state": "registered",
        "reason": None,
        "updated_at": _timestamp(),
    }
    _write_json(record_path, record)
    return {"state": "registered", "package": package, "attempt": attempt, "path": str(requested_path)}


def _full_commit(root: Path, value: str) -> str:
    if not COMMIT_RE.fullmatch(value):
        raise LifecycleError("integrated head must be a hexadecimal commit ID")
    return _git(root, ["rev-parse", "--verify", f"{value}^{{commit}}"]).stdout.strip()


def complete(root: Path, run_dir: Path, package: str, attempt: int, integrated_head: str) -> dict[str, Any]:
    run = _load_run(root, run_dir)
    record_path = _record_path(run_dir, package, attempt)
    record = _read_json(record_path)
    if record.get("schema") != WORKTREE_SCHEMA or record.get("run_id") != run_dir.name:
        raise LifecycleError("worktree record schema or run ID is invalid")
    if record.get("package") != package or record.get("attempt") != attempt:
        raise LifecycleError("worktree record does not match the requested package attempt")
    if record.get("origin") not in {"runtime", "agent-git", "codex"} or not isinstance(record.get("path"), str):
        raise LifecycleError("worktree record has invalid ownership or path metadata")
    if record["path"] in set(run["baseline_paths"]):
        raise LifecycleError("refusing to complete a worktree that existed before this run")
    if record.get("state") not in {"registered", "retained", "cleanup_pending", "removed", "absent", "missing"}:
        raise LifecycleError("worktree record has an unknown lifecycle state")
    if record["state"] in {"removed", "absent", "missing"}:
        terminal_path = Path(record["path"])
        entry = next(
            (item for item in _worktree_entries(root) if item.get("path") == record["path"]),
            None,
        )
        if terminal_path.exists() or entry is not None:
            reason = "registered worktree is no longer available; current path was left untouched as unowned"
            return {
                "state": "retained",
                "package": package,
                "attempt": attempt,
                "path": record["path"],
                "reason": reason,
            }
        return {"state": record["state"], "package": package, "attempt": attempt, "path": record["path"]}

    integrated = _full_commit(root, integrated_head)
    if record["state"] == "cleanup_pending":
        pending_head = record.get("integrated_head")
        if not isinstance(pending_head, str) or _full_commit(root, pending_head) != integrated:
            raise LifecycleError("retry head does not match the interrupted cleanup record")

    path = Path(record["path"]).resolve()
    if str(path) != record["path"] or record["path"] in set(run["baseline_paths"]):
        reason = "registered worktree path now resolves elsewhere or belongs to the run baseline"
        record.update(state="retained", reason=reason, updated_at=_timestamp())
        _write_json(record_path, record)
        return {"state": "retained", "package": package, "attempt": attempt, "path": record["path"], "reason": reason}

    entries = _worktree_entries(root)
    entry = next((item for item in entries if item.get("path") == str(path)), None)
    if entry is None:
        if not path.exists() and record["state"] == "cleanup_pending":
            record.update(state="removed", reason=None, updated_at=_timestamp())
            _write_json(record_path, record)
            return {"state": "removed", "package": package, "attempt": attempt, "path": str(path), "recovered": True}
        record.update(
            state="missing",
            reason="Git no longer lists the registered worktree; no filesystem deletion attempted",
            updated_at=_timestamp(),
        )
        _write_json(record_path, record)
        return {"state": "missing", "package": package, "attempt": attempt, "path": str(path)}

    identity = record.get("identity")
    if not isinstance(identity, dict):
        reason = "worktree identity was not recorded; preserved for safety"
    else:
        try:
            current_head = _git(path, ["rev-parse", "HEAD"]).stdout.strip()
            current_identity = _worktree_identity(path)
            if current_identity != identity:
                reason = "worktree identity changed after registration"
            elif entry.get("branch") != record.get("branch"):
                reason = "worktree branch changed after registration"
            elif current_head != record["head_commit"]:
                reason = "worktree HEAD changed after registration"
            else:
                dirty = _git(path, [
                    "status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching",
                ]).stdout
                if dirty:
                    reason = "worktree has tracked, untracked, or ignored changes"
                else:
                    ancestry = _git(root, ["merge-base", "--is-ancestor", current_head, integrated], check=False)
                    if ancestry.returncode == 0:
                        reason = None
                    elif ancestry.returncode == 1:
                        reason = "worktree commit is not an ancestor of the integrated head"
                    else:
                        reason = "Git could not determine whether the worktree commit was integrated"
        except (LifecycleError, OSError) as exc:
            reason = f"could not verify worktree identity or state; preserved ({exc})"

    if reason:
        record.update(state="retained", reason=reason, updated_at=_timestamp())
        _write_json(record_path, record)
        return {"state": "retained", "package": package, "attempt": attempt, "path": str(path), "reason": reason}

    record.update(state="cleanup_pending", integrated_head=integrated, reason=None, updated_at=_timestamp())
    _write_json(record_path, record)

    # Deliberately omit --force: Git must reject any late uncommitted changes.
    removed = _git(root, ["worktree", "remove", str(path)], check=False)
    if removed.returncode:
        record.update(state="retained", reason="Git refused worktree removal; no forced removal attempted", updated_at=_timestamp())
        _write_json(record_path, record)
        return {"state": "retained", "package": package, "attempt": attempt, "path": str(path), "reason": record["reason"]}

    record.update(state="removed", reason=None, updated_at=_timestamp())
    _write_json(record_path, record)
    return {"state": "removed", "package": package, "attempt": attempt, "path": str(path)}


def recover(root: Path, run_dir: Path) -> dict[str, Any]:
    state = _load_run(root, run_dir)
    records = _load_records(run_dir)
    current = _worktree_entries(root)
    baseline = set(state["baseline_paths"])
    current_paths = {str(entry.get("path")) for entry in current}
    active: list[dict[str, Any]] = []
    still_owned: set[tuple[str, tuple[tuple[str, Any], ...]]] = set()
    conflicts: dict[str, bool] = {}
    for record in records:
        if record["state"] in {"removed", "absent"}:
            if record["path"] in current_paths:
                conflicts[record["path"]] = True
            continue
        path = Path(record["path"])
        exists = path.exists()
        identity = record.get("identity")
        identity_matches = False
        if exists and isinstance(identity, dict):
            try:
                identity_matches = _worktree_identity(path) == identity
            except (LifecycleError, OSError):
                identity_matches = False
        if identity_matches:
            still_owned.add((record["path"], tuple(sorted(identity.items()))))
        elif exists:
            conflicts[record["path"]] = True
        active.append({
            "package": record["package"],
            "attempt": record["attempt"],
            "path": record["path"],
            "state": record["state"],
            "exists": exists,
            "identity_matches": identity_matches,
            "reason": record.get("reason") or (
                "current path has a different or unverifiable Git worktree identity; preserved"
                if exists and not identity_matches else None
            ),
        })
    unregistered = []
    for entry in current:
        path = str(entry.get("path"))
        if path in baseline:
            continue
        try:
            identity_items = tuple(sorted(_worktree_identity(Path(path)).items()))
        except (LifecycleError, OSError):
            identity_items = ()
        if identity_items and (path, identity_items) in still_owned:
            continue
        item = dict(entry)
        item["reason"] = (
            "path matches an old record but this Git worktree identity is unowned; preserved"
            if conflicts.get(path) else "worktree is not registered to an accepted package hand-off; preserved"
        )
        unregistered.append(item)
    return {
        "state": "recovery_report",
        "run_id": state["run_id"],
        "registered_worktrees": active,
        "unregistered_worktrees": unregistered,
        "cleanup_performed": False,
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=".", help="repository worktree root (default: current directory)")
    commands = parser.add_subparsers(dest="command", required=True)

    start = commands.add_parser("begin", help="record the run baseline before starting agents")
    start.add_argument("--run-dir", required=True)
    add = commands.add_parser("register", help="record one package worktree after its hand-off")
    add.add_argument("--run-dir", required=True)
    add.add_argument("--package", required=True)
    add.add_argument("--attempt", type=int, default=1)
    add.add_argument("--path", help="accepted hand-off worktree path; omit only when Codex agent ownership can be verified")
    add.add_argument("--origin", choices=("runtime", "agent-git", "codex"), default="runtime")
    add.add_argument("--expected-head", required=True)
    add.add_argument("--thread-id", help="agent_id returned by Codex spawn_agent for --origin codex")

    finish = commands.add_parser("complete", help="remove a clean package worktree after integration")
    finish.add_argument("--run-dir", required=True)
    finish.add_argument("--package", required=True)
    finish.add_argument("--attempt", type=int, default=1)
    finish.add_argument("--integrated-head", required=True)

    restore = commands.add_parser("recover", help="list run-owned and newly discovered worktrees without deleting")
    restore.add_argument("--run-dir", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        root = _repo_root(args.root)
        run_dir = _run_dir(root, args.run_dir)
        if args.command == "begin":
            result = begin(root, run_dir)
        elif args.command == "register":
            result = register(
                root, run_dir, args.package, args.attempt, args.path, args.origin,
                args.expected_head, args.thread_id,
            )
        elif args.command == "complete":
            result = complete(root, run_dir, args.package, args.attempt, args.integrated_head)
        else:
            result = recover(root, run_dir)
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except LifecycleError as exc:
        print(f"worktree lifecycle: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
