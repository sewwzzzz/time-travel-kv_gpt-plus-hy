// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { App } from './App';

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

type FetchImpl = (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;

function json(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function stubFetch(impl: FetchImpl): void {
  vi.stubGlobal('fetch', vi.fn(impl));
}

function mount(): { container: HTMLElement; unmount: () => void } {
  const container = document.createElement('div');
  document.body.appendChild(container);
  let root: Root;
  act(() => {
    root = createRoot(container);
    root.render(<App />);
  });
  return {
    container,
    unmount: () => {
      act(() => root.unmount());
      container.remove();
    },
  };
}

function button(container: HTMLElement, name: string): HTMLButtonElement {
  const found = Array.from(container.querySelectorAll('button')).find((el) => el.textContent?.trim() === name);
  if (!found) throw new Error(`未找到按钮 ${name}`);
  return found;
}

function setField(el: HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement, value: string): void {
  const proto =
    el instanceof HTMLSelectElement
      ? HTMLSelectElement.prototype
      : el instanceof HTMLTextAreaElement
        ? HTMLTextAreaElement.prototype
        : HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
  setter?.call(el, value);
  el.dispatchEvent(new Event(el instanceof HTMLSelectElement ? 'change' : 'input', { bubbles: true }));
}

function click(el: HTMLElement): void {
  el.dispatchEvent(new MouseEvent('click', { bubbles: true }));
}

function deferred<T>(): {
  promise: Promise<T>;
  resolve: (value: T) => void;
  reject: (reason?: unknown) => void;
} {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = '';
});

describe('CHG-0006 页面交互与回归', () => {
  it('REQ-0006-01 R4 切换键时忽略迟到响应，读数与历史按查询键标记', async () => {
    stubFetch((input) => {
      const url = String(input);
      if (url === '/api/versions') return Promise.resolve(json({ currentVersion: 1, versions: [0, 1] }));
      if (url === '/api/history?key=A' || url === '/api/history?key=B') {
        return Promise.resolve(json({ key: url.split('key=')[1], changes: [] }));
      }
      if (url === '/api/kv?key=A') {
        return delay(80).then(() => json({ key: 'A', value: '迟到的旧值', version: 1 }));
      }
      if (url === '/api/kv?key=B') {
        return Promise.resolve(json({ key: 'B', value: '新键值', version: 1 }));
      }
      return Promise.resolve(json({ status: 'ok' }));
    });
    const view = mount();
    const keyInput = view.container.querySelector('input') as HTMLInputElement;
    await act(async () => {
      await delay(10);
    });
    await act(async () => {
      setField(keyInput, 'B');
      await delay(120);
    });
    const result = view.container.querySelector('[data-testid="read-result"]')?.textContent ?? '';
    expect(result).toContain('键「B」');
    expect(result).toContain('新键值');
    expect(result).not.toContain('迟到的旧值');
    expect(view.container.textContent).toContain('键「B」的历史');
    view.unmount();
  });

  it('REQ-0006-06 R4 刷新失败标记过期并禁用旧版本回滚', async () => {
    let failRefresh = false;
    const unavailable = () =>
      Promise.resolve(
        json(
          { error: { code: 'STORAGE_UNAVAILABLE', message: '存储不可用', field: null } },
          503,
        ),
      );
    stubFetch((input) => {
      const url = String(input);
      if (url === '/api/versions') {
        return failRefresh
          ? unavailable()
          : Promise.resolve(json({ currentVersion: 2, versions: [0, 1, 2] }));
      }
      if (url.startsWith('/api/history')) {
        return failRefresh ? unavailable() : Promise.resolve(json({ key: 'A', changes: [] }));
      }
      if (url.startsWith('/api/kv')) {
        return failRefresh
          ? unavailable()
          : Promise.resolve(json({ key: 'A', value: '红', version: 2 }));
      }
      return Promise.resolve(json({ status: 'ok' }));
    });
    const view = mount();
    await act(async () => {
      await delay(5);
    });
    const select = view.container.querySelector('select') as HTMLSelectElement;
    await act(async () => {
      setField(select, '1');
    });
    expect(button(view.container, '选择回滚').disabled).toBe(false);
    failRefresh = true;
    await act(async () => {
      click(button(view.container, '刷新状态'));
      await delay(5);
    });
    expect(view.container.textContent).toContain('获取失败（已过期）');
    expect(view.container.textContent).toContain('版本列表获取失败');
    expect(view.container.textContent).toContain('历史获取失败（已过期）');
    expect(button(view.container, '选择回滚').disabled).toBe(true);
    expect(view.container.textContent).not.toContain('暂无变更记录');
    view.unmount();
  });

  it('REQ-0006-03 R4 多行与连续空白原样展示，空串单独标示', async () => {
    const spaced = '  行1\n  行2  ';
    stubFetch((input) => {
      const url = String(input);
      if (url === '/api/versions') return Promise.resolve(json({ currentVersion: 1, versions: [0, 1] }));
      if (url.startsWith('/api/history')) {
        return Promise.resolve(
          json({ key: 'A', changes: [{ version: 1, op: 'set', value: spaced, at: '2026-12-27T08:00:00.000Z' }] }),
        );
      }
      if (url.startsWith('/api/kv')) return Promise.resolve(json({ key: 'A', value: spaced, version: 1 }));
      return Promise.resolve(json({ status: 'ok' }));
    });
    const view = mount();
    await act(async () => {
      await delay(5);
    });
    const styleText = view.container.querySelector('style')?.textContent ?? '';
    expect(styleText).toContain('white-space: pre-wrap');
    const valueEl = view.container.querySelector('[data-testid="read-value"]') as HTMLSpanElement;
    expect(valueEl.textContent).toBe(spaced);
    expect(valueEl.className).toBe('kv-text');
    const cell = view.container.querySelector('tbody td.kv-text') as HTMLTableCellElement;
    expect(cell.textContent).toBe(spaced);
    view.unmount();
  });

  it('REQ-0006-01 R4 空串读取显示独立标记，不与其他状态混淆', async () => {
    stubFetch((input) => {
      const url = String(input);
      if (url === '/api/versions') return Promise.resolve(json({ currentVersion: 1, versions: [0, 1] }));
      if (url.startsWith('/api/history')) return Promise.resolve(json({ key: 'A', changes: [] }));
      if (url.startsWith('/api/kv')) return Promise.resolve(json({ key: 'A', value: '', version: 1 }));
      return Promise.resolve(json({ status: 'ok' }));
    });
    const view = mount();
    await act(async () => {
      await delay(5);
    });
    expect(view.container.querySelector('[data-testid="empty-value"]')?.textContent).toBe('（空串）');
    view.unmount();
  });

  it('REQ-0006-04 R4 必须主动选择目标，空选择不默认清库', async () => {
    const calls: Array<{ url: string; body?: string }> = [];
    let availableVersions = [0, 1, 2];
    stubFetch((input, init) => {
      const url = String(input);
      calls.push({ url, body: init?.body as string | undefined });
      if (url === '/api/versions') {
        return Promise.resolve(
          json({ currentVersion: availableVersions[availableVersions.length - 1], versions: availableVersions }),
        );
      }
      if (url.startsWith('/api/history')) return Promise.resolve(json({ key: 'A', changes: [] }));
      if (url.startsWith('/api/kv')) return Promise.resolve(json({ key: 'A', value: '红', version: 1 }));
      if (url === '/api/rollback') {
        availableVersions = [0, 1];
        return Promise.resolve(json({ currentVersion: 1 }));
      }
      return Promise.resolve(json({ status: 'ok' }));
    });
    const view = mount();
    await act(async () => {
      await delay(5);
    });
    expect(view.container.querySelectorAll('option')[0].textContent).toBe('请选择目标版本');
    expect(button(view.container, '选择回滚').disabled).toBe(true);
    expect(calls.some((c) => c.url === '/api/rollback')).toBe(false);

    const select = view.container.querySelector('select') as HTMLSelectElement;
    await act(async () => {
      setField(select, '1');
    });
    await act(async () => {
      click(button(view.container, '选择回滚'));
    });
    expect(view.container.querySelector('[role="dialog"]')?.textContent).toContain('起点为全库版本 2');
    await act(async () => {
      click(button(view.container, '确认回滚'));
      await delay(5);
    });
    const rollbackCall = calls.find((c) => c.url === '/api/rollback');
    expect(rollbackCall?.body).toBe(JSON.stringify({ version: 1, expectedVersion: 2 }));
    // 目标 1 仍在 [0,1] 中，选择保持有效；外部再裁剪到 0 后刷新，旧选择应清空并禁用回滚。
    availableVersions = [0];
    await act(async () => {
      click(button(view.container, '刷新状态'));
      await delay(5);
    });
    expect((view.container.querySelector('select') as HTMLSelectElement).value).toBe('');
    expect(button(view.container, '选择回滚').disabled).toBe(true);
    view.unmount();
  });

  it('REQ-0006-02 T-03 页面删除：只删目标键，其他键不变，读数与历史同步刷新', async () => {
    const deleted: string[] = [];
    let aDeleted = false;
    stubFetch((input, init) => {
      const url = String(input);
      if (url === '/api/versions') return Promise.resolve(json({ currentVersion: aDeleted ? 3 : 2, versions: aDeleted ? [0, 1, 2, 3] : [0, 1, 2] }));
      if (url.startsWith('/api/history?key=A')) {
        return Promise.resolve(
          json({ key: 'A', changes: aDeleted ? [{ version: 1, op: 'set', value: '红', at: '2026-12-27T08:00:00.000Z' }, { version: 3, op: 'delete', value: '红', at: '2026-12-27T08:01:00.000Z' }] : [{ version: 1, op: 'set', value: '红', at: '2026-12-27T08:00:00.000Z' }] }),
        );
      }
      if (url.startsWith('/api/history')) return Promise.resolve(json({ key: 'B', changes: [] }));
      if (url === '/api/kv?key=A' && init?.method === 'DELETE') {
        deleted.push(url);
        aDeleted = true;
        return Promise.resolve(json({ key: 'A', version: 3 }));
      }
      if (url === '/api/kv?key=A') {
        return aDeleted
          ? Promise.resolve(json({ error: { code: 'KEY_NOT_FOUND', message: '当前键不存在或已删除', field: 'key' } }, 404))
          : Promise.resolve(json({ key: 'A', value: '红', version: 1 }));
      }
      if (url === '/api/kv?key=B') return Promise.resolve(json({ key: 'B', value: '蓝', version: 2 }));
      return Promise.resolve(json({ status: 'ok' }));
    });
    const view = mount();
    await act(async () => {
      await delay(5);
    });
    expect(view.container.querySelector('[data-testid="read-result"]')?.textContent).toContain('红');
    await act(async () => {
      click(button(view.container, '删除'));
      await delay(5);
    });
    expect(view.container.textContent).toContain('已删除键「A」');
    expect(view.container.querySelector('[data-testid="read-result"]')?.textContent).toContain('不存在或已删除');
    expect(view.container.textContent).toContain('删除（前值）');
    view.unmount();
  });

  it('REQ-0006-01 S3 写入期间切键后锁正确释放，按钮恢复且旧响应不覆盖新键', async () => {
    const writeGate = deferred<Response>();
    let writeCount = 0;
    stubFetch((input, init) => {
      const url = String(input);
      if (url === '/api/versions') return Promise.resolve(json({ currentVersion: 2, versions: [0, 1, 2] }));
      if (url.startsWith('/api/history')) {
        return Promise.resolve(json({ key: url.split('key=')[1], changes: [] }));
      }
      if (url === '/api/kv' && init?.method === 'POST') {
        writeCount += 1;
        return writeCount === 1
          ? writeGate.promise
          : Promise.resolve(json({ key: 'B', value: '第二次写入', version: 3 }));
      }
      if (url === '/api/kv?key=A') return Promise.resolve(json({ key: 'A', value: '旧值', version: 1 }));
      if (url === '/api/kv?key=B') return Promise.resolve(json({ key: 'B', value: '蓝', version: 2 }));
      return Promise.resolve(json({ status: 'ok' }));
    });
    const view = mount();
    await act(async () => {
      await delay(5);
    });
    const keyInput = view.container.querySelector('input') as HTMLInputElement;
    const textarea = view.container.querySelector('textarea') as HTMLTextAreaElement;
    await act(async () => {
      setField(textarea, 'A 的新值');
      click(button(view.container, '写入'));
      await delay(5);
    });
    expect(button(view.container, '写入').disabled).toBe(true);

    // 操作未完成时切键到 B：B 刷新完成，但 A 的写入仍挂起。
    await act(async () => {
      setField(keyInput, 'B');
      await delay(20);
    });
    expect(view.container.querySelector('[data-testid="read-result"]')?.textContent).toContain('蓝');

    // 返回 A 的成功响应：旧操作结束应释放操作锁，按钮恢复，响应不覆盖 B 的读数。
    await act(async () => {
      writeGate.resolve(json({ key: 'A', value: 'A 的新值', version: 3 }));
      await delay(10);
    });
    for (const name of ['刷新状态', '写入', '读取', '删除', '查历史']) {
      expect(button(view.container, name).disabled).toBe(false);
    }
    expect(view.container.querySelector('[data-testid="read-result"]')?.textContent).toContain('蓝');
    expect(view.container.querySelector('[data-testid="read-result"]')?.textContent).not.toContain('A 的新值');
    expect((view.container.querySelector('select') as HTMLSelectElement).disabled).toBe(false);

    // 可以继续第二次操作。
    await act(async () => {
      setField(textarea, '第二次写入');
      click(button(view.container, '写入'));
      await delay(10);
    });
    expect(view.container.textContent).toContain('已写入键「B」');
    expect(button(view.container, '写入').disabled).toBe(false);
    view.unmount();
  });

  it('REQ-0006-06 S3 挂起写入失败后切键仍释放锁，可继续第二次操作', async () => {
    const writeGate = deferred<Response>();
    let writeCount = 0;
    stubFetch((input, init) => {
      const url = String(input);
      if (url === '/api/versions') return Promise.resolve(json({ currentVersion: 1, versions: [0, 1] }));
      if (url.startsWith('/api/history')) return Promise.resolve(json({ key: 'A', changes: [] }));
      if (url === '/api/kv' && init?.method === 'POST') {
        writeCount += 1;
        return writeCount === 1
          ? writeGate.promise
          : Promise.resolve(json({ key: 'B', value: '成功', version: 2 }));
      }
      if (url.startsWith('/api/kv')) return Promise.resolve(json({ key: 'A', value: '旧值', version: 1 }));
      return Promise.resolve(json({ status: 'ok' }));
    });
    const view = mount();
    await act(async () => {
      await delay(5);
    });
    const keyInput = view.container.querySelector('input') as HTMLInputElement;
    await act(async () => {
      click(button(view.container, '写入'));
      await delay(5);
    });
    await act(async () => {
      setField(keyInput, 'B');
      await delay(10);
    });
    await act(async () => {
      writeGate.reject(new Error('网络中断'));
      await delay(10);
    });
    expect(button(view.container, '刷新状态').disabled).toBe(false);
    expect(button(view.container, '写入').disabled).toBe(false);
    await act(async () => {
      click(button(view.container, '写入'));
      await delay(10);
    });
    expect(button(view.container, '写入').disabled).toBe(false);
    view.unmount();
  });

  it('REQ-0006-01 S3 手动刷新期间切键，旧刷新结束后锁释放', async () => {
    const versionGate = deferred<Response>();
    let versionsCount = 0;
    stubFetch((input) => {
      const url = String(input);
      if (url === '/api/versions') {
        versionsCount += 1;
        return versionsCount === 2
          ? versionGate.promise
          : Promise.resolve(json({ currentVersion: 1, versions: [0, 1] }));
      }
      if (url.startsWith('/api/history')) return Promise.resolve(json({ key: 'A', changes: [] }));
      if (url === '/api/kv?key=B') return Promise.resolve(json({ key: 'B', value: '蓝', version: 1 }));
      if (url.startsWith('/api/kv')) return Promise.resolve(json({ key: 'A', value: '红', version: 1 }));
      return Promise.resolve(json({ status: 'ok' }));
    });
    const view = mount();
    await act(async () => {
      await delay(5);
    });
    const keyInput = view.container.querySelector('input') as HTMLInputElement;
    await act(async () => {
      click(button(view.container, '刷新状态'));
      await delay(5);
    });
    expect(button(view.container, '刷新状态').disabled).toBe(true);
    await act(async () => {
      setField(keyInput, 'B');
      await delay(10);
    });
    await act(async () => {
      versionGate.resolve(json({ currentVersion: 1, versions: [0, 1] }));
      await delay(10);
    });
    expect(button(view.container, '刷新状态').disabled).toBe(false);
    expect(button(view.container, '写入').disabled).toBe(false);
    expect(view.container.querySelector('[data-testid="read-result"]')?.textContent).toContain('蓝');
    view.unmount();
  });

  it('REQ-0006-04 S4 版本过期后撤销已打开确认框，过期期间零次提交', async () => {
    let failVersions = false;
    const rollbackCalls: string[] = [];
    stubFetch((input, init) => {
      const url = String(input);
      if (url === '/api/versions') {
        return failVersions
          ? Promise.resolve(
              json({ error: { code: 'STORAGE_UNAVAILABLE', message: '存储不可用', field: null } }, 503),
            )
          : Promise.resolve(json({ currentVersion: 2, versions: [0, 1, 2] }));
      }
      if (url.startsWith('/api/history')) return Promise.resolve(json({ key: 'A', changes: [] }));
      if (url.startsWith('/api/kv')) return Promise.resolve(json({ key: 'A', value: '红', version: 1 }));
      if (url === '/api/rollback') {
        rollbackCalls.push(String(init?.body ?? ''));
        return Promise.resolve(json({ currentVersion: 0 }));
      }
      return Promise.resolve(json({ status: 'ok' }));
    });
    const view = mount();
    await act(async () => {
      await delay(5);
    });
    const select = view.container.querySelector('select') as HTMLSelectElement;
    await act(async () => {
      setField(select, '0');
      await delay(5);
    });
    await act(async () => {
      click(button(view.container, '选择回滚'));
      await delay(5);
    });
    expect(view.container.querySelector('[role="dialog"]')?.textContent).toContain('起点为全库版本 2');
    expect(button(view.container, '确认回滚').disabled).toBe(false);

    // 版本列表刷新失败 → 确认框撤销，确认回滚不可点，请求数为 0。
    failVersions = true;
    await act(async () => {
      click(button(view.container, '刷新状态'));
      await delay(10);
    });
    expect(view.container.querySelector('[role="dialog"]')).toBeNull();
    expect(rollbackCalls.length).toBe(0);

    // 重新获取有效版本并再次确认后才允许发送一次。
    failVersions = false;
    await act(async () => {
      click(button(view.container, '刷新状态'));
      await delay(10);
    });
    await act(async () => {
      setField(view.container.querySelector('select') as HTMLSelectElement, '0');
      await delay(5);
    });
    await act(async () => {
      click(button(view.container, '选择回滚'));
      await delay(5);
    });
    await act(async () => {
      click(button(view.container, '确认回滚'));
      await delay(10);
    });
    expect(rollbackCalls).toEqual([JSON.stringify({ version: 0, expectedVersion: 2 })]);
    view.unmount();
  });

  it('REQ-0006-04 S4 起点改变、目标失效或选择改变均撤销原确认', async () => {
    let currentVersion = 2;
    let versions = [0, 1, 2];
    const rollbackCalls: string[] = [];
    stubFetch((input, init) => {
      const url = String(input);
      if (url === '/api/versions') return Promise.resolve(json({ currentVersion: currentVersion, versions }));
      if (url.startsWith('/api/history')) return Promise.resolve(json({ key: 'A', changes: [] }));
      if (url.startsWith('/api/kv')) return Promise.resolve(json({ key: 'A', value: '红', version: 1 }));
      if (url === '/api/rollback') {
        rollbackCalls.push(String(init?.body ?? ''));
        return Promise.resolve(json({ currentVersion: 0 }));
      }
      return Promise.resolve(json({ status: 'ok' }));
    });
    const view = mount();
    await act(async () => {
      await delay(5);
    });
    const select = view.container.querySelector('select') as HTMLSelectElement;
    await act(async () => {
      setField(select, '0');
      await delay(5);
    });
    await act(async () => {
      click(button(view.container, '选择回滚'));
      await delay(5);
    });
    expect(view.container.querySelector('[role="dialog"]')).not.toBeNull();

    // 改变选择即撤销原确认。
    await act(async () => {
      setField(select, '1');
      await delay(5);
    });
    expect(view.container.querySelector('[role="dialog"]')).toBeNull();

    // 重新确认后起点变化（外部写入使 currentVersion 变 3）→ 撤销确认。
    await act(async () => {
      setField(view.container.querySelector('select') as HTMLSelectElement, '0');
      await delay(5);
    });
    await act(async () => {
      click(button(view.container, '选择回滚'));
      await delay(5);
    });
    currentVersion = 3;
    versions = [0, 1, 2, 3];
    await act(async () => {
      click(button(view.container, '刷新状态'));
      await delay(10);
    });
    expect(view.container.querySelector('[role="dialog"]')).toBeNull();

    // 重新确认后目标失效（目标 2 被裁掉）→ 撤销确认。
    await act(async () => {
      setField(view.container.querySelector('select') as HTMLSelectElement, '2');
      await delay(5);
    });
    await act(async () => {
      click(button(view.container, '选择回滚'));
      await delay(5);
    });
    versions = [0, 3];
    await act(async () => {
      click(button(view.container, '刷新状态'));
      await delay(10);
    });
    expect(view.container.querySelector('[role="dialog"]')).toBeNull();
    expect(rollbackCalls.length).toBe(0);
    view.unmount();
  });

  it('REQ-0006-06 F1 A 写入网络中断后切键，仍提示核实原键且 B 读数历史正确、无自动重放', async () => {
    const writeGate = deferred<Response>();
    let writeCount = 0;
    stubFetch((input, init) => {
      const url = String(input);
      if (url === '/api/versions') return Promise.resolve(json({ currentVersion: 1, versions: [0, 1] }));
      if (url === '/api/history?key=A') return Promise.resolve(json({ key: 'A', changes: [] }));
      if (url === '/api/history?key=B') {
        return Promise.resolve(
          json({ key: 'B', changes: [{ version: 1, op: 'set', value: '蓝', at: '2026-12-27T08:00:00.000Z' }] }),
        );
      }
      if (url === '/api/kv' && init?.method === 'POST') {
        writeCount += 1;
        return writeGate.promise;
      }
      if (url === '/api/kv?key=A') return Promise.resolve(json({ key: 'A', value: '红', version: 1 }));
      if (url === '/api/kv?key=B') return Promise.resolve(json({ key: 'B', value: '蓝', version: 1 }));
      return Promise.resolve(json({ status: 'ok' }));
    });
    const view = mount();
    await act(async () => {
      await delay(5);
    });
    const keyInput = view.container.querySelector('input') as HTMLInputElement;
    const textarea = view.container.querySelector('textarea') as HTMLTextAreaElement;
    await act(async () => {
      setField(textarea, 'A 的写入');
      click(button(view.container, '写入'));
      await delay(5);
    });
    expect(button(view.container, '写入').disabled).toBe(true);

    // 切到 B 并让 B 读取与历史成功。
    await act(async () => {
      setField(keyInput, 'B');
      await delay(20);
    });
    expect(view.container.querySelector('[data-testid="read-result"]')?.textContent).toContain('键「B」');
    expect(view.container.querySelector('[data-testid="read-result"]')?.textContent).toContain('蓝');
    expect(view.container.querySelector('tbody td.kv-text')?.textContent).toBe('蓝');

    // A 的写入因网络中断失败：原操作与原键的结果不明提示必须可见。
    await act(async () => {
      writeGate.reject(new Error('network down'));
      await delay(10);
    });
    const notice = view.container.textContent ?? '';
    expect(notice).toContain('键「A」写入结果不明');
    expect(notice).toContain('核实键「A」');
    expect(notice).toContain('请勿重复提交');
    expect(view.container.querySelector('[data-testid="read-result"]')?.textContent).toContain('蓝');
    expect(view.container.querySelector('[data-testid="read-result"]')?.textContent).not.toContain('A 的写入');
    expect(button(view.container, '写入').disabled).toBe(false);
    expect(writeCount).toBe(1); // 无自动重放
    view.unmount();
  });

  it('REQ-0006-06 F1 空白键 422 后切键仍显示原因，B 读数历史正确且无自动重放', async () => {
    const writeGate = deferred<Response>();
    let writeCount = 0;
    stubFetch((input, init) => {
      const url = String(input);
      if (url === '/api/versions') return Promise.resolve(json({ currentVersion: 1, versions: [0, 1] }));
      if (url.startsWith('/api/history?key=A')) return Promise.resolve(json({ key: 'A', changes: [] }));
      if (url.startsWith('/api/history?key=B')) {
        return Promise.resolve(
          json({ key: 'B', changes: [{ version: 1, op: 'set', value: '蓝', at: '2026-12-27T08:00:00.000Z' }] }),
        );
      }
      if (url === '/api/kv' && init?.method === 'POST') {
        writeCount += 1;
        return writeGate.promise;
      }
      if (url === '/api/kv?key=A') return Promise.resolve(json({ key: 'A', value: '红', version: 1 }));
      if (url === '/api/kv?key=B') return Promise.resolve(json({ key: 'B', value: '蓝', version: 1 }));
      return Promise.resolve(json({ status: 'ok' }));
    });
    const view = mount();
    await act(async () => {
      await delay(5);
    });
    const keyInput = view.container.querySelector('input') as HTMLInputElement;
    await act(async () => {
      setField(keyInput, '   ');
      await delay(5);
    });
    await act(async () => {
      click(button(view.container, '写入'));
      await delay(5);
    });
    await act(async () => {
      setField(keyInput, 'B');
      await delay(20);
    });
    expect(view.container.querySelector('[data-testid="read-result"]')?.textContent).toContain('蓝');
    expect(view.container.querySelector('tbody td.kv-text')?.textContent).toBe('蓝');

    // 返回 422 INVALID_ARGUMENT：原键与中文原因必须可见。
    await act(async () => {
      writeGate.resolve(
        json(
          { error: { code: 'INVALID_ARGUMENT', message: 'key 必须是非空且不全为空白的字符串', field: 'key' } },
          422,
        ),
      );
      await delay(10);
    });
    const notice = view.container.textContent ?? '';
    expect(notice).toContain('键「   」写入失败');
    expect(notice).toContain('非空且不全为空白');
    expect(view.container.querySelector('[data-testid="read-result"]')?.textContent).toContain('蓝');
    expect(button(view.container, '写入').disabled).toBe(false);
    expect(writeCount).toBe(1);
    view.unmount();
  });

  it('REQ-0006-06 F1 503 切键后提示核实原键与历史', async () => {
    const writeGate = deferred<Response>();
    stubFetch((input, init) => {
      const url = String(input);
      if (url === '/api/versions') return Promise.resolve(json({ currentVersion: 1, versions: [0, 1] }));
      if (url.startsWith('/api/history')) {
        return Promise.resolve(json({ key: url.split('key=')[1], changes: [] }));
      }
      if (url === '/api/kv' && init?.method === 'POST') return writeGate.promise;
      if (url === '/api/kv?key=B') return Promise.resolve(json({ key: 'B', value: '蓝', version: 1 }));
      if (url.startsWith('/api/kv')) return Promise.resolve(json({ key: 'A', value: '红', version: 1 }));
      return Promise.resolve(json({ status: 'ok' }));
    });
    const view = mount();
    await act(async () => {
      await delay(5);
    });
    const keyInput = view.container.querySelector('input') as HTMLInputElement;
    await act(async () => {
      click(button(view.container, '写入'));
      await delay(5);
    });
    await act(async () => {
      setField(keyInput, 'B');
      await delay(15);
    });
    await act(async () => {
      writeGate.resolve(
        json({ error: { code: 'STORAGE_UNAVAILABLE', message: '存储不可用', field: null } }, 503),
      );
      await delay(10);
    });
    expect(view.container.textContent).toContain('键「A」写入结果不明');
    expect(view.container.textContent).toContain('核实键「A」');
    expect(view.container.querySelector('[data-testid="read-result"]')?.textContent).toContain('蓝');
    expect(button(view.container, '写入').disabled).toBe(false);
    view.unmount();
  });
});
