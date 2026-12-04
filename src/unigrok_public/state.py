from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from . import local_plane_loader
from .cabinet.compile import compile_session, contains_origin, peer_last_job_markdown
from .cabinet.layers import estimate_tokens, zero_llm_l0
from .cabinet.retrieve import Candidate, WalkResult, walk
from .cabinet.uri import CabinetUri, fact_uri, handoff_uri, parse_uri, peer_last_job_uri
from .cabinet.wiki import WikiStore

SESSION_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
SCOPE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
TERM_PATTERN = re.compile(r"[A-Za-z0-9_]{2,}")
TENANT_SCOPE_PATTERN = re.compile(r"^(tenant-[0-9a-f]{24}):")
TENANT_SCOPE_GLOB = "tenant-" + "[0-9a-f]" * 24 + ":*"
DURABLE_TEXT_MAX_BYTES = 100_000
SPEND_GUARD_TICKS_PER_USD = 10_000_000_000
SPEND_GUARD_MAX_TICKS = (1 << 63) - 1
SPEND_GUARD_MAX_USD = SPEND_GUARD_MAX_TICKS / SPEND_GUARD_TICKS_PER_USD
SPEND_GUARD_RESERVATION_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}$"
)
SPEND_GUARD_MIN_STALE_SECONDS = 1
SPEND_GUARD_MAX_STALE_SECONDS = 24 * 60 * 60
# Bound work and durable growth for any one authenticated scope on one UTC day.
# Existing reservation ids are checked before this ceiling so retries remain
# idempotent; reaching it denies only creation of another provider attempt.
SPEND_GUARD_MAX_ROWS_PER_SCOPE_DAY = 10_000

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?im)\b((?:xai|openai|anthropic|claude|gemini|google|github|gh|aws|"
            r"azure|npm|pypi)[A-Z0-9_ -]*(?:api[_ -]?key|token|secret|password))"
            r"\s*[:=]\s*([^\s,;]+)"
        ),
        r"\1=[REDACTED]",
    ),
    (
        re.compile(
            r"(?im)\b((?:[A-Z][A-Z0-9_ -]{0,80}?)?(?:API[_ -]?KEY|ACCESS[_ -]?KEY|"
            r"TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL))\s*[:=]\s*([^\s,;]+)"
        ),
        r"\1=[REDACTED]",
    ),
    (
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*"),
        "Bearer [REDACTED]",
    ),
    (
        re.compile(r"\b(?:xai-|sk-(?:proj-)?|gh[opusr]_|GOCSPX-)[A-Za-z0-9_-]{12,}\b"),
        "[REDACTED_TOKEN]",
    ),
    (
        re.compile(r"\bya29\.[A-Za-z0-9._-]{20,}\b"),
        "[REDACTED_TOKEN]",
    ),
    (
        re.compile(
            r"-----BEGIN [^-]+ PRIVATE KEY-----.*?-----END [^-]+ PRIVATE KEY-----",
            re.DOTALL,
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
)

_SECRET_KEY_NAME = re.compile(
    r"(?i)(?:^|[_ -])(?:api[_ -]?key|xai[_ -]?key|access[_ -]?key|auth[_ -]?token|"
    r"access[_ -]?token|refresh[_ -]?token|id[_ -]?token|bearer[_ -]?token|"
    r"token|secret|client[_ -]?secret|password|passwd|credential|credentials|"
    r"private[_ -]?key|authorization|cookie|set[_ -]?cookie)$"
)


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _spend_guard_clock() -> tuple[datetime, str, str]:
    """Return one normalized UTC instant, its ISO timestamp, and UTC day."""
    try:
        instant = datetime.fromisoformat(utc_now())
    except ValueError as exc:
        raise RuntimeError("spend guard clock returned an invalid timestamp") from exc
    if instant.tzinfo is None:
        raise RuntimeError("spend guard clock must be timezone-aware")
    normalized = instant.astimezone(UTC)
    return normalized, normalized.isoformat(), normalized.date().isoformat()


def _spend_guard_ticks(
    value: Any,
    *,
    field: str,
    rounding: str,
    require_positive: bool = False,
) -> int:
    """Convert USD to exact 1e-10 USD ticks without ever rounding spend down."""
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a finite non-negative USD amount")
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field} must be a finite non-negative USD amount") from exc
    if not amount.is_finite() or amount < 0 or (require_positive and amount == 0):
        qualifier = "positive" if require_positive else "non-negative"
        raise ValueError(f"{field} must be a finite {qualifier} USD amount")
    ticks_decimal = (amount * SPEND_GUARD_TICKS_PER_USD).to_integral_value(
        rounding=rounding
    )
    ticks = int(ticks_decimal)
    if ticks > SPEND_GUARD_MAX_TICKS:
        raise ValueError(f"{field} exceeds the spend guard storage range")
    if require_positive and ticks < 1:
        ticks = 1
    return ticks


def _spend_guard_usd(ticks: int) -> float:
    return float(Decimal(int(ticks)) / SPEND_GUARD_TICKS_PER_USD)


def _validated_spend_guard_identity(value: Any, field: str) -> str:
    normalized = str(value or "").strip()
    if not SPEND_GUARD_RESERVATION_PATTERN.fullmatch(normalized):
        raise ValueError(
            f"{field} must be 1-160 characters using letters, numbers, '.', '_', "
            "':', '/', or '-'"
        )
    return normalized


