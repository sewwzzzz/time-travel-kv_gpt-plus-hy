"""CHG-0006 第 2 轮验收与回归测试：隔离库覆盖 REQ-0006-01 至 REQ-0006-06。"""

from __future__ import annotations

import gc
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import storage
from app.main import create_app
from app.storage import (
    DATA_DIR,
    MAX_VERSION,
    REPO_ROOT,
    KvStore,
    StorageUnavailable,
    resolve_data_dir,
)

RFC3339_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


@pytest.fixture
def store_dir() -> Iterator[Path]:
    base = DATA_DIR / "test-runs"
    base.mkdir(parents=True, exist_ok=True)
    path = Path(tempfile.mkdtemp(prefix="kv-", dir=base))
    yield path
    gc.collect()
    for _ in range(10):
        try:
            shutil.rmtree(path)
            break
        except OSError:
            time.sleep(0.05)


@pytest.fixture
def db_path(store_dir: Path) -> Path:
    return store_dir / "kv.sqlite3"


@pytest.fixture
def store(db_path: Path) -> KvStore:
    return KvStore(db_path)


@pytest.fixture
def client(store: KvStore) -> Iterator[TestClient]:
    with TestClient(create_app(store)) as instance:
        yield instance


def _put(client: TestClient, key: str, value: str) -> dict[str, Any]:
    resp = client.post("/api/kv", json={"key": key, "value": value})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _get(client: TestClient, key: str) -> Any:
    return client.get("/api/kv", params={"key": key})


def _history(client: TestClient, key: str) -> dict[str, Any]:
    resp = client.get("/api/history", params={"key": key})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _versions(client: TestClient) -> dict[str, Any]:
    resp = client.get("/api/versions")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _delete(client: TestClient, key: str) -> Any:
    return client.delete("/api/kv", params={"key": key})


def _rollback(client: TestClient, version: int, expected: int | None = None) -> Any:
    body: dict[str, Any] = {"version": version}
    if expected is not None:
        body["expectedVersion"] = expected
    return client.post("/api/rollback", json=body)


def _snapshot(client: TestClient) -> dict[str, Any]:
    """采集全库可见状态，用于非法请求前后逐项比对。"""
    version_info = _versions(client)
    result: dict[str, Any] = {"versions": version_info["versions"]}
    for key in ("A", "B", "C", "a/b +&", " A", "a", "\ufffd", "secret-key-for-log-check"):
        res = _get(client, key)
        result[f"get:{key}"] = (res.status_code, res.json())
        result[f"hist:{key}"] = _history(client, key)["changes"]
    return result


def _next_write_version(client: TestClient, key: str = "__probe__") -> int:
    """用一次合法写入验证非法请求没有消耗发号上限。"""
    return _put(client, key, "probe")["version"]


def _run_crash_child(db_path: Path, point: str, action: str) -> int:
    """在隔离测试子进程的事务边界硬退出，模拟提交前/提交后响应前的进程中断。"""
    if point == "before_commit":
        exit_code = "os._exit(9)"
    elif point == "after_commit":
        exit_code = "conn.execute('COMMIT')\n                os._exit(9)"
    else:
        raise ValueError(point)
    script = f"""
import os, sqlite3, sys
from contextlib import contextmanager
sys.path.insert(0, {str(REPO_ROOT / 'backend')!r})
from app.storage import KvStore

class FaultStore(KvStore):
    @contextmanager
    def _write_tx(self):
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                yield conn
                {exit_code}
            except BaseException:
                try:
                    conn.execute('ROLLBACK')
                except sqlite3.Error:
                    pass
                raise

store = FaultStore({str(db_path)!r})
{action}
"""
    return subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    ).returncode


def _run_cross_process_reader(db_path: Path) -> dict[str, Any]:
    """另起独立 Python 进程打开同一隔离库，通过路由复读全库状态。"""
    script = f"""
import json, sys
sys.path.insert(0, {str(REPO_ROOT / 'backend')!r})
from fastapi.testclient import TestClient
from app.main import create_app
from app.storage import KvStore
with TestClient(create_app(KvStore({str(db_path)!r}))) as c:
    print(json.dumps({{
        'versions': c.get('/api/versions').json(),
        'C': c.get('/api/kv', params={{'key': 'C'}}).json(),
        'A_hist': c.get('/api/history', params={{'key': 'A'}}).json(),
    }}, ensure_ascii=False))
"""
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("case_id", ["REQ-0006-01"])
def test_REQ_0006_01_write_read_restart(client: TestClient, db_path: Path, case_id: str) -> None:
    """HTTP 写入、跨端读回、反向覆盖；重新打开应用后复读；空串、中文、斜杠键往返。"""
    assert _put(client, "A", "红") == {"key": "A", "value": "红", "version": 1}
    assert _get(client, "A").json() == {"key": "A", "value": "红", "version": 1}
    assert _put(client, "A", "绿") == {"key": "A", "value": "绿", "version": 2}
    assert _get(client, "A").json() == {"key": "A", "value": "绿", "version": 2}

    for key in ("a/b +&", " A", "a"):
        assert _put(client, key, "行1\n行2").get("key") == key
    assert _get(client, "a/b +&").json()["value"] == "行1\n行2"
    assert _get(client, " A").json()["value"] == "行1\n行2"
    assert _get(client, "a").json()["value"] == "行1\n行2"
    assert _put(client, "空值键", "").get("value") == ""
    assert _get(client, "空值键").json()["value"] == ""

    # 重新打开应用（同进程新实例，同一数据目录）复读。
    with TestClient(create_app(KvStore(db_path))) as reopened:
        assert _get(reopened, "A").json() == {"key": "A", "value": "绿", "version": 2}
        assert _get(reopened, "a/b +&").json()["value"] == "行1\n行2"
        assert _get(reopened, "空值键").json()["value"] == ""
        assert _versions(reopened)["currentVersion"] == 6


