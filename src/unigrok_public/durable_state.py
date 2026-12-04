"""Copy the public sqlite brains onto a durable mount (A3 + A3b).

Tenant sessions (``tenant-<hash>:*``) and owner-only ops receipts (``ops-*``)
live in two physically separate SQLite files (``state_tenants.db`` and
``state_ops.db``). Both enforce ``journal_mode=DELETE`` (never WAL on GCS
FUSE), ``PRAGMA synchronous=FULL``, a local process lock, and strict
cross-prefix row rejection before flushing onto ``UNIGROK_DURABLE_DIR``.
"""

from __future__ import annotations

import atexit
import contextlib
import fcntl
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Literal

logger = logging.getLogger(__name__)

_INSTALLED = False
_MIN_BYTES = 100
_PROCESS_LOCK = threading.Lock()

PartitionRole = Literal["tenants", "ops"]

_TENANTS_DB_NAME = "state_tenants.db"
_OPS_DB_NAME = "state_ops.db"
_LEGACY_DB_NAME = "public-state.db"


def _local_tenant_db() -> Path:
    explicit = os.environ.get("UNIGROK_TENANT_STATE_PATH", "").strip()
    if explicit:
        return Path(explicit)
    raw = os.environ.get("UNIGROK_STATE_PATH", "").strip()
    if raw:
        return Path(raw)
    state_dir = os.environ.get("UNIGROK_STATE_DIR", "").strip()
    base = Path(state_dir) if state_dir else Path(tempfile.gettempdir()) / "unigrok"
    return base / _TENANTS_DB_NAME


def _local_ops_db() -> Path:
    explicit = os.environ.get("UNIGROK_OPS_STATE_PATH", "").strip()
    if explicit:
        return Path(explicit)
    raw = os.environ.get("UNIGROK_STATE_PATH", "").strip()
    if raw:
        return Path(raw).with_name(_OPS_DB_NAME)
    state_dir = os.environ.get("UNIGROK_STATE_DIR", "").strip()
    base = Path(state_dir) if state_dir else Path(tempfile.gettempdir()) / "unigrok"
    return base / _OPS_DB_NAME


def _local_db() -> Path:
    """Backward-compatible alias returning the local tenant DB path."""
    return _local_tenant_db()


def _durable_tenant_db() -> Path | None:
    root = os.environ.get("UNIGROK_DURABLE_DIR", "").strip()
    if not root:
        return None
    return Path(root) / _TENANTS_DB_NAME


def _durable_ops_db() -> Path | None:
    root = os.environ.get("UNIGROK_DURABLE_DIR", "").strip()
    if not root:
        return None
    return Path(root) / _OPS_DB_NAME


def _durable_db() -> Path | None:
    """Backward-compatible alias returning the durable tenant DB path."""
    return _durable_tenant_db()


@contextlib.contextmanager
def _local_process_lock(lock_dir: Path) -> Iterator[None]:
    """Serialize restore/flush/migration across threads and local processes."""
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / ".durable_state.lock"
    with _PROCESS_LOCK:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def enforce_fuse_safe_pragmas(path: Path) -> None:
    """Force journal_mode=DELETE and synchronous=FULL on a SQLite file."""
    connection = sqlite3.connect(path, timeout=30)
    try:
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA synchronous=FULL")
        connection.commit()
    finally:
        connection.close()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{path}{suffix}")
        if sidecar.exists():
            with contextlib.suppress(OSError):
                sidecar.unlink()


