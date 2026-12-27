# 后端 · 可回滚的本地键值存储

FastAPI 服务，负责单键读写删、按时间顺序的历史、全库回滚与磁盘持久化。属于 [CHG-0006](../../docs/changes/0006-kv-store/README.md) 的业务实现；接口契约以 [contracts/api.md](../../contracts/api.md) 为准，运行时提供 `/openapi.json`。

## 技术栈与目录

Python + FastAPI + SQLite 标准库，无外部数据库服务。依赖见 `requirements.txt`，`ruff` / `pytest` 配置见 `pyproject.toml`。

| 路径 | 职责 |
| --- | --- |
| `app/main.py` | FastAPI 应用工厂 `create_app()`、路由、请求校验、错误处理、中间件与 `/health` |
| `app/storage.py` | `KvStore`：SQLite 单事件表、发号、历史与回滚、数据目录范围校验 |
| `tests/test_kv.py` | 契约、六条需求验收与历轮返工回归用例 |
| `tests/test_health.py` | 健康检查与日志落点用例 |

## 设计要点

- **存储模型**：`events` 单事件表，全库自增版本（整数上限 `MAX_VERSION`），每次写入（含同值覆盖）与成功删除各占一个版本，读操作不发号。历史按版本升序，回滚在同一事务内按 `version > target` 裁剪，回滚本身不生成事件；被裁掉的版本号永不复用。
- **分层边界**：HTTP 对象只出现在 `main.py`，磁盘操作只经 `storage.py`，`KvStore` 不接触请求对象；`app/main.py` 导入无磁盘副作用，首次业务请求才延迟打开库，并用锁串行化初始化，避免并发首读 503。
- **数据目录与故障**：默认落在仓库根 `data/`，可用环境变量 `KV_DATA_DIR` 指向 `data/` 内的子目录做隔离；按仓库根解析并校验最终路径位于 `data/` 内，越界直接拒绝、不回退业务库。存储不可用（坏库、空文件、结构不符、目录不可用）时业务请求返回 `503 STORAGE_UNAVAILABLE`，`/health` 仍可用。
- **校验与安全**：两条 POST 路由共用媒体类型、禁止查询参数与原始请求体严格 UTF-8 校验；错误响应统一为 `{"error":{"code","message","field"}}`，不回显原始输入、堆栈或 SQL；业务响应带 `Cache-Control: no-store`，访问日志脱敏；交互文档页已关闭，保留 `/openapi.json`。

## 启动与测试

从仓库根执行：

```bash
npm run dev:backend                      # uvicorn，127.0.0.1:8000
python -m pytest -q backend              # 测试
python -m ruff check backend             # lint
python -m mypy --ignore-missing-imports backend/app   # 类型检查
```

运行数据落在仓库 `data/`（已被 `.gitignore` 忽略）。需要隔离测试时设置 `KV_DATA_DIR`（只能是 `data/` 内的相对或绝对路径），不要清理整个 `data/`。

验收结果、门禁记录与人工审批状态见 [04-验证](../../docs/changes/0006-kv-store/04-验证.md) 与 [05-发布](../../docs/changes/0006-kv-store/05-发布.md)。