@pytest.mark.parametrize("case_id", ["REQ-0006-01"])
def test_REQ_0006_01_commit_boundary(client: TestClient, db_path: Path, case_id: str) -> None:
    """提交前中断不产生记录；提交后响应前中断只保留一次写入。"""
    assert _run_crash_child(db_path, "before_commit", "store.set_key('A', '红')") == 9
    with TestClient(create_app(KvStore(db_path))) as reopened:
        assert _versions(reopened) == {"currentVersion": 0, "versions": [0]}
        assert _get(reopened, "A").status_code == 404

    assert _run_crash_child(db_path, "after_commit", "store.set_key('A', '红')") == 9
    with TestClient(create_app(KvStore(db_path))) as reopened:
        assert _get(reopened, "A").json() == {"key": "A", "value": "红", "version": 1}
        assert _put(reopened, "B", "蓝")["version"] == 2


@pytest.mark.parametrize("case_id", ["REQ-0006-01", "REQ-0006-06"])
def test_REQ_0006_01_corrupt_or_empty_file_fails_closed(
    db_path: Path, case_id: str
) -> None:
    """已有文件为空、损坏或结构不兼容时停止业务读写，严禁重建或覆盖。"""
    db_path.write_bytes(b"not-a-sqlite-database")
    with pytest.raises(StorageUnavailable):
        KvStore(db_path)
    assert db_path.read_bytes() == b"not-a-sqlite-database"

    empty_path = db_path.parent / "empty.sqlite3"
    empty_path.write_bytes(b"")
    with pytest.raises(StorageUnavailable):
        KvStore(empty_path)
    assert empty_path.read_bytes() == b""

    compat_path = db_path.parent / "good.sqlite3"
    with TestClient(create_app(KvStore(compat_path))) as good:
        assert _put(good, "A", "红")["version"] == 1
    with sqlite3.connect(str(compat_path)) as conn:
        conn.execute("PRAGMA user_version=99")
    original = compat_path.read_bytes()
    with pytest.raises(StorageUnavailable):
        KvStore(compat_path)
    assert compat_path.read_bytes() == original


@pytest.mark.parametrize("case_id", ["REQ-0006-06", "REQ-0006-01"])
def test_REQ_0006_06_storage_unavailable_returns_503(
    monkeypatch: pytest.MonkeyPatch, store_dir: Path, case_id: str
) -> None:
    """坏库、空文件、错误结构版本在 HTTP 层统一返回 503，健康检查仍可用，原文件字节不变。"""
    cases = {
        "corrupt": b"not-a-sqlite-database",
        "empty": b"",
    }
    for name, content in cases.items():
        target_dir = store_dir / name
        target_dir.mkdir(parents=True, exist_ok=True)
        db_file = target_dir / "kv.sqlite3"
        db_file.write_bytes(content)
        monkeypatch.setenv("KV_DATA_DIR", str(target_dir))
        with TestClient(create_app()) as broken:
            assert broken.get("/health").json() == {"status": "ok"}
            for method, path, kwargs in (
                ("GET", "/api/versions", {}),
                ("GET", "/api/kv", {"params": {"key": "A"}}),
                ("POST", "/api/kv", {"json": {"key": "A", "value": "红"}}),
                ("POST", "/api/rollback", {"json": {"version": 0}}),
            ):
                resp = broken.request(method, path, **kwargs)
                assert resp.status_code == 503, (name, path, resp.text)
                assert resp.json()["error"]["code"] == "STORAGE_UNAVAILABLE"
                assert resp.headers["Cache-Control"] == "no-store"
        assert db_file.read_bytes() == content

    mismatch_dir = store_dir / "mismatch"
    mismatch_dir.mkdir(parents=True, exist_ok=True)
    mismatch_file = mismatch_dir / "kv.sqlite3"
    with TestClient(create_app(KvStore(mismatch_file))) as good:
        assert _put(good, "A", "红")["version"] == 1
    with sqlite3.connect(str(mismatch_file)) as conn:
        conn.execute("PRAGMA user_version=99")
    original = mismatch_file.read_bytes()
    monkeypatch.setenv("KV_DATA_DIR", str(mismatch_dir))
    with TestClient(create_app()) as broken:
        assert broken.get("/health").status_code == 200
        resp = broken.get("/api/versions")
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "STORAGE_UNAVAILABLE"
    assert mismatch_file.read_bytes() == original


@pytest.mark.parametrize("case_id", ["REQ-0006-06"])
def test_REQ_0006_06_import_has_no_db_side_effect(
    store_dir: Path, case_id: str
) -> None:
    """仅导入 app.main 不创建默认库，数据目录可由 KV_DATA_DIR 注入。"""
    target_dir = store_dir / "import-only"
    target_dir.mkdir(parents=True, exist_ok=True)
    script = f"""
import sys
sys.path.insert(0, {str(REPO_ROOT / 'backend')!r})
import app.main
print('imported')
"""
    env = dict(os.environ)
    env["KV_DATA_DIR"] = str(target_dir)
    result = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "imported"
    assert not (target_dir / "kv.sqlite3").exists()


