# DealPilot

ИИ-агент, который продаёт курс в чате и собирает оплату по модулям через MCP ЮKassa.
Хакатон «Агентизация платежей с MCP ЮKassa», трек 2 «Интегратор».

> Полная документация будет в конце хакатона.

## Проверка MCP ЮKassa

```bash
brew install uv                      # один раз
cp .env.example .env                 # заполнить YOOKASSA_MCP_TOKEN
uv run scripts/mcp_smoke.py tools    # список инструментов
```

Остальные команды: `uv run scripts/mcp_smoke.py --help`.
