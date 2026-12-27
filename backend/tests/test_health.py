"""后端健康检查测试：注入专用日志目录与隔离根，不依赖宿主环境变量或真实业务库。"""

import gc
import shutil
import tempfile
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import storage
from app.main import app

client = TestClient(app)


def test_health(monkeypatch: pytest.MonkeyPatch) -> None:
    """健康检查返回 ok，审计日志只落在注入的专用目录，隔离根默认库不被触碰。"""
    scratch = storage.DATA_DIR / "test-runs"
    scratch.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix="health-", dir=scratch))
    isolated_root = base / "project"
    fake_data = isolated_root / "data"
    fake_data.mkdir(parents=True, exist_ok=True)
    log_dir = fake_data / "logs"
    monkeypatch.setattr(storage, "REPO_ROOT", isolated_root)
    monkeypatch.setattr(storage, "DATA_DIR", fake_data)
    monkeypatch.setenv("KV_DATA_DIR", str(log_dir))
    try:
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        assert resp.headers["Cache-Control"] == "no-store"
        assert (log_dir / "storage.log").exists()
        assert not (fake_data / "kv.sqlite3").exists()
    finally:
        gc.collect()
        for _ in range(10):
            try:
                shutil.rmtree(base)
                break
            except OSError:
                time.sleep(0.05)