@pytest.mark.parametrize("case_id", ["REQ-0006-02"])
def test_REQ_0006_02_delete_isolation(client: TestClient, db_path: Path, case_id: str) -> None:
    """删除仅影响目标键；重复删除报错不追加事件；空串值也能删除。"""
    assert _put(client, "A", "红")["version"] == 1
    assert _put(client, "B", "蓝")["version"] == 2
    assert _put(client, "空键", "")["version"] == 3

    resp = _delete(client, "A")
    assert resp.status_code == 200
    assert resp.json() == {"key": "A", "version": 4}
    missing = _get(client, "A")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "KEY_NOT_FOUND"
    assert _get(client, "B").json() == {"key": "B", "value": "蓝", "version": 2}
    assert _history(client, "A")["changes"][-1]["value"] == "红"
    assert _delete(client, "空键").json() == {"key": "空键", "version": 5}
    assert _history(client, "空键")["changes"][-1]["value"] == ""

    second = _delete(client, "A")
    assert second.status_code == 404
    assert second.json()["error"]["code"] == "KEY_NOT_FOUND"

    with TestClient(create_app(KvStore(db_path))) as restarted:
        assert _get(restarted, "A").status_code == 404
        assert _get(restarted, "B").json()["value"] == "蓝"
        assert _versions(restarted) == {"currentVersion": 5, "versions": [0, 1, 2, 3, 4, 5]}


@pytest.mark.parametrize("case_id", ["REQ-0006-03"])
def test_REQ_0006_03_history_order_and_format(client: TestClient, case_id: str) -> None:
    """交错两键，覆盖、同值写、删除、重建按版本升序逐条可见，无 B 记录。"""
    assert _put(client, "A", "红")["version"] == 1
    assert _put(client, "B", "蓝")["version"] == 2
    assert _put(client, "A", "绿")["version"] == 3
    assert _put(client, "A", "绿")["version"] == 4
    assert _delete(client, "A").json()["version"] == 5
    assert _put(client, "A", "红")["version"] == 6

    changes = _history(client, "A")["changes"]
    assert [(c["version"], c["op"], c["value"]) for c in changes] == [
        (1, "set", "红"),
        (3, "set", "绿"),
        (4, "set", "绿"),
        (5, "delete", "绿"),
        (6, "set", "红"),
    ]
    assert all(RFC3339_UTC.match(c["at"]) for c in changes)
    assert [c["version"] for c in changes] == sorted(c["version"] for c in changes)
    assert [c["version"] for c in _history(client, "B")["changes"]] == [2]

    assert _delete(client, "A").status_code == 200
    assert [(c["version"], c["op"]) for c in _history(client, "A")["changes"]] == [
        (1, "set"),
        (3, "set"),
        (4, "set"),
        (5, "delete"),
        (6, "set"),
        (7, "delete"),
    ]
    assert _history(client, "C") == {"key": "C", "changes": []}


def _build_design_sequence(client: TestClient) -> None:
    assert _put(client, "A", "红")["version"] == 1
    assert _put(client, "B", "蓝")["version"] == 2
    assert _put(client, "A", "绿")["version"] == 3
    assert _delete(client, "B").json()["version"] == 4
    assert _put(client, "C", "白")["version"] == 5


@pytest.mark.parametrize("case_id", ["REQ-0006-04", "REQ-0006-05"])
def test_REQ_0006_04_rollback_state_evolution_and_cross_process(
    client: TestClient, db_path: Path, case_id: str
) -> None:
    """严格复现设计状态演算表：2→6、回到 4 被拒、回到 0 后续写 [0,7]，并跨进程读回。"""
    _build_design_sequence(client)
    assert _versions(client) == {"currentVersion": 5, "versions": [0, 1, 2, 3, 4, 5]}
    assert _get(client, "A").json() == {"key": "A", "value": "绿", "version": 3}
    assert _get(client, "B").status_code == 404
    assert _get(client, "C").json()["value"] == "白"

    assert _rollback(client, 2, 5).json() == {"currentVersion": 2}
    assert _versions(client) == {"currentVersion": 2, "versions": [0, 1, 2]}
    assert _get(client, "A").json() == {"key": "A", "value": "红", "version": 1}
    assert _get(client, "B").json() == {"key": "B", "value": "蓝", "version": 2}
    assert _get(client, "C").status_code == 404
    assert _history(client, "C") == {"key": "C", "changes": []}

    with TestClient(create_app(KvStore(db_path))) as reopened:
        assert _versions(reopened)["versions"] == [0, 1, 2]
        assert _delete(reopened, "A").json() == {"key": "A", "version": 6}

    assert _versions(client) == {"currentVersion": 6, "versions": [0, 1, 2, 6]}
    assert [(c["version"], c["op"], c["value"]) for c in _history(client, "A")["changes"]] == [
        (1, "set", "红"),
        (6, "delete", "红"),
    ]
    assert _history(client, "C") == {"key": "C", "changes": []}

    gone = _rollback(client, 4, 6)
    assert gone.status_code == 404
    assert gone.json()["error"]["code"] == "VERSION_NOT_FOUND"

    assert _rollback(client, 0, 6).json() == {"currentVersion": 0}
    assert _put(client, "C", "")["version"] == 7
    expected = {
        "versions": {"currentVersion": 7, "versions": [0, 7]},
        "C": {"key": "C", "value": "", "version": 7},
        "A_hist": {"key": "A", "changes": []},
    }
    assert _versions(client) == expected["versions"]
    assert _get(client, "C").json() == expected["C"]
    assert _history(client, "A") == expected["A_hist"]
    assert _get(client, "B").status_code == 404
    assert _history(client, "B") == {"key": "B", "changes": []}

    # 真正另起进程打开同一文件读回，证明持久化而非同进程内存残留。
    assert _run_cross_process_reader(db_path) == expected