def _integrity(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size < _MIN_BYTES:
            return False
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            row = connection.execute("PRAGMA integrity_check").fetchone()
        finally:
            connection.close()
        return bool(row and row[0] == "ok")
    except (OSError, sqlite3.Error):
        return False


def validate_db_partition(path: Path, role: PartitionRole) -> tuple[bool, str]:
    """Reject cross-prefix rows before flushing or restoring a partition DB.

    - ``tenants`` DB must NEVER contain ``ops-*`` or ``ide-*`` rows.
    - ``ops`` DB must NEVER contain ``tenant-*`` rows.
    """
    if not path.is_file() or path.stat().st_size < _MIN_BYTES:
        return False, "missing_or_too_small"
    checks: tuple[tuple[str, str], ...] = (
        ("sessions", "name"),
        ("messages", "session_name"),
        ("session_commits", "session_name"),
        ("context_packs", "session_name"),
        ("knowledge", "scope"),
    )
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            tables = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            for table, column in checks:
                if table not in tables:
                    continue
                if role == "tenants":
                    hit = connection.execute(
                        f"SELECT {column} FROM {table} "  # noqa: S608
                        f"WHERE lower({column}) LIKE 'ops-%' "
                        f"OR lower({column}) LIKE 'ide-%' LIMIT 1"
                    ).fetchone()
                    if hit is not None:
                        return False, f"forbidden_ops_or_ide_row_in_tenants:{table}.{column}"
                else:
                    hit = connection.execute(
                        f"SELECT {column} FROM {table} "  # noqa: S608
                        f"WHERE lower({column}) LIKE 'tenant-%' LIMIT 1"
                    ).fetchone()
                    if hit is not None:
                        return False, f"forbidden_tenant_row_in_ops:{table}.{column}"
        finally:
            connection.close()
    except (OSError, sqlite3.Error) as exc:
        return False, f"partition_check_error:{type(exc).__name__}"
    return True, "ok"


def _fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _replace(source: Path, target: Path) -> None:
    """Move source onto target. Copy when the mount cannot rename."""
    try:
        source.replace(target)
    except OSError:
        shutil.copyfile(source, target)


def _restore_pair(source: Path | None, target: Path, role: PartitionRole) -> bool:
    if source is None or not source.is_file() or source.stat().st_size < _MIN_BYTES:
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f"{target.name}.restore")
    try:
        shutil.copyfile(source, temporary)
        if not _integrity(temporary):
            return False
        enforce_fuse_safe_pragmas(temporary)
        ok, reason = validate_db_partition(temporary, role)
        if not ok:
            logger.warning("durable_state restore rejected role=%s reason=%s", role, reason)
            return False
        _replace(temporary, target)
    except (OSError, sqlite3.Error):
        return False
    finally:
        temporary.unlink(missing_ok=True)
    logger.info("durable_state restored role=%s bytes=%s", role, target.stat().st_size)
    return True


def _flush_pair(source: Path, target: Path | None, role: PartitionRole) -> bool:
    if target is None or not source.is_file() or source.stat().st_size < _MIN_BYTES:
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    snapshot = source.with_name(f"{source.name}.flush")
    staged = target.with_name(f"{target.name}.tmp")
    try:
        src = sqlite3.connect(source, timeout=30)
        dst = sqlite3.connect(snapshot, timeout=30)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        enforce_fuse_safe_pragmas(snapshot)
        if not _integrity(snapshot):
            return False
        ok, reason = validate_db_partition(snapshot, role)
        if not ok:
            logger.error("durable_state flush aborted role=%s reason=%s", role, reason)
            return False
        shutil.copyfile(snapshot, staged)
        with contextlib.suppress(OSError):
            _fsync_file(staged)
        _replace(staged, target)
    except (OSError, sqlite3.Error):
        return False
    finally:
        snapshot.unlink(missing_ok=True)
        staged.unlink(missing_ok=True)
    return True


