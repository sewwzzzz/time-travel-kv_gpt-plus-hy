"""唯一持久化模块：只读写 data/，不许碰 HTTP 请求对象。

按 CHG-0006 与设计稿采用 SQLite 单事件表维护全库时间线：
- events.version 为全库自增主键，发号上限由 sqlite_sequence 持久维护；
- 回滚只裁掉 version > target 的行，不重置发号上限，被裁版本号永不复用；
- 当前值、单键历史与可选版本都从同一批已提交记录得出。
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from typing import Any, TypeVar, cast

# 与 contracts/api.md 一致的安全整数上限（2**53 - 1）
MAX_VERSION = 9007199254740991
SCHEMA_VERSION = 1

# 由模块位置定位仓库根：backend/app/storage.py -> parents[2]
REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "data"
DEFAULT_DB_NAME = "kv.sqlite3"


def _within_data_dir(path: Path) -> bool:
    """判断最终路径是否落在仓库 data/ 内（含 data/ 本身）。"""
    resolved = path.resolve()
    root = DATA_DIR.resolve()
    return resolved == root or root in resolved.parents


def resolve_data_dir() -> Path:
    """按仓库根解析运行期目录并校验位于 data/ 内；越界直接拒绝，绝不回退业务库。"""
    override = os.environ.get("KV_DATA_DIR")
    candidate = Path(override) if override else DATA_DIR
    if not candidate.is_absolute():
        candidate = REPO_ROOT / candidate
    resolved = candidate.resolve()
    if not _within_data_dir(resolved):
        raise StorageUnavailable("data_dir_out_of_range")
    return resolved

_EXPECTED_COLUMNS = frozenset({"version", "key", "op", "value", "at"})
F = TypeVar("F", bound=Callable[..., Any])


class StorageError(Exception):
    """存储层领域异常基类，不含任何 HTTP 概念。"""

    def __init__(self, code: str, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.field = field


class KeyNotFound(StorageError):
    def __init__(self) -> None:
        super().__init__("KEY_NOT_FOUND", "当前键不存在或已删除", "key")


class VersionNotFound(StorageError):
    def __init__(self) -> None:
        super().__init__("VERSION_NOT_FOUND", "目标版本不存在或已被回滚移除", "version")


class VersionConflict(StorageError):
    def __init__(self) -> None:
        super().__init__("VERSION_CONFLICT", "全库版本已变化，请刷新后重新确认", "expectedVersion")


class VersionExhausted(StorageError):
    def __init__(self) -> None:
        super().__init__("VERSION_EXHAUSTED", "可用版本号已耗尽，停止新增记录", None)


class StorageUnavailable(StorageError):
    def __init__(self, category: str = "storage_unavailable") -> None:
        super().__init__(
            "STORAGE_UNAVAILABLE",
            "存储不可用或提交结果无法确认，请检查存储并刷新核实",
            None,
        )
        self.category = category


@dataclass(frozen=True)
class KvRecord:
    key: str
    value: str
    version: int


@dataclass(frozen=True)
class HistoryChange:
    version: int
    op: str
    value: str
    at: str


def log_event(log_dir: Path, category: str, detail: str = "") -> None:
    """只记恢复失败类别或脱敏后的请求摘要，绝不记原始键值、请求体或 SQL 参数。"""
    try:
        if not _within_data_dir(log_dir):
            return
        log_dir.mkdir(parents=True, exist_ok=True)
        text = detail.replace("\n", " ").replace("\r", " ")[:200]
        line = f"{datetime.now(UTC).isoformat()} {category}"
        if text:
            line += f" {text}"
        with (log_dir / "storage.log").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def _utc_now_rfc3339() -> str:
    now = datetime.now(UTC)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def _guard(category: str) -> Callable[[F], F]:
    """把未预期的 sqlite/OSError 转成脱敏的存储故障。"""

    def decorator(fn: F) -> F:
        @wraps(fn)
        def wrapped(self: KvStore, *args: Any, **kwargs: Any) -> Any:
            try:
                return fn(self, *args, **kwargs)
            except StorageError:
                raise
            except (sqlite3.Error, OSError) as exc:
                log_event(self.log_dir, category)
                raise StorageUnavailable(category) from exc

        return cast(F, wrapped)

    return decorator


class KvStore:
    """SQLite 单事件表存储。每个操作独立开闭连接，多步读取共用同一读事务。"""

    def __init__(self, db_path: Path | str | None = None) -> None:
        try:
            candidate = (
                Path(db_path) if db_path is not None else resolve_data_dir() / DEFAULT_DB_NAME
            )
            if not candidate.is_absolute():
                candidate = REPO_ROOT / candidate
            resolved = candidate.resolve()
            if not _within_data_dir(resolved):
                raise StorageUnavailable("data_dir_out_of_range")
            self.db_path = resolved
            self.log_dir = resolved.parent
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._ensure_ready()
        except StorageUnavailable:
            raise
        except OSError as exc:
            raise StorageUnavailable("init_failed") from exc

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("PRAGMA synchronous=EXTRA")
            conn.execute("PRAGMA temp_store=MEMORY")
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _read_tx(self) -> Iterator[sqlite3.Connection]:
        with self._connection() as conn:
            conn.execute("BEGIN")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def _ensure_ready(self) -> None:
        try:
            existed = self.db_path.exists()
            if existed and self.db_path.stat().st_size == 0:
                log_event(self.log_dir, "empty_database")
                raise StorageUnavailable("empty_database")
            with self._connection() as conn:
                if existed:
                    self._verify(conn)
                else:
                    self._initialize(conn)
        except StorageUnavailable:
            raise
        except (sqlite3.Error, OSError) as exc:
            log_event(self.log_dir, "open_failed")
            raise StorageUnavailable("open_failed") from exc

    def _initialize(self, conn: sqlite3.Connection) -> None:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "CREATE TABLE events ("
                "version INTEGER PRIMARY KEY AUTOINCREMENT, "
                "key TEXT NOT NULL COLLATE BINARY, "
                "op TEXT NOT NULL CHECK (op IN ('set', 'delete')), "
                "value TEXT NOT NULL, "
                "at TEXT NOT NULL)"
            )
            conn.execute("CREATE INDEX idx_events_key_version ON events (key, version)")
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def _verify(self, conn: sqlite3.Connection) -> None:
        user_version = conn.execute("PRAGMA user_version").fetchone()[0]
        if user_version != SCHEMA_VERSION:
            log_event(self.log_dir, "schema_mismatch")
            raise StorageUnavailable("schema_mismatch")
        table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='events'"
        ).fetchone()
        index = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_events_key_version'"
        ).fetchone()
        columns = {row[1] for row in conn.execute("PRAGMA table_info(events)").fetchall()}
        if table is None or index is None or columns != _EXPECTED_COLUMNS:
            log_event(self.log_dir, "schema_incomplete")
            raise StorageUnavailable("schema_incomplete")
        check = conn.execute("PRAGMA integrity_check").fetchone()
        if check is None or check[0] != "ok":
            log_event(self.log_dir, "integrity_check_failed")
            raise StorageUnavailable("integrity_check_failed")

    @staticmethod
    def _sequence(conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='events'").fetchone()
        return int(row[0]) if row is not None else 0

    @staticmethod
    def _current_version(conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT COALESCE(MAX(version), 0) FROM events").fetchone()
        return int(row[0])

    def _append(self, conn: sqlite3.Connection, key: str, op: str, value: str) -> int:
        if self._sequence(conn) >= MAX_VERSION:
            log_event(self.log_dir, "version_exhausted")
            raise VersionExhausted()
        cursor = conn.execute(
            "INSERT INTO events (key, op, value, at) VALUES (?, ?, ?, ?)",
            (key, op, value, _utc_now_rfc3339()),
        )
        lastrowid = cursor.lastrowid
        if lastrowid is None or not 1 <= lastrowid <= MAX_VERSION:
            raise VersionExhausted()
        return int(lastrowid)

    @staticmethod
    def _latest(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT version, op, value FROM events WHERE key = ? ORDER BY version DESC LIMIT 1",
            (key,),
        ).fetchone()

    @_guard("write_failed")
    def set_key(self, key: str, value: str) -> KvRecord:
        with self._write_tx() as conn:
            version = self._append(conn, key, "set", value)
            return KvRecord(key=key, value=value, version=version)

    @_guard("read_failed")
    def get_key(self, key: str) -> KvRecord:
        with self._read_tx() as conn:
            row = self._latest(conn, key)
            if row is None or row["op"] != "set":
                raise KeyNotFound()
            return KvRecord(key=key, value=row["value"], version=int(row["version"]))

    @_guard("delete_failed")
    def delete_key(self, key: str) -> int:
        with self._write_tx() as conn:
            row = self._latest(conn, key)
            if row is None or row["op"] != "set":
                raise KeyNotFound()
            return self._append(conn, key, "delete", row["value"])

    @_guard("history_failed")
    def history(self, key: str) -> list[HistoryChange]:
        with self._read_tx() as conn:
            rows = conn.execute(
                "SELECT version, op, value, at FROM events WHERE key = ? ORDER BY version ASC",
                (key,),
            ).fetchall()
            return [
                HistoryChange(int(r["version"]), r["op"], r["value"], r["at"]) for r in rows
            ]

    @_guard("versions_failed")
    def versions(self) -> list[int]:
        with self._read_tx() as conn:
            rows = conn.execute("SELECT version FROM events ORDER BY version ASC").fetchall()
            return [0] + [int(r["version"]) for r in rows]

    @_guard("rollback_failed")
    def rollback(self, version: int, expected_version: int | None = None) -> int:
        with self._write_tx() as conn:
            current = self._current_version(conn)
            if version != 0 and conn.execute(
                "SELECT 1 FROM events WHERE version = ?", (version,)
            ).fetchone() is None:
                raise VersionNotFound()
            if expected_version is not None and expected_version != current:
                raise VersionConflict()
            if version != current:
                conn.execute("DELETE FROM events WHERE version > ?", (version,))
            return version