@pytest.mark.parametrize("case_id", ["REQ-0006-04"])
def test_REQ_0006_04_rollback_to_delete_event(
    client: TestClient, db_path: Path, case_id: str
) -> None:
    """回滚到删除事件版本 4 时该键保持缺失，历史保留删除前值。"""
    _build_design_sequence(client)
    assert _rollback(client, 4, 5).json() == {"currentVersion": 4}
    assert _versions(client) == {"currentVersion": 4, "versions": [0, 1, 2, 3, 4]}
    assert _get(client, "A").json() == {"key": "A", "value": "绿", "version": 3}
    assert _get(client, "B").status_code == 404
    assert _get(client, "C").status_code == 404
    assert [(c["version"], c["op"], c["value"]) for c in _history(client, "B")["changes"]] == [
        (2, "set", "蓝"),
        (4, "delete", "蓝"),
    ]
    assert _put(client, "D", "黄")["version"] == 6
    assert _versions(client)["versions"] == [0, 1, 2, 3, 4, 6]
    assert _run_cross_process_reader(db_path)["versions"]["currentVersion"] == 6


@pytest.mark.parametrize("case_id", ["REQ-0006-05"])
def test_REQ_0006_05_continue_and_no_version_reuse(
    client: TestClient, db_path: Path, case_id: str
) -> None:
    """回滚后续写使用发号上限；旧号不可选、不可回滚，二次回滚继续演进。"""
    _build_design_sequence(client)
    assert _rollback(client, 2, 5).status_code == 200
    assert _delete(client, "A").json()["version"] == 6
    assert _versions(client)["versions"] == [0, 1, 2, 6]

    assert _rollback(client, 4, 6).status_code == 404
    assert _versions(client)["versions"] == [0, 1, 2, 6]

    assert _rollback(client, 2, 6).json() == {"currentVersion": 2}
    assert _put(client, "D", "黄")["version"] == 7
    assert _versions(client) == {"currentVersion": 7, "versions": [0, 1, 2, 7]}
    assert _get(client, "D").json()["value"] == "黄"
    assert _get(client, "A").json()["value"] == "红"
    assert _rollback(client, 7, 7).json() == {"currentVersion": 7}

    conflict = _rollback(client, 2, 6)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "VERSION_CONFLICT"
    assert _versions(client)["versions"] == [0, 1, 2, 7]

    with TestClient(create_app(KvStore(db_path))) as restarted:
        assert _put(restarted, "E", "黑")["version"] == 8
        assert _versions(restarted)["versions"] == [0, 1, 2, 7, 8]
        assert _rollback(restarted, 8, 8).status_code == 200


@pytest.mark.parametrize("case_id", ["REQ-0006-04", "REQ-0006-06"])
def test_REQ_0006_04_rollback_crash_atomicity(
    client: TestClient, db_path: Path, case_id: str
) -> None:
    """裁剪后提交前中断仍是完整旧库；提交成功后响应前中断已是完整目标库。"""
    _build_design_sequence(client)
    before = _snapshot(client)

    assert _run_crash_child(db_path, "before_commit", "store.rollback(2, 5)") == 9
    with TestClient(create_app(KvStore(db_path))) as reopened:
        assert _snapshot(reopened) == before
        assert _put(reopened, "D", "黄")["version"] == 6

    fresh_path = db_path.parent / "post-commit.sqlite3"
    with TestClient(create_app(KvStore(fresh_path))) as fresh:
        _build_design_sequence(fresh)
    assert _run_crash_child(fresh_path, "after_commit", "store.rollback(2, 5)") == 9
    with TestClient(create_app(KvStore(fresh_path))) as reopened:
        assert _versions(reopened) == {"currentVersion": 2, "versions": [0, 1, 2]}
        assert _get(reopened, "A").json() == {"key": "A", "value": "红", "version": 1}
        assert _get(reopened, "B").json() == {"key": "B", "value": "蓝", "version": 2}
        assert _get(reopened, "C").status_code == 404
        assert _put(reopened, "C", "新")["version"] == 6


@pytest.mark.parametrize("case_id", ["REQ-0006-06"])
def test_REQ_0006_06_r1_rollback_expected_null_regression(
    client: TestClient, case_id: str
) -> None:
    """R1 回归：显式 null 起点必须 422 且不改动数据；省略/起点 0/过期起点按契约处理。"""
    assert _put(client, "A", "红")["version"] == 1
    assert _put(client, "B", "蓝")["version"] == 2
    before = _snapshot(client)

    resp = client.post("/api/rollback", json={"version": 0, "expectedVersion": None})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "INVALID_ARGUMENT"
    assert resp.json()["error"]["field"] == "expectedVersion"
    assert "整数" in resp.json()["error"]["message"] and "不能为 null" in resp.json()["error"]["message"]
    assert _snapshot(client) == before
    assert _next_write_version(client) == 3

    # 同一个库继续：省略起点、起点 0、起点过期分别符合契约。
    assert _rollback(client, 0).json() == {"currentVersion": 0}
    assert _versions(client) == {"currentVersion": 0, "versions": [0]}
    assert _next_write_version(client, "C") == 4
    conflict = _rollback(client, 0, 0)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "VERSION_CONFLICT"
    assert _versions(client) == {"currentVersion": 4, "versions": [0, 4]}


