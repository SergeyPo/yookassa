"""Настройки из переменных окружения (.env)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from cryptography.fernet import Fernet
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Settings:
    mcp_url: str
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    llm_reasoning_effort: str | None
    llm_model_smart: str | None
    telegram_token: str
    secret_key: bytes
    db_path: Path
    demo_mode: bool
    owner_tg_id: int | None
    demo_school_file: Path
    bootstrap_mcp_token: str | None
    tick_seconds: int
    journal_port: int
    public_host: str | None


def _require(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise SystemExit(f"Не задана переменная окружения {name} (см. .env.example)")
    return value


def _secret_key(data_dir: Path) -> bytes:
    """Ключ шифрования MCP-токенов школ: из SECRET_KEY или из data/secret.key."""
    env_key = os.getenv("SECRET_KEY", "").strip()
    if env_key:
        return env_key.encode()
    path = data_dir / "secret.key"
    if path.exists():
        return path.read_bytes().strip()
    data_dir.mkdir(parents=True, exist_ok=True)
    key = Fernet.generate_key()
    path.write_bytes(key)
    path.chmod(0o600)
    return key


def load_settings() -> Settings:
    load_dotenv(ROOT / ".env")
    data_dir = ROOT / "data"
    owner = os.getenv("OWNER_TG_ID", "").strip()
    return Settings(
        mcp_url=os.getenv("YOOKASSA_MCP_URL", "").strip() or "https://mcp.yookassa.ru/hackathon",
        llm_base_url=_require("LLM_BASE_URL"),
        llm_api_key=_require("LLM_API_KEY"),
        llm_model=_require("LLM_MODEL"),
        llm_reasoning_effort=os.getenv("LLM_REASONING_EFFORT", "low").strip() or None,
        llm_model_smart=os.getenv("LLM_MODEL_SMART", "").strip() or None,
        telegram_token=_require("TELEGRAM_BOT_TOKEN"),
        secret_key=_secret_key(data_dir),
        db_path=Path(os.getenv("DB_PATH", "").strip() or data_dir / "dealpilot.db"),
        demo_mode=os.getenv("DEMO_MODE", "1").strip() not in ("0", "false", "no", ""),
        owner_tg_id=int(owner) if owner else None,
        demo_school_file=ROOT / "schools" / "demo.json",
        bootstrap_mcp_token=os.getenv("YOOKASSA_MCP_TOKEN", "").strip() or None,
        tick_seconds=int(os.getenv("TICK_SECONDS", "15")),
        journal_port=int(os.getenv("JOURNAL_PORT", "8090")),
        public_host=os.getenv("PUBLIC_HOST", "").strip() or None,
    )


class TokenBox:
    """Шифрует MCP-токены школ перед записью в базу."""

    def __init__(self, key: bytes) -> None:
        self._fernet = Fernet(key)

    def seal(self, token: str) -> str:
        return self._fernet.encrypt(token.encode()).decode()

    def open(self, sealed: str) -> str:
        return self._fernet.decrypt(sealed.encode()).decode()
