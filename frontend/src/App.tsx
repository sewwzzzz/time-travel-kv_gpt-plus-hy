import { useCallback, useEffect, useRef, useState } from 'react';
import {
  ApiError,
  deleteKey,
  getHealth,
  getHistory,
  getKey,
  getVersions,
  rollback,
  setKey,
  type HistoryChange,
  type VersionsResponse,
} from './api';

type ReadState =
  | { kind: 'idle'; key: string }
  | { kind: 'value'; key: string; value: string; version: number }
  | { kind: 'missing'; key: string; message: string }
  | { kind: 'error'; key: string; message: string };

function messageOf(err: unknown): string {
  return err instanceof Error ? err.message : '请求失败，请刷新后核实当前状态';
}

export function App() {
  const [health, setHealth] = useState('未连接');
  const [keyInput, setKeyInput] = useState('A');
  const [valueInput, setValueInput] = useState('');
  const [readState, setReadState] = useState<ReadState>({ kind: 'idle', key: 'A' });
  const [history, setHistory] = useState<{ key: string; changes: HistoryChange[] } | null>(null);
  const [historyError, setHistoryError] = useState<string | null>(null);
  const [versions, setVersions] = useState<VersionsResponse | null>(null);
  const [versionsError, setVersionsError] = useState<string | null>(null);
  const [selectedVersion, setSelectedVersion] = useState('');
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [confirmTarget, setConfirmTarget] = useState<number | null>(null);
  const [confirmStart, setConfirmStart] = useState<number | null>(null);
  // generationRef 只标记查询结果是否过期；操作锁用 busyRef + opIdRef 独立维护，
  // 避免切键递增 generation 后旧操作永不释放 busy。
  const generationRef = useRef(0);
  const activeKeyRef = useRef('A');
  const busyRef = useRef(false);
  const opIdRef = useRef(0);
  const confirmRef = useRef<{ target: number | null; start: number | null }>({
    target: null,
    start: null,
  });

  const setConfirmation = (target: number | null, start: number | null) => {
    confirmRef.current = { target, start };
    setConfirmTarget(target);
    setConfirmStart(start);
  };

  const refreshAll = useCallback(async (key: string, gen: number) => {
    const [versionsResult, historyResult, readResult] = await Promise.allSettled([
      getVersions(),
      getHistory(key),
      getKey(key),
    ]);
    if (gen !== generationRef.current || key !== activeKeyRef.current) return;
    if (versionsResult.status === 'fulfilled') {
      const current = versionsResult.value;
      setVersions(current);
      setVersionsError(null);
      setSelectedVersion((prev) =>
        prev !== '' && current.versions.includes(Number(prev)) ? prev : '',
      );
      // 版本过期、起点改变或目标失效时撤销已打开的确认框。
      const { target, start } = confirmRef.current;
      if (target !== null && (start !== current.currentVersion || !current.versions.includes(target))) {
        confirmRef.current = { target: null, start: null };
        setConfirmTarget(null);
        setConfirmStart(null);
      }
    } else {
      // 刷新失败即标记旧版本与旧列表过期，并撤销基于旧版本的确认与回滚。
      setVersions(null);
      setVersionsError(messageOf(versionsResult.reason));
      if (confirmRef.current.target !== null) {
        confirmRef.current = { target: null, start: null };
        setConfirmTarget(null);
        setConfirmStart(null);
      }
    }
    if (historyResult.status === 'fulfilled') {
      setHistory({ key: historyResult.value.key, changes: historyResult.value.changes });
      setHistoryError(null);
    } else {
      setHistory(null);
      setHistoryError(messageOf(historyResult.reason));
    }
    if (readResult.status === 'fulfilled') {
      setReadState({
        kind: 'value',
        key,
        value: readResult.value.value,
        version: readResult.value.version,
      });
    } else if (readResult.reason instanceof ApiError && readResult.reason.code === 'KEY_NOT_FOUND') {
      setReadState({ kind: 'missing', key, message: readResult.reason.message });
    } else {
      setReadState({ kind: 'error', key, message: messageOf(readResult.reason) });
    }
  }, []);

  useEffect(() => {
    const gen = ++generationRef.current;
    void refreshAll(keyInput, gen);
    void getHealth()
      .then((res) => {
        if (gen === generationRef.current) setHealth(res.status);
      })
      .catch((err: unknown) => {
        if (gen === generationRef.current) setHealth(`连接异常：${messageOf(err)}`);
      });
  }, [refreshAll]);

  const changeKey = (next: string) => {
    setKeyInput(next);
    activeKeyRef.current = next;
    const gen = ++generationRef.current;
    setReadState({ kind: 'idle', key: next });
    setHistory(null);
    setHistoryError(null);
    setNotice(null);
    void refreshAll(next, gen);
  };

  const beginOp = (): number | null => {
    if (busyRef.current) return null;
    busyRef.current = true;
    setBusy(true);
    return ++opIdRef.current;
  };

  const endOp = (op: number) => {
    if (op !== opIdRef.current) return;
    busyRef.current = false;
    setBusy(false);
  };

  const targetVersion =
    selectedVersion !== '' && versions?.versions.includes(Number(selectedVersion))
      ? Number(selectedVersion)
      : null;

  // 操作结果（提示）与当前键的读数/历史分开：提示始终关联发起操作时的原键与原操作，
  // 不因切键丢失；旧查询结果仍按 generation 丢弃，不覆盖新键读数与历史，且不自动重放。
  const runMutation = async (
    action: () => Promise<unknown>,
    success: string,
    label: string,
  ) => {
    const op = beginOp();
    if (op === null) return;
    const actionKey = activeKeyRef.current;
    setNotice(null);
    try {
      await action();
      if (op !== opIdRef.current) return;
      setNotice(success);
      await refreshAll(activeKeyRef.current, ++generationRef.current);
    } catch (err) {
      if (op !== opIdRef.current) return;
      if (
        err instanceof ApiError &&
        (err.code === 'NETWORK_ERROR' || err.code === 'STORAGE_UNAVAILABLE')
      ) {
        setNotice(
          `键「${actionKey}」${label}结果不明，请手动刷新并核实键「${actionKey}」的当前值、历史与全库版本；未确认前请勿重复提交`,
        );
      } else {
        setNotice(`键「${actionKey}」${label}失败：${messageOf(err)}`);
      }
      await refreshAll(activeKeyRef.current, ++generationRef.current);
    } finally {
      endOp(op);
    }
  };

  const executeRollback = async () => {
    if (busyRef.current) return;
    const target = confirmRef.current.target;
    const start = confirmRef.current.start;
    // 提交前复核：列表有效、目标仍在列表且与确认目标一致、起点未变。
    if (
      target === null ||
      start === null ||
      !versions ||
      versionsError ||
      start !== versions.currentVersion ||
      !versions.versions.includes(target) ||
      targetVersion !== target
    ) {
      setConfirmation(null, null);
      setNotice('版本列表已过期或目标已变化，请刷新后重新确认');
      return;
    }
    const op = beginOp();
    if (op === null) return;
    setNotice(null);
    setConfirmation(null, null);
    try {
      await rollback(target, start);
      if (op !== opIdRef.current) return;
      setNotice(`已回滚到版本 ${target}，全库后续变更已永久丢弃`);
      await refreshAll(activeKeyRef.current, ++generationRef.current);
    } catch (err) {
      if (op !== opIdRef.current) return;
      if (err instanceof ApiError && err.code === 'VERSION_CONFLICT') {
        setNotice('全库版本已变化，请刷新并重新确认回滚目标');
      } else if (
        err instanceof ApiError &&
        (err.code === 'NETWORK_ERROR' || err.code === 'STORAGE_UNAVAILABLE')
      ) {
        setNotice('提交结果不明，请手动刷新并核实当前版本、值与历史');
      } else {
        setNotice(`回滚失败：${messageOf(err)}`);
      }
      await refreshAll(activeKeyRef.current, ++generationRef.current);
    } finally {
      endOp(op);
    }
  };

  const manualRefresh = () => {
    const op = beginOp();
    if (op === null) return;
    setNotice(null);
    void refreshAll(activeKeyRef.current, ++generationRef.current).finally(() => endOp(op));
  };

  const confirmValid =
    confirmTarget !== null &&
    confirmStart !== null &&
    versions !== null &&
    !versionsError &&
    confirmStart === versions.currentVersion &&
    versions.versions.includes(confirmTarget) &&
    targetVersion === confirmTarget;

  return (
    <main>
      <style>{`.kv-text { white-space: pre-wrap; word-break: break-word; }`}</style>
      <h1>Time-Travel KV Store</h1>
      <p>后端状态：{health}</p>
      <section aria-label="全库状态">
        <p>
          全库当前版本：
          {versions ? versions.currentVersion : versionsError ? '获取失败（已过期）' : '加载中'}
        </p>
        <button type="button" disabled={busy} onClick={manualRefresh}>
          刷新状态
        </button>
        {versionsError && <p role="alert">版本列表获取失败：{versionsError}</p>}
      </section>

      <section aria-label="键值操作">
        <label>
          键
          <input
            type="text"
            value={keyInput}
            onChange={(e) => changeKey(e.target.value)}
            placeholder="输入键名"
          />
        </label>
        <label>
          字符串值
          <textarea
            value={valueInput}
            onChange={(e) => setValueInput(e.target.value)}
            placeholder="输入字符串值，可为空串"
          />
        </label>
        <div>
          <button
            type="button"
            disabled={busy}
            onClick={() =>
              void runMutation(
                () => setKey(keyInput, valueInput),
                `已写入键「${keyInput}」`,
                '写入',
              )
            }
          >
            写入
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() =>
              void runMutation(async () => {
                const res = await getKey(keyInput);
                setReadState({ kind: 'value', key: keyInput, value: res.value, version: res.version });
              }, '读取完成', '读取')
            }
          >
            读取
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() =>
              void runMutation(
                () => deleteKey(keyInput),
                `已删除键「${keyInput}」`,
                '删除',
              )
            }
          >
            删除
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() =>
              void runMutation(async () => {
                const res = await getHistory(keyInput);
                setHistory({ key: keyInput, changes: res.changes });
                setHistoryError(null);
              }, '历史已刷新', '查历史')
            }
          >
            查历史
          </button>
        </div>
        <div aria-live="polite" data-testid="read-result">
          {readState.key !== keyInput || readState.kind === 'idle' ? (
            <p>读取结果：尚未读取键「{keyInput}」</p>
          ) : readState.kind === 'value' ? (
            <p>
              键「{readState.key}」读取结果（版本 {readState.version}）：
              {readState.value === '' ? (
                <strong data-testid="empty-value">（空串）</strong>
              ) : (
                <span className="kv-text" data-testid="read-value">{readState.value}</span>
              )}
            </p>
          ) : readState.kind === 'missing' ? (
            <p>键「{readState.key}」读取结果：不存在或已删除（{readState.message}）</p>
          ) : (
            <p role="alert">键「{readState.key}」读取失败：{readState.message}</p>
          )}
        </div>
      </section>

      <section aria-label="单键历史">
        <h2>键「{history && history.key === keyInput ? history.key : keyInput}」的历史</h2>
        {historyError && <p role="alert">历史获取失败（已过期）：{historyError}</p>}
        {!historyError && (!history || history.key !== keyInput) && <p>历史：尚未加载</p>}
        {!historyError && history && history.key === keyInput && history.changes.length === 0 && (
          <p>暂无变更记录</p>
        )}
        {!historyError && history && history.key === keyInput && history.changes.length > 0 && (
          <table>
            <thead>
              <tr>
                <th>版本</th>
                <th>时间（UTC）</th>
                <th>操作</th>
                <th>值</th>
              </tr>
            </thead>
            <tbody>
              {history.changes.map((item) => (
                <tr key={item.version}>
                  <td>{item.version}</td>
                  <td>{item.at}</td>
                  <td>{item.op === 'delete' ? '删除（前值）' : '写入'}</td>
                  <td className="kv-text">
                    {item.value === '' ? '（空串）' : item.value}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      <section aria-label="全库回滚">
        <h2>全库回滚</h2>
        <label>
          目标版本
          <select
            value={selectedVersion}
            onChange={(e) => {
              setSelectedVersion(e.target.value);
              setConfirmation(null, null);
            }}
            disabled={busy || !versions}
          >
            <option value="">请选择目标版本</option>
            {versions?.versions.map((v) => (
              <option key={v} value={v}>
                {v === 0 ? '0（空库）' : v}
              </option>
            ))}
          </select>
        </label>
        <button
          type="button"
          disabled={busy || targetVersion === null || !versions}
          onClick={() => {
            // 选择改变时同步撤销原确认；此处按当前有效列表与目标重新建立确认。
            if (versions) setConfirmation(targetVersion, versions.currentVersion);
          }}
        >
          选择回滚
        </button>
        {confirmTarget !== null && (
          <div role="dialog" aria-modal="true" aria-label="回滚确认">
            <p>
              确认将整个存储回滚到版本 {confirmTarget}？起点为全库版本{' '}
              {confirmStart ?? '未知'}，此次操作影响所有键，并永久丢弃该版本之后的所有变更与历史，
              无法撤销。
            </p>
            <button
              type="button"
              disabled={busy || !confirmValid}
              onClick={() => void executeRollback()}
            >
              确认回滚
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => setConfirmation(null, null)}
            >
              取消
            </button>
          </div>
        )}
      </section>

      {notice && <p aria-live="polite">{notice}</p>}
    </main>
  );
}