@pytest.mark.parametrize("case_id", ["REQ-0006-06", "REQ-0006-02"])
def test_REQ_0006_06_r2_query_encoding_regression(
    client: TestClient, case_id: str
) -> None:
    """R2 回归：非法百分号/UTF-8 查询在 GET/历史/DELETE 上均 422，合法 U+FFFD 键不受影响。"""
    replacement_key = "\ufffd"
    assert _put(client, replacement_key, "合法替换字符")["version"] == 1
    assert _put(client, "B", "蓝")["version"] == 2
    before = _snapshot(client)

    bad_queries = [
        ("GET", "/api/kv?key=%FF"),
        ("GET", "/api/kv?key=%ZZ"),
        ("GET", "/api/kv?key=%2"),
        ("GET", "/api/kv?key=%C3%28"),
        ("GET", "/api/history?key=%FF"),
        ("DELETE", "/api/kv?key=%FF"),
        ("GET", "/api/kv?key=%EF%BF%BD&key=%EF%BF%BD"),
    ]
    for method, url in bad_queries:
        resp = client.request(method, url)
        assert resp.status_code == 422, (method, url, resp.text)
        assert resp.json()["error"]["code"] == "INVALID_ARGUMENT", (method, url)
        assert _snapshot(client) == before, (method, url)

    # 合法百分号编码的 U+FFFD 可读写、查历史、删除。
    assert _get(client, replacement_key).json() == {
        "key": replacement_key,
        "value": "合法替换字符",
        "version": 1,
    }
    assert len(_history(client, replacement_key)["changes"]) == 1
    assert _delete(client, replacement_key).json()["version"] == 3
    assert _get(client, replacement_key).status_code == 404
    assert _get(client, "B").json()["value"] == "蓝"
    assert _versions(client) == {"currentVersion": 3, "versions": [0, 1, 2, 3]}


@pytest.mark.parametrize("case_id", ["REQ-0006-06"])
def test_REQ_0006_06_invalid_requests_leave_state_untouched(
    client: TestClient, case_id: str
) -> None:
    """各类非法请求均返回明确中文约束且不改动数据、历史与发号上限。"""
    assert _put(client, "A", "红")["version"] == 1
    assert _put(client, "B", "蓝")["version"] == 2
    before = _snapshot(client)

    bad_writes: list[tuple[str, dict[str, Any], int, str, str | None, str]] = [
        ("空白键", {"key": "   ", "value": "x"}, 422, "INVALID_ARGUMENT", "key", "非空且不全为空白"),
        ("缺字段 value", {"key": "A"}, 422, "INVALID_ARGUMENT", "value", "缺少必填字段"),
        ("缺字段 key", {"value": "x"}, 422, "INVALID_ARGUMENT", "key", "缺少必填字段"),
        ("额外字段", {"key": "A", "value": "x", "extra": 1}, 422, "INVALID_ARGUMENT", "extra", "不支持的额外字段"),
        ("数字值", {"key": "A", "value": 12}, 422, "INVALID_ARGUMENT", "value", "必须是字符串"),
        ("布尔值", {"key": "A", "value": True}, 422, "INVALID_ARGUMENT", "value", "必须是字符串"),
        ("null 值", {"key": "A", "value": None}, 422, "INVALID_ARGUMENT", "value", "必须是字符串"),
        ("数组值", {"key": "A", "value": ["x"]}, 422, "INVALID_ARGUMENT", "value", "必须是字符串"),
        ("对象值", {"key": "A", "value": {"x": 1}}, 422, "INVALID_ARGUMENT", "value", "必须是字符串"),
    ]
    for label, body, status, code, field, hint in bad_writes:
        resp = client.post("/api/kv", json=body)
        error = resp.json()["error"]
        assert (resp.status_code, error["code"], error["field"]) == (status, code, field), label
        assert hint in error["message"], (label, error["message"])
        assert _snapshot(client) == before, label

    bad_media = client.post("/api/kv", content='{"key":"A","value":"x"}', headers={
        "Content-Type": "text/plain"
    })
    assert bad_media.status_code == 415
    assert bad_media.json()["error"]["code"] == "UNSUPPORTED_MEDIA_TYPE"

    bad_json = client.post("/api/kv", content="{oops", headers={"Content-Type": "application/json"})
    assert bad_json.status_code == 422
    assert bad_json.json()["error"]["code"] == "INVALID_ARGUMENT"
    assert "合法的 UTF-8 JSON" in bad_json.json()["error"]["message"]
    assert _snapshot(client) == before

    bad_queries = [
        ("重复查询参数", "/api/kv?key=A&key=B"),
        ("空白查询参数", "/api/kv?key=%20%20"),
        ("额外查询参数", "/api/kv?key=A&other=1"),
        ("缺查询参数", "/api/kv"),
        ("历史重复参数", "/api/history?key=A&key=B"),
        ("版本列表带查询", "/api/versions?x=1"),
    ]
    for label, url in bad_queries:
        resp = client.get(url)
        assert resp.status_code == 422, label
        assert resp.json()["error"]["code"] == "INVALID_ARGUMENT", label
        assert _snapshot(client) == before, label

    resp = client.post("/api/rollback?version=1", json={"version": 1})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "INVALID_ARGUMENT"
    assert _snapshot(client) == before

    bad_rollbacks: list[tuple[str, dict[str, Any], int, str, str | None]] = [
        ("缺 version", {}, 422, "INVALID_ARGUMENT", "version"),
        ("显式 null 起点", {"version": 1, "expectedVersion": None}, 422, "INVALID_ARGUMENT", "expectedVersion"),
        ("负号版本", {"version": -1}, 422, "INVALID_ARGUMENT", "version"),
        ("布尔版本", {"version": True}, 422, "INVALID_ARGUMENT", "version"),
        ("浮点版本", {"version": 1.5}, 422, "INVALID_ARGUMENT", "version"),
        ("字符串版本", {"version": "1"}, 422, "INVALID_ARGUMENT", "version"),
        ("null 版本", {"version": None}, 422, "INVALID_ARGUMENT", "version"),
        ("超范围版本", {"version": MAX_VERSION + 1}, 422, "INVALID_ARGUMENT", "version"),
        ("额外字段", {"version": 1, "extra": 1}, 422, "INVALID_ARGUMENT", "extra"),
        ("间隙编号", {"version": 999}, 404, "VERSION_NOT_FOUND", "version"),
        ("未来编号", {"version": 100}, 404, "VERSION_NOT_FOUND", "version"),
        ("布尔起点", {"version": 1, "expectedVersion": False}, 422, "INVALID_ARGUMENT", "expectedVersion"),
        ("字符串起点", {"version": 1, "expectedVersion": "2"}, 422, "INVALID_ARGUMENT", "expectedVersion"),
        ("负号起点", {"version": 1, "expectedVersion": -1}, 422, "INVALID_ARGUMENT", "expectedVersion"),
        ("超范围起点", {"version": 1, "expectedVersion": MAX_VERSION + 1}, 422, "INVALID_ARGUMENT", "expectedVersion"),
    ]
    for label, body, status, code, field in bad_rollbacks:
        resp = client.post("/api/rollback", json=body)
        error = resp.json()["error"]
        assert (resp.status_code, error["code"], error["field"]) == (status, code, field), label
        assert error["message"], label
        assert _snapshot(client) == before, label

    assert _next_write_version(client, "C") == 3


