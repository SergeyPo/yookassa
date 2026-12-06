"""Клиент MCP-сервера ЮKassa.

У каждой школы свой MCP-токен: подключить новую школу — значит выдать агенту
её токен, без shopId, секретного ключа и разработки.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

log = logging.getLogger(__name__)


class McpError(Exception):
    """Ошибка вызова инструмента MCP (ответ сервера с is_error или сбой транспорта)."""


class McpGateway:
    def __init__(self, url: str, token: str) -> None:
        self._url = url
        self._token = token
        self._tools: list[dict[str, Any]] | None = None

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[ClientSession]:
        http = create_mcp_http_client(headers={"Authorization": f"Bearer {self._token}"})
        async with http, streamable_http_client(self._url, http_client=http) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                yield session

    async def list_tools(self, refresh: bool = False) -> list[dict[str, Any]]:
        """Список инструментов сервера (tools/list), кешируется."""
        if self._tools is None or refresh:
            try:
                async with self._session() as session:
                    listed = await session.list_tools()
            except Exception as exc:  # noqa: BLE001 — сеть, авторизация, протокол
                raise McpError(f"Не удалось получить список инструментов MCP: {exc}") from exc
            self._tools = [
                {
                    "name": t.name,
                    "description": t.description or "",
                    "input_schema": t.input_schema or {"type": "object", "properties": {}},
                }
                for t in listed.tools
            ]
        return self._tools

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Вызывает инструмент и возвращает структурированный ответ."""
        try:
            async with self._session() as session:
                result = await session.call_tool(name, arguments)
        except Exception as exc:  # noqa: BLE001
            log.warning("MCP %s: сбой транспорта: %s", name, exc)
            raise McpError(f"Сбой связи с MCP ЮKassa: {exc}") from exc
        data = result.model_dump(mode="json", exclude_none=True)
        text = " ".join(c.get("text", "") for c in data.get("content", []) if c.get("type") == "text")
        if data.get("is_error"):
            raise McpError(text or "MCP вернул ошибку без описания")
        structured = data.get("structured_content")
        if isinstance(structured, dict):
            return structured
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            return {"text": text}
        return parsed if isinstance(parsed, dict) else {"result": parsed}
