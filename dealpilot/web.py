"""Страница «журнал решений агента» в реальном времени — для владельца и для демо.

Доступ по секретной ссылке, которую владелец получает командой /weblog.
"""

from __future__ import annotations

import html
import json
import logging
import secrets

from aiohttp import web

from .billing import MSK
from .db import Store, parse

log = logging.getLogger(__name__)

ACTORS = {
    "agent": ("агент", "#534AB7", "#EEEDFE"),
    "guard": ("слой правил", "#0F6E56", "#E1F5EE"),
    "mcp": ("ЮKassa MCP", "#185FA5", "#E6F1FB"),
    "system": ("система", "#5F5E5A", "#F1EFE8"),
    "owner": ("владелец", "#854F0B", "#FAEEDA"),
    "student": ("студент", "#993556", "#FBEAF0"),
}

PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Журнал решений — {school}</title>
<style>
body{{font-family:-apple-system,"Segoe UI",Roboto,sans-serif;margin:0;background:#fafaf8;color:#222}}
header{{padding:18px 24px;border-bottom:1px solid #e5e3dc;background:#fff;position:sticky;top:0}}
h1{{font-size:18px;font-weight:600;margin:0}} .sub{{color:#777;font-size:13px;margin-top:4px}}
#list{{padding:12px 24px 40px;max-width:980px}}
.row{{display:grid;grid-template-columns:118px 128px 1fr;gap:12px;padding:9px 0;border-bottom:1px solid #eee;
font-size:14px;line-height:1.45;animation:fade .6s}}
.ts{{color:#888;font-variant-numeric:tabular-nums}}
.badge{{display:inline-block;padding:2px 8px;border-radius:10px;font-size:12px;font-weight:500;height:fit-content}}
.data{{font-family:ui-monospace,Menlo,monospace;font-size:12px;color:#666;margin-top:3px;white-space:pre-wrap;
word-break:break-all;max-height:3.2em;overflow:hidden}}
.k-guard_block,.k-mcp_error,.k-llm_error{{color:#A32D2D}} .k-paid{{color:#3B6D11;font-weight:500}}
@keyframes fade{{from{{background:#fff7d6}}to{{background:transparent}}}}
</style></head><body>
<header><h1>Журнал решений агента — {school}</h1>
<div class="sub">Каждый шаг: что решила модель, что пропустил или остановил слой правил, что ответила ЮKassa через MCP.
Обновляется сам.</div></header>
<div id="list"></div>
<script>
const ACTORS={actors};
let after=0;
function esc(s){{return String(s).replace(/[&<>"]/g,c=>({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}}[c]))}}
async function poll(){{
  try{{
    const r=await fetch("data?s={school_id}&after="+after);
    const rows=await r.json();
    const list=document.getElementById("list");
    for(const e of rows){{
      after=Math.max(after,e.id);
      const a=ACTORS[e.actor]||[e.actor,"#444","#eee"];
      const div=document.createElement("div");div.className="row";
      div.innerHTML=`<div class="ts">${{esc(e.time)}}</div>`+
        `<div><span class="badge" style="color:${{a[1]}};background:${{a[2]}}">${{esc(a[0])}}</span></div>`+
        `<div><div class="k-${{esc(e.kind)}}">${{esc(e.text)}}</div>`+(e.data?`<div class="data">${{esc(e.data)}}</div>`:"")+`</div>`;
      list.prepend(div);
    }}
  }}catch(err){{}}
  setTimeout(poll,1500);
}}
poll();
</script></body></html>"""


def journal_key(store: Store) -> str:
    key = store.get_setting("journal_key")
    if not key:
        key = secrets.token_urlsafe(16)
        store.set_setting("journal_key", key)
    return key


class JournalWeb:
    def __init__(self, store: Store, port: int) -> None:
        self.store = store
        self.port = port
        self.key = journal_key(store)

    def link(self, host: str, school_id: int) -> str:
        return f"http://{host}:{self.port}/j/{self.key}/?s={school_id}"

    def _check(self, request: web.Request) -> int:
        if not secrets.compare_digest(request.match_info.get("key", ""), self.key):
            raise web.HTTPNotFound()
        try:
            school_id = int(request.query.get("s", "0"))
        except ValueError as exc:
            raise web.HTTPBadRequest() from exc
        if self.store.school(school_id) is None:
            raise web.HTTPNotFound()
        return school_id

    async def page(self, request: web.Request) -> web.Response:
        school_id = self._check(request)
        school = self.store.school(school_id)
        assert school is not None
        body = PAGE.format(
            school=html.escape(school["name"]), school_id=school_id,
            actors=json.dumps({k: list(v) for k, v in ACTORS.items()}, ensure_ascii=False),
        )
        return web.Response(text=body, content_type="text/html")

    async def data(self, request: web.Request) -> web.Response:
        school_id = self._check(request)
        try:
            after = int(request.query.get("after", "0"))
        except ValueError:
            after = 0
        rows = list(reversed(self.store.journal(school_id, limit=200, after_id=after)))
        out = []
        for r in rows:
            ts = parse(r["ts"])
            data = r["data_json"]
            if data and r["kind"] not in ("tool_call", "guard_allow", "guard_block", "guard_approve"):
                data = None  # ответы ЮKassa длинные — показываем только аргументы вызовов
            out.append({
                "id": r["id"], "actor": r["actor"], "kind": r["kind"], "text": r["text"],
                "time": ts.astimezone(MSK).strftime("%d.%m %H:%M:%S") if ts else "",
                "data": data[:400] if data else None,
            })
        return web.json_response(out)

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/j/{key}/", self.page)
        app.router.add_get("/j/{key}/data", self.data)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", self.port).start()  # noqa: S104 — страница закрыта секретным ключом
        log.info("Журнал решений доступен на порту %s", self.port)