@pytest.mark.parametrize("case_id", ["REQ-0006-06"])
def test_REQ_0006_06_version_exhausted(client: TestClient, store: KvStore, case_id: str) -> None:
    """发号上限耗尽时拒绝追加，保留读取与已有数据。"""
    assert _put(client, "A", "红")["version"] == 1
    with sqlite3.connect(str(store.db_path)) as conn:
        conn.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = 'events'", (MAX_VERSION,))
    resp = client.post("/api/kv", json={"key": "A", "value": "绿"})
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "VERSION_EXHAUSTED"
    assert _get(client, "A").json()["value"] == "红"
    assert _versions(client)["currentVersion"] == 1


@pytest.mark.parametrize("case_id", ["REQ-0006-01", "REQ-0006-06"])
def test_contract_openapi_no_store_and_log_redaction(
    client: TestClient, store: KvStore, case_id: str
) -> None:
    """核对 OpenAPI 请求体/查询参数/严格类型与范围、无外网文档、no-store 与日志脱敏。"""
    assert client.get("/docs").status_code >= 400  # 交互文档已关闭，不加载外部脚本
    schema = client.get("/openapi.json").json()
    assert set(schema["paths"].keys()) == {
        "/health",
        "/api/kv",
        "/api/history",
        "/api/versions",
        "/api/rollback",
    }
    assert set(schema["paths"]["/api/kv"].keys()) == {"get", "post", "delete"}
    assert "ErrorResponse" in schema["components"]["schemas"]
    assert "swagger-ui" not in schema.get("openapi", "")

    write_op = schema["paths"]["/api/kv"]["post"]
    assert write_op["requestBody"]["required"] is True
    assert write_op["requestBody"]["content"]["application/json"]["schema"]["$ref"].endswith(
        "KvWriteBody"
    )
    for path, method in (("/api/kv", "get"), ("/api/kv", "delete"), ("/api/history", "get")):
        params = schema["paths"][path][method]["parameters"]
        assert len(params) == 1
        assert params[0]["name"] == "key" and params[0]["in"] == "query"
        assert params[0]["required"] is True
        assert params[0]["schema"]["type"] == "string"

    rollback_op = schema["paths"]["/api/rollback"]["post"]
    assert rollback_op["requestBody"]["required"] is True
    assert rollback_op["requestBody"]["content"]["application/json"]["schema"]["$ref"].endswith(
        "RollbackBody"
    )
    write_schema = schema["components"]["schemas"]["KvWriteBody"]
    assert set(write_schema["required"]) == {"key", "value"}
    assert write_schema["additionalProperties"] is False
    assert write_schema["properties"]["value"]["type"] == "string"
    rollback_schema = schema["components"]["schemas"]["RollbackBody"]
    assert rollback_schema["required"] == ["version"]
    assert rollback_schema["additionalProperties"] is False
    version_schema = rollback_schema["properties"]["version"]
    assert version_schema["type"] == "integer"
    assert version_schema["minimum"] == 0 and version_schema["maximum"] == MAX_VERSION
    expected_schema = rollback_schema["properties"]["expectedVersion"]
    assert all(item.get("type") != "null" for item in expected_schema["anyOf"])
    assert any(
        item.get("minimum") == 0 and item.get("maximum") == MAX_VERSION
        for item in expected_schema["anyOf"]
    )

    secret_key = "secret-key-for-log-check"
    secret_value = "secret-value-for-log-check"
    ok = _put(client, secret_key, secret_value)
    assert ok["key"] == secret_key
    assert client.get("/health").headers["Cache-Control"] == "no-store"
    assert _get(client, secret_key).headers["Cache-Control"] == "no-store"
    err = _get(client, "no-such-key")
    assert err.headers["Cache-Control"] == "no-store"
    assert set(err.json()["error"].keys()) == {"code", "message", "field"}

    log_text = (store.log_dir / "storage.log").read_text(encoding="utf-8")
    assert secret_key not in log_text
    assert secret_value not in log_text
    assert "route=/api/kv" in log_text
    assert "KEY_NOT_FOUND" in log_text