def migrate_legacy_db(
    legacy_path: Path,
    tenant_target: Path,
    ops_target: Path,
) -> bool:
    """Split a legacy single public-state.db into separate tenant and ops DBs.

    Returns False with ZERO flush to durable targets if migration fails at any step.
    """
    if not legacy_path.is_file() or legacy_path.stat().st_size < _MIN_BYTES:
        return False
    if not _integrity(legacy_path):
        logger.error("legacy migration aborted: integrity_check failed")
        return False

    tenant_stage = tenant_target.with_name(f"{tenant_target.name}.migrate")
    ops_stage = ops_target.with_name(f"{ops_target.name}.migrate")
    tenant_stage.unlink(missing_ok=True)
    ops_stage.unlink(missing_ok=True)
    try:
        for stage_path, role in ((tenant_stage, "tenants"), (ops_stage, "ops")):
            stage_path.parent.mkdir(parents=True, exist_ok=True)
            src = sqlite3.connect(f"file:{legacy_path}?mode=ro", uri=True, timeout=30)
            dst = sqlite3.connect(stage_path, timeout=30)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            conn = sqlite3.connect(stage_path, timeout=30)
            try:
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA journal_mode=DELETE")
                conn.execute("PRAGMA synchronous=FULL")
                tables = {
                    str(row[0])
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if role == "tenants":
                    if "sessions" in tables:
                        conn.execute(
                            "DELETE FROM sessions WHERE lower(name) LIKE 'ops-%' "
                            "OR lower(name) LIKE 'ide-%'"
                        )
                    if "messages" in tables:
                        conn.execute(
                            "DELETE FROM messages WHERE lower(session_name) LIKE 'ops-%' "
                            "OR lower(session_name) LIKE 'ide-%'"
                        )
                    if "knowledge" in tables:
                        conn.execute(
                            "DELETE FROM knowledge WHERE lower(scope) LIKE 'ops-%' "
                            "OR lower(scope) LIKE 'ide-%'"
                        )
                else:
                    if "sessions" in tables:
                        conn.execute(
                            "DELETE FROM sessions WHERE lower(name) NOT LIKE 'ops-%' "
                            "AND lower(name) NOT LIKE 'ide-%'"
                        )
                    if "messages" in tables:
                        conn.execute(
                            "DELETE FROM messages WHERE lower(session_name) NOT LIKE 'ops-%' "
                            "AND lower(session_name) NOT LIKE 'ide-%'"
                        )
                    if "knowledge" in tables:
                        conn.execute(
                            "DELETE FROM knowledge WHERE lower(scope) NOT LIKE 'ops-%' "
                            "AND lower(scope) NOT LIKE 'ide-%'"
                        )
                conn.commit()
            finally:
                conn.close()
            enforce_fuse_safe_pragmas(stage_path)
            if not _integrity(stage_path):
                return False
            ok, reason = validate_db_partition(stage_path, role)
            if not ok:
                logger.error(
                    "legacy migration partition check failed role=%s reason=%s",
                    role,
                    reason,
                )
                return False

        _replace(tenant_stage, tenant_target)
        _replace(ops_stage, ops_target)
        return True
    except (OSError, sqlite3.Error):
        logger.exception("legacy migration aborted with zero durable flush")
        return False
    finally:
        tenant_stage.unlink(missing_ok=True)
        ops_stage.unlink(missing_ok=True)


def restore() -> bool:
    """Copy valid durable tenant & ops databases to local disk."""
    tenant_local = _local_tenant_db()
    ops_local = _local_ops_db()
    tenant_durable = _durable_tenant_db()
    ops_durable = _durable_ops_db()
    with _local_process_lock(tenant_local.parent):
        durable_root = os.environ.get("UNIGROK_DURABLE_DIR", "").strip()
        if durable_root and tenant_durable is not None and ops_durable is not None:
            legacy_durable = Path(durable_root) / _LEGACY_DB_NAME
            if (
                legacy_durable.is_file()
                and not tenant_durable.exists()
                and not ops_durable.exists()
            ):
                migrate_legacy_db(legacy_durable, tenant_local, ops_local)
                # Note: do NOT auto-flush failed migration; only local if valid.
                if tenant_local.is_file() or ops_local.is_file():
                    return True
        restored_tenants = _restore_pair(tenant_durable, tenant_local, "tenants")
        restored_ops = _restore_pair(ops_durable, ops_local, "ops")
        return restored_tenants or restored_ops


def flush() -> bool:
    """Write consistent, partition-verified sqlite snapshots onto the durable mount."""
    tenant_local = _local_tenant_db()
    ops_local = _local_ops_db()
    tenant_durable = _durable_tenant_db()
    ops_durable = _durable_ops_db()
    if tenant_durable is None or ops_durable is None:
        return False
    with _local_process_lock(tenant_local.parent):
        results: list[bool] = []
        if tenant_local.is_file() and tenant_local.stat().st_size >= _MIN_BYTES:
            if not _flush_pair(tenant_local, tenant_durable, "tenants"):
                return False
            results.append(True)
        if ops_local.is_file() and ops_local.stat().st_size >= _MIN_BYTES:
            if not _flush_pair(ops_local, ops_durable, "ops"):
                return False
            results.append(True)
        return any(results)


def install() -> None:
    """Restore once, then refresh durable copies until the process exits."""
    global _INSTALLED
    if _INSTALLED:
        return
    if os.environ.get("UNIGROK_RUNTIME", "").strip().lower() != "cloudrun":
        return
    if _durable_tenant_db() is None:
        return
    _INSTALLED = True
    restore()
    stop = threading.Event()

    def _loop() -> None:
        while not stop.wait(15):
            flush()

    threading.Thread(target=_loop, name="unigrok-durable-state", daemon=True).start()

    def _flush_on_exit() -> None:
        stop.set()
        flush()

    atexit.register(_flush_on_exit)
