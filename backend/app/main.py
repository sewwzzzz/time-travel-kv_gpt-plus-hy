"""FastAPI 路由入口：严格校验、统一错误与脱敏日志，按 contracts/api.md 实现。"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Sequence
from typing import Annotated, Any

from fastapi import Body, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.storage import (
    MAX_VERSION,
    KvStore,
    StorageError,
    StorageUnavailable,
    log_event,
    resolve_data_dir,
)

logging.getLogger("uvicorn.access").disabled = True

_STATUS_BY_CODE = {
    "KEY_NOT_FOUND": 404,
    "VERSION_NOT_FOUND": 404,
    "VERSION_CONFLICT": 409,
    "VERSION_EXHAUSTED": 409,
    "STORAGE_UNAVAILABLE": 503,
}
_HEX_DIGITS = frozenset(b"0123456789abcdefABCDEF")
_KEY_DESC = "非空且不全为空白的字符串，按原文区分大小写，保留首尾空格，URLSearchParams 等价编码，禁止重复传参"


class ErrorDetail(BaseModel):
    code: str
    message: str
    field: str | None


class ErrorResponse(BaseModel):
    error: ErrorDetail


class KvValueResponse(BaseModel):
    key: str
    value: str
    version: int


class KvDeleteResponse(BaseModel):
    key: str
    version: int


class HistoryChangeResponse(BaseModel):
    version: int
    op: str
    value: str
    at: str


class HistoryResponse(BaseModel):
    key: str
    changes: list[HistoryChangeResponse]


class VersionsResponse(BaseModel):
    currentVersion: int
    versions: list[int]


class RollbackResponse(BaseModel):
    currentVersion: int


class KvWriteBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    key: str = Field(description="非空且不全为空白的字符串，保留首尾空格，不做 Unicode 归一化")
    value: str = Field(description="任意字符串，允许空串、换行与空白，不接受非字符串类型")

    @field_validator("key")
    @classmethod
    def validate_key(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("key 必须是非空且不全为空白的字符串")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("key 必须能编码为 UTF-8") from exc
        return value

    @field_validator("value")
    @classmethod
    def validate_value(cls, value: str) -> str:
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("value 必须能编码为 UTF-8") from exc
        return value


class RollbackBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version: int = Field(
        ge=0,
        le=MAX_VERSION,
        description="目标全库版本，0 至 9007199254740991 的整数",
    )
    # 缺省表示不校验起点；显式 null 由 before 校验器拒绝，避免把“省略”和“null”混为一谈。
    expectedVersion: int | None = Field(
        default=None,
        ge=0,
        le=MAX_VERSION,
        description="可选，确认时看到的全库起点；省略表示直接基于执行时状态回滚，不能为 null",
    )

    @field_validator("expectedVersion", mode="before")
    @classmethod
    def reject_explicit_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError(
                "expectedVersion 必须是 0 至 9007199254740991 的整数，不能为 null；省略表示不校验起点"
            )
        return value


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.field = field


def _error_response(status_code: int, code: str, message: str, field: str | None) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message, "field": field}},
        headers={"Cache-Control": "no-store"},
    )


def _field_of(errors: Sequence[Any]) -> str | None:
    if not errors:
        return None
    first = errors[0]
    loc = first.get("loc", ()) if isinstance(first, dict) else getattr(first, "loc", ())
    return str(loc[-1]) if loc else None


def _validation_error(errors: Sequence[Any]) -> ApiError:
    """把框架校验错误转成明确中文约束，不回显请求原始输入。"""
    first = errors[0]
    err_type = first.get("type", "") if isinstance(first, dict) else getattr(first, "type", "")
    msg = first.get("msg", "") if isinstance(first, dict) else getattr(first, "msg", "")
    loc = first.get("loc", ()) if isinstance(first, dict) else getattr(first, "loc", ())
    field = _field_of(errors)

    if err_type == "json_invalid":
        return ApiError(422, "INVALID_ARGUMENT", "请求体不是合法的 UTF-8 JSON 格式", None)
    if err_type == "extra_forbidden":
        return ApiError(422, "INVALID_ARGUMENT", "请求包含不支持的额外字段", field)
    if err_type == "missing":
        where = "查询参数" if loc and loc[0] == "query" else "字段"
        return ApiError(422, "INVALID_ARGUMENT", f"缺少必填{where} {field}", field)
    if err_type == "value_error":
        clean = msg.removeprefix("Value error, ")
        safe = clean if ("必须" in clean or "不能" in clean) else "参数不符合约束，请按契约修正"
        return ApiError(422, "INVALID_ARGUMENT", safe, field)
    if field == "value":
        return ApiError(
            422, "INVALID_ARGUMENT", "参数 value 必须是字符串，不接受数字、布尔、null、数组或对象", field
        )
    if field in ("version", "expectedVersion"):
        return ApiError(
            422,
            "INVALID_ARGUMENT",
            f"参数 {field} 必须是 0 至 {MAX_VERSION} 的整数，不接受字符串、浮点数、布尔或 null",
            field,
        )
    return ApiError(422, "INVALID_ARGUMENT", "参数类型或取值范围不符合约束，请按契约修正", field)


def _decode_query_component(raw: bytes) -> str:
    """严格校验原始查询串的百分号转义与 UTF-8，拒绝框架静默替换非法字节。"""
    out = bytearray()
    i = 0
    while i < len(raw):
        current = raw[i]
        if current == 0x25:  # '%'
            if i + 2 >= len(raw) or raw[i + 1] not in _HEX_DIGITS or raw[i + 2] not in _HEX_DIGITS:
                raise ApiError(422, "INVALID_ARGUMENT", "查询参数包含非法百分号转义", "key")
            out.append(int(raw[i + 1 : i + 3], 16))
            i += 3
        elif current == 0x2B:  # '+' 与空格等价，按 URLSearchParams 约定保留
            out.append(0x20)
            i += 1
        elif 0x21 <= current <= 0x7E and current not in (0x26, 0x3D):
            out.append(current)
            i += 1
        else:
            raise ApiError(422, "INVALID_ARGUMENT", "查询参数包含未编码字符或非法字节", "key")
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ApiError(422, "INVALID_ARGUMENT", "查询参数必须能解码为合法 UTF-8", "key") from exc


def _parse_single_key_query(request: Request) -> str:
    raw = request.scope.get("query_string", b"")
    if not raw:
        raise ApiError(422, "INVALID_ARGUMENT", "缺少必填查询参数 key", "key")
    values: list[str] = []
    for segment in raw.split(b"&"):
        if b"=" not in segment:
            raise ApiError(422, "INVALID_ARGUMENT", "查询参数格式错误，应为 key=值", None)
        name_raw, value_raw = segment.split(b"=", 1)
        name = _decode_query_component(name_raw)
        if name != "key":
            raise ApiError(422, "INVALID_ARGUMENT", "存在不支持的查询参数", None)
        values.append(_decode_query_component(value_raw))
    if len(values) != 1:
        raise ApiError(422, "INVALID_ARGUMENT", "查询参数 key 不允许重复", "key")
    key = values[0]
    if not key.strip():
        raise ApiError(422, "INVALID_ARGUMENT", "key 必须是非空且不全为空白的字符串", "key")
    return key


def _no_query_params(request: Request) -> None:
    if request.scope.get("query_string", b""):
        raise ApiError(422, "INVALID_ARGUMENT", "该端点不接受查询参数", None)


def _validate_body_utf8(raw: bytes) -> None:
    """按契约在解析前严格校验原始请求体为 UTF-8，拒绝 UTF-16/UTF-32 与非法字节。"""
    if not raw:
        return
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in raw:
        raise ApiError(
            422, "INVALID_ARGUMENT", "请求体必须采用 UTF-8 编码，不接受 UTF-16/UTF-32", None
        )
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ApiError(
            422, "INVALID_ARGUMENT", "请求体包含非法 UTF-8 字节，必须采用 UTF-8 编码", None
        ) from exc


ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    code: {"model": ErrorResponse} for code in (404, 409, 415, 422, 503)
}


def create_app(store: KvStore | None = None) -> FastAPI:
    """传入隔离 store 或延迟到首个业务请求时按 KV_DATA_DIR 打开库；导入模块无磁盘副作用。"""
    instance = store
    init_lock = threading.Lock()
    application = FastAPI(
        title="Time-Travel KV Store",
        docs_url=None,
        redoc_url=None,
        openapi_url="/openapi.json",
    )

    def get_store() -> KvStore:
        """首次初始化串行完成且仅在成功后共享实例，避免并行首读竞态。"""
        nonlocal instance
        if instance is None:
            with init_lock:
                if instance is None:
                    instance = KvStore()
        return instance

    def log_dir_or_none() -> Any:
        if instance is not None:
            return instance.log_dir
        try:
            return resolve_data_dir()
        except StorageUnavailable:
            return None

    def audit(request: Request, response: Any, started: float, error_code: Any) -> Any:
        response.headers["Cache-Control"] = "no-store"
        directory = log_dir_or_none()
        if directory is not None:
            route = request.scope.get("route")
            template = getattr(route, "path", "<unmatched>")
            elapsed_ms = int((time.monotonic() - started) * 1000)
            log_event(
                directory,
                "access",
                f"method={request.method} route={template} status={response.status_code} "
                f"ms={elapsed_ms} code={error_code}",
            )
        return response

    def openapi_schema() -> dict[str, Any]:
        schema = get_openapi(
            title=application.title,
            version=application.version,
            description=application.description,
            routes=application.routes,
        )
        prop = (
            schema.get("components", {})
            .get("schemas", {})
            .get("RollbackBody", {})
            .get("properties", {})
            .get("expectedVersion")
        )
        if isinstance(prop, dict) and isinstance(prop.get("anyOf"), list):
            prop["anyOf"] = [item for item in prop["anyOf"] if item.get("type") != "null"]
            prop.pop("default", None)
        return schema

    application.openapi = openapi_schema  # type: ignore[method-assign]

    @application.exception_handler(ApiError)
    async def handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
        request.state.error_code = exc.code
        return _error_response(exc.status_code, exc.code, exc.message, exc.field)

    @application.exception_handler(StorageError)
    async def handle_storage_error(request: Request, exc: StorageError) -> JSONResponse:
        request.state.error_code = exc.code
        return _error_response(
            _STATUS_BY_CODE.get(exc.code, 503), exc.code, exc.message, exc.field
        )

    @application.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        api_err = _validation_error(exc.errors())
        request.state.error_code = api_err.code
        return _error_response(api_err.status_code, api_err.code, api_err.message, api_err.field)

    @application.exception_handler(StarletteHTTPException)
    async def handle_http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        if exc.status_code == 415:
            request.state.error_code = "UNSUPPORTED_MEDIA_TYPE"
            return _error_response(
                415, "UNSUPPORTED_MEDIA_TYPE", "POST 必须使用 application/json 请求体", None
            )
        request.state.error_code = "INVALID_ARGUMENT"
        return _error_response(422, "INVALID_ARGUMENT", "请求路径或方法不受支持", None)

    @application.middleware("http")
    async def no_store_and_audit(request: Request, call_next: Any) -> Any:
        started = time.monotonic()
        # 两个 POST 共用媒体类型、查询参数与原始 UTF-8 编码校验，均在变更前完成。
        if request.method == "POST" and request.url.path.startswith("/api/"):
            media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if media_type != "application/json":
                request.state.error_code = "UNSUPPORTED_MEDIA_TYPE"
                return audit(
                    request,
                    _error_response(
                        415, "UNSUPPORTED_MEDIA_TYPE", "POST 必须使用 application/json 请求体", None
                    ),
                    started,
                    "UNSUPPORTED_MEDIA_TYPE",
                )
            try:
                _no_query_params(request)
                raw_body = await request.body()
                _validate_body_utf8(raw_body)
            except ApiError as exc:
                request.state.error_code = exc.code
                return audit(
                    request,
                    _error_response(exc.status_code, exc.code, exc.message, exc.field),
                    started,
                    exc.code,
                )
        response = await call_next(request)
        return audit(request, response, started, getattr(request.state, "error_code", None))

    @application.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.post("/api/kv", response_model=KvValueResponse, responses=ERROR_RESPONSES)
    def set_kv(body: Annotated[KvWriteBody, Body()]) -> KvValueResponse:
        record = get_store().set_key(body.key, body.value)
        return KvValueResponse(key=record.key, value=record.value, version=record.version)

    @application.get("/api/kv", response_model=KvValueResponse, responses=ERROR_RESPONSES)
    def get_kv(
        request: Request,
        key: str = Query(description=_KEY_DESC),
    ) -> KvValueResponse:
        parsed = _parse_single_key_query(request)
        record = get_store().get_key(parsed)
        return KvValueResponse(key=record.key, value=record.value, version=record.version)

    @application.delete("/api/kv", response_model=KvDeleteResponse, responses=ERROR_RESPONSES)
    def delete_kv(
        request: Request,
        key: str = Query(description=_KEY_DESC),
    ) -> KvDeleteResponse:
        parsed = _parse_single_key_query(request)
        version = get_store().delete_key(parsed)
        return KvDeleteResponse(key=key, version=version)

    @application.get("/api/history", response_model=HistoryResponse, responses=ERROR_RESPONSES)
    def get_history(
        request: Request,
        key: str = Query(description=_KEY_DESC),
    ) -> HistoryResponse:
        parsed = _parse_single_key_query(request)
        changes = get_store().history(parsed)
        return HistoryResponse(
            key=parsed,
            changes=[
                HistoryChangeResponse(
                    version=item.version, op=item.op, value=item.value, at=item.at
                )
                for item in changes
            ],
        )

    @application.get("/api/versions", response_model=VersionsResponse, responses=ERROR_RESPONSES)
    def get_versions(request: Request) -> VersionsResponse:
        _no_query_params(request)
        versions = get_store().versions()
        return VersionsResponse(currentVersion=versions[-1], versions=versions)

    @application.post("/api/rollback", response_model=RollbackResponse, responses=ERROR_RESPONSES)
    def rollback(
        request: Request,
        body: Annotated[RollbackBody, Body()],
    ) -> RollbackResponse:
        _no_query_params(request)
        current = get_store().rollback(body.version, body.expectedVersion)
        return RollbackResponse(currentVersion=current)

    return application


app = create_app()
