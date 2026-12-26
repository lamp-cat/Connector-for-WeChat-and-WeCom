"""Async adapter for the local QQNT snapshot engine (receive-only)."""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, Optional

from ..reader_client import ReaderError
from .qq_engine import QQEngine, QQQueryError


class QQReader:
    source = "qq"

    def __init__(self) -> None:
        self._engine: Optional[QQEngine] = None
        self._lock = asyncio.Lock()

    def _ensure_engine(self) -> QQEngine:
        if self._engine is None:
            self._engine = QQEngine()
        return self._engine

    @property
    def account_id(self) -> Optional[str]:
        return self._engine.account_id() if self._engine else None

    @property
    def state(self) -> Dict[str, Any]:
        if self._engine is None:
            return {"code": "idle", "title": "等待 QQ 连接"}
        return dict(self._engine.state)

    @property
    def runtime_ready(self) -> bool:
        return bool(self._engine and self._engine.runtime_ready)

    @runtime_ready.setter
    def runtime_ready(self, value: bool) -> None:
        if self._engine:
            self._engine.runtime_ready = value

    @property
    def managed_pid(self) -> Optional[int]:
        return self._engine.managed_pid if self._engine else None

    @property
    def notices(self):
        return list(self._engine.notices) if self._engine else []

    async def start(self) -> None:
        async with self._lock:
            eng = self._ensure_engine()
            await asyncio.to_thread(eng.sync, False)

    async def stop(self) -> None:
        async with self._lock:
            if self._engine is not None:
                eng = self._engine
                self._engine = None
                await asyncio.to_thread(eng.close)

    async def send(self, command: Dict[str, Any]) -> None:
        await self.start()
        eng = self._ensure_engine()
        op = str(command.get("op") or "")
        try:
            await asyncio.to_thread(eng.handle_command, op)
        except QQQueryError as exc:
            raise ReaderError(exc.status, exc.detail) from None

    async def get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        await self.start()
        eng = self._ensure_engine()
        try:
            return await asyncio.to_thread(eng.query, path, params)
        except QQQueryError as exc:
            raise ReaderError(exc.status, exc.detail) from None

    async def request(self, method: str, path: str, *, params: Optional[Dict[str, Any]] = None, **kwargs: Any):
        if method != "GET":
            raise ReaderError(405, "只支持读取")
        data = await self.get_json(path, params)
        return 200, json.dumps(data, ensure_ascii=False).encode("utf-8"), {"content-type": "application/json"}


qq = QQReader()
