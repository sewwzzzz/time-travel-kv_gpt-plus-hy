# 本地键值存储 API 契约

现有健康检查保持不变。下列 `/api` 端点为 [CHG-0006](../docs/changes/0006-kv-store/README.md) 的接口契约，已按此实现。前后端以此为准，落地时对照 FastAPI 生成的 `/openapi.json` 做契约测试。兼容变更只增可选字段，破坏性变更另走完整评审。

## 请求和返回

浏览器使用同源相对路径。请求体与响应均为 UTF-8 JSON，POST 指定 `Content-Type: application/json`。业务响应禁止缓存（`Cache-Control: no-store`）。表内字段均必填，唯独回滚的 `expectedVersion` 可省略。示例中的版本只用于说明字段。

| 方法与路径 | 请求 | 成功时 HTTP 200 | 业务失败 |
| --- | --- | --- | --- |
| GET `/health` | 无 | `{"status":"ok"}` | 只检查服务存活 |
| POST `/api/kv` | `{"key":"A","value":"红"}` | `{"key":"A","value":"红","version":1}` | 存储故障或版本耗尽 |
| GET `/api/kv` | 查询串 `?key=A` | `{"key":"A","value":"红","version":1}` | 键不存在或已删除返回 `KEY_NOT_FOUND` |
| DELETE `/api/kv` | 查询串 `?key=A` | `{"key":"A","version":3}` | 键不存在返回 `KEY_NOT_FOUND`，不写记录 |
| GET `/api/history` | 查询串 `?key=A` | `{"key":"A","changes":[]}`，有记录时见下例 | 从未变更或记录全部被裁掉时仍成功 |
| GET `/api/versions` | 无 | `{"currentVersion":3,"versions":[0,1,2,3]}` | 存储故障 |
| POST `/api/rollback` | `{"version":1,"expectedVersion":3}` | `{"currentVersion":1}` | 目标无效返回 `VERSION_NOT_FOUND`，起点已变返回 `VERSION_CONFLICT` |

- `key` 必须是非空且不全为空白的字符串，按原文区分大小写，保留首尾空格，不做 Unicode 归一化。查询参数用 URLSearchParams 等价编码，`a/b +&` 传为 `?key=a%2Fb+%2B%26`。禁止重复传同一查询参数。
- `value` 必须是字符串，允许空串、换行和空白，禁止把数字、布尔、null、数组、对象转成字符串。键和值均须能编码为 UTF-8。
- 版本号为 JSON 整数，范围为 0 至 9007199254740991。拒绝字符串、浮点数、布尔和 null。缺少必填项、额外请求字段、非法查询或格式错误统一按下表处理。校验在变更前完成。
- 写入响应的 `version` 是本次写入号，读取返回该键最后一次有效写入号，删除返回本次删除号。全库当前号只看 `currentVersion`。每次写入（含同值覆盖）和成功删除各产生一个全库唯一递增版本。读操作不产生版本。

## 历史与回滚

下例中版本 2 修改了另一个键。历史按实际提交顺序（版本升序）排列，`at` 是 UTC 的 RFC 3339 时间，用于展示。操作 `set` 的 `value` 表示写入的新值，`delete` 的 `value` 表示删除前的值。删除后历史仍可查，读取返回 404。

```json
{
  "key": "A",
  "changes": [
    {"version": 1, "op": "set", "value": "红", "at": "2026-12-27T08:00:00.000Z"},
    {"version": 3, "op": "delete", "value": "红", "at": "2026-12-27T08:02:00.000Z"}
  ]
}
```

1. `versions` 按升序返回全部可选版本，始终含空库 0。最后一项是当前号。只能选择列表中的实际成员，不能按整数区间推算。
2. 回滚先检查目标存在，再检查可选的 `expectedVersion` 是否等于当前号。界面必传确认时看到的起点，省略表示直接基于执行时的状态回滚。检查与变更不可分割。
3. 成功后保留目标版本及以前的全部记录，永久丢弃之后所有键的变更，不生成回滚记录。选当前版本成功且无变化。回到 0 清空可见数据和历史。
4. 例中回到 1 后，若下一次写入分到 4，列表为 `[0,1,4]`。版本 2、3 永久失效，不能被重新分配。即使重启也遵守此规则。

## 统一错误

业务端点的非成功响应形如 `{"error":{"code":"VERSION_NOT_FOUND","message":"目标版本不存在或已被回滚移除","field":"version"}}`。三个字段均必有，`field` 为出错参数名或 null。前端按稳定的 `code` 分支，展示中文 `message`。不返回框架堆栈、SQL、路径、原始键值或请求体。

| HTTP | code | 原因与处理 |
| --- | --- | --- |
| 422 | INVALID_ARGUMENT | 参数或 JSON 错误，包括非法版本类型、负数、超出范围。明确指出字段和约束，修正后再提交。 |
| 415 | UNSUPPORTED_MEDIA_TYPE | POST 使用了错误的媒体类型，改用 JSON。 |
| 404 | KEY_NOT_FOUND | 当前键不存在，清空旧读数，仍可查历史。 |
| 404 | VERSION_NOT_FOUND | 格式合法但版本从未存在或已丢弃，刷新版本列表。 |
| 409 | VERSION_CONFLICT | 确认后全库版本已变，刷新并重新确认。 |
| 409 | VERSION_EXHAUSTED | 无可用安全整数编号，停止新增记录，保留读取能力。 |
| 503 | STORAGE_UNAVAILABLE | 存储不可用或提交结果无法确认，提示检查存储并刷新，禁止自动重放。 |

上述 4xx 均不修改数据、历史或编号。只有持久化提交成功才能返回写操作成功。网络中断或 503 时不能断言操作未生效，先重新读取状态与历史。GET 可重试，重复写入会追加记录，重复删除可能得到 404，重试无条件回滚可能裁掉新写入，客户端禁止自动重试变更。
