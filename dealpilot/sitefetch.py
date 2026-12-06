"""Чтение сайта или лендинга школы для подключения по ссылке.

Владелец присылает ссылку — бот читает главную страницу и несколько страниц того же
сайта, похожих на программы курсов, цены и оферту, и отдаёт текст сильной модели.

Защита от SSRF: только http(s) и стандартные порты, каждый IP проверяется в момент
соединения (свой резолвер, поэтому подмена DNS между проверкой и запросом не
поможет), никаких частных, локальных и служебных адресов, ограничение размера,
числа страниц и времени.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urldefrag, urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver
from aiohttp.resolver import ThreadedResolver

log = logging.getLogger(__name__)

URL_RE = re.compile(r"https?://[^\s<>\"'«»]+", re.IGNORECASE)
BARE_DOMAIN_RE = re.compile(r"^(?:www\.)?[a-z0-9а-яё-]+(?:\.[a-z0-9а-яё-]+)+(?:/\S*)?$", re.IGNORECASE)

MAX_BYTES = 1_500_000
MAX_PAGES = 6
MAX_TEXT = 24_000
TIMEOUT = aiohttp.ClientTimeout(total=12, connect=6)
ALLOWED_PORTS = {None, 80, 443}
# страницы, где обычно лежат программы, цены и условия
INTERESTING = re.compile(
    r"курс|программ|прайс|цен|стоим|тариф|оплат|оферт|договор|возврат|обуч|модул|"
    r"course|program|price|pricing|tariff|offer|terms|refund|curriculum",
    re.IGNORECASE,
)
SKIP_EXT = re.compile(r"\.(?:jpg|jpeg|png|gif|webp|svg|ico|css|js|zip|rar|mp4|mp3|woff2?|ttf)(?:$|\?)", re.I)


class UnsafeUrl(ValueError):
    pass


class SiteBlocked(Exception):
    """Сайт не пускает (защита от ботов, гео-блок)."""


class BlockedAddress(OSError):
    """Хост резолвится только во внутренние адреса (aiohttp ждёт от резолвера OSError)."""


def is_public_ip(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value.split("%")[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_link_local)


class PublicOnlyResolver(AbstractResolver):
    """Резолвер, который не даёт соединиться с внутренними адресами."""

    def __init__(self) -> None:
        self._inner = ThreadedResolver()

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[dict[str, Any]]:
        hosts = await self._inner.resolve(host, port, family)
        safe = [h for h in hosts if is_public_ip(h["host"])]
        if not safe:
            raise BlockedAddress(f"адрес {host} ведёт во внутреннюю сеть")
        return safe

    async def close(self) -> None:
        await self._inner.close()


def normalize_url(raw: str) -> str:
    """Ссылка от владельца → проверенный http(s)-адрес. Голый домен дополняем https://."""
    url = raw.strip().rstrip(".,;)»")
    if not re.match(r"^https?://", url, re.I):
        if not BARE_DOMAIN_RE.match(url):
            raise UnsafeUrl("это не похоже на ссылку")
        url = "https://" + url
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise UnsafeUrl("нужна ссылка http или https")
    if parts.username or parts.password:
        raise UnsafeUrl("ссылка с логином и паролем не подходит")
    if parts.port not in ALLOWED_PORTS:
        raise UnsafeUrl("нестандартный порт")
    host = parts.hostname.lower()
    if host == "localhost" or host.endswith((".local", ".internal", ".localhost")):
        raise UnsafeUrl("внутренний адрес")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not is_public_ip(host):
            raise UnsafeUrl("внутренний адрес")
    return urldefrag(url)[0]


def find_urls(text: str) -> list[str]:
    """Ссылки из ответа владельца; если весь ответ — голый домен, тоже считаем ссылкой."""
    urls = URL_RE.findall(text or "")
    stripped = (text or "").strip()
    if not urls and BARE_DOMAIN_RE.match(stripped) and " " not in stripped:
        urls = [stripped]
    result: list[str] = []
    for u in urls:
        try:
            n = normalize_url(u)
        except UnsafeUrl:
            continue
        if n not in result:
            result.append(n)
    return result[:3]


