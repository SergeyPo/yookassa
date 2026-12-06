"""Хранилище SQLite.

Все суммы — в копейках, время — ISO 8601 в UTC. Переходы статусов, от которых
зависят деньги (подтверждения, списания), делаются атомарно через
«сравнить и установить», поэтому повторное нажатие кнопки или повторный
тик планировщика не создают второе списание.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS schools (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    owner_tg_id INTEGER NOT NULL,
    mcp_token_enc TEXT NOT NULL,
    config_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    tg_id INTEGER PRIMARY KEY,
    name TEXT,
    mode TEXT NOT NULL DEFAULT 'student',
    school_id INTEGER,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS students (
    id INTEGER PRIMARY KEY,
    school_id INTEGER NOT NULL,
    tg_id INTEGER NOT NULL,
    name TEXT,
    email TEXT,
    phone TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (school_id, tg_id)
);
CREATE TABLE IF NOT EXISTS enrollments (
    id INTEGER PRIMARY KEY,
    school_id INTEGER NOT NULL,
    student_id INTEGER NOT NULL,
    course_id TEXT NOT NULL,
    plan TEXT NOT NULL CHECK (plan IN ('full', 'modules')),
    status TEXT NOT NULL,
    autopay_consent_at TEXT,
    payment_method_id TEXT,
    opened_modules INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS installments (
    id INTEGER PRIMARY KEY,
    enrollment_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    amount INTEGER NOT NULL CHECK (amount > 0),
    module_from INTEGER NOT NULL,
    module_to INTEGER NOT NULL,
    due_at TEXT NOT NULL,
    status TEXT NOT NULL,
    deferred_until TEXT,
    reminded_at TEXT,
    paid_at TEXT,
    action_url TEXT,
    UNIQUE (enrollment_id, seq)
);
CREATE TABLE IF NOT EXISTS payments (
    id TEXT PRIMARY KEY,
    school_id INTEGER NOT NULL,
    enrollment_id INTEGER,
    installment_id INTEGER,
    kind TEXT NOT NULL,
    amount INTEGER NOT NULL,
    status TEXT NOT NULL,
    confirmation_url TEXT,
    payment_method_id TEXT,
    refunded INTEGER NOT NULL DEFAULT 0,
    processed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS refunds (
    id TEXT PRIMARY KEY,
    payment_id TEXT NOT NULL,
    amount INTEGER NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY,
    school_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    summary TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    decided_at TEXT,
    result_json TEXT
);
CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    school_id INTEGER,
    student_id INTEGER,
    actor TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    data_json TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    school_id INTEGER NOT NULL,
    tg_id INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS choices (
    id INTEGER PRIMARY KEY,
    tg_id INTEGER NOT NULL,
    school_id INTEGER NOT NULL,
    label TEXT NOT NULL,
    action TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_payments_status ON payments (status);
CREATE INDEX IF NOT EXISTS ix_installments_status ON installments (status);
CREATE INDEX IF NOT EXISTS ix_journal_school ON journal (school_id, id);
CREATE INDEX IF NOT EXISTS ix_messages_chat ON messages (school_id, tg_id, id);
"""