@pytest.mark.parametrize("case_id", ["REQ-0006-06"])
def test_storage_temp_store_and_lastrowid(store: KvStore, db_path: Path, case_id: str) -> None:
    """每条连接 temp_store=MEMORY，写入返回 INSERT 实际主键且发号上限不复用。"""
    with store._connection() as conn:
        assert conn.execute("PRAGMA temp_store").fetchone()[0] == 2  # MEMORY
    first = store.set_key("A", "红")
    assert first.version == 1
    store.rollback(0, 1)
    second = store.set_key("B", "蓝")
    assert second.version == 2
    with sqlite3.connect(str(db_path)) as conn:
        assert conn.execute("SELECT MAX(version) FROM events").fetchone()[0] == 2
        assert conn.execute("SELECT seq FROM sqlite_sequence WHERE name='events'").fetchone()[0] == 2


@pytest.mark.parametrize("case_id", ["REQ-0006-06"])
def test_REQ_0006_06_s1_invalid_write_requests_leave_state_untouched(
    client: TestClient, case_id: str
) -> None:
    """S1 回归：两个 POST 共用查询参数与 UTF-8 校验，非法写入与回滚均 422 且不改数据。"""
    assert _put(client, "A", "old")["version"] == 1
    assert _put(client, "B", "蓝")["version"] == 2
    before = _snapshot(client)

    cases: list[tuple[str, str, bytes | None, dict[str, Any] | None, str, str | None]] = [
        # label, url, raw content, json body, hint, field
        ("写入额外查询参数", "/api/kv?other=1", None, {"key": "A", "value": "changed"}, "不接受查询参数", None),
        ("写入重复查询参数", "/api/kv?key=B&key=C", None, {"key": "A", "value": "changed"}, "不接受查询参数", None),
        ("写入 UTF-16", "/api/kv", '{"key":"A","value":"changed"}'.encode("utf-16"), None, "UTF-8 编码", None),
        ("写入 UTF-32", "/api/kv", '{"key":"A","value":"changed"}'.encode("utf-32"), None, "UTF-8 编码", None),
        ("写入非法 UTF-8 字节", "/api/kv", b'{"key":"A","value":"\xff"}', None, "非法 UTF-8 字节", None),
        ("写入格式错误", "/api/kv", b"{oops", None, "JSON 格式", None),
        ("回滚额外查询参数", "/api/rollback?other=1", None, {"version": 1}, "不接受查询参数", None),
        ("回滚重复查询参数", "/api/rollback?version=1&version=2", None, {"version": 1}, "不接受查询参数", None),
        ("回滚 UTF-16", "/api/rollback", '{"version":1}'.encode("utf-16"), None, "UTF-8 编码", None),
        ("回滚非法 UTF-8 字节", "/api/rollback", b'{"version":1,"x":"\xff"}', None, "非法 UTF-8 字节", None),
        ("回滚格式错误", "/api/rollback", b"{oops", None, "JSON 格式", None),
    ]
    for label, url, raw, body, hint, field in cases:
        kwargs: dict[str, Any] = {"headers": {"Content-Type": "application/json"}}
        if raw is not None:
            kwargs["content"] = raw
        else:
            kwargs["json"] = body
        resp = client.post(url, **kwargs)
        assert resp.status_code == 422, (label, resp.text)
        error = resp.json()["error"]
        assert error["code"] == "INVALID_ARGUMENT", label
        assert hint in error["message"], (label, error["message"])
        assert "请求路径或方法不受支持" not in error["message"], label
        assert error["field"] == field, label
        assert _snapshot(client) == before, label

    # 区分路由错误与编码/格式错误。
    route_err = client.post("/api/nonexistent", json={"key": "A", "value": "x"})
    assert route_err.status_code == 422
    assert route_err.json()["error"]["message"] == "请求路径或方法不受支持"

    # 合法 UTF-8 写入与回滚仍正常，且下一次发号未被非法请求消耗。
    assert _put(client, "A", "合法 UTF-8 值")["version"] == 3
    assert _rollback(client, 2, 3).json() == {"currentVersion": 2}
    assert _put(client, "C", "继续")["version"] == 4


@pytest.mark.parametrize("case_id", ["REQ-0006-01", "REQ-0006-06"])
def test_REQ_0006_01_s2_parallel_first_read_no_503(
    monkeypatch: pytest.MonkeyPatch, store_dir: Path, case_id: str
) -> None:
    """S2 回归：全新目录、单应用单进程并行首读无 503，空库 [0]、历史空、键缺失，首写为 1。"""
    for attempt in range(5):
        fresh = store_dir / f"fresh-{attempt}"
        fresh.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("KV_DATA_DIR", str(fresh))
        app = create_app()
        with TestClient(app) as instance:
            def read(kind: str) -> Any:
                if kind == "versions":
                    return instance.get("/api/versions")
                if kind == "history":
                    return instance.get("/api/history", params={"key": "A"})
                return instance.get("/api/kv", params={"key": "A"})

            with ThreadPoolExecutor(max_workers=3) as pool:
                results = list(pool.map(read, ("versions", "history", "get")))
            assert [r.status_code for r in results] == [200, 200, 404], [
                (r.status_code, r.text) for r in results
            ]
            assert results[0].json() == {"currentVersion": 0, "versions": [0]}
            assert results[1].json() == {"key": "A", "changes": []}
            assert results[2].json()["error"]["code"] == "KEY_NOT_FOUND"
            assert _put(instance, "A", "红")["version"] == 1