class _TextParser(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template", "iframe", "head"}
    BLOCK = {"p", "div", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article",
             "header", "footer", "table", "ul", "ol", "dt", "dd", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.links: list[tuple[str, str]] = []
        self.title = ""
        self.description = ""
        self._skip = 0
        self._in_title = False
        self._href: str | None = None
        self._anchor: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "title":
            self._in_title = True
        if tag == "meta" and (a.get("name") or a.get("property") or "").lower() in ("description", "og:description"):
            self.description = self.description or (a.get("content") or "")
        if tag in self.SKIP:
            self._skip += 1
            return
        if tag in self.BLOCK:
            self.parts.append("\n")
        if tag == "a" and a.get("href"):
            self._href, self._anchor = a["href"], []

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        if tag in self.SKIP:
            self._skip = max(0, self._skip - 1)
            return
        if tag == "a" and self._href is not None:
            self.links.append((self._href, " ".join(self._anchor).strip()))
            self._href = None
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
            return
        if self._skip:
            return
        text = " ".join(data.split())
        if text:
            self.parts.append(text + " ")
            if self._href is not None:
                self._anchor.append(text)


@dataclass
class Page:
    url: str
    title: str
    text: str
    links: list[tuple[str, str]] = field(default_factory=list)


def parse_html(url: str, body: str) -> Page:
    p = _TextParser()
    try:
        p.feed(body)
    except Exception:  # noqa: BLE001 — кривой HTML не должен ронять подключение
        pass
    raw = "".join(p.parts)
    lines = [ln.strip() for ln in raw.splitlines()]
    text = "\n".join(ln for ln in lines if ln)
    text = re.sub(r"\n{3,}", "\n\n", text)
    if p.description and p.description not in text:
        text = p.description.strip() + "\n" + text
    links = []
    for href, anchor in p.links:
        if href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        links.append((urldefrag(urljoin(url, href))[0], anchor[:80]))
    return Page(url, " ".join(p.title.split()), text, links)


async def _get(session: aiohttp.ClientSession, url: str) -> tuple[str, str] | None:
    """Скачивает страницу, вручную проходя редиректы с проверкой каждого адреса."""
    for _ in range(4):
        url = normalize_url(url)
        async with session.get(url, allow_redirects=False) as resp:
            if resp.status in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
                url = urljoin(url, resp.headers["Location"])
                continue
            if resp.status in (401, 403, 429, 451):
                raise SiteBlocked(resp.status)
            if resp.status != 200:
                return None
            ctype = resp.headers.get("Content-Type", "")
            if "html" not in ctype and "text/plain" not in ctype:
                return None
            body = await resp.content.read(MAX_BYTES)
            charset = resp.charset or "utf-8"
            return str(resp.url), body.decode(charset, errors="replace")
    return None


async def read_site(start_url: str) -> list[Page]:
    """Главная страница + до MAX_PAGES-1 страниц того же сайта про курсы, цены и условия."""
    start_url = normalize_url(start_url)
    connector = aiohttp.TCPConnector(resolver=PublicOnlyResolver(), limit=4, ttl_dns_cache=60)
    headers = {"User-Agent": "DealPilotBot/1.0 (+catalog import for school owner)"}
    pages: list[Page] = []
    async with aiohttp.ClientSession(connector=connector, timeout=TIMEOUT, headers=headers) as session:
        first = await _get(session, start_url)
        if first is None:
            return []
        page = parse_html(*first)
        pages.append(page)
        host = urlsplit(page.url).hostname
        seen = {page.url, start_url}
        candidates: list[str] = []
        for href, anchor in page.links:
            parts = urlsplit(href)
            if parts.hostname != host or href in seen or SKIP_EXT.search(parts.path):
                continue
            if INTERESTING.search(anchor) or INTERESTING.search(parts.path):
                seen.add(href)
                candidates.append(href)
        results = await asyncio.gather(
            *(_get(session, u) for u in candidates[: MAX_PAGES - 1]), return_exceptions=True
        )
        for res in results:
            if isinstance(res, tuple):
                pages.append(parse_html(*res))
    return pages


def pages_to_text(pages: list[Page]) -> str:
    """Текст для модели: по каждой странице заголовок, адрес, текст и ссылки на программы."""
    chunks: list[str] = []
    budget = MAX_TEXT
    for page in pages:
        links = [f"- {a or '(без текста)'} → {u}" for u, a in page.links
                 if INTERESTING.search(a) or INTERESTING.search(urlsplit(u).path)][:25]
        block = f"=== Страница: {page.title or page.url}\nАдрес: {page.url}\n{page.text[:budget]}"
        if links:
            block += "\nСсылки на странице:\n" + "\n".join(links)
        chunks.append(block)
        budget -= len(block)
        if budget <= 1000:
            break
    return "\n\n".join(chunks)[:MAX_TEXT]


async def site_text(url: str) -> tuple[str, str]:
    """(текст сайта, ошибка). Ошибка — короткая и понятная владельцу."""
    try:
        pages = await read_site(url)
    except UnsafeUrl as exc:
        return "", f"ссылку открыть нельзя: {exc}"
    except SiteBlocked:
        return "", "сайт не пускает автоматическое чтение (защита от ботов)"
    except aiohttp.ClientConnectorError as exc:
        if isinstance(exc.os_error, BlockedAddress):
            return "", "ссылку открыть нельзя: адрес ведёт во внутреннюю сеть"
        log.info("Не удалось прочитать сайт %s: %s", url, exc)
        return "", "сайт не открылся"
    except (TimeoutError, aiohttp.ClientError, UnicodeError, OSError) as exc:
        log.info("Не удалось прочитать сайт %s: %s", url, exc)
        return "", "сайт не открылся"
    if not pages or sum(len(p.text.strip()) for p in pages) < 400:
        return "", "на странице почти нет текста — похоже, он подгружается скриптами"
    return pages_to_text(pages), ""