def _validated_spend_guard_stale_seconds(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("stale_after_seconds must be an integer")
    try:
        seconds = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("stale_after_seconds must be an integer") from exc
    if not SPEND_GUARD_MIN_STALE_SECONDS <= seconds <= SPEND_GUARD_MAX_STALE_SECONDS:
        raise ValueError(
            "stale_after_seconds must be between 1 and 86400 seconds"
        )
    return seconds


def redact_secrets(value: Any) -> str:
    text = str(value or "")
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def redact_json_value(value: Any, *, key: str | None = None) -> Any:
    """Recursively redact structured payloads without destroying their shape."""
    normalized_key = (
        str(key or "").strip().casefold().replace("-", "_").replace(" ", "_")
    )
    if (
        normalized_key == "continue_token"
        and isinstance(value, str)
        and re.fullmatch(r"[0-9a-fA-F]{32}", value)
    ):
        return value
    if key and _SECRET_KEY_NAME.search(str(key)):
        return None if value is None else "[REDACTED]"
    if isinstance(value, dict):
        return {
            str(item_key): redact_json_value(item, key=str(item_key))
            for item_key, item in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [redact_json_value(item) for item in value]
    if isinstance(value, str):
        return redact_secrets(value)
    return value


def bounded_redacted_text(value: Any, *, max_bytes: int = DURABLE_TEXT_MAX_BYTES) -> str:
    """Redact and cap durable human-readable text on a UTF-8 boundary."""
    text = redact_secrets(value)
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    marker = "\n…[truncated]"
    marker_bytes = marker.encode("utf-8")
    if max_bytes <= len(marker_bytes):
        return marker_bytes[:max_bytes].decode("utf-8", errors="ignore")
    cut = encoded[: max_bytes - len(marker_bytes)]
    while cut:
        try:
            return cut.decode("utf-8") + marker
        except UnicodeDecodeError:
            cut = cut[:-1]
    return marker.lstrip()


def _durable_agent_payload(payload: dict[str, Any]) -> dict[str, Any]:
    safe = redact_json_value(payload)
    if not isinstance(safe, dict):
        return {}
    mission = safe.get("mission")
    autonomy = safe.get("autonomy")
    mission_payload = (
        isinstance(mission, dict)
        and mission.get("protocol") == "unigrok_mission_v2"
    )
    legacy_continue = (
        safe.get("status") == "continue"
        and isinstance(autonomy, dict)
        and autonomy.get("protocol") == "unigrok_continue_v1"
    )
    if mission_payload or legacy_continue:
        for field in ("text", "proposed_text", "status_text", "review"):
            if field in safe:
                safe[field] = bounded_redacted_text(safe[field])
    return safe


def _retention_cutoff() -> str:
    raw = os.environ.get("UNIGROK_STATE_RETENTION_HOURS", "24")
    try:
        hours = int(raw)
    except ValueError:
        hours = 24
    hours = max(1, min(hours, 24 * 30))
    now, _, _ = _spend_guard_clock()
    return (now - timedelta(hours=hours)).isoformat()


def normalize_session(value: Any) -> str:
    session = str(value or "").strip()
    if not SESSION_PATTERN.fullmatch(session):
        raise ValueError(
            "session must be 1-128 characters using letters, numbers, '.', '_', ':', '/', or '-'"
        )
    return session


def normalize_scope(value: Any) -> str:
    scope = str(value or "global").strip() or "global"
    if not SCOPE_PATTERN.fullmatch(scope):
        raise ValueError(
            "scope must be 1-128 characters using letters, numbers, '.', '_', ':', '/', or '-'"
        )
    return scope


def _terms(value: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(match.lower() for match in TERM_PATTERN.findall(value)))


def cabinet_qid(query: str, scope: str | None) -> str:
    blob = f"{query}\n{scope or ''}".encode()
    return hashlib.sha256(blob).hexdigest()[:16]


def _age_days(iso: str) -> float:
    raw = str(iso or "").strip()
    if not raw:
        return 0.0
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return max(0.0, (datetime.now(UTC) - stamp).total_seconds() / 86_400.0)


class PublicStateStore:
    """Small local SQLite store for public sessions and distilled facts.

    Connections are short-lived and every write is a single transaction. This
    keeps the public service resilient across container restarts without
    inheriting any IDE, Git, shell, or provider state.
    """

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        partition: str | None = None,
    ) -> None:
        self.partition = partition
        if path is None and partition == "ops":
            from .durable_state import _local_ops_db

            configured: str | Path = _local_ops_db()
        elif path is None and os.environ.get("UNIGROK_TENANT_STATE_PATH"):
            configured = os.environ["UNIGROK_TENANT_STATE_PATH"]
        else:
            default_dir_db = (
                "state_tenants.db"
                if (
                    partition == "tenants"
                    or os.environ.get("UNIGROK_RUNTIME", "").strip().lower() == "cloudrun"
                    or bool(os.environ.get("UNIGROK_DURABLE_DIR", "").strip())
                )
                else "public-state.db"
            )
            configured = (
                path
                or os.environ.get("UNIGROK_STATE_PATH")
                or (
                    Path(os.environ["UNIGROK_STATE_DIR"]) / default_dir_db
                    if os.environ.get("UNIGROK_STATE_DIR")
                    else None
                )
                or (Path.home() / ".local" / "share" / "unigrok" / "public-state.db")
            )
        self.path = Path(configured).expanduser()
        self.cabinet_root = self.path.parent / f"{self.path.stem}-cabinet"
        self._initialized = False
        self._init_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._cabinet_has_fts = False

    def _fuse_safe_sqlite(self) -> bool:
        return (
            self.partition in {"tenants", "ops"}
            or os.environ.get("UNIGROK_RUNTIME", "").strip().lower() == "cloudrun"
            or bool(os.environ.get("UNIGROK_DURABLE_DIR", "").strip())
        )

    def _effective_partition(self) -> str | None:
        if self.partition in {"tenants", "ops"}:
            return self.partition
        if os.environ.get("UNIGROK_RUNTIME", "").strip().lower() == "cloudrun":
            return "tenants"
        return None

    def _enforce_write_partition(self, session: str) -> None:
        role = self._effective_partition()
        low = session.lower()
        if role == "tenants" and low.startswith(("ops-", "ide-")):
            raise ValueError("ops-/ide- sessions are forbidden in the tenant database")
        if role == "ops" and low.startswith("tenant-"):
            raise ValueError("tenant-* sessions are forbidden in the ops database")

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=30000")
        if self._fuse_safe_sqlite():
            connection.execute("PRAGMA synchronous=FULL")
        return connection

    @staticmethod
    def _prune_retention_connection(connection: sqlite3.Connection) -> int:
        cutoff = _retention_cutoff()
        deleted = 0
        for statement in (
            "DELETE FROM agent_jobs WHERE created_at < ? "
            "AND status IN ('complete','error')",
            "DELETE FROM autonomy_jobs WHERE updated_at < ? "
            "AND status IN ('committed','terminal')",
            "DELETE FROM missions WHERE updated_at < ? "
            "AND status IN ('complete','failed','budget_exhausted','cancelled')",
        ):
            cursor = connection.execute(statement, (cutoff,))
            deleted += max(0, int(cursor.rowcount))
        now, _, _ = _spend_guard_clock()
        utc_day_start = now.replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        )
        # Pending and unknown spend rows are permanent fail-closed evidence.
        # Known final rows have exact replay protection for at least the configured
        # retention window and for their full UTC accounting day; only then may the
        # ordinary retention pass remove them.
        finalized_spend = connection.execute(
            """
            DELETE FROM spend_guard_reservations
            WHERE status='reconciled'
              AND updated_at < ?
              AND utc_day < ?
            """,
            (cutoff, utc_day_start.date().isoformat()),
        )
        deleted += max(0, int(finalized_spend.rowcount))
        telemetry = connection.execute(
            """
            DELETE FROM telemetry
            WHERE created_at < ?
              AND (
                    created_at < ?
                    OR EXISTS (
                        SELECT 1
                        FROM spend_guard_telemetry_baselines AS baseline
                        WHERE baseline.telemetry_caller = telemetry.caller
                          AND baseline.utc_day = ?
                    )
              )
            """,
            (
                cutoff,
                utc_day_start.isoformat(),
                utc_day_start.date().isoformat(),
            ),
        )
        deleted += max(0, int(telemetry.rowcount))
        return deleted

    def _initialize_sync(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            if self._fuse_safe_sqlite():
                connection.execute("PRAGMA journal_mode=DELETE")
                connection.execute("PRAGMA synchronous=FULL")
            else:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA synchronous=NORMAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    name TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    model TEXT,
                    plane TEXT
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_name TEXT NOT NULL REFERENCES sessions(name) ON DELETE CASCADE,
                    role TEXT NOT NULL CHECK(role IN ('user', 'assistant', 'system')),
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    metadata TEXT
                );
                CREATE INDEX IF NOT EXISTS messages_session_id
                    ON messages(session_name, id);
                CREATE TABLE IF NOT EXISTS session_commits (
                    job_id TEXT PRIMARY KEY,
                    session_name TEXT NOT NULL
                        REFERENCES sessions(name) ON DELETE CASCADE,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS context_packs (
                    session_name TEXT PRIMARY KEY
                        REFERENCES sessions(name) ON DELETE CASCADE,
                    pack_json TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS knowledge (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope TEXT NOT NULL,
                    fact TEXT NOT NULL,
                    terms TEXT NOT NULL,
                    source TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    last_used_at TEXT,
                    uses INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(scope, fact)
                );
                CREATE INDEX IF NOT EXISTS knowledge_scope_id
                    ON knowledge(scope, id DESC);
                CREATE TABLE IF NOT EXISTS telemetry (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    session_name TEXT,
                    caller TEXT NOT NULL,
                    request_kind TEXT NOT NULL,
                    route TEXT,
                    requested_plane TEXT,
                    resolved_plane TEXT,
                    model TEXT,
                    success INTEGER,
                    verified INTEGER NOT NULL DEFAULT 0,
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    cost_usd REAL NOT NULL DEFAULT 0,
                    fallback_reason TEXT,
                    stop_reason TEXT,
                    metadata TEXT
                );
                CREATE INDEX IF NOT EXISTS telemetry_created_at
                    ON telemetry(created_at DESC);
                CREATE INDEX IF NOT EXISTS telemetry_caller_created
                    ON telemetry(caller, created_at DESC);
                CREATE TABLE IF NOT EXISTS spend_guard_reservations (
                    reservation_id TEXT PRIMARY KEY,
                    scope TEXT NOT NULL,
                    utc_day TEXT NOT NULL,
                    status TEXT NOT NULL
                        CHECK(status IN ('pending', 'reconciled', 'unknown')),
                    limit_ticks INTEGER NOT NULL CHECK(limit_ticks >= 0),
                    reserved_ticks INTEGER NOT NULL CHECK(reserved_ticks > 0),
                    reservation_mode TEXT NOT NULL DEFAULT 'fixed'
                        CHECK(reservation_mode IN ('fixed', 'remaining')),
                    actual_ticks INTEGER CHECK(actual_ticks >= 0),
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    reconciled_at TEXT,
                    updated_at TEXT NOT NULL,
                    unknown_reason TEXT
                );
                CREATE INDEX IF NOT EXISTS spend_guard_scope_day
                    ON spend_guard_reservations(scope, utc_day, status);
                CREATE INDEX IF NOT EXISTS spend_guard_pending_expiry
                    ON spend_guard_reservations(status, expires_at);
                CREATE TABLE IF NOT EXISTS spend_guard_telemetry_baselines (
                    scope TEXT NOT NULL,
                    utc_day TEXT NOT NULL,
                    telemetry_caller TEXT NOT NULL,
                    baseline_ticks INTEGER NOT NULL CHECK(baseline_ticks >= 0),
                    source_max_telemetry_id INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(scope, utc_day)
                );
                CREATE TABLE IF NOT EXISTS agent_jobs (
                    job_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    payload TEXT,
                    owner TEXT
                );
                CREATE TABLE IF NOT EXISTS autonomy_jobs (
                    job_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    acceptance_hash TEXT NOT NULL,
                    acceptance_text TEXT NOT NULL,
                    continue_token TEXT NOT NULL UNIQUE,
                    claim_lease TEXT,
                    claim_expires_at TEXT,
                    ledger_cursor INTEGER NOT NULL DEFAULT 0,
                    request_json TEXT
                );
                CREATE INDEX IF NOT EXISTS autonomy_jobs_token
                    ON autonomy_jobs(continue_token);
                CREATE TABLE IF NOT EXISTS autonomy_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL REFERENCES autonomy_jobs(job_id) ON DELETE CASCADE,
                    event_type TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS autonomy_ledger_job
                    ON autonomy_ledger(job_id, id);
                CREATE TABLE IF NOT EXISTS autonomy_artifacts (
                    hash TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL REFERENCES autonomy_jobs(job_id) ON DELETE CASCADE,
                    kind TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS missions (
                    mission_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    acceptance_hash TEXT NOT NULL,
                    acceptance_text TEXT NOT NULL,
                    continue_token TEXT NOT NULL UNIQUE,
                    package_json TEXT NOT NULL,
                    checkpoint_json TEXT NOT NULL,
                    checkpoint_version INTEGER NOT NULL DEFAULT 0,
                    lease_token TEXT,
                    lease_generation INTEGER NOT NULL DEFAULT 0,
                    lease_expires_at TEXT,
                    envelope_version INTEGER NOT NULL DEFAULT 1,
                    verify_failures INTEGER NOT NULL DEFAULT 0,
                    ledger_cursor INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS missions_status
                    ON missions(status, updated_at);
                CREATE TABLE IF NOT EXISTS mission_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mission_id TEXT NOT NULL REFERENCES missions(mission_id) ON DELETE CASCADE,
                    event_type TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS mission_ledger_mission
                    ON mission_ledger(mission_id, id);
                CREATE TABLE IF NOT EXISTS mission_artifacts (
                    hash TEXT PRIMARY KEY,
                    mission_id TEXT NOT NULL REFERENCES missions(mission_id) ON DELETE CASCADE,
                    kind TEXT NOT NULL,
                    sealed TEXT NOT NULL,
                    projection TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mission_evidence (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mission_id TEXT NOT NULL REFERENCES missions(mission_id) ON DELETE CASCADE,
                    class TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    artifact_refs TEXT NOT NULL,
                    lease_generation INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(mission_id, digest)
                );
                CREATE TABLE IF NOT EXISTS mission_side_effects (
                    quantum_key TEXT PRIMARY KEY,
                    mission_id TEXT NOT NULL REFERENCES missions(mission_id) ON DELETE CASCADE,
                    receipt_json TEXT NOT NULL,
                    lease_generation INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )

            self._ensure_local_plane_schema_sync(connection)
            self._ensure_cabinet_schema_sync(connection)
            self._seed_local_plane_sync(connection)

            columns = {
                str(row[1])
                for row in connection.execute("PRAGMA table_info(autonomy_jobs)").fetchall()
            }
            if columns and "request_json" not in columns:
                connection.execute(
                    "ALTER TABLE autonomy_jobs ADD COLUMN request_json TEXT"
                )
            telemetry_columns = {
                str(row[1])
                for row in connection.execute("PRAGMA table_info(telemetry)").fetchall()
            }
            if telemetry_columns and "session_name" not in telemetry_columns:
                connection.execute("ALTER TABLE telemetry ADD COLUMN session_name TEXT")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS telemetry_session_created "
                "ON telemetry(session_name, created_at DESC)"
            )
            spend_guard_columns = {
                str(row[1])
                for row in connection.execute(
                    "PRAGMA table_info(spend_guard_reservations)"
                ).fetchall()
            }
            if spend_guard_columns and "reservation_mode" not in spend_guard_columns:
                connection.execute(
                    "ALTER TABLE spend_guard_reservations "
                    "ADD COLUMN reservation_mode TEXT NOT NULL DEFAULT 'fixed'"
                )
            agent_job_columns = {
                str(row[1])
                for row in connection.execute("PRAGMA table_info(agent_jobs)").fetchall()
            }
            if agent_job_columns and "owner" not in agent_job_columns:
                connection.execute("ALTER TABLE agent_jobs ADD COLUMN owner TEXT")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS agent_jobs_owner "
                "ON agent_jobs(owner, job_id)"
            )
            self._prune_retention_connection(connection)
            connection.commit()

    def _ensure_cabinet_schema_sync(self, connection: sqlite3.Connection) -> None:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS cabinet_nodes (
                uri TEXT PRIMARY KEY,
                parent TEXT,
                scope TEXT NOT NULL,
                kind TEXT NOT NULL,
                path TEXT NOT NULL,
                is_dir INTEGER NOT NULL DEFAULT 0,
                title TEXT,
                l0 TEXT,
                l1 TEXT,
                body TEXT,
                sha256 TEXT,
                tokens_l0 INTEGER,
                tokens_l1 INTEGER,
                pinned INTEGER NOT NULL DEFAULT 0,
                tags TEXT,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS cabinet_nodes_scope
                ON cabinet_nodes(scope, kind);
            CREATE TABLE IF NOT EXISTS cabinet_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session TEXT NOT NULL,
                kind TEXT NOT NULL,
                ts TEXT NOT NULL,
                uri TEXT,
                body TEXT NOT NULL,
                hash TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS cabinet_events_session
                ON cabinet_events(session, id);
            CREATE TABLE IF NOT EXISTS cabinet_traj (
                qid TEXT PRIMARY KEY,
                query TEXT NOT NULL,
                gamma_json TEXT NOT NULL,
                picked_uris TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cabinet_handoff (
                cwd_or_scope TEXT PRIMARY KEY,
                from_seat TEXT,
                to_seat TEXT,
                state TEXT,
                body TEXT NOT NULL,
                obs_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        try:
            connection.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS cabinet_fts USING fts5("
                "title, l0, l1, body, uri UNINDEXED)"
            )
            self._cabinet_has_fts = True
        except sqlite3.OperationalError:
            self._cabinet_has_fts = False

    def _ensure_local_plane_schema_sync(self, connection: sqlite3.Connection) -> None:
        schema_path = Path(__file__).with_name("schema_local_plane.sql")
        connection.executescript(schema_path.read_text(encoding="utf-8"))
        defaults: list[tuple[str, Any]] = [
            ("local_concurrency_budget", 2),
            ("breaker_429", {"n": 5, "window_s": 60, "half_open_s": 30}),
            ("continue_max_per_job_on_shed", 3),
            ("catalog_ttl_s", 60),
        ]
        for key, value in defaults:
            connection.execute(
                """
                INSERT OR IGNORE INTO local_plane_knobs (key, value_json, updated_at)
                VALUES (?, ?, ?)
                """,
                (key, json.dumps(value), utc_now()),
            )

    def _seed_local_plane_sync(self, connection: sqlite3.Connection) -> None:
        """Load optional local-plane seed data + automatic offline min-role dogfood."""
        seed_dir = Path(
            os.environ.get("UNIGROK_LOCAL_SEED_DIR")
            or (Path(__file__).parent / "data" / "local_plane")
        )
        if seed_dir.is_dir():
            try:
                local_plane_loader.load_seed_assets(
                    connection,
                    dialect_matrix_path=seed_dir / "dialect_matrix.json",
                    family_map_path=seed_dir / "family_map.json",
                    scorecard_path=seed_dir / "scorecard.json",
                    gate_manifest_path=seed_dir / "gate_manifest.json",
                    promote_path=seed_dir / "promote.json",
                    traps_path=seed_dir / "traps.json",
                )
            except (sqlite3.Error, OSError, ValueError):
                pass
        # Automatic: fund router+text_generator when empty so local plane can arm
        # whenever DMR is reachable (no manual per-seat SQL).
        try:
            local_plane_loader.ensure_dogfood_min_roles(connection)
        except (sqlite3.Error, AttributeError, ValueError):
            pass

    async def local_knob(self, key: str, default: Any = None) -> Any:
        def operation() -> Any:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT value_json FROM local_plane_knobs WHERE key = ?",
                    (key,),
                ).fetchone()
            if row is None:
                return default
            try:
                return json.loads(str(row["value_json"]))
            except (TypeError, ValueError, json.JSONDecodeError):
                return default

        return await self._read(operation)

    async def rewrite_local_binds(self, discovered: list[dict[str, Any]]) -> dict[str, Any]:
        def operation() -> dict[str, Any]:
            models = [
                local_plane_loader.DiscoveredModel(
                    model_id=str(item["model_id"]),
                    raw_name=str(item.get("raw_name") or item["model_id"]),
                    runtime=str(item.get("runtime") or "other"),
                    adapters=tuple(item.get("adapters") or ()),
                )
                for item in discovered or []
                if isinstance(item, dict) and item.get("model_id")
            ]
            with self._connect() as connection:
                report = local_plane_loader.rewrite_at_load(connection, models)
            return {
                "ok": report.ok,
                "ready_candidate": report.ready_candidate,
                "missing_min_roles": list(report.missing_min_roles),
                "errors": list(report.errors),
                "skipped_non_chat": list(report.skipped_non_chat),
                "binds": [
                    {
                        "model_id": bind.model_id,
                        "role": bind.role,
                        "family": bind.family,
                        "metric_id": bind.metric_id,
                        "cert_id": bind.cert_id,
                    }
                    for bind in report.binds
                ],
            }

        return dict(await self._write(operation))

    async def local_data_ready(self) -> bool:
        def operation() -> bool:
            with self._connect() as connection:
                return bool(local_plane_loader.plane_data_ready(connection))

        return bool(await self._read(operation))

    async def local_bind(self, model_id: str, role: str) -> dict[str, Any] | None:
        def operation() -> dict[str, Any] | None:
            with self._connect() as connection:
                bind = local_plane_loader.get_bind(connection, model_id, role)
            if bind is None:
                return None
            return {
                "model_id": bind.model_id,
                "role": bind.role,
                "family": bind.family,
                "metric_id": bind.metric_id,
                "cert_id": bind.cert_id,
            }

        return await self._read(operation)

    async def local_binds(
        self,
        model_id: str | None = None,
        role: str | None = None,
    ) -> list[dict[str, Any]]:
        def operation() -> list[dict[str, Any]]:
            with self._connect() as connection:
                binds = local_plane_loader.list_binds(
                    connection, model_id=model_id, role=role
                )
            return [
                {
                    "model_id": bind.model_id,
                    "role": bind.role,
                    "family": bind.family,
                    "metric_id": bind.metric_id,
                    "cert_id": bind.cert_id,
                }
                for bind in binds
            ]

        return list(await self._read(operation))

    async def local_seed_assets(self, seed_dir: str) -> dict[str, Any]:
        def operation() -> dict[str, Any]:
            base = Path(seed_dir)
            with self._connect() as connection:
                stats = local_plane_loader.load_seed_assets(
                    connection,
                    dialect_matrix_path=base / "dialect_matrix.json",
                    family_map_path=base / "family_map.json",
                    scorecard_path=base / "scorecard.json",
                    gate_manifest_path=base / "gate_manifest.json",
                    promote_path=base / "promote.json",
                    traps_path=base / "traps.json",
                )
            return {
                "errors": list(stats.errors),
                "counts": {
                    "family_map": stats.family_map,
                    "dialect_profiles": stats.dialect_profiles,
                    "gate_manifest": stats.gate_manifest,
                    "promote": stats.promote,
                    "traps": stats.traps,
                    "scorecard": stats.scorecard,
                },
            }

        return dict(await self._write(operation))

    async def initialize(self) -> None:
        if self._initialized:
            return
        async with self._init_lock:
            if self._initialized:
                return
            await asyncio.to_thread(self._initialize_sync)
            self._initialized = True

    async def _read(self, operation: Callable[..., Any], *args: Any) -> Any:
        await self.initialize()
        return await asyncio.to_thread(operation, *args)

    async def _write(self, operation: Callable[..., Any], *args: Any) -> Any:
        await self.initialize()
        async with self._write_lock:
            return await asyncio.to_thread(operation, *args)

    def _prune_retention_sync(self) -> int:
        with self._connect() as connection:
            deleted = self._prune_retention_connection(connection)
            connection.commit()
        return deleted

    async def prune_retention(self) -> int:
        return int(await self._write(self._prune_retention_sync))

    def _health_sync(self) -> bool:
        with self._connect() as connection:
            row = connection.execute("SELECT 1").fetchone()
        return bool(row and row[0] == 1)

    async def health(self) -> bool:
        try:
            return bool(await self._read(self._health_sync))
        except (OSError, sqlite3.Error):
            return False

    def _append_turn_sync(
        self,
        session: str,
        user_text: str,
        assistant_text: str,
        model: str | None,
        plane: str | None,
        metadata: dict[str, Any] | None,
        commit_key: str | None,
    ) -> tuple[int, bool]:
        now = utc_now()
        safe_user = bounded_redacted_text(user_text).strip()
        safe_assistant = bounded_redacted_text(assistant_text).strip()
        safe_metadata = (
            json.dumps(redact_json_value(metadata), separators=(",", ":"))
            if metadata
            else None
        )
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO sessions(name, created_at, updated_at, model, plane)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    updated_at=excluded.updated_at,
                    model=COALESCE(excluded.model, sessions.model),
                    plane=COALESCE(excluded.plane, sessions.plane)
                """,
                (session, now, now, model, plane),
            )
            if commit_key:
                claimed = connection.execute(
                    "INSERT INTO session_commits(job_id, session_name, created_at) "
                    "VALUES (?, ?, ?) ON CONFLICT(job_id) DO NOTHING",
                    (commit_key, session, now),
                )
                if int(claimed.rowcount) != 1:
                    row = connection.execute(
                        "SELECT COUNT(*) FROM messages WHERE session_name=?", (session,)
                    ).fetchone()
                    connection.commit()
                    return int(row[0] if row else 0), False
            connection.executemany(
                """
                INSERT INTO messages(session_name, role, content, created_at, metadata)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    (session, "user", safe_user, now, None),
                    (session, "assistant", safe_assistant, now, safe_metadata),
                ),
            )
            row = connection.execute(
                "SELECT COUNT(*) FROM messages WHERE session_name=?", (session,)
            ).fetchone()
            connection.commit()
        count = int(row[0] if row else 0)
        try:
            self._compile_session_turn_sync(session, safe_user, safe_assistant, now)
        except (OSError, sqlite3.Error, ValueError):
            pass
        return count, True

    async def append_turn(
        self,
        session: str,
        user_text: str,
        assistant_text: str,
        *,
        model: str | None = None,
        plane: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> int:
        normalized = normalize_session(session)
        self._enforce_write_partition(normalized)
        count, _ = await self._write(
            self._append_turn_sync,
            normalized,
            user_text,
            assistant_text,
            model,
            plane,
            metadata,
            None,
        )
        return int(count)

    async def append_turn_once(
        self,
        session: str,
        user_text: str,
        assistant_text: str,
        *,
        commit_key: str,
        model: str | None = None,
        plane: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[int, bool]:
        key = str(commit_key or "").strip()
        if not key:
            raise ValueError("commit_key is required")
        normalized = normalize_session(session)
        self._enforce_write_partition(normalized)
        count, inserted = await self._write(
            self._append_turn_sync,
            normalized,
            user_text,
            assistant_text,
            model,
            plane,
            metadata,
            key,
        )
        return int(count), bool(inserted)

    def _load_messages_sync(self, session: str, limit: int) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT role, content, created_at, metadata FROM (
                    SELECT id, role, content, created_at, metadata
                    FROM messages WHERE session_name=? ORDER BY id DESC LIMIT ?
                ) ORDER BY id ASC
                """,
                (session, limit),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            metadata: dict[str, Any] | None = None
            if row["metadata"]:
                try:
                    parsed = json.loads(row["metadata"])
                    metadata = parsed if isinstance(parsed, dict) else None
                except json.JSONDecodeError:
                    metadata = None
            result.append(
                {
                    "role": row["role"],
                    "content": row["content"],
                    "created_at": row["created_at"],
                    "metadata": metadata,
                }
            )
        return result

    async def load_messages(self, session: str, limit: int = 24) -> list[dict[str, Any]]:
        bounded = max(1, min(int(limit or 24), 100))
        return list(await self._read(self._load_messages_sync, normalize_session(session), bounded))

    def _save_context_pack_sync(
        self, session: str, pack: dict[str, Any], version: int
    ) -> None:
        now = utc_now()
        payload = json.dumps(
            redact_json_value(pack), separators=(",", ":"), default=str
        )
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO context_packs(session_name, pack_json, version, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(session_name) DO UPDATE SET
                    pack_json=excluded.pack_json,
                    version=excluded.version,
                    updated_at=excluded.updated_at
                """,
                (session, payload, int(version), now),
            )
            connection.commit()

    async def save_context_pack(
        self, session: str, pack: dict[str, Any], *, version: int = 1
    ) -> None:
        normalized = normalize_session(session)
        self._enforce_write_partition(normalized)
        await self._write(
            self._save_context_pack_sync,
            normalized,
            pack,
            int(version),
        )

    def _load_context_pack_sync(self, session: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT pack_json, version FROM context_packs WHERE session_name=?",
                (session,),
            ).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row["pack_json"] or "{}")
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict):
            return None
        data["version"] = int(row["version"] or data.get("version") or 1)
        return data

    async def load_context_pack(self, session: str) -> dict[str, Any] | None:
        return await self._read(
            self._load_context_pack_sync, normalize_session(session)
        )

    def _list_sessions_sync(
        self, limit: int, prefix: str | None
    ) -> list[dict[str, Any]]:
        with self._connect() as connection:
            if prefix:
                rows = connection.execute(
                    """
                    SELECT s.name, s.created_at, s.updated_at, s.model, s.plane,
                           COUNT(m.id) AS message_count
                    FROM sessions s LEFT JOIN messages m ON m.session_name=s.name
                    WHERE s.name LIKE ?
                    GROUP BY s.name ORDER BY s.updated_at DESC LIMIT ?
                    """,
                    (f"{prefix}%", limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT s.name, s.created_at, s.updated_at, s.model, s.plane,
                           COUNT(m.id) AS message_count
                    FROM sessions s LEFT JOIN messages m ON m.session_name=s.name
                    GROUP BY s.name ORDER BY s.updated_at DESC LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
        return [dict(row) for row in rows]

    async def list_sessions(
        self, limit: int = 50, *, prefix: str | None = None
    ) -> list[dict[str, Any]]:
        bounded = max(1, min(int(limit or 50), 100))
        safe_prefix = str(prefix or "")[:40] or None
        return list(await self._read(self._list_sessions_sync, bounded, safe_prefix))

    def _delete_session_sync(self, session: str) -> bool:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute("DELETE FROM sessions WHERE name=?", (session,))
            connection.execute(
                "UPDATE telemetry SET session_name=NULL WHERE session_name=?",
                (session,),
            )
            connection.commit()
        return bool(cursor.rowcount)

    async def delete_session(self, session: str) -> bool:
        return bool(await self._write(self._delete_session_sync, normalize_session(session)))

    def _save_fact_sync(self, fact: str, scope: str, source: str) -> int:
        now = utc_now()
        terms = " ".join(_terms(fact))
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO knowledge(scope, fact, terms, source, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(scope, fact) DO UPDATE SET source=excluded.source
                """,
                (scope, fact, terms, source, now),
            )
            row = connection.execute(
                "SELECT id FROM knowledge WHERE scope=? AND fact=?", (scope, fact)
            ).fetchone()
            fact_id = int(row[0])
            self._cabinet_write_fact_sync(connection, fact_id, scope, fact, now)
            connection.commit()
        return fact_id

    async def save_fact(self, fact: str, *, scope: str = "global", source: str = "manual") -> int:
        safe_fact = redact_secrets(fact).strip()
        if not safe_fact:
            raise ValueError("fact must not be empty")
        if len(safe_fact) > 4_000:
            raise ValueError("fact exceeds the 4000 character limit")
        if contains_origin(safe_fact):
            raise ValueError("fact must not contain cabinet origin markers")
        return int(
            await self._write(
                self._save_fact_sync,
                safe_fact,
                normalize_scope(scope),
                str(source or "manual")[:160],
            )
        )

    def _search_facts_sync(self, query: str, scope: str | None, limit: int) -> list[dict[str, Any]]:
        query_terms = set(_terms(query))
        if not query_terms:
            return []
        with self._connect() as connection:
            tenant_match = TENANT_SCOPE_PATTERN.match(scope or "")
            tenant_global = (
                f"{tenant_match.group(1)}:global" if tenant_match is not None else None
            )
            if scope and tenant_global and scope != tenant_global:
                rows = connection.execute(
                    "SELECT * FROM knowledge WHERE scope IN (?, ?) "
                    "ORDER BY id DESC LIMIT 400",
                    (tenant_global, scope),
                ).fetchall()
            elif scope and tenant_global:
                rows = connection.execute(
                    "SELECT * FROM knowledge WHERE scope=? ORDER BY id DESC LIMIT 400",
                    (tenant_global,),
                ).fetchall()
            elif scope and scope != "global":
                rows = connection.execute(
                    "SELECT * FROM knowledge WHERE scope IN ('global', ?) "
                    "ORDER BY id DESC LIMIT 400",
                    (scope,),
                ).fetchall()
            elif scope:
                rows = connection.execute(
                    "SELECT * FROM knowledge WHERE scope='global' ORDER BY id DESC LIMIT 400"
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM knowledge WHERE scope NOT GLOB ? "
                    "ORDER BY id DESC LIMIT 400",
                    (TENANT_SCOPE_GLOB,),
                ).fetchall()
        scored: list[dict[str, Any]] = []
        for row in rows:
            row_terms = set(str(row["terms"] or "").split())
            overlap = len(query_terms & row_terms)
            if overlap <= 0:
                continue
            item = dict(row)
            item["score"] = overlap / max(len(query_terms), 1)
            scored.append(item)
        scored.sort(key=lambda item: (float(item["score"]), int(item["id"])), reverse=True)
        qid = cabinet_qid(query, scope)
        selected = scored[:limit]
        for item in selected:
            item["uri"] = str(fact_uri(str(item["scope"]), int(item["id"])))
            item["qid"] = qid
        return selected

    async def search_facts(
        self, query: str, *, scope: str | None = None, limit: int = 5
    ) -> list[dict[str, Any]]:
        text = str(query or "").strip()
        if not text:
            raise ValueError("query must not be empty")
        bounded = max(1, min(int(limit or 5), 25))
        scope_value = normalize_scope(scope) if scope else None
        return list(await self._read(self._search_facts_sync, text, scope_value, bounded))

    def _touch_facts_sync(self, fact_ids: list[int]) -> None:
        if not fact_ids:
            return
        now = utc_now()
        with self._connect() as connection:
            connection.executemany(
                "UPDATE knowledge SET last_used_at=?, uses=uses+1 WHERE id=?",
                ((now, fact_id) for fact_id in fact_ids),
            )
            connection.commit()

    async def touch_facts(self, fact_ids: list[int]) -> None:
        ids = list(dict.fromkeys(int(value) for value in fact_ids))
        await self._write(self._touch_facts_sync, ids)

    def _count_facts_sync(self) -> int:
        with self._connect() as connection:
            row = connection.execute("SELECT COUNT(*) FROM knowledge").fetchone()
        return int(row[0])

    async def count_facts(self) -> int:
        return int(await self._read(self._count_facts_sync))

    def _delete_fact_sync(self, fact_id: int, scope_prefix: str | None) -> bool:
        with self._connect() as connection:
            if scope_prefix:
                row = connection.execute(
                    "SELECT id, scope FROM knowledge WHERE id=? AND scope LIKE ?",
                    (fact_id, f"{scope_prefix}%"),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT id, scope FROM knowledge WHERE id=?",
                    (fact_id,),
                ).fetchone()
            if row is None:
                return False
            uri = fact_uri(str(row["scope"]), int(row["id"]))
            self._cabinet_delete_node_sync(connection, str(uri))
            cursor = connection.execute(
                "DELETE FROM knowledge WHERE id=?", (int(row["id"]),)
            )
            connection.commit()
        try:
            WikiStore(self.cabinet_root).delete_leaf(uri)
        except OSError:
            pass
        return bool(cursor.rowcount)

    async def delete_fact(self, fact_id: int, *, scope_prefix: str | None = None) -> bool:
        return bool(
            await self._write(
                self._delete_fact_sync,
                int(fact_id),
                str(scope_prefix or "")[:40] or None,
            )
        )

    def _wiki(self) -> WikiStore:
        return WikiStore(self.cabinet_root)

    def _cabinet_upsert_node_sync(
        self,
        connection: sqlite3.Connection,
        *,
        uri: CabinetUri,
        is_dir: bool,
        title: str,
        l0: str,
        l1: str,
        body: str,
        now: str,
        pinned: bool = False,
        tags: str = "",
    ) -> None:
        parent = uri.parent()
        parent_s = str(parent) if parent is not None else None
        sha = hashlib.sha256(str(body or l0 or "").encode("utf-8")).hexdigest()
        connection.execute(
            """
            INSERT INTO cabinet_nodes(
                uri, parent, scope, kind, path, is_dir, title, l0, l1, body,
                sha256, tokens_l0, tokens_l1, pinned, tags, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(uri) DO UPDATE SET
                parent=excluded.parent,
                title=excluded.title,
                l0=excluded.l0,
                l1=excluded.l1,
                body=excluded.body,
                sha256=excluded.sha256,
                tokens_l0=excluded.tokens_l0,
                tokens_l1=excluded.tokens_l1,
                pinned=excluded.pinned,
                tags=excluded.tags,
                updated_at=excluded.updated_at
            """,
            (
                str(uri),
                parent_s,
                uri.scope,
                uri.kind,
                uri.normalized_path(),
                int(is_dir),
                title,
                l0,
                l1,
                body,
                sha,
                estimate_tokens(l0),
                estimate_tokens(l1),
                int(pinned),
                tags,
                now,
            ),
        )
        if self._cabinet_has_fts:
            connection.execute("DELETE FROM cabinet_fts WHERE uri=?", (str(uri),))
            connection.execute(
                "INSERT INTO cabinet_fts(title, l0, l1, body, uri) VALUES (?, ?, ?, ?, ?)",
                (title, l0, l1, body, str(uri)),
            )

    def _cabinet_delete_node_sync(
        self, connection: sqlite3.Connection, uri: str
    ) -> None:
        connection.execute("DELETE FROM cabinet_nodes WHERE uri=?", (uri,))
        if self._cabinet_has_fts:
            connection.execute("DELETE FROM cabinet_fts WHERE uri=?", (uri,))

    def _cabinet_write_fact_sync(
        self,
        connection: sqlite3.Connection,
        fact_id: int,
        scope: str,
        fact: str,
        now: str,
    ) -> None:
        uri = fact_uri(scope, fact_id)
        wiki = self._wiki()
        try:
            wiki.write_leaf(uri, fact, title=f"fact {fact_id}")
        except OSError:
            pass
        l0 = zero_llm_l0(fact)
        self._cabinet_upsert_node_sync(
            connection,
            uri=uri,
            is_dir=False,
            title=f"fact {fact_id}",
            l0=l0,
            l1="",
            body=fact,
            now=now,
        )
        parent = uri.parent()
        if parent is not None:
            self._cabinet_upsert_node_sync(
                connection,
                uri=parent,
                is_dir=True,
                title=parent.normalized_path() or parent.kind,
                l0=wiki.read_l0(parent),
                l1=wiki.read_l1(parent),
                body="",
                now=now,
            )
            kind_root = CabinetUri(scope, uri.kind, "")
            self._cabinet_upsert_node_sync(
                connection,
                uri=kind_root,
                is_dir=True,
                title=uri.kind,
                l0=wiki.read_l0(kind_root),
                l1=wiki.read_l1(kind_root),
                body="",
                now=now,
            )

    def _compile_session_turn_sync(
        self,
        session: str,
        user_text: str,
        assistant_text: str,
        now: str,
    ) -> None:
        if contains_origin(user_text) or contains_origin(assistant_text):
            return
        compiled = compile_session(
            session,
            [
                {"role": "user", "content": user_text},
                {"role": "assistant", "content": assistant_text},
            ],
            scope="global",
        )
        uri = handoff_uri("global", session)
        with self._connect() as connection:
            existing = connection.execute(
                "SELECT obs_hash FROM cabinet_handoff WHERE cwd_or_scope=?",
                (session,),
            ).fetchone()
            if existing and str(existing["obs_hash"]) == compiled["observation"]:
                return
            for event in compiled["events"]:
                body = str(event.get("body") or "")
                connection.execute(
                    """
                    INSERT INTO cabinet_events(session, kind, ts, uri, body, hash)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session,
                        str(event.get("kind") or "other"),
                        now,
                        compiled["uri"],
                        body,
                        hashlib.sha256(body.encode("utf-8")).hexdigest(),
                    ),
                )
            connection.execute(
                """
                INSERT INTO cabinet_handoff(
                    cwd_or_scope, from_seat, to_seat, state, body, obs_hash, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cwd_or_scope) DO UPDATE SET
                    from_seat=excluded.from_seat,
                    to_seat=excluded.to_seat,
                    state=excluded.state,
                    body=excluded.body,
                    obs_hash=excluded.obs_hash,
                    created_at=excluded.created_at
                """,
                (
                    session,
                    compiled["from_seat"],
                    compiled["to_seat"],
                    "open",
                    compiled["handoff"],
                    compiled["observation"],
                    now,
                ),
            )
            wiki = self._wiki()
            try:
                wiki.write_leaf(uri, compiled["handoff"], title=f"{session} handoff")
            except OSError:
                pass
            self._cabinet_upsert_node_sync(
                connection,
                uri=uri,
                is_dir=False,
                title=f"{session} handoff",
                l0=zero_llm_l0(compiled["handoff"]),
                l1="",
                body=compiled["handoff"],
                now=now,
            )
            connection.commit()

    def _scope_rows(
        self,
        connection: sqlite3.Connection,
        table: str,
        scope: str | None,
        *,
        order: str,
        limit: int,
    ) -> list[sqlite3.Row]:
        tenant_match = TENANT_SCOPE_PATTERN.match(scope or "")
        tenant_global = (
            f"{tenant_match.group(1)}:global" if tenant_match is not None else None
        )
        statements = {
            ("cabinet_nodes", "updated"): (
                "SELECT * FROM cabinet_nodes WHERE scope IN (?, ?) "
                "ORDER BY updated_at DESC LIMIT ?",
                "SELECT * FROM cabinet_nodes WHERE scope=? "
                "ORDER BY updated_at DESC LIMIT ?",
                "SELECT * FROM cabinet_nodes WHERE scope IN ('global', ?) "
                "ORDER BY updated_at DESC LIMIT ?",
                "SELECT * FROM cabinet_nodes WHERE scope='global' "
                "ORDER BY updated_at DESC LIMIT ?",
                "SELECT * FROM cabinet_nodes WHERE scope NOT GLOB ? "
                "ORDER BY updated_at DESC LIMIT ?",
            ),
            ("knowledge", "id"): (
                "SELECT * FROM knowledge WHERE scope IN (?, ?) "
                "ORDER BY id DESC LIMIT ?",
                "SELECT * FROM knowledge WHERE scope=? ORDER BY id DESC LIMIT ?",
                "SELECT * FROM knowledge WHERE scope IN ('global', ?) "
                "ORDER BY id DESC LIMIT ?",
                "SELECT * FROM knowledge WHERE scope='global' ORDER BY id DESC LIMIT ?",
                "SELECT * FROM knowledge WHERE scope NOT GLOB ? ORDER BY id DESC LIMIT ?",
            ),
        }
        key = (
            table,
            "updated" if order == "ORDER BY updated_at DESC" else "id",
        )
        sql = statements.get(key)
        if sql is None:
            raise ValueError("unsupported cabinet table")
        in_two, one, with_global, only_global, unauth = sql
        if scope and tenant_global and scope != tenant_global:
            return connection.execute(in_two, (tenant_global, scope, limit)).fetchall()
        if scope and tenant_global:
            return connection.execute(one, (tenant_global, limit)).fetchall()
        if scope and scope != "global":
            return connection.execute(with_global, (scope, limit)).fetchall()
        if scope:
            return connection.execute(only_global, (limit,)).fetchall()
        return connection.execute(unauth, (TENANT_SCOPE_GLOB, limit)).fetchall()

    def _candidate_from_node(self, row: sqlite3.Row) -> Candidate:
        tags = tuple(
            part for part in str(row["tags"] or "").split() if part
        )
        return Candidate(
            uri=str(row["uri"]),
            scope=str(row["scope"]),
            kind=str(row["kind"]),
            path=str(row["path"] or ""),
            parent_uri=str(row["parent"]) if row["parent"] else None,
            is_dir=bool(row["is_dir"]),
            l0=str(row["l0"] or ""),
            l1=str(row["l1"] or ""),
            body=str(row["body"] or ""),
            updated_at=str(row["updated_at"] or ""),
            age_days=_age_days(str(row["updated_at"] or "")),
            pinned=bool(row["pinned"]),
            tags=tags,
        )

    def _fts_ranking_sync(
        self, connection: sqlite3.Connection, query: str, allowed: set[str]
    ) -> list[str] | None:
        if not self._cabinet_has_fts or not allowed:
            return None
        terms = _terms(query)
        if not terms:
            return None
        quoted = ['"' + term.replace('"', "") + '"' for term in terms if term]
        if not quoted:
            return None
        match = " OR ".join(quoted)
        try:
            rows = connection.execute(
                "SELECT uri FROM cabinet_fts WHERE cabinet_fts MATCH ? ORDER BY rank",
                (match,),
            ).fetchall()
        except sqlite3.OperationalError:
            return None
        return [str(row["uri"]) for row in rows if str(row["uri"]) in allowed]

    def _walk_cabinet_sync(
        self, query: str, scope: str | None, budget: int
    ) -> WalkResult:
        qid = cabinet_qid(query, scope)
        with self._connect() as connection:
            rows = self._scope_rows(
                connection,
                "cabinet_nodes",
                scope,
                order="ORDER BY updated_at DESC",
                limit=400,
            )
            candidates = [self._candidate_from_node(row) for row in rows]
            if not candidates:
                facts = self._scope_rows(
                    connection,
                    "knowledge",
                    scope,
                    order="ORDER BY id DESC",
                    limit=400,
                )
                for fact in facts:
                    uri = fact_uri(str(fact["scope"]), int(fact["id"]))
                    body = str(fact["fact"] or "")
                    candidates.append(
                        Candidate(
                            uri=str(uri),
                            scope=str(fact["scope"]),
                            kind="memories",
                            path=uri.normalized_path(),
                            parent_uri=str(uri.parent()) if uri.parent() else None,
                            is_dir=False,
                            l0=zero_llm_l0(body),
                            l1="",
                            body=body,
                            updated_at=str(fact["created_at"] or ""),
                            age_days=_age_days(str(fact["created_at"] or "")),
                        )
                    )
            allowed = {item.uri for item in candidates}
            fts_ranking = self._fts_ranking_sync(connection, query, allowed)
            result = walk(
                query,
                candidates,
                qid=qid,
                budget=max(1, int(budget)),
                fts_ranking=fts_ranking,
            )
            connection.execute(
                """
                INSERT INTO cabinet_traj(qid, query, gamma_json, picked_uris, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(qid) DO UPDATE SET
                    query=excluded.query,
                    gamma_json=excluded.gamma_json,
                    picked_uris=excluded.picked_uris,
                    created_at=excluded.created_at
                """,
                (
                    result.qid,
                    query,
                    json.dumps(result.trajectory, ensure_ascii=False),
                    json.dumps([hit.uri for hit in result.hits], ensure_ascii=False),
                    utc_now(),
                ),
            )
            connection.commit()
        return result

    async def walk_cabinet(
        self,
        query: str,
        *,
        scope: str | None = None,
        budget: int = 2000,
    ) -> WalkResult:
        text = str(query or "").strip()
        if not text:
            raise ValueError("query must not be empty")
        scope_value = normalize_scope(scope) if scope else None
        return await self._write(
            self._walk_cabinet_sync, text, scope_value, max(1, int(budget))
        )

    def _load_trajectory_sync(self, qid: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT qid, query, gamma_json, picked_uris, created_at "
                "FROM cabinet_traj WHERE qid=?",
                (qid,),
            ).fetchone()
        if row is None:
            return None
        try:
            gamma = json.loads(row["gamma_json"])
        except json.JSONDecodeError:
            gamma = []
        try:
            picked = json.loads(row["picked_uris"])
        except json.JSONDecodeError:
            picked = []
        return {
            "qid": str(row["qid"]),
            "query": str(row["query"]),
            "trajectory": gamma if isinstance(gamma, list) else [],
            "picked_uris": picked if isinstance(picked, list) else [],
            "created_at": str(row["created_at"]),
        }

    async def load_trajectory(self, qid: str) -> dict[str, Any] | None:
        token = str(qid or "").strip()
        if not token:
            raise ValueError("qid is required")
        return await self._read(self._load_trajectory_sync, token)

    def _guard_cabinet_uri(self, uri: CabinetUri, scope_prefix: str | None) -> None:
        if TENANT_SCOPE_PATTERN.match(uri.scope):
            prefix = str(scope_prefix or "")
            if not prefix or not uri.scope.startswith(prefix):
                raise ValueError("cabinet uri is outside the caller tenant")

    def _cabinet_ls_sync(
        self, uri_value: str, scope_prefix: str | None
    ) -> list[dict[str, Any]]:
        uri = parse_uri(uri_value)
        self._guard_cabinet_uri(uri, scope_prefix)
        directory = self._wiki().node_dir(uri)
        if not directory.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for child in sorted(directory.iterdir()):
            if child.name.startswith(".") or child.name in {".abstract.md", ".overview.md"}:
                continue
            if child.suffix == ".md" and child.is_file():
                items.append(
                    {
                        "name": child.stem,
                        "is_dir": False,
                        "l0": zero_llm_l0(child.read_text(encoding="utf-8"), limit=40),
                    }
                )
            elif child.is_dir():
                sidecar = child / ".abstract.md"
                items.append(
                    {
                        "name": child.name,
                        "is_dir": True,
                        "l0": sidecar.read_text(encoding="utf-8").strip()
                        if sidecar.is_file()
                        else "",
                    }
                )
        return items

    async def cabinet_ls(
        self, uri: str, *, scope_prefix: str | None = None
    ) -> list[dict[str, Any]]:
        return list(
            await self._read(
                self._cabinet_ls_sync,
                str(uri),
                str(scope_prefix or "")[:40] or None,
            )
        )

    def _cabinet_read_sync(
        self, uri_value: str, layer: int, scope_prefix: str | None
    ) -> dict[str, Any]:
        uri = parse_uri(uri_value)
        self._guard_cabinet_uri(uri, scope_prefix)
        wiki = self._wiki()
        if layer <= 0:
            text = wiki.read_l0(uri)
        elif layer == 1:
            text = wiki.read_l1(uri)
        else:
            text = wiki.read_leaf(uri)
        return {"uri": str(uri), "layer": int(layer), "text": text}

    async def cabinet_read(
        self, uri: str, *, layer: int = 0, scope_prefix: str | None = None
    ) -> dict[str, Any]:
        bounded = max(0, min(int(layer), 2))
        return dict(
            await self._read(
                self._cabinet_read_sync,
                str(uri),
                bounded,
                str(scope_prefix or "")[:40] or None,
            )
        )

    def _write_peer_last_job_sync(
        self, seat: str, body: str, scope: str, next_step: str, now: str
    ) -> str:
        uri = peer_last_job_uri(scope, seat)
        markdown = peer_last_job_markdown(seat, body, next_step=next_step)
        wiki = self._wiki()
        wiki.write_leaf(uri, markdown, title=f"{seat} last-job")
        with self._connect() as connection:
            self._cabinet_upsert_node_sync(
                connection,
                uri=uri,
                is_dir=False,
                title=f"{seat} last-job",
                l0=zero_llm_l0(markdown),
                l1="",
                body=markdown,
                now=now,
            )
            parent = uri.parent()
            if parent is not None:
                self._cabinet_upsert_node_sync(
                    connection,
                    uri=parent,
                    is_dir=True,
                    title=seat,
                    l0=wiki.read_l0(parent),
                    l1=wiki.read_l1(parent),
                    body="",
                    now=now,
                )
            connection.commit()
        return str(uri)

    async def write_peer_last_job(
        self,
        seat: str,
        body: str,
        *,
        scope: str = "global",
        next_step: str = "",
    ) -> str:
        name = str(seat or "").strip()
        if not name:
            raise ValueError("seat is required")
        text = str(body or "").strip()
        if not text:
            raise ValueError("last-job body must not be empty")
        if contains_origin(text) or contains_origin(str(next_step or "")):
            raise ValueError("last-job must not contain cabinet origin markers")
        return str(
            await self._write(
                self._write_peer_last_job_sync,
                name,
                text,
                normalize_scope(scope),
                str(next_step or ""),
                utc_now(),
            )
        )

    def _save_telemetry_sync(self, row: dict[str, Any]) -> int:
        safe_metadata = json.dumps(
            redact_json_value(row.get("metadata") or {}),
            separators=(",", ":"),
            sort_keys=True,
        )
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO telemetry(
                    created_at, session_name, caller, request_kind, route, requested_plane,
                    resolved_plane, model, success, verified, latency_ms,
                    cost_usd, fallback_reason, stop_reason, metadata
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    utc_now(),
                    str(row.get("session_name") or "")[:160] or None,
                    str(row.get("caller") or "anonymous")[:160],
                    str(row.get("request_kind") or "agent")[:80],
                    str(row.get("route") or "")[:80] or None,
                    str(row.get("requested_plane") or "")[:24] or None,
                    str(row.get("resolved_plane") or "")[:24] or None,
                    str(row.get("model") or "")[:160] or None,
                    None if row.get("success") is None else int(bool(row.get("success"))),
                    int(bool(row.get("verified"))),
                    max(0, int(row.get("latency_ms") or 0)),
                    max(0.0, float(row.get("cost_usd") or 0.0)),
                    redact_secrets(row.get("fallback_reason") or "")[:120] or None,
                    redact_secrets(row.get("stop_reason") or "")[:80] or None,
                    safe_metadata,
                ),
            )
            self._prune_retention_connection(connection)
            connection.commit()
        return int(cursor.lastrowid)

    async def save_telemetry(self, row: dict[str, Any]) -> int:
        return int(await self._write(self._save_telemetry_sync, dict(row)))

    def _get_caller_cost_today_sync(self, caller: str, day_start: str) -> float:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) FROM telemetry "
                "WHERE caller=? AND created_at>=?",
                (caller, day_start),
            ).fetchone()
        return float(row[0] if row and row[0] is not None else 0.0)

    async def get_caller_cost_today(self, caller: str) -> float:
        """Return this UTC day's exact-principal telemetry spend."""
        normalized = str(caller or "").strip()
        if not normalized or len(normalized) > 160:
            raise ValueError("caller must be 1-160 characters")
        day_start = datetime.now(UTC).replace(
            hour=0, minute=0, second=0, microsecond=0
        ).isoformat()
        return float(
            await self._read(
                self._get_caller_cost_today_sync,
                normalized,
                day_start,
            )
        )

    @staticmethod
    def _expire_spend_guard_reservations_connection(
        connection: sqlite3.Connection,
        *,
        now: str,
    ) -> int:
        """Turn abandoned pending reservations into explicit unknown spend."""
        changed = connection.execute(
            """
            UPDATE spend_guard_reservations
            SET status='unknown', actual_ticks=NULL,
                unknown_reason='stale_reservation', updated_at=?
            WHERE status='pending' AND expires_at<=?
            """,
            (now, now),
        )
        return max(0, int(changed.rowcount))

    @staticmethod
    def _ensure_spend_guard_telemetry_baseline_connection(
        connection: sqlite3.Connection,
        *,
        scope: str,
        utc_day: str,
        telemetry_caller: str | None,
        now: str,
    ) -> int:
        """Snapshot pre-guard telemetry exactly once for one hosted scope/day."""
        existing = connection.execute(
            """
            SELECT telemetry_caller, baseline_ticks
            FROM spend_guard_telemetry_baselines
            WHERE scope=? AND utc_day=?
            """,
            (scope, utc_day),
        ).fetchone()
        if existing is not None:
            if (
                telemetry_caller is not None
                and str(existing["telemetry_caller"]) != telemetry_caller
            ):
                raise ValueError("spend guard baseline caller does not match its scope")
            return int(existing["baseline_ticks"])
        if telemetry_caller is None:
            return 0

        day_start = datetime.fromisoformat(utc_day).replace(tzinfo=UTC)
        day_end = day_start + timedelta(days=1)
        first_guard = connection.execute(
            """
            SELECT MIN(created_at)
            FROM spend_guard_reservations
            WHERE scope=? AND utc_day=?
            """,
            (scope, utc_day),
        ).fetchone()
        telemetry_upper_bound = day_end
        if first_guard is not None and first_guard[0]:
            try:
                first_guard_at = datetime.fromisoformat(str(first_guard[0]))
            except ValueError as exc:
                raise RuntimeError(
                    "spend guard reservation has an invalid creation timestamp"
                ) from exc
            if first_guard_at.tzinfo is None:
                raise RuntimeError(
                    "spend guard reservation creation timestamp has no timezone"
                )
            first_guard_at = first_guard_at.astimezone(UTC)
            telemetry_upper_bound = min(
                day_end,
                max(day_start, first_guard_at),
            )
        telemetry = connection.execute(
            """
            SELECT COALESCE(SUM(cost_usd), 0), COALESCE(MAX(id), 0)
            FROM telemetry
            WHERE caller=? AND created_at>=? AND created_at<?
            """,
            (
                telemetry_caller,
                day_start.isoformat(),
                telemetry_upper_bound.isoformat(),
            ),
        ).fetchone()
        baseline_ticks = _spend_guard_ticks(
            telemetry[0] if telemetry is not None else 0,
            field="telemetry_baseline_usd",
            rounding=ROUND_CEILING,
        )
        source_max_id = int(telemetry[1] if telemetry is not None else 0)
        connection.execute(
            """
            INSERT INTO spend_guard_telemetry_baselines(
                scope, utc_day, telemetry_caller, baseline_ticks,
                source_max_telemetry_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                scope,
                utc_day,
                telemetry_caller,
                baseline_ticks,
                source_max_id,
                now,
            ),
        )
        return baseline_ticks

    @staticmethod
    def _spend_guard_totals_connection(
        connection: sqlite3.Connection,
        *,
        scope: str,
        utc_day: str,
    ) -> tuple[int, int, int]:
        totals = connection.execute(
            """
            SELECT
                COALESCE((
                    SELECT baseline_ticks
                    FROM spend_guard_telemetry_baselines
                    WHERE scope=? AND utc_day=?
                ), 0)
                + COALESCE(SUM(
                    CASE
                        WHEN status='reconciled' AND actual_ticks IS NOT NULL
                            THEN actual_ticks
                        ELSE 0
                    END
                ), 0) AS committed_ticks,
                COALESCE(SUM(
                    CASE WHEN status='pending' THEN reserved_ticks ELSE 0 END
                ), 0) AS pending_ticks,
                COALESCE(SUM(
                    CASE
                        WHEN status='unknown'
                            OR (status='reconciled' AND actual_ticks IS NULL)
                            THEN 1
                        ELSE 0
                    END
                ), 0) AS unknown_count
            FROM spend_guard_reservations
            WHERE scope=? AND utc_day=?
            """,
            (scope, utc_day, scope, utc_day),
        ).fetchone()
        if totals is None:  # pragma: no cover - aggregate always returns one row
            return 0, 0, 0
        return (
            int(totals["committed_ticks"] or 0),
            int(totals["pending_ticks"] or 0),
            int(totals["unknown_count"] or 0),
        )

    @staticmethod
    def _spend_guard_admission_payload(
        *,
        reservation_id: str,
        scope: str,
        utc_day: str,
        status: str,
        reservation_mode: str,
        limit_ticks: int,
        reserved_ticks: int,
        committed_ticks: int,
        pending_ticks: int,
        unknown_count: int,
        admitted: bool,
        created: bool,
        reason: str | None,
        expires_at: str | None,
    ) -> dict[str, Any]:
        accounted_ticks = committed_ticks + pending_ticks
        remaining_ticks = max(0, limit_ticks - accounted_ticks)
        return {
            "reservation_id": reservation_id,
            "scope": scope,
            "utc_day": utc_day,
            "status": status,
            "reservation_mode": reservation_mode,
            "admitted": admitted,
            # Only a newly created pending reservation authorizes one provider call.
            "execute_provider": bool(admitted and created and status == "pending"),
            "created": created,
            "reason": reason,
            "limit_usd": _spend_guard_usd(limit_ticks),
            "reserved_usd": _spend_guard_usd(reserved_ticks),
            "committed_usd": _spend_guard_usd(committed_ticks),
            "pending_usd": _spend_guard_usd(pending_ticks),
            "remaining_usd": _spend_guard_usd(remaining_ticks),
            "unknown_count": unknown_count,
            "expires_at": expires_at,
        }

    def _reserve_spend_guard_sync(
        self,
        reservation_id: str,
        scope: str,
        limit_ticks: int,
        requested_ticks: int | None,
        reservation_mode: str,
        stale_after_seconds: int,
        telemetry_baseline_caller: str | None,
    ) -> dict[str, Any]:
        instant, now, utc_day = _spend_guard_clock()
        expires_at = (instant + timedelta(seconds=stale_after_seconds)).isoformat()
        with self._connect() as connection:
            # The write lock must be acquired before totals are read. BEGIN IMMEDIATE
            # provides that property across processes, not merely within this object.
            connection.execute("BEGIN IMMEDIATE")
            self._expire_spend_guard_reservations_connection(connection, now=now)
            existing = connection.execute(
                """
                SELECT reservation_id, scope, utc_day, status, limit_ticks,
                       reserved_ticks, reservation_mode, expires_at, unknown_reason
                FROM spend_guard_reservations
                WHERE reservation_id=?
                """,
                (reservation_id,),
            ).fetchone()
            if existing is not None:
                existing_scope = str(existing["scope"])
                existing_day = str(existing["utc_day"])
                existing_reserved = int(existing["reserved_ticks"])
                existing_mode = str(existing["reservation_mode"] or "fixed")
                if (
                    existing_scope != scope
                    or existing_mode != reservation_mode
                    or (
                        reservation_mode == "fixed"
                        and existing_reserved != requested_ticks
                    )
                ):
                    raise ValueError(
                        "reservation_id is already bound to a different spend attempt"
                    )
                self._ensure_spend_guard_telemetry_baseline_connection(
                    connection,
                    scope=scope,
                    utc_day=existing_day,
                    telemetry_caller=telemetry_baseline_caller,
                    now=now,
                )
                status = str(existing["status"])
                committed, pending, unknown = self._spend_guard_totals_connection(
                    connection,
                    scope=scope,
                    utc_day=existing_day,
                )
                admitted = status in {"pending", "reconciled"}
                reason = (
                    "reservation_exists"
                    if admitted
                    else str(existing["unknown_reason"] or "unknown_cost")
                )
                return self._spend_guard_admission_payload(
                    reservation_id=reservation_id,
                    scope=scope,
                    utc_day=existing_day,
                    status=status,
                    reservation_mode=existing_mode,
                    limit_ticks=int(existing["limit_ticks"]),
                    reserved_ticks=existing_reserved,
                    committed_ticks=committed,
                    pending_ticks=pending,
                    unknown_count=unknown,
                    admitted=admitted,
                    created=False,
                    reason=reason,
                    expires_at=str(existing["expires_at"]),
                )

            self._ensure_spend_guard_telemetry_baseline_connection(
                connection,
                scope=scope,
                utc_day=utc_day,
                telemetry_caller=telemetry_baseline_caller,
                now=now,
            )
            committed, pending, unknown = self._spend_guard_totals_connection(
                connection,
                scope=scope,
                utc_day=utc_day,
            )
            if reservation_mode == "remaining":
                reserved_ticks = max(0, limit_ticks - committed - pending)
            elif requested_ticks is not None:
                reserved_ticks = requested_ticks
            else:  # pragma: no cover - validated before the transaction
                raise RuntimeError("fixed spend reservation is missing its amount")
            if unknown:
                return self._spend_guard_admission_payload(
                    reservation_id=reservation_id,
                    scope=scope,
                    utc_day=utc_day,
                    status="denied",
                    reservation_mode=reservation_mode,
                    limit_ticks=limit_ticks,
                    reserved_ticks=reserved_ticks,
                    committed_ticks=committed,
                    pending_ticks=pending,
                    unknown_count=unknown,
                    admitted=False,
                    created=False,
                    reason="unknown_cost",
                    expires_at=None,
                )
            if reservation_mode == "remaining" and pending > 0:
                return self._spend_guard_admission_payload(
                    reservation_id=reservation_id,
                    scope=scope,
                    utc_day=utc_day,
                    status="denied",
                    reservation_mode=reservation_mode,
                    limit_ticks=limit_ticks,
                    reserved_ticks=reserved_ticks,
                    committed_ticks=committed,
                    pending_ticks=pending,
                    unknown_count=0,
                    admitted=False,
                    created=False,
                    reason="scope_busy",
                    expires_at=None,
                )
            if (
                reserved_ticks <= 0
                or committed + pending + reserved_ticks > limit_ticks
            ):
                return self._spend_guard_admission_payload(
                    reservation_id=reservation_id,
                    scope=scope,
                    utc_day=utc_day,
                    status="denied",
                    reservation_mode=reservation_mode,
                    limit_ticks=limit_ticks,
                    reserved_ticks=reserved_ticks,
                    committed_ticks=committed,
                    pending_ticks=pending,
                    unknown_count=0,
                    admitted=False,
                    created=False,
                    reason="limit_reached",
                    expires_at=None,
                )

            row_count = connection.execute(
                """
                SELECT COUNT(*)
                FROM spend_guard_reservations
                WHERE scope=? AND utc_day=?
                """,
                (scope, utc_day),
            ).fetchone()
            if int(row_count[0] if row_count is not None else 0) >= (
                SPEND_GUARD_MAX_ROWS_PER_SCOPE_DAY
            ):
                return self._spend_guard_admission_payload(
                    reservation_id=reservation_id,
                    scope=scope,
                    utc_day=utc_day,
                    status="denied",
                    reservation_mode=reservation_mode,
                    limit_ticks=limit_ticks,
                    reserved_ticks=reserved_ticks,
                    committed_ticks=committed,
                    pending_ticks=pending,
                    unknown_count=0,
                    admitted=False,
                    created=False,
                    reason="ledger_capacity",
                    expires_at=None,
                )

            connection.execute(
                """
                INSERT INTO spend_guard_reservations(
                    reservation_id, scope, utc_day, status, limit_ticks,
                    reserved_ticks, reservation_mode, actual_ticks, created_at,
                    expires_at, reconciled_at, updated_at, unknown_reason
                ) VALUES (?, ?, ?, 'pending', ?, ?, ?, NULL, ?, ?, NULL, ?, NULL)
                """,
                (
                    reservation_id,
                    scope,
                    utc_day,
                    limit_ticks,
                    reserved_ticks,
                    reservation_mode,
                    now,
                    expires_at,
                    now,
                ),
            )
            pending += reserved_ticks
            return self._spend_guard_admission_payload(
                reservation_id=reservation_id,
                scope=scope,
                utc_day=utc_day,
                status="pending",
                reservation_mode=reservation_mode,
                limit_ticks=limit_ticks,
                reserved_ticks=reserved_ticks,
                committed_ticks=committed,
                pending_ticks=pending,
                unknown_count=0,
                admitted=True,
                created=True,
                reason=None,
                expires_at=expires_at,
            )

    async def reserve_spend_guard(
        self,
        *,
        reservation_id: str,
        scope: str,
        limit_usd: float,
        reserve_usd: float | None = None,
        stale_after_seconds: int,
        reserve_remaining: bool = False,
        telemetry_baseline_caller: str | None = None,
    ) -> dict[str, Any]:
        """Atomically reserve fixed dollars or the scope's remaining UTC-day budget.

        Fixed mode remains the default and requires ``reserve_usd``. In remaining
        mode, the write transaction reserves every currently uncommitted tick, so
        at most one attempt per scope can be pending. Neither mode is a provider-
        enforced ceiling: one call can still exceed its reservation or remaining
        budget. Reconciliation records that overshoot and blocks later admissions.
        """
        normalized_id = _validated_spend_guard_identity(
            reservation_id, "reservation_id"
        )
        normalized_scope = _validated_spend_guard_identity(scope, "scope")
        normalized_baseline_caller = (
            _validated_spend_guard_identity(
                telemetry_baseline_caller,
                "telemetry_baseline_caller",
            )
            if telemetry_baseline_caller is not None
            else None
        )
        limit_ticks = _spend_guard_ticks(
            limit_usd,
            field="limit_usd",
            rounding=ROUND_FLOOR,
        )
        if reserve_remaining:
            if reserve_usd is not None:
                raise ValueError(
                    "reserve_usd must be omitted when reserve_remaining is true"
                )
            requested_ticks = None
            reservation_mode = "remaining"
        else:
            if reserve_usd is None:
                raise ValueError("reserve_usd is required for a fixed reservation")
            requested_ticks = _spend_guard_ticks(
                reserve_usd,
                field="reserve_usd",
                rounding=ROUND_CEILING,
                require_positive=True,
            )
            reservation_mode = "fixed"
        stale_seconds = _validated_spend_guard_stale_seconds(stale_after_seconds)
        return dict(
            await self._write(
                self._reserve_spend_guard_sync,
                normalized_id,
                normalized_scope,
                limit_ticks,
                requested_ticks,
                reservation_mode,
                stale_seconds,
                normalized_baseline_caller,
            )
        )

    def _reconcile_spend_guard_sync(
        self,
        reservation_id: str,
        actual_ticks: int | None,
        unknown_reason: str,
        resolve_unknown: bool,
        expected_scope: str | None,
    ) -> dict[str, Any]:
        _, now, _ = _spend_guard_clock()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._expire_spend_guard_reservations_connection(connection, now=now)
            row = connection.execute(
                """
                SELECT reservation_id, scope, utc_day, status, limit_ticks,
                       reserved_ticks, reservation_mode, actual_ticks,
                       expires_at, unknown_reason
                FROM spend_guard_reservations
                WHERE reservation_id=?
                """,
                (reservation_id,),
            ).fetchone()
            if row is None:
                raise ValueError("spend guard reservation was not found")
            if expected_scope is not None and str(row["scope"]) != expected_scope:
                raise ValueError("spend guard reservation belongs to another scope")

            current_status = str(row["status"])
            current_actual = row["actual_ticks"]
            if current_status == "reconciled":
                if (
                    actual_ticks is None
                    or current_actual is not None
                    and int(current_actual) == actual_ticks
                ):
                    pass
                else:
                    connection.execute(
                        """
                        UPDATE spend_guard_reservations
                        SET status='unknown', actual_ticks=NULL,
                            unknown_reason='conflicting_reconciliation', updated_at=?
                        WHERE reservation_id=?
                        """,
                        (now, reservation_id),
                    )
            elif current_status == "unknown" and not resolve_unknown:
                # Unknown is fail-closed and sticky. Ordinary terminal-path
                # retries cannot clear it; only the explicit authoritative
                # resolution API below may do so.
                pass
            elif actual_ticks is None:
                connection.execute(
                    """
                    UPDATE spend_guard_reservations
                    SET status='unknown', actual_ticks=NULL, unknown_reason=?,
                        reconciled_at=?, updated_at=?
                    WHERE reservation_id=?
                    """,
                    (unknown_reason, now, now, reservation_id),
                )
            else:
                # A late authoritative amount may resolve a stale/unknown reservation.
                connection.execute(
                    """
                    UPDATE spend_guard_reservations
                    SET status='reconciled', actual_ticks=?, unknown_reason=NULL,
                        reconciled_at=?, updated_at=?
                    WHERE reservation_id=?
                    """,
                    (actual_ticks, now, now, reservation_id),
                )

            resolved = connection.execute(
                """
                SELECT scope, utc_day, status, limit_ticks, reserved_ticks,
                       reservation_mode, actual_ticks, expires_at, unknown_reason
                FROM spend_guard_reservations
                WHERE reservation_id=?
                """,
                (reservation_id,),
            ).fetchone()
            if resolved is None:  # pragma: no cover - same-transaction invariant
                raise RuntimeError("spend guard reservation disappeared")
            scope = str(resolved["scope"])
            utc_day = str(resolved["utc_day"])
            committed, pending, unknown = self._spend_guard_totals_connection(
                connection,
                scope=scope,
                utc_day=utc_day,
            )
            status = str(resolved["status"])
            reason = (
                str(resolved["unknown_reason"] or "unknown_cost")
                if status == "unknown"
                else None
            )
            return self._spend_guard_admission_payload(
                reservation_id=reservation_id,
                scope=scope,
                utc_day=utc_day,
                status=status,
                reservation_mode=str(resolved["reservation_mode"] or "fixed"),
                limit_ticks=int(resolved["limit_ticks"]),
                reserved_ticks=int(resolved["reserved_ticks"]),
                committed_ticks=committed,
                pending_ticks=pending,
                unknown_count=unknown,
                admitted=status == "reconciled",
                created=False,
                reason=reason,
                expires_at=str(resolved["expires_at"]),
            )

    async def reconcile_spend_guard(
        self,
        *,
        reservation_id: str,
        actual_cost_usd: float | None,
        unknown_reason: str = "provider_cost_unavailable",
        expected_scope: str | None = None,
    ) -> dict[str, Any]:
        """Idempotently replace one reservation with known or unknown actual cost.

        Unknown cost is durable and fail-closed for the reservation's scope/day.
        A later authoritative amount may resolve it. A contradictory second known
        amount marks the reservation unknown instead of choosing one silently.
        """
        normalized_id = _validated_spend_guard_identity(
            reservation_id, "reservation_id"
        )
        normalized_scope = (
            _validated_spend_guard_identity(expected_scope, "expected_scope")
            if expected_scope is not None
            else None
        )
        if not re.fullmatch(r"[a-z0-9_:-]{1,80}", str(unknown_reason or "")):
            raise ValueError("unknown_reason must be a bounded machine label")
        actual_ticks: int | None
        if actual_cost_usd is None:
            actual_ticks = None
        else:
            try:
                actual_ticks = _spend_guard_ticks(
                    actual_cost_usd,
                    field="actual_cost_usd",
                    rounding=ROUND_CEILING,
                )
            except ValueError:
                actual_ticks = None
                unknown_reason = "invalid_actual_cost"
        return dict(
            await self._write(
                self._reconcile_spend_guard_sync,
                normalized_id,
                actual_ticks,
                str(unknown_reason),
                False,
                normalized_scope,
            )
        )

    async def resolve_spend_guard_unknown(
        self,
        *,
        reservation_id: str,
        authoritative_cost_usd: float,
    ) -> dict[str, Any]:
        """Resolve a fail-closed unknown row from an authoritative cost result.

        This is deliberately separate from normal reconciliation so duplicate,
        contradictory, or delayed terminal handlers cannot silently reopen the
        spend guard. Callers must establish the provider result's authority.
        """
        normalized_id = _validated_spend_guard_identity(
            reservation_id, "reservation_id"
        )
        actual_ticks = _spend_guard_ticks(
            authoritative_cost_usd,
            field="authoritative_cost_usd",
            rounding=ROUND_CEILING,
        )
        return dict(
            await self._write(
                self._reconcile_spend_guard_sync,
                normalized_id,
                actual_ticks,
                "authoritative_resolution",
                True,
                None,
            )
        )

    def _spend_guard_status_sync(self, scope: str) -> dict[str, Any]:
        _, now, utc_day = _spend_guard_clock()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            expired = self._expire_spend_guard_reservations_connection(
                connection,
                now=now,
            )
            committed, pending, unknown = self._spend_guard_totals_connection(
                connection,
                scope=scope,
                utc_day=utc_day,
            )
            return {
                "scope": scope,
                "utc_day": utc_day,
                "committed_usd": _spend_guard_usd(committed),
                "pending_usd": _spend_guard_usd(pending),
                "unknown_count": unknown,
                "blocked_unknown": bool(unknown),
                "expired_reservations_marked_unknown": expired,
            }

    async def spend_guard_status(self, *, scope: str) -> dict[str, Any]:
        """Return current UTC-day durable guard totals, expiring stale attempts."""
        normalized_scope = _validated_spend_guard_identity(scope, "scope")
        return dict(await self._write(self._spend_guard_status_sync, normalized_scope))

    def _reclassify_telemetry_error_sync(
        self,
        telemetry_id: int,
        latency_ms: int,
        fallback_reason: str,
        error_type: str,
        incurred_attempts: list[dict[str, Any]],
    ) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT metadata FROM telemetry WHERE id=?", (telemetry_id,)
            ).fetchone()
            if row is None:
                return False
            try:
                metadata = json.loads(row["metadata"] or "{}")
            except json.JSONDecodeError:
                metadata = {}
            if not isinstance(metadata, dict):
                metadata = {}
            metadata["post_provider_error"] = {
                "error_type": str(error_type or "Error")[:160],
                "incurred_attempts": incurred_attempts,
            }
            connection.execute(
                """
                UPDATE telemetry
                SET route='error', success=0, verified=1, latency_ms=?,
                    fallback_reason=?, stop_reason='error', metadata=?
                WHERE id=?
                """,
                (
                    max(0, int(latency_ms)),
                    redact_secrets(fallback_reason or "")[:120] or None,
                    json.dumps(
                        redact_json_value(metadata),
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                    telemetry_id,
                ),
            )
            connection.commit()
        return True

    async def reclassify_telemetry_error(
        self,
        telemetry_id: int,
        *,
        latency_ms: int,
        fallback_reason: str,
        error_type: str,
        incurred_attempts: list[dict[str, Any]],
    ) -> bool:
        return bool(
            await self._write(
                self._reclassify_telemetry_error_sync,
                int(telemetry_id),
                int(latency_ms),
                fallback_reason,
                error_type,
                incurred_attempts,
            )
        )

    def _save_agent_job_sync(
        self,
        job_id: str,
        status: str,
        payload: str | None,
        owner: str | None,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO agent_jobs (job_id, created_at, status, payload, owner) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(job_id) DO UPDATE SET "
                "created_at=excluded.created_at, status=excluded.status, "
                "payload=excluded.payload, owner=COALESCE(agent_jobs.owner, excluded.owner)",
                (job_id, utc_now(), status, payload, owner),
            )
            self._prune_retention_connection(connection)
            connection.commit()

    async def save_agent_job(
        self,
        job_id: str,
        status: str,
        payload: dict[str, Any] | None = None,
        *,
        owner: str | None = None,
    ) -> None:
        encoded = (
            json.dumps(
                _durable_agent_payload(payload), separators=(",", ":"), default=str
            )
            if payload is not None
            else None
        )
        await self._write(
            self._save_agent_job_sync,
            job_id,
            status,
            encoded,
            str(owner or "")[:160] or None,
        )

    def _load_agent_job_sync(
        self, job_id: str, owner: str | None
    ) -> dict[str, Any] | None:
        with self._connect() as connection:
            if owner:
                row = connection.execute(
                    "SELECT status, payload, owner FROM agent_jobs "
                    "WHERE job_id=? AND owner=?",
                    (job_id, owner),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT status, payload, owner FROM agent_jobs WHERE job_id=?",
                    (job_id,),
                ).fetchone()
        if row is None:
            return None
        payload: dict[str, Any] | None = None
        if row["payload"]:
            try:
                decoded = json.loads(row["payload"])
                payload = decoded if isinstance(decoded, dict) else None
            except json.JSONDecodeError:
                payload = None
        return {
            "status": str(row["status"]),
            "payload": payload,
        }

    async def load_agent_job(
        self, job_id: str, *, owner: str | None = None
    ) -> dict[str, Any] | None:
        return await self._read(
            self._load_agent_job_sync,
            job_id,
            str(owner or "")[:160] or None,
        )

    def _mirror_mission_result_sync(
        self,
        mission_id: str,
        expect_status: str,
        expect_checkpoint_version: int,
        expect_lease_generation: int,
        job_id: str,
        job_status: str,
        autonomy_status: str,
        encoded_payload: str,
    ) -> bool:
        now = utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            mission = connection.execute(
                "SELECT status, job_id, checkpoint_version, lease_generation "
                "FROM missions WHERE mission_id=?",
                (mission_id,),
            ).fetchone()
            if (
                mission is None
                or str(mission["status"] or "") != expect_status
                or str(mission["job_id"] or "") != job_id
                or int(mission["checkpoint_version"] or 0)
                != int(expect_checkpoint_version)
                or int(mission["lease_generation"] or 0)
                != int(expect_lease_generation)
            ):
                connection.rollback()
                return False
            connection.execute(
                "INSERT INTO agent_jobs(job_id, created_at, status, payload) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(job_id) DO UPDATE SET "
                "created_at=excluded.created_at, status=excluded.status, "
                "payload=excluded.payload",
                (job_id, now, job_status, encoded_payload),
            )
            connection.execute(
                "UPDATE autonomy_jobs SET status=?, updated_at=? WHERE job_id=?",
                (autonomy_status, now, job_id),
            )
            self._prune_retention_connection(connection)
            connection.commit()
        return True

    async def mirror_mission_result(
        self,
        mission_id: str,
        *,
        expect_status: str,
        expect_checkpoint_version: int,
        expect_lease_generation: int,
        job_id: str,
        job_status: str,
        autonomy_status: str,
        payload: dict[str, Any],
    ) -> bool:
        encoded = json.dumps(
            _durable_agent_payload(payload), separators=(",", ":"), default=str
        )
        return bool(
            await self._write(
                self._mirror_mission_result_sync,
                mission_id,
                expect_status,
                int(expect_checkpoint_version),
                int(expect_lease_generation),
                job_id,
                job_status,
                autonomy_status,
                encoded,
            )
        )

    def _record_benchmark_result_sync(
        self,
        telemetry_id: int,
        success: bool,
        note: str,
        caller: str | None,
    ) -> bool:
        with self._connect() as connection:
            if caller:
                row = connection.execute(
                    "SELECT metadata FROM telemetry WHERE id=? AND caller=?",
                    (telemetry_id, caller),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT metadata FROM telemetry WHERE id=?", (telemetry_id,)
                ).fetchone()
            if row is None:
                return False
            try:
                metadata = json.loads(row["metadata"] or "{}")
            except json.JSONDecodeError:
                metadata = {}
            if not isinstance(metadata, dict):
                metadata = {}
            metadata["benchmark_feedback"] = {
                "success": bool(success),
                "note": redact_secrets(note).strip()[:1000],
                "recorded_at": utc_now(),
            }
            encoded = json.dumps(
                redact_json_value(metadata), separators=(",", ":"), sort_keys=True
            )
            if caller:
                connection.execute(
                    "UPDATE telemetry SET success=?, verified=1, metadata=? "
                    "WHERE id=? AND caller=?",
                    (int(bool(success)), encoded, telemetry_id, caller),
                )
            else:
                connection.execute(
                    "UPDATE telemetry SET success=?, verified=1, metadata=? WHERE id=?",
                    (int(bool(success)), encoded, telemetry_id),
                )
            connection.commit()
        return True

    async def record_benchmark_result(
        self,
        telemetry_id: int,
        success: bool,
        note: str = "",
        *,
        caller: str | None = None,
    ) -> bool:
        return bool(
            await self._write(
                self._record_benchmark_result_sync,
                int(telemetry_id),
                bool(success),
                note,
                str(caller or "")[:160] or None,
            )
        )

    def _telemetry_summary_sync(
        self, limit: int, caller: str | None
    ) -> dict[str, Any]:
        with self._connect() as connection:
            if caller:
                rows = connection.execute(
                    "SELECT * FROM telemetry WHERE caller=? "
                    "ORDER BY id DESC LIMIT ?",
                    (caller, limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM telemetry ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        items = [dict(row) for row in rows]
        latencies = sorted(int(item["latency_ms"] or 0) for item in items)

        def percentile(fraction: float) -> int:
            if not latencies:
                return 0
            index = min(len(latencies) - 1, round((len(latencies) - 1) * fraction))
            return latencies[index]

        def aggregate(field: str) -> list[dict[str, Any]]:
            grouped: dict[str, dict[str, Any]] = {}
            for item in items:
                key = str(item.get(field) or "unknown")
                bucket = grouped.setdefault(
                    key,
                    {"name": key, "calls": 0, "verified": 0, "successes": 0, "cost_usd": 0.0},
                )
                bucket["calls"] += 1
                bucket["cost_usd"] += float(item.get("cost_usd") or 0.0)
                if item.get("verified"):
                    bucket["verified"] += 1
                    bucket["successes"] += int(bool(item.get("success")))
            result = []
            for bucket in grouped.values():
                verified = int(bucket["verified"])
                bucket["success_rate"] = (
                    round(int(bucket["successes"]) / verified, 4) if verified else None
                )
                bucket["cost_usd"] = round(float(bucket["cost_usd"]), 6)
                result.append(bucket)
            return sorted(result, key=lambda value: int(value["calls"]), reverse=True)

        verified = [item for item in items if item.get("verified")]
        return {
            "sample_size": len(items),
            "verified_samples": len(verified),
            "verified_success_rate": (
                round(sum(int(bool(item.get("success"))) for item in verified) / len(verified), 4)
                if verified
                else None
            ),
            "latency_ms": {
                "average": round(sum(latencies) / len(latencies)) if latencies else 0,
                "p50": percentile(0.50),
                "p95": percentile(0.95),
            },
            "cost_usd": round(sum(float(item.get("cost_usd") or 0.0) for item in items), 6),
            "callers": aggregate("caller"),
            "models": aggregate("model"),
            "routes": aggregate("route"),
            "planes": aggregate("resolved_plane"),
            "kinds": aggregate("request_kind"),
            "fallbacks": aggregate("fallback_reason"),
            "recent": [
                {
                    key: item.get(key)
                    for key in (
                        "id",
                        "created_at",
                        "caller",
                        "request_kind",
                        "route",
                        "resolved_plane",
                        "model",
                        "success",
                        "verified",
                        "latency_ms",
                        "cost_usd",
                        "fallback_reason",
                        "stop_reason",
                    )
                }
                for item in items[:50]
            ],
        }

    async def telemetry_summary(
        self, limit: int = 1000, *, caller: str | None = None
    ) -> dict[str, Any]:
        bounded = max(1, min(int(limit or 1000), 10_000))
        return dict(
            await self._read(
                self._telemetry_summary_sync,
                bounded,
                str(caller or "")[:160] or None,
            )
        )

    def _create_autonomy_job_sync(
        self,
        job_id: str,
        acceptance_hash: str,
        acceptance_text: str,
        continue_token: str,
        request_json: str,
    ) -> None:
        now = utc_now()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO autonomy_jobs(
                    job_id, created_at, updated_at, status, acceptance_hash,
                    acceptance_text, continue_token, ledger_cursor, request_json
                ) VALUES (?, ?, ?, 'running', ?, ?, ?, 0, ?)
                """,
                (
                    job_id,
                    now,
                    now,
                    acceptance_hash,
                    redact_secrets(acceptance_text).strip()[:20_000],
                    continue_token,
                    request_json,
                ),
            )
            connection.execute(
                """
                INSERT INTO autonomy_ledger(job_id, event_type, payload, created_at)
                VALUES (?, 'JobCreated', ?, ?)
                """,
                (
                    job_id,
                    json.dumps(
                        {"acceptance_hash": acceptance_hash},
                        separators=(",", ":"),
                    ),
                    now,
                ),
            )
            self._prune_retention_connection(connection)
            connection.commit()

    async def create_autonomy_job(
        self,
        job_id: str,
        *,
        acceptance_hash: str,
        acceptance_text: str,
        continue_token: str,
        request: dict[str, Any] | None = None,
    ) -> None:
        encoded = json.dumps(
            redact_json_value(request or {}), separators=(",", ":"), default=str
        )
        await self._write(
            self._create_autonomy_job_sync,
            job_id,
            acceptance_hash,
            acceptance_text,
            continue_token,
            encoded,
        )

    def _load_autonomy_job_sync(self, job_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM autonomy_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    async def load_autonomy_job(self, job_id: str) -> dict[str, Any] | None:
        return await self._read(self._load_autonomy_job_sync, job_id)

    def _load_autonomy_by_token_sync(self, continue_token: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM autonomy_jobs WHERE continue_token=?",
                (continue_token,),
            ).fetchone()
        return dict(row) if row is not None else None

    async def load_autonomy_by_token(self, continue_token: str) -> dict[str, Any] | None:
        token = str(continue_token or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{32}", token):
            raise ValueError("continue_token must be a 32-character hex token")
        return await self._read(self._load_autonomy_by_token_sync, token)

    def _set_autonomy_status_sync(self, job_id: str, status: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE autonomy_jobs SET status=?, updated_at=? WHERE job_id=?",
                (status, utc_now(), job_id),
            )
            connection.commit()

    async def set_autonomy_status(self, job_id: str, status: str) -> None:
        await self._write(self._set_autonomy_status_sync, job_id, status)

    def _claim_autonomy_sync(
        self, job_id: str, claim_lease: str, ttl_seconds: int
    ) -> bool:
        now = utc_now()
        expires = datetime.now(UTC).timestamp() + max(5, int(ttl_seconds))
        expires_at = datetime.fromtimestamp(expires, tz=UTC).isoformat()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT claim_lease, claim_expires_at FROM autonomy_jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
            if row is None:
                return False
            current = row["claim_lease"]
            current_exp = row["claim_expires_at"]
            if current and current_exp and current_exp > now and current != claim_lease:
                return False
            connection.execute(
                """
                UPDATE autonomy_jobs
                SET claim_lease=?, claim_expires_at=?, updated_at=?
                WHERE job_id=?
                """,
                (claim_lease, expires_at, now, job_id),
            )
            connection.commit()
        return True

    async def claim_autonomy(
        self, job_id: str, claim_lease: str, *, ttl_seconds: int = 120
    ) -> bool:
        return bool(
            await self._write(
                self._claim_autonomy_sync, job_id, claim_lease, int(ttl_seconds)
            )
        )

    def _release_autonomy_claim_sync(self, job_id: str, claim_lease: str) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE autonomy_jobs
                SET claim_lease=NULL, claim_expires_at=NULL, updated_at=?
                WHERE job_id=? AND claim_lease=?
                """,
                (utc_now(), job_id, claim_lease),
            )
            connection.commit()

    async def release_autonomy_claim(self, job_id: str, claim_lease: str) -> None:
        await self._write(self._release_autonomy_claim_sync, job_id, claim_lease)

    def _merge_agent_job_enrichment_sync(
        self, job_id: str, enrichment: dict[str, Any]
    ) -> str | None:
        """Attach enrichment without downgrading a terminal durable status."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT status, payload FROM agent_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            if row is None:
                return None
            status = str(row["status"])
            payload: dict[str, Any] = {}
            if row["payload"]:
                try:
                    decoded = json.loads(row["payload"])
                    if isinstance(decoded, dict):
                        payload = decoded
                except json.JSONDecodeError:
                    payload = {}
            safe_enrichment = redact_json_value(enrichment)
            if status in {"complete", "error", "needs_continuation"}:
                payload.update(safe_enrichment)
                if enrichment.get("review_kind") and payload.get("status") == "complete":
                    payload["review"] = payload.get("text")
            else:
                pending = payload.get("pending_enrichment")
                if not isinstance(pending, dict):
                    pending = {}
                pending.update(safe_enrichment)
                payload["pending_enrichment"] = pending
            connection.execute(
                "UPDATE agent_jobs SET payload=? WHERE job_id=?",
                (
                    json.dumps(
                        redact_json_value(payload),
                        separators=(",", ":"),
                        default=str,
                    ),
                    job_id,
                ),
            )
            connection.commit()
        return status

    async def merge_agent_job_enrichment(
        self, job_id: str, enrichment: dict[str, Any]
    ) -> str | None:
        return await self._write(
            self._merge_agent_job_enrichment_sync, job_id, dict(enrichment)
        )

    def _append_autonomy_event_sync(
        self, job_id: str, event_type: str, payload: dict[str, Any]
    ) -> int:
        now = utc_now()
        encoded = json.dumps(
            redact_json_value(payload), separators=(",", ":"), default=str
        )
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO autonomy_ledger(job_id, event_type, payload, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (job_id, event_type, encoded, now),
            )
            event_id = int(cursor.lastrowid)
            connection.execute(
                """
                UPDATE autonomy_jobs
                SET ledger_cursor=?, updated_at=?
                WHERE job_id=?
                """,
                (event_id, now, job_id),
            )
            connection.commit()
        return event_id

    async def append_autonomy_event(
        self, job_id: str, event_type: str, payload: dict[str, Any] | None = None
    ) -> int:
        return int(
            await self._write(
                self._append_autonomy_event_sync,
                job_id,
                event_type,
                dict(payload or {}),
            )
        )

    def _list_autonomy_events_sync(
        self, job_id: str, after_id: int, limit: int
    ) -> list[dict[str, Any]]:
        bounded = max(1, min(int(limit), 200))
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT id, event_type, payload, created_at
                FROM autonomy_ledger
                WHERE job_id=? AND id>?
                ORDER BY id ASC
                LIMIT ?
                """,
                (job_id, int(after_id), bounded),
            ).fetchall()
        events: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                item["payload"] = json.loads(item["payload"])
            except json.JSONDecodeError:
                item["payload"] = {"raw": item["payload"]}
            events.append(item)
        return events

    async def list_autonomy_events(
        self, job_id: str, *, after_id: int = 0, limit: int = 50
    ) -> list[dict[str, Any]]:
        return list(
            await self._read(
                self._list_autonomy_events_sync,
                job_id,
                int(after_id),
                int(limit),
            )
        )

    def _put_autonomy_artifact_sync(
        self, job_id: str, digest: str, kind: str, content: str
    ) -> None:
        now = utc_now()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO autonomy_artifacts(hash, job_id, kind, content, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(hash) DO NOTHING
                """,
                (
                    digest,
                    job_id,
                    kind,
                    redact_secrets(content).strip()[:100_000],
                    now,
                ),
            )
            self._prune_retention_connection(connection)
            connection.commit()

    async def put_autonomy_artifact(
        self, job_id: str, digest: str, *, kind: str, content: str
    ) -> None:
        await self._write(
            self._put_autonomy_artifact_sync,
            job_id,
            digest,
            kind,
            content,
        )

    def _get_autonomy_artifact_sync(self, digest: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT hash, job_id, kind, content, created_at "
                "FROM autonomy_artifacts WHERE hash=?",
                (digest,),
            ).fetchone()
        return dict(row) if row is not None else None

    async def get_autonomy_artifact(self, digest: str) -> dict[str, Any] | None:
        return await self._read(self._get_autonomy_artifact_sync, digest)

    # --- Mission controller (UNIGROK_MISSION_V2) ---------------------------------

    def _create_mission_sync(
        self,
        mission_id: str,
        job_id: str,
        acceptance_hash: str,
        acceptance_text: str,
        continue_token: str,
        package_json: str,
        lease_token: str,
        lease_generation: int,
        lease_expires_at: str,
    ) -> None:
        now = utc_now()
        checkpoint = {
            "epoch": 0,
            "plan": [],
            "step_cursor": 0,
            "previous_checkpoint_hash": None,
        }
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO missions(
                    mission_id, job_id, created_at, updated_at, status,
                    acceptance_hash, acceptance_text, continue_token,
                    package_json, checkpoint_json, checkpoint_version,
                    lease_token, lease_generation, lease_expires_at,
                    envelope_version, verify_failures, ledger_cursor
                ) VALUES (?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, 0, ?, ?, ?, 1, 0, 0)
                """,
                (
                    mission_id,
                    job_id,
                    now,
                    now,
                    acceptance_hash,
                    redact_secrets(acceptance_text),
                    continue_token,
                    package_json,
                    json.dumps(checkpoint, separators=(",", ":"), default=str),
                    lease_token,
                    int(lease_generation),
                    lease_expires_at,
                ),
            )
            self._prune_retention_connection(connection)
            connection.commit()

    async def create_mission(
        self,
        mission_id: str,
        *,
        job_id: str,
        acceptance_hash: str,
        acceptance_text: str,
        continue_token: str,
        package: dict[str, Any],
        lease_token: str,
        lease_generation: int,
        lease_expires_at: str,
    ) -> None:
        await self._write(
            self._create_mission_sync,
            mission_id,
            job_id,
            acceptance_hash,
            acceptance_text,
            continue_token,
            json.dumps(
                redact_json_value(package), separators=(",", ":"), default=str
            ),
            lease_token,
            int(lease_generation),
            lease_expires_at,
        )

    def _load_mission_sync(self, mission_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM missions WHERE mission_id=?", (mission_id,)
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        for key, field in (("package", "package_json"), ("checkpoint", "checkpoint_json")):
            try:
                item[key] = json.loads(item.get(field) or "{}")
            except json.JSONDecodeError:
                item[key] = {}
        return item

    async def load_mission(self, mission_id: str) -> dict[str, Any] | None:
        return await self._read(self._load_mission_sync, mission_id)

    def _load_mission_by_job_sync(self, job_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT mission_id FROM missions WHERE job_id=?", (job_id,)
            ).fetchone()
        if row is None:
            return None
        return self._load_mission_sync(str(row["mission_id"]))

    async def load_mission_by_job(self, job_id: str) -> dict[str, Any] | None:
        return await self._read(self._load_mission_by_job_sync, job_id)

    def _load_mission_by_token_sync(self, continue_token: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT mission_id FROM missions WHERE continue_token=?",
                (continue_token,),
            ).fetchone()
        if row is None:
            return None
        return self._load_mission_sync(str(row["mission_id"]))

    async def load_mission_by_token(self, continue_token: str) -> dict[str, Any] | None:
        token = str(continue_token or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{32}", token):
            raise ValueError("continue_token must be a 32-character hex token")
        return await self._read(self._load_mission_by_token_sync, token)

    def _claim_mission_sync(
        self,
        mission_id: str,
        lease_token: str,
        ttl_seconds: int,
        expect_generation: int | None,
    ) -> tuple[bool, int]:
        from unigrok_public.mission.lease import lease_expiry_iso

        now = utc_now()
        expires_at = lease_expiry_iso(ttl_seconds=ttl_seconds)
        expected = int(expect_generation) if expect_generation is not None else None
        with self._connect() as connection:
            claimed = connection.execute(
                """
                UPDATE missions
                SET lease_token=:lease_token,
                    lease_generation=CASE
                        WHEN lease_token=:lease_token
                             AND :expect_generation IS NOT NULL
                             AND lease_generation=:expect_generation
                        THEN lease_generation
                        ELSE lease_generation + 1
                    END,
                    lease_expires_at=:expires_at,
                    status=CASE WHEN status IN (
                        'queued','waiting_event'
                    ) THEN 'running' ELSE status END,
                    updated_at=:now
                WHERE mission_id=:mission_id
                  AND status IN ('queued','waiting_event','running','verifying')
                  AND (
                      (
                          lease_token=:lease_token
                          AND :expect_generation IS NOT NULL
                          AND lease_generation=:expect_generation
                      )
                      OR COALESCE(lease_token, '')=''
                      OR lease_expires_at IS NULL
                      OR lease_expires_at <= :now
                  )
                RETURNING lease_generation
                """,
                {
                    "mission_id": mission_id,
                    "lease_token": lease_token,
                    "expect_generation": expected,
                    "expires_at": expires_at,
                    "now": now,
                },
            ).fetchall()
            if claimed:
                generation = int(claimed[0]["lease_generation"] or 0)
                connection.commit()
                return True, generation

            # Preserve the public return shape: a rejected claim reports the
            # current fence, while a missing mission reports generation zero.
            row = connection.execute(
                "SELECT lease_generation FROM missions WHERE mission_id=?",
                (mission_id,),
            ).fetchone()
            connection.commit()
        return False, int(row["lease_generation"] or 0) if row is not None else 0

    async def claim_mission(
        self,
        mission_id: str,
        *,
        lease_token: str,
        ttl_seconds: int = 180,
        expect_generation: int | None = None,
    ) -> tuple[bool, int]:
        return await self._write(
            self._claim_mission_sync,
            mission_id,
            lease_token,
            int(ttl_seconds),
            expect_generation,
        )

    def _heartbeat_mission_sync(
        self,
        mission_id: str,
        lease_token: str,
        lease_generation: int,
        ttl_seconds: int,
    ) -> bool:
        from unigrok_public.mission.lease import lease_expiry_iso

        now = utc_now()
        expires_at = lease_expiry_iso(ttl_seconds=ttl_seconds)
        with self._connect() as connection:
            cur = connection.execute(
                """
                UPDATE missions
                SET lease_expires_at=?, updated_at=?
                WHERE mission_id=? AND lease_token=? AND lease_generation=?
                """,
                (expires_at, now, mission_id, lease_token, int(lease_generation)),
            )
            connection.commit()
            return cur.rowcount == 1

    async def heartbeat_mission(
        self,
        mission_id: str,
        *,
        lease_token: str,
        lease_generation: int,
        ttl_seconds: int = 180,
    ) -> bool:
        return bool(
            await self._write(
                self._heartbeat_mission_sync,
                mission_id,
                lease_token,
                int(lease_generation),
                int(ttl_seconds),
            )
        )

    def _cas_mission_status_sync(
        self,
        mission_id: str,
        expect_status: str,
        expect_version: int,
        expect_lease_generation: int,
        new_status: str,
        expect_lease_token: str | None,
        clear_lease: bool,
        checkpoint_update: dict[str, Any] | None,
        bump_verify_failure: bool,
    ) -> bool:
        from unigrok_public.mission.types import legal_transition

        if not legal_transition(expect_status, new_status):
            return False
        now = utc_now()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT status, checkpoint_version, lease_generation, checkpoint_json, "
                "verify_failures, job_id FROM missions WHERE mission_id=?",
                (mission_id,),
            ).fetchone()
            if row is None:
                return False
            if str(row["status"]) != str(expect_status):
                return False
            if int(row["checkpoint_version"] or 0) != int(expect_version):
                return False
            if int(row["lease_generation"] or 0) != int(expect_lease_generation):
                return False
            try:
                checkpoint = json.loads(row["checkpoint_json"] or "{}")
            except json.JSONDecodeError:
                checkpoint = {}
            if checkpoint_update:
                checkpoint.update(redact_json_value(checkpoint_update))
            new_version = int(expect_version) + 1
            verify_failures = int(row["verify_failures"] or 0)
            if bump_verify_failure:
                verify_failures += 1
            if clear_lease:
                # Bump lease_generation when releasing so a stale worker cannot
                # CommitDone after sweeper requeue + new claim.
                fenced_gen = int(expect_lease_generation) + 1
                cur = connection.execute(
                    """
                    UPDATE missions
                    SET status=?, checkpoint_json=?, checkpoint_version=?,
                        lease_token=NULL, lease_expires_at=NULL,
                        lease_generation=?,
                        verify_failures=?, updated_at=?
                    WHERE mission_id=? AND status=? AND checkpoint_version=?
                          AND lease_generation=?
                          AND (? IS NULL OR lease_token=?)
                    """,
                    (
                        new_status,
                        json.dumps(checkpoint, separators=(",", ":"), default=str),
                        new_version,
                        fenced_gen,
                        verify_failures,
                        now,
                        mission_id,
                        expect_status,
                        int(expect_version),
                        int(expect_lease_generation),
                        expect_lease_token,
                        expect_lease_token,
                    ),
                )
            else:
                cur = connection.execute(
                    """
                    UPDATE missions
                    SET status=?, checkpoint_json=?, checkpoint_version=?,
                        verify_failures=?, updated_at=?
                    WHERE mission_id=? AND status=? AND checkpoint_version=?
                          AND lease_generation=?
                          AND (? IS NULL OR lease_token=?)
                    """,
                    (
                        new_status,
                        json.dumps(checkpoint, separators=(",", ":"), default=str),
                        new_version,
                        verify_failures,
                        now,
                        mission_id,
                        expect_status,
                        int(expect_version),
                        int(expect_lease_generation),
                        expect_lease_token,
                        expect_lease_token,
                    ),
                )
            changed = int(cur.rowcount) == 1
            if changed and new_status in {
                "complete",
                "failed",
                "budget_exhausted",
                "cancelled",
            }:
                connection.execute(
                    "UPDATE autonomy_jobs SET status=?, updated_at=? WHERE job_id=?",
                    (
                        "committed" if new_status == "complete" else "terminal",
                        now,
                        str(row["job_id"]),
                    ),
                )
            connection.commit()
            return changed

    async def cas_mission_status(
        self,
        mission_id: str,
        *,
        expect_status: str,
        expect_version: int,
        expect_lease_generation: int,
        new_status: str,
        expect_lease_token: str | None = None,
        clear_lease: bool = False,
        checkpoint_update: dict[str, Any] | None = None,
        bump_verify_failure: bool = False,
    ) -> bool:
        return bool(
            await self._write(
                self._cas_mission_status_sync,
                mission_id,
                expect_status,
                int(expect_version),
                int(expect_lease_generation),
                new_status,
                expect_lease_token,
                clear_lease,
                checkpoint_update,
                bump_verify_failure,
            )
        )

    def _touch_mission_envelope_sync(
        self,
        mission_id: str,
        envelope_version: int,
        lease_token: str | None = None,
        lease_generation: int | None = None,
    ) -> bool:
        """Record deployment envelope version; never raise mission caps here."""
        now = utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if lease_token is not None or lease_generation is not None:
                if lease_token is None or lease_generation is None:
                    connection.rollback()
                    return False
                row = connection.execute(
                    "SELECT envelope_version, package_json FROM missions "
                    "WHERE mission_id=? AND lease_token=? AND lease_generation=? "
                    "AND status NOT IN ('complete','failed','budget_exhausted','cancelled')",
                    (mission_id, lease_token, int(lease_generation)),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT envelope_version, package_json FROM missions "
                    "WHERE mission_id=? "
                    "AND status NOT IN ('complete','failed','budget_exhausted','cancelled')",
                    (mission_id,),
                ).fetchone()
            if row is None:
                connection.rollback()
                return False
            current = int(row["envelope_version"] or 1)
            new_v = max(current, int(envelope_version))
            try:
                package = json.loads(row["package_json"] or "{}")
            except json.JSONDecodeError:
                package = {}
            package["bound_envelope_version"] = new_v
            encoded_pkg = json.dumps(
                redact_json_value(package), separators=(",", ":"), default=str
            )
            if lease_token is not None and lease_generation is not None:
                updated = connection.execute(
                    """
                    UPDATE missions
                    SET envelope_version=?, package_json=?, updated_at=?
                    WHERE mission_id=? AND lease_token=? AND lease_generation=?
                      AND status NOT IN ('complete','failed','budget_exhausted','cancelled')
                    """,
                    (
                        new_v,
                        encoded_pkg,
                        now,
                        mission_id,
                        lease_token,
                        int(lease_generation),
                    ),
                )
            else:
                updated = connection.execute(
                    """
                    UPDATE missions
                    SET envelope_version=?, package_json=?, updated_at=?
                    WHERE mission_id=?
                      AND status NOT IN ('complete','failed','budget_exhausted','cancelled')
                    """,
                    (
                        new_v,
                        encoded_pkg,
                        now,
                        mission_id,
                    ),
                )
            connection.commit()
            return int(updated.rowcount) == 1

    async def touch_mission_envelope(
        self,
        mission_id: str,
        *,
        envelope_version: int,
        lease_token: str | None = None,
        lease_generation: int | None = None,
    ) -> bool:
        return bool(
            await self._write(
                self._touch_mission_envelope_sync,
                mission_id,
                int(envelope_version),
                lease_token,
                int(lease_generation) if lease_generation is not None else None,
            )
        )

    def _append_mission_event_sync(
        self,
        mission_id: str,
        event_type: str,
        payload: dict[str, Any],
        lease_token: str | None,
        lease_generation: int | None,
    ) -> int:
        now = utc_now()
        encoded = json.dumps(
            redact_json_value(payload), separators=(",", ":"), default=str
        )
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if lease_token is not None or lease_generation is not None:
                if lease_token is None or lease_generation is None:
                    connection.rollback()
                    return 0
                owner = connection.execute(
                    "SELECT 1 FROM missions WHERE mission_id=? AND lease_token=? "
                    "AND lease_generation=?",
                    (mission_id, lease_token, int(lease_generation)),
                ).fetchone()
                if owner is None:
                    connection.rollback()
                    return 0
            cursor = connection.execute(
                """
                INSERT INTO mission_ledger(mission_id, event_type, payload, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (mission_id, event_type, encoded, now),
            )
            event_id = int(cursor.lastrowid)
            connection.execute(
                """
                UPDATE missions SET ledger_cursor=?, updated_at=? WHERE mission_id=?
                """,
                (event_id, now, mission_id),
            )
            connection.commit()
        return event_id

    async def append_mission_event(
        self,
        mission_id: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        lease_token: str | None = None,
        lease_generation: int | None = None,
    ) -> int:
        return int(
            await self._write(
                self._append_mission_event_sync,
                mission_id,
                event_type,
                dict(payload or {}),
                lease_token,
                lease_generation,
            )
        )

    def _put_mission_artifact_sync(
        self,
        mission_id: str,
        digest: str,
        kind: str,
        sealed: str,
        projection: str,
        lease_token: str | None,
        lease_generation: int | None,
    ) -> bool:
        now = utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if lease_token is not None or lease_generation is not None:
                if lease_token is None or lease_generation is None:
                    connection.rollback()
                    return False
                owner = connection.execute(
                    "SELECT 1 FROM missions WHERE mission_id=? AND lease_token=? "
                    "AND lease_generation=?",
                    (mission_id, lease_token, int(lease_generation)),
                ).fetchone()
                if owner is None:
                    connection.rollback()
                    return False
            connection.execute(
                """
                INSERT INTO mission_artifacts(
                    hash, mission_id, kind, sealed, projection, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(hash) DO NOTHING
                """,
                (
                    digest,
                    mission_id,
                    kind,
                    redact_secrets(sealed),
                    redact_secrets(projection),
                    now,
                ),
            )
            connection.commit()
        return True

    async def put_mission_artifact(
        self,
        mission_id: str,
        digest: str,
        *,
        kind: str,
        sealed: str,
        projection: str,
        lease_token: str | None = None,
        lease_generation: int | None = None,
    ) -> bool:
        return bool(
            await self._write(
                self._put_mission_artifact_sync,
                mission_id,
                digest,
                kind,
                sealed,
                projection,
                lease_token,
                lease_generation,
            )
        )

    def _get_mission_artifact_sync(self, digest: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT hash, mission_id, kind, sealed, projection, created_at "
                "FROM mission_artifacts WHERE hash=?",
                (digest,),
            ).fetchone()
        return dict(row) if row is not None else None

    async def get_mission_artifact(self, digest: str) -> dict[str, Any] | None:
        return await self._read(self._get_mission_artifact_sync, digest)

    def _append_mission_evidence_sync(
        self,
        mission_id: str,
        klass: str,
        digest: str,
        payload: dict[str, Any],
        artifact_refs: list[str],
        lease_generation: int,
        lease_token: str | None,
    ) -> bool:
        now = utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT lease_generation, lease_token FROM missions WHERE mission_id=?",
                (mission_id,),
            ).fetchone()
            if row is None:
                connection.rollback()
                return False
            if int(row["lease_generation"] or 0) != int(lease_generation):
                connection.rollback()
                return False
            if lease_token is not None and str(row["lease_token"] or "") != lease_token:
                connection.rollback()
                return False
            connection.execute(
                """
                INSERT INTO mission_evidence(
                    mission_id, class, digest, payload, artifact_refs,
                    lease_generation, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(mission_id, digest) DO NOTHING
                """,
                (
                    mission_id,
                    klass,
                    digest,
                    json.dumps(
                        redact_json_value(payload),
                        separators=(",", ":"),
                        default=str,
                    ),
                    json.dumps(list(artifact_refs), separators=(",", ":")),
                    int(lease_generation),
                    now,
                ),
            )
            connection.commit()
        return True

    async def append_mission_evidence(
        self,
        mission_id: str,
        *,
        klass: str,
        digest: str,
        payload: dict[str, Any],
        artifact_refs: list[str],
        lease_generation: int,
        lease_token: str | None = None,
    ) -> bool:
        return bool(
            await self._write(
                self._append_mission_evidence_sync,
                mission_id,
                klass,
                digest,
                payload,
                artifact_refs,
                int(lease_generation),
                lease_token,
            )
        )

    def _list_mission_evidence_sync(self, mission_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT class, digest, payload, artifact_refs, lease_generation, created_at
                FROM mission_evidence WHERE mission_id=? ORDER BY id ASC
                """,
                (mission_id,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                item["payload"] = json.loads(item["payload"])
            except json.JSONDecodeError:
                item["payload"] = {}
            try:
                item["artifact_refs"] = json.loads(item["artifact_refs"])
            except json.JSONDecodeError:
                item["artifact_refs"] = []
            out.append(item)
        return out

    async def list_mission_evidence(self, mission_id: str) -> list[dict[str, Any]]:
        return list(await self._read(self._list_mission_evidence_sync, mission_id))

    def _put_side_effect_sync(
        self,
        quantum_key: str,
        mission_id: str,
        receipt: dict[str, Any],
        lease_generation: int,
    ) -> bool:
        now = utc_now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT lease_generation FROM missions WHERE mission_id=?",
                (mission_id,),
            ).fetchone()
            if row is None:
                return False
            if int(row["lease_generation"] or 0) != int(lease_generation):
                return False
            existing = connection.execute(
                "SELECT quantum_key FROM mission_side_effects WHERE quantum_key=?",
                (quantum_key,),
            ).fetchone()
            if existing is not None:
                return True  # idempotent hit
            connection.execute(
                """
                INSERT INTO mission_side_effects(
                    quantum_key, mission_id, receipt_json, lease_generation, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    quantum_key,
                    mission_id,
                    json.dumps(
                        redact_json_value(receipt),
                        separators=(",", ":"),
                        default=str,
                    ),
                    int(lease_generation),
                    now,
                ),
            )
            connection.commit()
        return True

    async def put_mission_side_effect(
        self,
        quantum_key: str,
        *,
        mission_id: str,
        receipt: dict[str, Any],
        lease_generation: int,
    ) -> bool:
        return bool(
            await self._write(
                self._put_side_effect_sync,
                quantum_key,
                mission_id,
                receipt,
                int(lease_generation),
            )
        )

    def _list_expired_mission_leases_sync(self, limit: int) -> list[dict[str, Any]]:
        now = utc_now()
        bounded = max(1, min(int(limit), 200))
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT mission_id, status, checkpoint_version, lease_generation,
                       lease_expires_at
                FROM missions
                WHERE lease_expires_at IS NOT NULL
                  AND lease_expires_at < ?
                  AND status NOT IN ('complete','failed','cancelled','budget_exhausted')
                ORDER BY updated_at ASC
                LIMIT ?
                """,
                (now, bounded),
            ).fetchall()
        return [dict(row) for row in rows]

    async def list_expired_mission_leases(self, *, limit: int = 50) -> list[dict[str, Any]]:
        return list(await self._read(self._list_expired_mission_leases_sync, int(limit)))

    def _requeue_expired_mission_sync(
        self,
        mission_id: str,
        expect_status: str,
        expect_version: int,
        expect_lease_generation: int,
        expect_lease_expires_at: str,
    ) -> bool:
        from unigrok_public.mission.types import MissionStatus, legal_transition

        if not legal_transition(expect_status, MissionStatus.QUEUED):
            return False
        now = utc_now()
        with self._connect() as connection:
            changed = connection.execute(
                """
                UPDATE missions
                SET status='queued', checkpoint_version=checkpoint_version + 1,
                    lease_token=NULL, lease_expires_at=NULL,
                    lease_generation=lease_generation + 1, updated_at=?
                WHERE mission_id=? AND status=? AND checkpoint_version=?
                  AND lease_generation=? AND lease_expires_at=?
                  AND lease_expires_at < ?
                """,
                (
                    now,
                    mission_id,
                    expect_status,
                    int(expect_version),
                    int(expect_lease_generation),
                    expect_lease_expires_at,
                    now,
                ),
            )
            connection.commit()
            return int(changed.rowcount) == 1

    async def requeue_expired_mission(
        self,
        mission_id: str,
        *,
        expect_status: str,
        expect_version: int,
        expect_lease_generation: int,
        expect_lease_expires_at: str,
    ) -> bool:
        return bool(
            await self._write(
                self._requeue_expired_mission_sync,
                mission_id,
                expect_status,
                int(expect_version),
                int(expect_lease_generation),
                expect_lease_expires_at,
            )
        )
