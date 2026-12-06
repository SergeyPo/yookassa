"""Подключение школы по ссылке на сайт или файлу с прайсом, свой бот школы."""

from __future__ import annotations

import io
import sqlite3
import zipfile

import pytest

from dealpilot import onboarding as onboarding_module
from dealpilot.bot import BOT_TOKEN_RE
from dealpilot.db import Store
from dealpilot.onboarding import document_text
from dealpilot.sitefetch import UnsafeUrl, find_urls, is_public_ip, normalize_url, pages_to_text, parse_html

from .test_onboarding import make

LANDING = """<html><head><title>Speak Code — английский для IT</title>
<meta name="description" content="Онлайн-школа английского для разработчиков"><style>.x{}</style></head>
<body><script>var secret = 1;</script>
<h1>Английский для IT</h1><p>3 месяца, 24 урока, 4 500 ₽ в месяц</p>
<a href="/program/it-english">Программа курса</a> <a href="/blog/news">Блог</a>
<a href="https://other.example/price">Цены партнёра</a></body></html>"""


def test_parse_html_keeps_text_and_program_links():
    page = parse_html("https://speakcode.example/", LANDING)
    assert page.title.startswith("Speak Code")
    assert "4 500 ₽ в месяц" in page.text and "secret" not in page.text and ".x{}" not in page.text
    assert "Онлайн-школа английского" in page.text
    assert ("https://speakcode.example/program/it-english", "Программа курса") in page.links
    text = pages_to_text([page])
    assert "https://speakcode.example/program/it-english" in text and "/blog/news" not in text


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/", "http://169.254.169.254/latest/meta-data", "http://10.1.2.3", "http://[::1]/",
    "http://localhost/", "https://intranet.local/", "http://example.com:8090/", "ftp://example.com",
    "http://user:pass@example.com/", "file:///etc/passwd",
])
def test_internal_and_odd_urls_are_rejected(url):
    with pytest.raises(UnsafeUrl):
        normalize_url(url)


def test_public_ip_check():
    assert is_public_ip("8.8.8.8")
    for ip in ("127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.169.254", "::1", "fc00::1", "::ffff:127.0.0.1",
               "100.64.0.1", "0.0.0.0"):
        assert not is_public_ip(ip), ip


def test_find_urls_in_answers():
    assert find_urls("наш сайт https://speakcode.example/курсы, там всё") == ["https://speakcode.example/курсы"]
    assert find_urls("speakcode.example") == ["https://speakcode.example"]
    assert find_urls("Python с нуля, 4 модуля") == []


async def test_link_as_first_answer_builds_catalog_from_site(env, monkeypatch):
    ob = make(env)

    async def fake_site(url):
        return f"Текст сайта {url}: Английский для IT, 3 месяца по 4 500 ₽", ""

    monkeypatch.setattr(onboarding_module, "site_text", fake_site)
    ob.start(555)
    prompt = ob.answer(555, "https://speakcode.example", "Telegram @owner")
    assert prompt.build and "сайт" in prompt.text
    confirm = await ob.build_draft(555)
    assert "Проверьте" in confirm.text
    sent = ob.seen[0]
    assert "Английский для IT" in sent and "Telegram @owner" in sent  # куратор по умолчанию — владелец
    assert "Название школы: не указано" in sent  # в ответе была только ссылка
    assert "куратора с сайта" in sent


async def test_unreadable_site_falls_back_to_questions(env, monkeypatch):
    ob = make(env)

    async def broken_site(url):
        return "", "сайт не открылся"

    monkeypatch.setattr(onboarding_module, "site_text", broken_site)
    ob.start(555)
    ob.answer(555, "https://down.example")
    prompt = await ob.build_draft(555)
    assert "Не получилось прочитать сайт" in prompt.text and "Вопрос 2" in prompt.text
    assert ob.state(555)["step"] == "q1" and not ob.seen
    # переспросили только курсы — сразу сборка, без вопросов 3–5
    again = ob.answer(555, "Английский для IT, 3 модуля по 4 500 ₽")
    assert again.build
    confirm = await ob.build_draft(555)
    assert "Проверьте" in confirm.text and "Английский для IT" in ob.seen[0]


async def test_price_file_builds_catalog(env):
    ob = make(env)
    ob.start(555)
    prompt = ob.accept_document(555, "прайс.txt", "Английский для IT — 3 модуля по 4 500 ₽".encode(), "@owner")
    assert prompt.build
    await ob.build_draft(555)
    assert "прайс.txt" in ob.seen[0] and "4 500 ₽" in ob.seen[0]


def test_document_text_formats():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", "<w:document><w:p><w:t>Курс SQL</w:t></w:p><w:p><w:t>9 900 ₽</w:t></w:p>"
                                        "</w:document>")
    assert "Курс SQL" in document_text("price.docx", buf.getvalue())
    assert document_text("a.txt", "привет".encode()) == "привет"
    assert document_text("broken.pdf", b"not a pdf") == ""
    assert document_text("image.png", b"\x89PNG") == ""


def test_bot_token_format():
    assert BOT_TOKEN_RE.fullmatch("1234567890:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw0")
    assert not BOT_TOKEN_RE.fullmatch("off")
    assert not BOT_TOKEN_RE.fullmatch("123:short")


def test_old_database_gets_new_columns(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE schools (id INTEGER PRIMARY KEY, name TEXT NOT NULL, owner_tg_id INTEGER NOT NULL,
            mcp_token_enc TEXT NOT NULL, config_json TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE students (id INTEGER PRIMARY KEY, school_id INTEGER NOT NULL, tg_id INTEGER NOT NULL,
            name TEXT, email TEXT, phone TEXT, created_at TEXT NOT NULL, UNIQUE (school_id, tg_id));
        INSERT INTO schools VALUES (1, 'Старая', 7, '', '{}', '2026-12-01T00:00:00+00:00');
    """)
    conn.commit()
    conn.close()
    store = Store(path)
    assert store.school(1)["bot_username"] == ""
    store.set_school_bot(1, "enc", "speakcode_bot")
    assert store.school_by_bot("speakcode_bot")["id"] == 1
    student = store.ensure_student(1, 42, "Аня")
    assert student["bot_id"] == 0
    store.set_student_bot(student["id"], 777)
    assert store.student(student["id"])["bot_id"] == 777


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text))


async def test_reminders_go_to_the_bot_student_uses(env):
    from dealpilot.bot import TelegramNotifier

    main, school_bot = FakeBot(), FakeBot()
    notifier = TelegramNotifier(main, env.store)
    notifier.bots[777] = school_bot
    a = env.store.ensure_student(env.school_id, 1, "через общий бот")
    b = env.store.ensure_student(env.school_id, 2, "через бот школы")
    env.store.set_student_bot(b["id"], 777)
    await notifier.to_student(a["id"], "напоминание")
    await notifier.to_student(b["id"], "напоминание")
    assert main.sent == [(1, "напоминание")] and school_bot.sent == [(2, "напоминание")]


def test_courses_without_price_are_dropped_not_fatal():
    from dealpilot.onboarding import drop_unpriced

    data = {"courses": [
        {"title": "Резьба по воску", "module_price": 45000, "modules": [{"title": "Модуль 1"}]},
        {"title": "Бесплатный вебинар", "module_price": 0, "modules": [{"title": "Вебинар"}]},
        {"title": "Цена по запросу", "modules": [{"title": "Модуль 1"}]},
    ]}
    assert drop_unpriced(data) == ["Бесплатный вебинар", "Цена по запросу"]
    assert [c["title"] for c in data["courses"]] == ["Резьба по воску"]
