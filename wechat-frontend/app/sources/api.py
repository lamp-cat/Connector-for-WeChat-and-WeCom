from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from . import registry
from .qq import qq
from .wecom import wecom

router = APIRouter()
selections = {}


@router.get("/api/sources")
async def sources():
    return {**registry.config(), "revision": registry.revision, "labels": registry.SOURCES}


class SourceChoice(BaseModel):
    source: str = Field(pattern="^(personal|wecom|qq)$")


@router.put("/api/sources")
async def choose(body: SourceChoice):
    cfg = registry.select(body.source)
    if body.source == "wecom":
        await wecom.start()
    elif body.source == "qq":
        await qq.start()
    return {**cfg, "revision": registry.revision, "labels": registry.SOURCES}


class Selection(BaseModel):
    client_id: str = Field(min_length=1, max_length=100)
    source: str = Field(pattern="^(personal|wecom|qq)$")
    chat: str = Field(max_length=300)
    revision: int = Field(ge=0)


@router.put("/api/selection")
async def selection(body: Selection):
    if len(selections) > 1000:
        selections.clear()
    previous = selections.get(body.client_id)
    if previous and body.revision < previous[2]:
        return {"ok": False, "stale": True}
    selections[body.client_id] = (body.source, body.chat, body.revision)
    if body.source == "qq" and qq._engine is not None and body.chat:
        qq._engine.chosen_chat = body.chat
    return {"ok": True}


class NativeCommand(BaseModel):
    op: str = Field(pattern="^(prepare|start_runtime|restored|retry)$")
    confirmed: bool = False


async def _native_connection(adapter, source_name: str):
    await adapter.start()
    return {"source": source_name, "account_id": adapter.account_id, "status": adapter.state,
            "runtime_ready": adapter.runtime_ready, "managed_pid": adapter.managed_pid,
            "notices": adapter.notices[-5:]}


async def _native_command(adapter, body: NativeCommand):
    if body.op in ("prepare", "start_runtime", "restored") and not body.confirmed:
        raise HTTPException(400, "请通过原生连接引导确认客户端操作")
    if body.op == "retry":
        await adapter.stop()
        await adapter.start()
    else:
        if body.op == "prepare":
            adapter.runtime_ready = False
        if body.op == "start_runtime" and not adapter.runtime_ready:
            raise HTTPException(409, "请先准备临时副本")
        await adapter.send({"op": body.op})
    return {"ok": True}


@router.get("/api/wecom/connection")
async def connection():
    return await _native_connection(wecom, "wecom")


@router.post("/api/wecom/connection")
async def command(body: NativeCommand):
    return await _native_command(wecom, body)


@router.get("/api/qq/connection")
async def qq_connection():
    return await _native_connection(qq, "qq")


@router.post("/api/qq/connection")
async def qq_command(body: NativeCommand):
    return await _native_command(qq, body)
