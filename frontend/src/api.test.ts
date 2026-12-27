import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  ApiError,
  deleteKey,
  getHistory,
  getKey,
  getVersions,
  rollback,
  setKey,
} from './api';

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function errorResponse(status: number, code: string, message: string, field: string | null) {
  return jsonResponse(status, { error: { code, message, field } });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('CHG-0006 契约客户端', () => {
  it('REQ-0006-01 写入发出 JSON POST，读取按 URLSearchParams 编码特殊键', async () => {
    const fetchMock = vi.fn().mockResolvedValueOnce(
      jsonResponse(200, { key: 'a/b +&', value: '红\n蓝', version: 1 }),
    );
    vi.stubGlobal('fetch', fetchMock);
    const written = await setKey('a/b +&', '红\n蓝');
    expect(written).toEqual({ key: 'a/b +&', value: '红\n蓝', version: 1 });
    expect(fetchMock).toHaveBeenCalledWith('/api/kv', {
      cache: 'no-store',
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key: 'a/b +&', value: '红\n蓝' }),
    });

    fetchMock.mockResolvedValueOnce(
      jsonResponse(200, { key: 'a/b +&', value: '红\n蓝', version: 1 }),
    );
    const read = await getKey('a/b +&');
    expect(read.value).toBe('红\n蓝');
    expect(fetchMock.mock.calls[1][0]).toBe('/api/kv?key=a%2Fb+%2B%26');
  });

  it('REQ-0006-02 删除走编码查询串，缺失键得到 KEY_NOT_FOUND', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse(200, { key: 'A', version: 3 }))
      .mockResolvedValueOnce(errorResponse(404, 'KEY_NOT_FOUND', '当前键不存在或已删除', 'key'));
    vi.stubGlobal('fetch', fetchMock);
    expect(await deleteKey('A')).toEqual({ key: 'A', version: 3 });
    expect(fetchMock.mock.calls[0][0]).toBe('/api/kv?key=A');
    expect(fetchMock.mock.calls[0][1]).toMatchObject({ method: 'DELETE' });
    await expect(getKey('A')).rejects.toMatchObject({
      status: 404,
      code: 'KEY_NOT_FOUND',
      field: 'key',
    });
  });

  it('REQ-0006-03 历史响应保持版本升序与删除前值', async () => {
    const changes = [
      { version: 1, op: 'set', value: '红', at: '2026-12-27T08:00:00.000Z' },
      { version: 3, op: 'delete', value: '红', at: '2026-12-27T08:02:00.000Z' },
    ];
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse(200, { key: 'A', changes })));
    const res = await getHistory('A');
    expect(res.changes).toEqual(changes);
  });

  it('REQ-0006-04 版本列表与回滚按契约提交起点并解析结果', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse(200, { currentVersion: 5, versions: [0, 1, 2, 3, 4, 5] }))
      .mockResolvedValueOnce(jsonResponse(200, { currentVersion: 2 }));
    vi.stubGlobal('fetch', fetchMock);
    expect(await getVersions()).toEqual({ currentVersion: 5, versions: [0, 1, 2, 3, 4, 5] });
    expect(await rollback(2, 5)).toEqual({ currentVersion: 2 });
    expect(fetchMock.mock.calls[1][1]).toMatchObject({
      method: 'POST',
      body: JSON.stringify({ version: 2, expectedVersion: 5 }),
    });
  });

  it('REQ-0006-05 省略起点时不发送 expectedVersion 字段', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(200, { currentVersion: 0 }));
    vi.stubGlobal('fetch', fetchMock);
    expect(await rollback(0)).toEqual({ currentVersion: 0 });
    expect(fetchMock.mock.calls[0][1]).toMatchObject({
      body: JSON.stringify({ version: 0 }),
    });
  });

  it('REQ-0006-06 各类错误按稳定 code 抛出，变更请求不自动重试', async () => {
    const cases: Array<[number, string, string | null]> = [
      [422, 'INVALID_ARGUMENT', 'value'],
      [415, 'UNSUPPORTED_MEDIA_TYPE', null],
      [404, 'VERSION_NOT_FOUND', 'version'],
      [409, 'VERSION_CONFLICT', 'expectedVersion'],
      [409, 'VERSION_EXHAUSTED', null],
      [503, 'STORAGE_UNAVAILABLE', null],
    ];
    for (const [status, code, field] of cases) {
      const fetchMock = vi.fn().mockResolvedValue(
        errorResponse(status, code, '中文错误提示', field),
      );
      vi.stubGlobal('fetch', fetchMock);
      let caught: unknown;
      try {
        await setKey('A', 'x');
      } catch (err) {
        caught = err;
      }
      expect(caught).toBeInstanceOf(ApiError);
      expect(caught).toMatchObject({ status, code, message: '中文错误提示', field });
      expect(fetchMock).toHaveBeenCalledTimes(1);
    }
  });

  it('REQ-0006-06 成功响应体读取中断按结果不明处理且不重放变更', async () => {
    const broken = new Response('{"key":"A","value":"红","version":1}', { status: 200 });
    Object.defineProperty(broken, 'json', {
      value: () => Promise.reject(new TypeError('body stream interrupted')),
    });
    const fetchMock = vi.fn().mockResolvedValue(broken);
    vi.stubGlobal('fetch', fetchMock);
    await expect(setKey('A', '红')).rejects.toMatchObject({
      status: 0,
      code: 'NETWORK_ERROR',
      message: expect.stringContaining('刷新后核实'),
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('REQ-0006-06 网络中断与非 JSON 错误均给出刷新核实提示', async () => {
    const networkMock = vi.fn().mockRejectedValue(new TypeError('Failed to fetch'));
    vi.stubGlobal('fetch', networkMock);
    await expect(rollback(1)).rejects.toMatchObject({
      status: 0,
      code: 'NETWORK_ERROR',
      message: expect.stringContaining('刷新后核实'),
    });
    expect(networkMock).toHaveBeenCalledTimes(1);

    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('broken', { status: 500 })));
    await expect(getVersions()).rejects.toMatchObject({
      status: 500,
      code: 'UNKNOWN_ERROR',
    });
  });
});