@pytest.mark.parametrize("case_id", ["REQ-0006-06", "REQ-0006-01"])
def test_REQ_0006_06_s5_data_dir_boundary_and_system_errors(
    monkeypatch: pytest.MonkeyPatch, store_dir: Path, case_id: str
) -> None:
    """S5 回归：按仓库根解析并限制 data/ 内；越界拒绝且不回退业务库；目录不可用返回 503。"""
    # 不同启动目录下相对路径仍解析到仓库 data/ 内。
    relative = Path("data") / "test-runs" / store_dir.name / "sub"
    monkeypatch.chdir(REPO_ROOT / "frontend")
    monkeypatch.setenv("KV_DATA_DIR", str(relative))
    assert resolve_data_dir() == (REPO_ROOT / relative).resolve()
    with TestClient(create_app()) as instance:
        assert instance.get("/health").json() == {"status": "ok"}
        assert _put(instance, "A", "红")["version"] == 1
    assert (REPO_ROOT / relative / "kv.sqlite3").exists()
    assert (REPO_ROOT / relative / "storage.log").exists()

    # 越界配置一律拒绝，健康检查仍可用，业务请求 503，绝不回退业务库。
    monkeypatch.chdir(REPO_ROOT)
    for outside in (
        "../outside",
        str(REPO_ROOT.parent / "outside"),
        "data/../escape",
    ):
        monkeypatch.setenv("KV_DATA_DIR", outside)
        with pytest.raises(StorageUnavailable):
            resolve_data_dir()
        with TestClient(create_app()) as instance:
            assert instance.get("/health").status_code == 200
            resp = instance.get("/api/versions")
            assert resp.status_code == 503
            assert resp.json()["error"]["code"] == "STORAGE_UNAVAILABLE"
    # 不回退到默认库的断言放在夹具完全控制的临时根下（见 F2 用例），
    # 不依赖真实 data/ 下是否存在业务库。

    # 目录位置被普通文件占用时，建目录的系统错误映射为 503 而非 500。
    blocker = store_dir / "blocked-dir"
    blocker.write_bytes(b"not a directory")
    monkeypatch.setenv("KV_DATA_DIR", str(blocker))
    with TestClient(create_app()) as instance:
        assert instance.get("/health").status_code == 200
        resp = instance.get("/api/versions")
        assert resp.status_code == 503, resp.text
        assert resp.json()["error"]["code"] == "STORAGE_UNAVAILABLE"


@pytest.mark.parametrize("case_id", ["REQ-0006-06", "REQ-0006-01"])
@pytest.mark.parametrize("with_existing_db", [False, True])
def test_REQ_0006_06_f2_no_fallback_under_controlled_root(
    monkeypatch: pytest.MonkeyPatch,
    store_dir: Path,
    with_existing_db: bool,
    case_id: str,
) -> None:
    """F2 回归：在夹具完全控制的临时根下验证越界不回退默认库；无库与已有库两种前置均通过。"""
    fake_root = store_dir / "fake-repo"
    fake_data = fake_root / "data"
    fake_data.mkdir(parents=True, exist_ok=True)
    default_db = fake_data / "kv.sqlite3"
    dedicated_log = fake_data / "logs"
    dedicated_log.mkdir(parents=True, exist_ok=True)

    # 在受控根的默认目录预置模拟业务库（可选前置）。
    if with_existing_db:
        with TestClient(create_app(KvStore(default_db))) as seed:
            assert _put(seed, "A", "持久化值")["version"] == 1

    original_bytes = default_db.read_bytes() if default_db.exists() else None
    default_log = fake_data / "storage.log"
    log_before = default_log.read_bytes() if default_log.exists() else b""

    monkeypatch.setattr(storage, "REPO_ROOT", fake_root)
    monkeypatch.setattr(storage, "DATA_DIR", fake_data)

    # 越界配置：健康检查 200、业务 503，绝不回退或改动受控根的默认库。
    for outside in ("../escape", str(fake_root.parent / "outside"), "data/../escape"):
        monkeypatch.setenv("KV_DATA_DIR", outside)
        with pytest.raises(StorageUnavailable):
            resolve_data_dir()
        with TestClient(create_app()) as instance:
            assert instance.get("/health").status_code == 200
            resp = instance.get("/api/versions")
            assert resp.status_code == 503
            assert resp.json()["error"]["code"] == "STORAGE_UNAVAILABLE"

    if with_existing_db:
        assert default_db.read_bytes() == original_bytes
    else:
        assert not default_db.exists()
    # 越界配置与健康检查既未回退建默认库，也未向受控根默认目录写日志。
    assert (default_log.read_bytes() if default_log.exists() else b"") == log_before

    # 健康检查在专用日志目录落盘，不污染默认库所在目录。
    monkeypatch.setenv("KV_DATA_DIR", str(dedicated_log))
    with TestClient(create_app()) as instance:
        assert instance.get("/health").status_code == 200
    assert (dedicated_log / "storage.log").exists()
    assert (default_log.read_bytes() if default_log.exists() else b"") == log_before

    # 已有库前置：越界之后内容与完整历史仍可正常读回。
    if with_existing_db:
        assert default_db.read_bytes() == original_bytes
        with TestClient(create_app(KvStore(default_db))) as verify:
            assert _get(verify, "A").json() == {"key": "A", "value": "持久化值", "version": 1}
            assert [(c["version"], c["op"], c["value"]) for c in _history(verify, "A")["changes"]] == [
                (1, "set", "持久化值")
            ]