UTC = UTC


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def parse(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


Row = dict[str, Any]


class Store:
    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Новые колонки для уже созданных баз (без потери данных)."""
        wanted = {
            "schools": {"bot_token_enc": "TEXT NOT NULL DEFAULT ''", "bot_username": "TEXT NOT NULL DEFAULT ''"},
            "students": {"bot_id": "INTEGER NOT NULL DEFAULT 0"},
        }
        for table, cols in wanted.items():
            have = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for name, ddl in cols.items():
                if name not in have:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    # --- служебное -------------------------------------------------------

    def _one(self, sql: str, params: Iterable[Any] = ()) -> Row | None:
        row = self.conn.execute(sql, tuple(params)).fetchone()
        return dict(row) if row else None

    def _all(self, sql: str, params: Iterable[Any] = ()) -> list[Row]:
        return [dict(r) for r in self.conn.execute(sql, tuple(params)).fetchall()]

    def _exec(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, tuple(params))

    # --- настройки и часы -----------------------------------------------

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self._one("SELECT value FROM settings WHERE key = ?", (key,))
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self._exec(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def settings_with_prefix(self, prefix: str) -> list[str]:
        rows = self._all("SELECT value FROM settings WHERE key LIKE ? AND value != ''", (prefix + "%",))
        return [r["value"] for r in rows]

    def now(self) -> datetime:
        """Текущее время с учётом сдвига для демо («перемотка»)."""
        offset = int(self.get_setting("clock_offset_seconds", "0") or 0)
        return datetime.now(UTC) + timedelta(seconds=offset)

    def shift_clock(self, delta: timedelta) -> datetime:
        offset = int(self.get_setting("clock_offset_seconds", "0") or 0)
        self.set_setting("clock_offset_seconds", str(offset + int(delta.total_seconds())))
        return self.now()

    # --- школы и пользователи -------------------------------------------

    def create_school(self, name: str, owner_tg_id: int, token_enc: str, config_json: str) -> int:
        cur = self._exec(
            "INSERT INTO schools (name, owner_tg_id, mcp_token_enc, config_json, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (name, owner_tg_id, token_enc, config_json, iso(self.now())),
        )
        return int(cur.lastrowid)

    def update_school_config(self, school_id: int, name: str, config_json: str) -> None:
        self._exec(
            "UPDATE schools SET name = ?, config_json = ? WHERE id = ?", (name, config_json, school_id)
        )

    def set_school_owner(self, school_id: int, owner_tg_id: int) -> bool:
        """Передать демо-школу владельцу. Срабатывает только для школы без владельца (owner_tg_id = 0)."""
        cur = self._exec(
            "UPDATE schools SET owner_tg_id = ? WHERE id = ? AND owner_tg_id = 0", (owner_tg_id, school_id)
        )
        return cur.rowcount == 1

    def set_school_token(self, school_id: int, token_enc: str) -> None:
        self._exec("UPDATE schools SET mcp_token_enc = ? WHERE id = ?", (token_enc, school_id))

    def set_school_bot(self, school_id: int, token_enc: str, username: str) -> None:
        self._exec("UPDATE schools SET bot_token_enc = ?, bot_username = ? WHERE id = ?",
                   (token_enc, username, school_id))

    def school_by_bot(self, username: str) -> Row | None:
        return self._one("SELECT * FROM schools WHERE bot_username = ? AND bot_username != ''", (username,))

    def set_student_bot(self, student_id: int, bot_id: int) -> None:
        """Через какого бота студент пишет — туда же уходят напоминания и ссылки на оплату."""
        self._exec("UPDATE students SET bot_id = ? WHERE id = ? AND bot_id != ?", (bot_id, student_id, bot_id))

    def school(self, school_id: int) -> Row | None:
        return self._one("SELECT * FROM schools WHERE id = ?", (school_id,))

    def schools(self) -> list[Row]:
        return self._all("SELECT * FROM schools ORDER BY id")

    def schools_of_owner(self, tg_id: int) -> list[Row]:
        return self._all("SELECT * FROM schools WHERE owner_tg_id = ? ORDER BY id", (tg_id,))

    def user(self, tg_id: int) -> Row | None:
        return self._one("SELECT * FROM users WHERE tg_id = ?", (tg_id,))

    def set_user(self, tg_id: int, name: str | None, mode: str, school_id: int | None) -> None:
        self._exec(
            "INSERT INTO users (tg_id, name, mode, school_id, updated_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(tg_id) DO UPDATE SET name = excluded.name, mode = excluded.mode, "
            "school_id = excluded.school_id, updated_at = excluded.updated_at",
            (tg_id, name, mode, school_id, iso(self.now())),
        )

    # --- студенты -------------------------------------------------------

    def student(self, student_id: int) -> Row | None:
        return self._one("SELECT * FROM students WHERE id = ?", (student_id,))

    def student_by_tg(self, school_id: int, tg_id: int) -> Row | None:
        return self._one(
            "SELECT * FROM students WHERE school_id = ? AND tg_id = ?", (school_id, tg_id)
        )

    def ensure_student(self, school_id: int, tg_id: int, name: str | None) -> Row:
        self._exec(
            "INSERT INTO students (school_id, tg_id, name, created_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(school_id, tg_id) DO NOTHING",
            (school_id, tg_id, name, iso(self.now())),
        )
        row = self.student_by_tg(school_id, tg_id)
        assert row is not None
        return row

    def set_student_contact(self, student_id: int, email: str | None, phone: str | None) -> None:
        self._exec(
            "UPDATE students SET email = COALESCE(?, email), phone = COALESCE(?, phone) WHERE id = ?",
            (email, phone, student_id),
        )

    def students_of_school(self, school_id: int) -> list[Row]:
        return self._all("SELECT * FROM students WHERE school_id = ? ORDER BY id", (school_id,))

    # --- записи на курс и график ----------------------------------------

    def create_enrollment(
        self,
        school_id: int,
        student_id: int,
        course_id: str,
        plan: str,
        consent: bool,
        installments: list[tuple[int, int, int, datetime]],
    ) -> int:
        """installments: (сумма, модуль с, модуль по, срок)."""
        now = iso(self.now())
        self._exec("BEGIN")
        try:
            cur = self._exec(
                "INSERT INTO enrollments (school_id, student_id, course_id, plan, status, "
                "autopay_consent_at, created_at) VALUES (?, ?, ?, ?, 'draft', ?, ?)",
                (school_id, student_id, course_id, plan, now if consent else None, now),
            )
            enrollment_id = int(cur.lastrowid)
            for seq, (amount, m_from, m_to, due) in enumerate(installments, start=1):
                self._exec(
                    "INSERT INTO installments (enrollment_id, seq, amount, module_from, module_to, "
                    "due_at, status) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (enrollment_id, seq, amount, m_from, m_to, iso(due), "due" if seq == 1 else "planned"),
                )
            self._exec("COMMIT")
        except Exception:
            self._exec("ROLLBACK")
            raise
        return enrollment_id

    def enrollment(self, enrollment_id: int) -> Row | None:
        return self._one("SELECT * FROM enrollments WHERE id = ?", (enrollment_id,))

    def enrollments_of_student(self, student_id: int) -> list[Row]:
        return self._all(
            "SELECT * FROM enrollments WHERE student_id = ? ORDER BY id DESC", (student_id,)
        )

    def enrollments_of_school(self, school_id: int) -> list[Row]:
        return self._all("SELECT * FROM enrollments WHERE school_id = ? ORDER BY id", (school_id,))

    def update_enrollment(self, enrollment_id: int, **fields: Any) -> None:
        self._update("enrollments", enrollment_id, fields)

    def cancel_draft_enrollments(self, student_id: int) -> None:
        drafts = self._all(
            "SELECT id FROM enrollments WHERE student_id = ? AND status = 'draft'", (student_id,)
        )
        for row in drafts:
            self._exec("UPDATE enrollments SET status = 'cancelled' WHERE id = ?", (row["id"],))
            self._exec(
                "UPDATE installments SET status = 'cancelled' WHERE enrollment_id = ? "
                "AND status IN ('due', 'planned')",
                (row["id"],),
            )

    def installments(self, enrollment_id: int) -> list[Row]:
        return self._all(
            "SELECT * FROM installments WHERE enrollment_id = ? ORDER BY seq", (enrollment_id,)
        )

    def installment(self, installment_id: int) -> Row | None:
        return self._one("SELECT * FROM installments WHERE id = ?", (installment_id,))

    def installments_by_status(self, statuses: Iterable[str]) -> list[Row]:
        statuses = list(statuses)
        marks = ",".join("?" * len(statuses))
        return self._all(
            "SELECT i.*, e.school_id, e.student_id, e.course_id, e.plan, e.payment_method_id, "
            "e.autopay_consent_at, e.status AS enrollment_status "
            "FROM installments i JOIN enrollments e ON e.id = i.enrollment_id "
            f"WHERE i.status IN ({marks}) ORDER BY i.due_at",
            statuses,
        )

    def update_installment(self, installment_id: int, **fields: Any) -> None:
        self._update("installments", installment_id, fields)

    def transition_installment(self, installment_id: int, from_statuses: Iterable[str], to: str) -> bool:
        """Атомарно меняет статус, только если текущий входит в from_statuses."""
        from_statuses = list(from_statuses)
        marks = ",".join("?" * len(from_statuses))
        cur = self._exec(
            f"UPDATE installments SET status = ? WHERE id = ? AND status IN ({marks})",
            [to, installment_id, *from_statuses],
        )
        return cur.rowcount == 1

    # --- платежи и возвраты ---------------------------------------------

    def save_payment(
        self,
        payment_id: str,
        school_id: int,
        kind: str,
        amount: int,
        status: str,
        enrollment_id: int | None = None,
        installment_id: int | None = None,
        confirmation_url: str | None = None,
        payment_method_id: str | None = None,
    ) -> None:
        now = iso(self.now())
        self._exec(
            "INSERT INTO payments (id, school_id, enrollment_id, installment_id, kind, amount, status, "
            "confirmation_url, payment_method_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET status = excluded.status, "
            "confirmation_url = COALESCE(excluded.confirmation_url, payments.confirmation_url), "
            "payment_method_id = COALESCE(excluded.payment_method_id, payments.payment_method_id), "
            "updated_at = excluded.updated_at",
            (
                payment_id, school_id, enrollment_id, installment_id, kind, amount, status,
                confirmation_url, payment_method_id, now, now,
            ),
        )

    def payment(self, payment_id: str) -> Row | None:
        return self._one("SELECT * FROM payments WHERE id = ?", (payment_id,))

    def payments_of_enrollment(self, enrollment_id: int) -> list[Row]:
        return self._all(
            "SELECT * FROM payments WHERE enrollment_id = ? ORDER BY created_at", (enrollment_id,)
        )

    def payments_of_student(self, student_id: int) -> list[Row]:
        return self._all(
            "SELECT p.* FROM payments p JOIN enrollments e ON e.id = p.enrollment_id "
            "WHERE e.student_id = ? ORDER BY p.created_at",
            (student_id,),
        )

    def open_payment_for_installment(self, installment_id: int) -> Row | None:
        return self._one(
            "SELECT * FROM payments WHERE installment_id = ? AND status IN ('pending', 'waiting_for_capture') "
            "ORDER BY created_at DESC LIMIT 1",
            (installment_id,),
        )

    def unprocessed_payments(self) -> list[Row]:
        """Платежи, по которым ещё не довели до конца бизнес-логику."""
        return self._all(
            "SELECT * FROM payments WHERE processed = 0 AND installment_id IS NOT NULL ORDER BY created_at"
        )

    def mark_payment_processed(self, payment_id: str) -> bool:
        cur = self._exec(
            "UPDATE payments SET processed = 1 WHERE id = ? AND processed = 0", (payment_id,)
        )
        return cur.rowcount == 1

    def update_payment_status(self, payment_id: str, status: str, payment_method_id: str | None) -> None:
        self._exec(
            "UPDATE payments SET status = ?, payment_method_id = COALESCE(?, payment_method_id), "
            "updated_at = ? WHERE id = ?",
            (status, payment_method_id, iso(self.now()), payment_id),
        )

    def add_refund(self, refund_id: str, payment_id: str, amount: int, status: str) -> None:
        self._exec(
            "INSERT INTO refunds (id, payment_id, amount, status, created_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET status = excluded.status",
            (refund_id, payment_id, amount, status, iso(self.now())),
        )
        self._exec(
            "UPDATE payments SET refunded = (SELECT COALESCE(SUM(amount), 0) FROM refunds "
            "WHERE payment_id = ? AND status != 'canceled') WHERE id = ?",
            (payment_id, payment_id),
        )

    def refunds_of_payment(self, payment_id: str) -> list[Row]:
        return self._all("SELECT * FROM refunds WHERE payment_id = ? ORDER BY created_at", (payment_id,))

    # --- подтверждения владельца -----------------------------------------

    def create_approval(
        self, school_id: int, kind: str, payload: dict[str, Any], summary: str, ttl: timedelta
    ) -> int:
        now = self.now()
        cur = self._exec(
            "INSERT INTO approvals (school_id, kind, payload_json, summary, status, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, 'pending', ?, ?)",
            (school_id, kind, json.dumps(payload, ensure_ascii=False), summary, iso(now), iso(now + ttl)),
        )
        return int(cur.lastrowid)

    def approval(self, approval_id: int) -> Row | None:
        row = self._one("SELECT * FROM approvals WHERE id = ?", (approval_id,))
        if row:
            row["payload"] = json.loads(row["payload_json"])
        return row

    def pending_approvals(self, school_id: int | None = None) -> list[Row]:
        if school_id is None:
            return self._all("SELECT * FROM approvals WHERE status = 'pending' ORDER BY id")
        return self._all(
            "SELECT * FROM approvals WHERE status = 'pending' AND school_id = ? ORDER BY id", (school_id,)
        )

    def decide_approval(self, approval_id: int, to: str) -> bool:
        """pending → approved/rejected/expired ровно один раз."""
        cur = self._exec(
            "UPDATE approvals SET status = ?, decided_at = ? WHERE id = ? AND status = 'pending'",
            (to, iso(self.now()), approval_id),
        )
        return cur.rowcount == 1

    def finish_approval(self, approval_id: int, status: str, result: dict[str, Any]) -> None:
        self._exec(
            "UPDATE approvals SET status = ?, result_json = ? WHERE id = ?",
            (status, json.dumps(result, ensure_ascii=False), approval_id),
        )

    # --- журнал и переписка ---------------------------------------------

    def log(
        self,
        actor: str,
        kind: str,
        text: str,
        school_id: int | None = None,
        student_id: int | None = None,
        data: Any = None,
    ) -> None:
        self._exec(
            "INSERT INTO journal (ts, school_id, student_id, actor, kind, text, data_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                iso(self.now()), school_id, student_id, actor, kind, text,
                json.dumps(data, ensure_ascii=False, default=str) if data is not None else None,
            ),
        )

    def journal(self, school_id: int, limit: int = 30, student_id: int | None = None, after_id: int = 0) -> list[Row]:
        if student_id is None:
            return self._all(
                "SELECT * FROM journal WHERE school_id = ? AND id > ? ORDER BY id DESC LIMIT ?",
                (school_id, after_id, limit),
            )
        return self._all(
            "SELECT * FROM journal WHERE school_id = ? AND student_id = ? AND id > ? ORDER BY id DESC LIMIT ?",
            (school_id, student_id, after_id, limit),
        )

    def add_message(self, school_id: int, tg_id: int, role: str, content: str) -> None:
        self._exec(
            "INSERT INTO messages (school_id, tg_id, role, content, ts) VALUES (?, ?, ?, ?, ?)",
            (school_id, tg_id, role, content, iso(self.now())),
        )

    def recent_messages(self, school_id: int, tg_id: int, limit: int = 16) -> list[Row]:
        rows = self._all(
            "SELECT role, content FROM messages WHERE school_id = ? AND tg_id = ? ORDER BY id DESC LIMIT ?",
            (school_id, tg_id, limit),
        )
        return list(reversed(rows))

    def clear_messages(self, school_id: int, tg_id: int) -> None:
        self._exec("DELETE FROM messages WHERE school_id = ? AND tg_id = ?", (school_id, tg_id))

    # --- варианты для кнопок -------------------------------------------
    # В callback_data кнопки Telegram помещается только 64 байта, поэтому сами
    # варианты лежат здесь, а в кнопке — номер записи.

    def add_choice(self, tg_id: int, school_id: int, label: str, action: str, payload: dict[str, Any]) -> int:
        cur = self._exec(
            "INSERT INTO choices (tg_id, school_id, label, action, payload, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (tg_id, school_id, label, action, json.dumps(payload, ensure_ascii=False), iso(self.now())),
        )
        return int(cur.lastrowid)

    def choice(self, choice_id: int) -> Row | None:
        row = self._one("SELECT * FROM choices WHERE id = ?", (choice_id,))
        if row:
            row["payload"] = json.loads(row["payload"])
        return row

    # --- общее обновление -----------------------------------------------

    _UPDATABLE = {
        "enrollments": {"status", "autopay_consent_at", "payment_method_id", "opened_modules", "started_at"},
        "installments": {"status", "due_at", "deferred_until", "reminded_at", "paid_at", "action_url"},
    }

    def _update(self, table: str, row_id: int, fields: dict[str, Any]) -> None:
        if not fields:
            return
        allowed = self._UPDATABLE[table]
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"Нельзя обновить поля {unknown} в {table}")
        values = [iso(v) if isinstance(v, datetime) else v for v in fields.values()]
        assignments = ", ".join(f"{k} = ?" for k in fields)
        self._exec(f"UPDATE {table} SET {assignments} WHERE id = ?", [*values, row_id])
