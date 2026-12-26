"""Dedicated read-only MCP over local HTTP for isolated sources (wecom / qq)."""
from __future__ import annotations

import hmac
import json
import secrets
from typing import Dict

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from .reader_client import ReaderError
from .settings import settings
from .sources import registry

router = APIRouter()
sessions: Dict[str, tuple] = {}
ROUTES = {
    "list_sessions": "/api/sessions",
    "search_contacts": "/api/contacts",
    "get_messages": "/api/messages",
    "search_messages": "/api/search",
    "get_new_messages": "/api/messages",
    "sync_status": "/api/status",
}
SOURCE_META = {
    "wecom": {"label": "企业微信", "server": "wecom-reader"},
    "qq": {"label": "QQ", "server": "qq-reader"},
}


def token_file(source: str = "wecom"):
    return settings.config_path.parent / "mcp" / f"{source}-token"


def credential(source: str = "wecom") -> str:
    try:
        return token_file(source).read_text().strip()
    except OSError:
        return ""


class Access(BaseModel):
    enabled: bool
    confirm: bool = False


async def set_access(body: Access, source: str = "wecom"):
    if source not in SOURCE_META:
        raise HTTPException(400, "不支持的 MCP 来源")
    label = SOURCE_META[source]["label"]
    if body.enabled and not body.confirm:
        raise HTTPException(400, f"开启 {label} MCP 需要单独确认")
    cfg = registry.config()
    cfg["mcp"][source] = body.enabled
    registry.save(cfg)
    for sid in [k for k, v in sessions.items() if isinstance(v, tuple) and v[0] == source]:
        sessions.pop(sid, None)
    path = token_file(source)
    if body.enabled:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        from .archive import _atomic_write
        _atomic_write(path, secrets.token_urlsafe(32).encode())
    else:
        path.unlink(missing_ok=True)
    return {"enabled": body.enabled, "source": source}


def tools(source: str = "wecom"):
    label = SOURCE_META.get(source, SOURCE_META["wecom"])["label"]
    common = {
        "chat": {"type": "string"},
        "keyword": {"type": "string"},
        "sender": {"type": "string"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
        "before": {"type": "string", "description": "Opaque next_before cursor from this account and chat"},
        "after": {"type": "string", "description": "Opaque next_after cursor from this account and chat"},
        "since": {"type": "string"},
        "until": {"type": "string"},
    }
    fields = {
        "list_sessions": ["keyword", "limit"],
        "search_contacts": ["keyword", "limit"],
        "get_messages": list(common),
        "search_messages": list(common),
        "get_new_messages": ["chat", "after", "before", "limit"],
        "sync_status": [],
    }
    descriptions = {
        "list_sessions": f"列出{label}快照会话",
        "search_contacts": "查询已解析联系人",
        "get_messages": "读取选定会话消息并分页",
        "search_messages": "搜索快照中的可读消息",
        "get_new_messages": "读取游标之后的消息；has_more 时保留原 after，用 next_before 补页，完成后再推进 after",
        "sync_status": "查看账号、快照状态和能力限制",
    }
    return [
        {
            "name": name,
            "description": descriptions[name],
            "inputSchema": {
                "type": "object",
                "properties": {k: common[k] for k in fields[name]},
                "required": ["chat"] if name in ("get_messages", "get_new_messages") else [],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        }
        for name in ROUTES
    ]


async def dispatch(payload, session_id=None, source: str = "wecom"):
    meta = SOURCE_META[source]
    method, rpc_id = payload.get("method"), payload.get("id")
    result = None
    if method == "initialize":
        if len(sessions) >= 500:
            sessions.clear()
        session_id = secrets.token_urlsafe(24)
        sessions[session_id] = (source, None)
        result = {
            "protocolVersion": (payload.get("params") or {}).get("protocolVersion", "2024-11-05"),
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": meta["server"], "version": "2.0.0"},
        }
    elif method and method.startswith("notifications/"):
        return None, session_id
    elif method == "ping":
        result = {}
    elif method in ("tools/list", "tools/call"):
        entry = sessions.get(session_id)
        if not entry or entry[0] != source:
            raise HTTPException(404, "MCP session expired; initialize again")
        if method == "tools/list":
            result = {"tools": tools(source)}
        else:
            params = payload.get("params") or {}
            name = params.get("name")
            arguments = params.get("arguments") or {}
            if name not in ROUTES:
                return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32602, "message": "Unknown read tool"}}, session_id
            try:
                bound_account = entry[1]
                if bound_account is None:
                    status = await registry.fixed(source).get_json("/api/status")
                    bound_account = registry.account(status)
                    if not bound_account:
                        raise ReaderError(503, f"{meta['label']}当前账号未就绪")
                    sessions[session_id] = (source, bound_account)
                if name == "get_messages" and not arguments.get("chat"):
                    raise ReaderError(400, "chat is required")
                if name == "get_new_messages" and not arguments.get("after"):
                    raise ReaderError(400, "请先用 get_messages 取得 next_after 游标")
                if name == "search_messages" and not (arguments.get("keyword") or arguments.get("sender")):
                    raise ReaderError(400, "keyword or sender is required")
                data = await registry.fixed(source, bound_account).get_json(ROUTES[name], arguments)
                result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}], "isError": False}
            except ReaderError as exc:
                result = {"content": [{"type": "text", "text": exc.detail}], "isError": True}
    else:
        return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32601, "message": "Method not found"}}, session_id
    return {"jsonrpc": "2.0", "id": rpc_id, "result": result}, session_id


async def _handle_mcp(request: Request, source: str):
    meta = SOURCE_META[source]
    expected = credential(source)
    provided = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if not registry.config()["mcp"].get(source) or not expected or not hmac.compare_digest(expected, provided):
        raise HTTPException(401, f"{meta['label']} MCP 未授权")
    session_id = request.headers.get("mcp-session-id")
    if request.method == "DELETE":
        sessions.pop(session_id, None)
        return Response(status_code=204)
    if request.method == "GET":
        return Response(status_code=405, headers={"Allow": "POST, DELETE"})
    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise ValueError()
    except Exception:
        raise HTTPException(400, "Expected JSON-RPC object")
    result, session_id = await dispatch(payload, session_id, source=source)
    headers = {"Mcp-Session-Id": session_id} if session_id else {}
    if result is None:
        return Response(status_code=202, headers=headers)
    return JSONResponse(result, headers=headers)


@router.api_route("/mcp/wecom", methods=["POST", "GET", "DELETE"])
async def mcp_wecom(request: Request):
    return await _handle_mcp(request, "wecom")


@router.api_route("/mcp/qq", methods=["POST", "GET", "DELETE"])
async def mcp_qq(request: Request):
    return await _handle_mcp(request, "qq")
