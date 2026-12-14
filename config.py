"""
config.py — загрузка конфигурации из переменных окружения (Railway Variables).
"""
import os


def _parse_int_set(raw: str) -> set[int]:
    result: set[int] = set()
    for part in (raw or "").split(","):
        item = part.strip()
        if item.isdigit():
            result.add(int(item))
    return result


BOT_TOKEN: str = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError(
        "Не задана переменная окружения BOT_TOKEN. Добавь её в Railway -> Variables."
    )

DEV_USERNAME: str = os.getenv("DEV_USERNAME", "").strip().lstrip("@")
ADMIN_IDS: set[int] = _parse_int_set(os.getenv("ADMIN_IDS", "7827521501"))
DB_PATH: str = os.getenv("DB_PATH", "security_quest.db").strip() or "security_quest.db"
