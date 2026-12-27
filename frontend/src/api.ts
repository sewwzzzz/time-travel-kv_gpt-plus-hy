// 唯一 API 客户端：按 contracts/api.md 对接后端，组件不许直连 fetch。

export interface HealthResponse {
  status: string;
}

export interface KvValueResponse {
  key: string;
  value: string;
  version: number;
}

export interface KvDeleteResponse {
  key: string;
  version: number;
}

export interface HistoryChange {
  version: number;
  op: 'set' | 'delete';
  value: string;
  at: string;
}

export interface HistoryResponse {
  key: string;
  changes: HistoryChange[];
}

export interface VersionsResponse {
  currentVersion: number;
  versions: number[];
}

export interface RollbackResponse {
  currentVersion: number;
}

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    readonly field: string | null,
  ) {
    super(message);
    this.name = 'ApiError';
  }
}

const UNCERTAIN_MESSAGE = '网络中断或响应读取不完整，提交结果无法确认，请刷新后核实当前状态与历史';

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(path, { cache: 'no-store', ...init });
  } catch {
    throw new ApiError(0, 'NETWORK_ERROR', UNCERTAIN_MESSAGE, null);
  }
  if (!res.ok) {
    let code = 'UNKNOWN_ERROR';
    let message = '请求失败，请刷新后核实当前状态';
    let field: string | null = null;
    try {
      const body = (await res.json()) as {
        error?: { code?: string; message?: string; field?: string | null };
      };
      if (body.error && typeof body.error.code === 'string') {
        code = body.error.code;
        if (typeof body.error.message === 'string') message = body.error.message;
        field = typeof body.error.field === 'string' ? body.error.field : null;
      }
    } catch {
      // 非 JSON 错误响应按通用失败处理，不泄露原始响应体。
    }
    throw new ApiError(res.status, code, message, field);
  }
  try {
    return (await res.json()) as T;
  } catch {
    // 成功响应体读取中断同样无法断言写入是否生效，按结果不明处理且不重放变更。
    throw new ApiError(0, 'NETWORK_ERROR', UNCERTAIN_MESSAGE, null);
  }
}

function keyQuery(key: string): string {
  return new URLSearchParams({ key }).toString();
}

export async function getHealth(): Promise<HealthResponse> {
  return request<HealthResponse>('/health');
}

export async function setKey(key: string, value: string): Promise<KvValueResponse> {
  return request<KvValueResponse>('/api/kv', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ key, value }),
  });
}

export async function getKey(key: string): Promise<KvValueResponse> {
  return request<KvValueResponse>(`/api/kv?${keyQuery(key)}`);
}

export async function deleteKey(key: string): Promise<KvDeleteResponse> {
  return request<KvDeleteResponse>(`/api/kv?${keyQuery(key)}`, { method: 'DELETE' });
}

export async function getHistory(key: string): Promise<HistoryResponse> {
  return request<HistoryResponse>(`/api/history?${keyQuery(key)}`);
}

export async function getVersions(): Promise<VersionsResponse> {
  return request<VersionsResponse>('/api/versions');
}

export async function rollback(
  version: number,
  expectedVersion?: number,
): Promise<RollbackResponse> {
  const body: { version: number; expectedVersion?: number } = { version };
  if (expectedVersion !== undefined) body.expectedVersion = expectedVersion;
  return request<RollbackResponse>('/api/rollback', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}
