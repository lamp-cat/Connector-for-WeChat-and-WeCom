"""Settings API for agent-tool (MCP) integration. Token-gated (mounted behind require_auth).

- GET  /api/agents            which local agent tools are detected / registered
- POST /api/agents            {action: "register"|"unregister", tools: [...]} — backup first, non-destructive
- GET  /api/mcp-info          how to connect: stdio command, and the equivalent read-only HTTP endpoint
- POST /api/mcp-info/token    {action: "reveal"} → reader token, for the in-app copy button only (no-store)
Receive-only: the MCP server exposes read tools only; nothing here can send a WeChat message.
"""
from __future__ import annotations

import asyncio
from typing import List, Optional

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from . import agent_register as ar
from .config_api import READER_BIN, READER_CFG_DIR
from .qq_agent_register import implementation as qq_ar
from .settings import settings
from .sources.registry import selected, config
from .wecom_agent_register import implementation as wecom_ar
from . import mcp_api

router = APIRouter()


def _bin() -> str:
    return str(READER_BIN)


def _cfg() -> str:
    return str(READER_CFG_DIR)


def _impl(source: str):
    if source == "wecom":
        return wecom_ar
    if source == "qq":
        return qq_ar
    return ar


class AgentAction(BaseModel):
    action: str = Field(pattern="^(register|unregister)$")
    tools: Optional[List[str]] = None


@router.get("/api/agents")
async def agents_status():
    source = selected()
    impl = _impl(source)
    st = await asyncio.to_thread(impl.status, _bin(), _cfg())
    st["reader_bin_exists"] = True if source in ("wecom", "qq") else READER_BIN.is_file()
    st["source"] = source
    st["mcp_enabled"] = config()["mcp"][source]
    return st


@router.post("/api/agents")
async def agents_action(body: AgentAction):
    source = selected()
    if source in ("wecom", "qq") and body.action == "register" and not config()["mcp"][source]:
        label = "QQ" if source == "qq" else "企业微信"
        raise HTTPException(409, f"请先单独开启{label} MCP 授权")
    valid = {t["id"] for t in ar.tool_specs()}
    tools = [t for t in (body.tools or []) if t in valid] or None
    if body.tools and not tools:
        raise HTTPException(400, "unknown tool id")
    impl = _impl(source)
    fn = impl.register if body.action == "register" else impl.unregister
    results = await asyncio.to_thread(fn, _bin(), _cfg(), tools)
    st = await asyncio.to_thread(impl.status, _bin(), _cfg())
    st["reader_bin_exists"] = True if source in ("wecom", "qq") else READER_BIN.is_file()
    return {"ok": all(r.get("result") != "error" for r in results), "results": results, "status": st}


@router.get("/api/mcp-info")
async def mcp_info():
    source = selected()
    if source in ("wecom", "qq"):
        meta = mcp_api.SOURCE_META[source]
        entry = _impl(source).server_entry(_bin(), _cfg())
        return {
            "source": source,
            "server_name": meta["server"],
            "enabled": config()["mcp"][source],
            "receive_only": True,
            "stdio": {**entry, "note": f"固定读取{meta['label']}；凭据仅从本机 0600 文件读取。"},
            "http": {
                "url": f"http://127.0.0.1:{settings.bind_port}/mcp/{source}",
                "auth": f"Authorization: Bearer <{meta['label']} MCP 专用令牌>",
                "token_file": str(mcp_api.token_file(source)),
            },
            "tools": list(mcp_api.ROUTES),
        }
    return {
        "source": "personal", "server_name": "wechat-reader",
        "receive_only": True,
        "stdio": {"command": _bin(), "args": ["mcp"], "env": {"WECHAT_READER_CONFIG": _cfg()},
                  "note": "本机 agent 直接启动该命令即可，命令自己读取 0600 密钥文件，配置里不含任何令牌。"},
        "http": {"url": f"{settings.reader_base}/mcp", "auth": "Authorization: Bearer <读取器令牌>",
                 "token_file": str(settings.reader_token_file),
                 "note": "只监听 127.0.0.1。令牌 = 完整读权限，请勿外传。"},
        "tools": ["list_sessions", "search_contacts", "get_messages", "search_messages", "list_chat_members",
                  "get_new_messages", "get_image", "get_video", "get_voice", "sync_status"],
    }


class Reveal(BaseModel):
    action: str = Field(pattern="^reveal$")


@router.post("/api/mcp-info/token")
async def mcp_token(body: Reveal, response: Response):
    source = selected()
    tok = mcp_api.credential(source) if source in ("wecom", "qq") else settings.reader_token
    if not tok:
        raise HTTPException(404, "reader token not created yet")
    response.headers["Cache-Control"] = "no-store"
    return {"token": tok}


@router.put("/api/mcp/access")
async def mcp_access(body: mcp_api.Access):
    source = selected()
    if source not in ("wecom", "qq"):
        raise HTTPException(400, "个人微信保留已有读取器授权；此开关仅用于企业微信或 QQ")
    return await mcp_api.set_access(body, source=source)
