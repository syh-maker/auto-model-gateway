from __future__ import annotations

import base64
import hashlib
import json
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .auth import configured_keys
from .config import settings
from .schemas import RouteDecision


class PendingStoreError(RuntimeError):
    pass


class PendingNotFound(PendingStoreError):
    pass


class PendingForbidden(PendingStoreError):
    pass


class PendingBusy(PendingStoreError):
    pass


class PendingTerminal(PendingStoreError):
    def __init__(self, state: str) -> None:
        self.state = state
        super().__init__(f"Confirmation request is already in terminal state {state!r}")


TERMINAL_STATES = {"completed", "cancelled", "uncertain"}
ACTIVE_STATES = {"claimed", "dispatched"}
ALL_STATES = {"pending", *ACTIVE_STATES, *TERMINAL_STATES}


class PendingStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._aes = AESGCM(self._derive_key())
        self._init_db()

    @staticmethod
    def _derive_key() -> bytes:
        material = settings.store_secret
        if not material:
            keys = configured_keys()
            material = "|".join(f"{name}:{keys[name]}" for name in sorted(keys))
        if not material:
            material = "auto-model-gateway-local-development-only"
        return hashlib.sha256(material.encode("utf-8")).digest()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
        return {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}

    def _init_db(self) -> None:
        with self._lock, self._connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_requests (
                    request_id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    api TEXT NOT NULL,
                    encrypted_blob BLOB NOT NULL,
                    expires_at REAL NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending',
                    lease_until REAL,
                    claimed_at REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL DEFAULT 0,
                    terminal_at REAL,
                    last_error TEXT
                )
                """
            )
            columns = self._columns(conn, "pending_requests")
            migrations = {
                "lease_until": "ALTER TABLE pending_requests ADD COLUMN lease_until REAL",
                "updated_at": "ALTER TABLE pending_requests ADD COLUMN updated_at REAL NOT NULL DEFAULT 0",
                "terminal_at": "ALTER TABLE pending_requests ADD COLUMN terminal_at REAL",
                "last_error": "ALTER TABLE pending_requests ADD COLUMN last_error TEXT",
            }
            for column, statement in migrations.items():
                if column not in columns:
                    conn.execute(statement)
            conn.execute(
                "UPDATE pending_requests SET state='claimed', lease_until=COALESCE(lease_until, claimed_at), "
                "updated_at=CASE WHEN updated_at=0 THEN created_at ELSE updated_at END WHERE state='processing'"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pending_expiry ON pending_requests(expires_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pending_state_lease ON pending_requests(state, lease_until)")

            response_columns = conn.execute("PRAGMA table_info(response_routes)").fetchall()
            primary_key = [row["name"] for row in sorted(response_columns, key=lambda row: row["pk"]) if row["pk"]]
            if response_columns and primary_key != ["response_id", "owner"]:
                conn.execute("ALTER TABLE response_routes RENAME TO response_routes_legacy")
                response_columns = []
            if not response_columns:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS response_routes (
                        response_id TEXT NOT NULL,
                        owner TEXT NOT NULL,
                        encrypted_blob BLOB NOT NULL,
                        expires_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        PRIMARY KEY(response_id, owner)
                    )
                    """
                )
                legacy_exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='response_routes_legacy'"
                ).fetchone()
                if legacy_exists:
                    conn.execute(
                        "INSERT OR IGNORE INTO response_routes(response_id, owner, encrypted_blob, expires_at, updated_at) "
                        "SELECT response_id, owner, encrypted_blob, expires_at, updated_at FROM response_routes_legacy"
                    )
                    conn.execute("DROP TABLE response_routes_legacy")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_response_routes_expiry ON response_routes(expires_at)")

    @staticmethod
    def _aad(scope: str, identifier: str, owner: str) -> bytes:
        return f"amg:v1:{scope}:{identifier}:{owner}".encode("utf-8")

    def _encrypt(self, identifier: str, value: dict[str, Any], *, owner: str, scope: str) -> bytes:
        nonce = secrets.token_bytes(12)
        plaintext = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
        ciphertext = self._aes.encrypt(nonce, plaintext, self._aad(scope, identifier, owner))
        return base64.urlsafe_b64encode(nonce + ciphertext)

    def _decrypt(self, identifier: str, blob: bytes, *, owner: str, scope: str) -> dict[str, Any]:
        raw = base64.urlsafe_b64decode(blob)
        if len(raw) < 13:
            raise PendingStoreError("Invalid encrypted payload")
        nonce, ciphertext = raw[:12], raw[12:]
        try:
            plaintext = self._aes.decrypt(nonce, ciphertext, self._aad(scope, identifier, owner))
        except Exception:
            plaintext = self._aes.decrypt(nonce, ciphertext, identifier.encode("utf-8"))
        value = json.loads(plaintext)
        if not isinstance(value, dict):
            raise PendingStoreError("Invalid pending payload")
        return value

    def _lease_seconds(self) -> int:
        return int(settings.router.get("confirmation", {}).get("stale_claim_seconds", 120))

    def _execution_retention_seconds(self) -> int:
        stream = int(settings.runtime.get("max_stream_seconds", 3600))
        return max(self._lease_seconds() * 2, stream + 300)

    def cleanup(self) -> int:
        now = time.time()
        retention = int(settings.runtime.get("terminal_confirmation_retention_seconds", 7 * 24 * 3600))
        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                # A stale claim before dispatch can safely return to pending.
                conn.execute(
                    "UPDATE pending_requests SET state='pending', lease_until=NULL, claimed_at=NULL, updated_at=? "
                    "WHERE state='claimed' AND lease_until IS NOT NULL AND lease_until < ?",
                    (now, now),
                )
                # A stale request after dispatch has unknown execution state and must never replay automatically.
                conn.execute(
                    "UPDATE pending_requests SET state='uncertain', terminal_at=?, updated_at=?, "
                    "last_error=COALESCE(last_error, 'execution lease expired after dispatch') "
                    "WHERE state='dispatched' AND lease_until IS NOT NULL AND lease_until < ?",
                    (now, now, now),
                )
                cursor = conn.execute(
                    "DELETE FROM pending_requests WHERE "
                    "(state='pending' AND expires_at < ?) OR "
                    "(state IN ('completed','cancelled','uncertain') AND terminal_at IS NOT NULL AND terminal_at < ?)",
                    (now, now - retention),
                )
                conn.execute("DELETE FROM response_routes WHERE expires_at < ?", (now,))
                conn.execute("COMMIT")
                return int(cursor.rowcount or 0)
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def save(
        self,
        request_id: str,
        owner: str,
        api: str,
        payload: dict[str, Any],
        decision: RouteDecision,
        expires_at: float,
    ) -> None:
        value = {"api": api, "payload": payload, "decision": decision.model_dump(mode="json")}
        serialized_size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8"))
        max_bytes = int(settings.runtime.get("max_persisted_request_bytes", 16 * 1024 * 1024))
        if serialized_size > max_bytes:
            raise PendingStoreError(
                f"Confirmation payload is too large to persist safely ({serialized_size} > {max_bytes} bytes)"
            )
        blob = self._encrypt(request_id, value, owner=owner, scope="pending")
        now = time.time()
        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                count = int(
                    conn.execute(
                        "SELECT COUNT(*) AS n FROM pending_requests WHERE state NOT IN ('completed','cancelled','uncertain')"
                    ).fetchone()["n"]
                )
                limit = int(settings.runtime.get("max_pending_confirmations", 1000))
                if count >= limit:
                    raise PendingStoreError(
                        f"Pending confirmation capacity reached ({limit}); complete, cancel, or expire older requests"
                    )
                conn.execute(
                    "INSERT INTO pending_requests(request_id, owner, api, encrypted_blob, expires_at, state, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,'pending',?,?)",
                    (request_id, owner, api, blob, expires_at, now, now),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def claim(self, request_id: str, owner: str) -> dict[str, Any]:
        self.cleanup()
        now = time.time()
        lease_until = now + self._lease_seconds()
        extended_expiry = now + self._execution_retention_seconds()
        with self._lock, self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT owner, encrypted_blob, expires_at, state FROM pending_requests WHERE request_id=?",
                (request_id,),
            ).fetchone()
            if row is None or (row["state"] == "pending" and float(row["expires_at"]) < now):
                conn.execute("ROLLBACK")
                raise PendingNotFound("Request not found or expired")
            if row["owner"] != owner:
                conn.execute("ROLLBACK")
                raise PendingForbidden("Confirmation request belongs to a different client key")
            state = str(row["state"])
            if state in TERMINAL_STATES:
                conn.execute("ROLLBACK")
                raise PendingTerminal(state)
            if state != "pending":
                conn.execute("ROLLBACK")
                raise PendingBusy("Confirmation request is already being processed")
            try:
                value = self._decrypt(request_id, row["encrypted_blob"], owner=owner, scope="pending")
            except Exception as exc:
                conn.execute("ROLLBACK")
                raise PendingStoreError("Pending request cannot be decrypted. AMG_STORE_SECRET may have changed.") from exc
            cursor = conn.execute(
                "UPDATE pending_requests SET state='claimed', claimed_at=?, lease_until=?, expires_at=MAX(expires_at, ?), updated_at=? "
                "WHERE request_id=? AND owner=? AND state='pending'",
                (now, lease_until, extended_expiry, now, request_id, owner),
            )
            if cursor.rowcount != 1:
                conn.execute("ROLLBACK")
                raise PendingBusy("Confirmation request was claimed concurrently")
            conn.execute("COMMIT")
        value["request_id"] = request_id
        value["owner"] = owner
        return value

    def touch(self, request_id: str, owner: str) -> bool:
        now = time.time()
        with self._lock, self._connection() as conn:
            cursor = conn.execute(
                "UPDATE pending_requests SET lease_until=?, updated_at=? "
                "WHERE request_id=? AND owner=? AND state IN ('claimed','dispatched')",
                (now + self._lease_seconds(), now, request_id, owner),
            )
            return bool(cursor.rowcount)

    def mark_dispatched(self, request_id: str, owner: str) -> None:
        now = time.time()
        with self._lock, self._connection() as conn:
            cursor = conn.execute(
                "UPDATE pending_requests SET state='dispatched', lease_until=?, updated_at=? "
                "WHERE request_id=? AND owner=? AND state='claimed'",
                (now + self._lease_seconds(), now, request_id, owner),
            )
            if cursor.rowcount != 1:
                raise PendingStoreError("Confirmation could not transition from claimed to dispatched")

    def release(self, request_id: str, owner: str, *, error: str | None = None) -> None:
        now = time.time()
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT state FROM pending_requests WHERE request_id=? AND owner=?",
                (request_id, owner),
            ).fetchone()
            if row is None:
                return
            state = str(row["state"])
            if state == "claimed":
                conn.execute(
                    "UPDATE pending_requests SET state='pending', lease_until=NULL, claimed_at=NULL, updated_at=?, last_error=? "
                    "WHERE request_id=? AND owner=? AND state='claimed'",
                    (now, (error or "")[:1000] or None, request_id, owner),
                )
            elif state == "dispatched":
                self._set_terminal(conn, request_id, owner, "uncertain", error or "execution failed after dispatch")

    def safe_retry(self, request_id: str, owner: str, *, error: str | None = None) -> None:
        """Explicitly re-open a failed request only when the caller proved no side effect occurred."""
        now = time.time()
        with self._lock, self._connection() as conn:
            cursor = conn.execute(
                "UPDATE pending_requests SET state='pending', lease_until=NULL, claimed_at=NULL, updated_at=?, last_error=? "
                "WHERE request_id=? AND owner=? AND state IN ('claimed','dispatched')",
                (now, (error or "")[:1000] or None, request_id, owner),
            )
            if cursor.rowcount != 1:
                row = conn.execute(
                    "SELECT state FROM pending_requests WHERE request_id=? AND owner=?",
                    (request_id, owner),
                ).fetchone()
                if row is not None and str(row["state"]) in TERMINAL_STATES:
                    raise PendingTerminal(str(row["state"]))

    @staticmethod
    def _set_terminal(
        conn: sqlite3.Connection,
        request_id: str,
        owner: str,
        state: str,
        error: str | None = None,
    ) -> None:
        if state not in TERMINAL_STATES:
            raise PendingStoreError(f"Invalid terminal state: {state}")
        now = time.time()
        row = conn.execute(
            "SELECT state FROM pending_requests WHERE request_id=? AND owner=?",
            (request_id, owner),
        ).fetchone()
        if row is None:
            raise PendingNotFound("Request not found")
        current = str(row["state"])
        if current in TERMINAL_STATES:
            if current == state:
                return
            raise PendingTerminal(current)
        conn.execute(
            "UPDATE pending_requests SET state=?, lease_until=NULL, terminal_at=?, updated_at=?, last_error=? "
            "WHERE request_id=? AND owner=?",
            (state, now, now, (error or "")[:1000] or None, request_id, owner),
        )

    def complete(self, request_id: str, owner: str) -> None:
        with self._lock, self._connection() as conn:
            self._set_terminal(conn, request_id, owner, "completed")

    def cancel(self, request_id: str, owner: str) -> None:
        with self._lock, self._connection() as conn:
            self._set_terminal(conn, request_id, owner, "cancelled")

    def mark_uncertain(self, request_id: str, owner: str, error: str) -> None:
        with self._lock, self._connection() as conn:
            self._set_terminal(conn, request_id, owner, "uncertain", error)

    def status(self, request_id: str, owner: str, *, allow_admin: bool = False) -> dict[str, Any]:
        self.cleanup()
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT request_id, owner, api, expires_at, state, lease_until, created_at, updated_at, terminal_at, last_error "
                "FROM pending_requests WHERE request_id=?",
                (request_id,),
            ).fetchone()
        if row is None:
            raise PendingNotFound("Request not found")
        if row["owner"] != owner and not allow_admin:
            raise PendingForbidden("Confirmation request belongs to a different client key")
        return {key: row[key] for key in row.keys() if key != "owner"}

    def save_response_route(self, response_id: str, owner: str, state: dict[str, Any], expires_at: float) -> None:
        if not response_id:
            return
        blob = self._encrypt(response_id, state, owner=owner, scope="response_route")
        with self._lock, self._connection() as conn:
            now = time.time()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("DELETE FROM response_routes WHERE expires_at < ?", (now,))
                exists = conn.execute(
                    "SELECT 1 FROM response_routes WHERE response_id=? AND owner=?",
                    (response_id, owner),
                ).fetchone() is not None
                if not exists:
                    count = int(conn.execute("SELECT COUNT(*) AS n FROM response_routes").fetchone()["n"])
                    limit = int(settings.runtime.get("max_response_routes", 10000))
                    excess = count - limit + 1
                    if excess > 0:
                        conn.execute(
                            "DELETE FROM response_routes WHERE rowid IN "
                            "(SELECT rowid FROM response_routes ORDER BY updated_at ASC LIMIT ?)",
                            (excess,),
                        )
                conn.execute(
                    "INSERT INTO response_routes(response_id, owner, encrypted_blob, expires_at, updated_at) "
                    "VALUES(?,?,?,?,?) ON CONFLICT(response_id, owner) DO UPDATE SET "
                    "encrypted_blob=excluded.encrypted_blob, expires_at=excluded.expires_at, updated_at=excluded.updated_at",
                    (response_id, owner, blob, expires_at, now),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def get_response_route(self, response_id: str, owner: str) -> dict[str, Any] | None:
        self.cleanup()
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT owner, encrypted_blob, expires_at FROM response_routes WHERE response_id=? AND owner=?",
                (response_id, owner),
            ).fetchone()
            foreign = None if row is not None else conn.execute(
                "SELECT 1 FROM response_routes WHERE response_id=? LIMIT 1",
                (response_id,),
            ).fetchone()
        if row is None:
            if foreign is not None:
                raise PendingForbidden("Previous response belongs to a different client key")
            return None
        if float(row["expires_at"]) < time.time():
            return None
        try:
            return self._decrypt(response_id, row["encrypted_blob"], owner=owner, scope="response_route")
        except Exception as exc:
            raise PendingStoreError("Previous-response route cannot be decrypted. AMG_STORE_SECRET may have changed.") from exc

    def response_route_count(self) -> int:
        self.cleanup()
        with self._lock, self._connection() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM response_routes").fetchone()
        return int(row["n"])

    def count(self) -> int:
        self.cleanup()
        with self._lock, self._connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM pending_requests WHERE state NOT IN ('completed','cancelled','uncertain')"
            ).fetchone()
        return int(row["n"])


pending_store = PendingStore(settings.pending_db)
