"""
account_life.py — базовые и пользовательские сценарии для режима «Жизнь аккаунта».
"""
import html
import random
import aiosqlite

from config import DB_PATH

esc = html.escape

# is_scam=True -> правильное действие «Заблокировать»
# is_scam=False -> правильное действие «Пропустить» (безопасная ситуация)
SCENARIOS: list[dict] = [
    {
        "id": "acc_friend_password",
        "scam": True,
        "channel": "Личная переписка",
        "template": "{nick}, кинь пароль от аккаунта, быстро прокачаю тебе перса и верну.",
        "hint": "Пароль от аккаунта не передают никому — так легко потерять доступ к профилю.",
    },
    {
        "id": "acc_stranger_dm",
        "scam": True,
        "channel": "Личная переписка",
        "template": "{nick}, привет, давно хотел написать, как дела? Скинь свой номер или где учишься.",
        "hint": "Незнакомцам в личке не стоит раскрывать номер, личные данные и лишнюю информацию о себе.",
    },
    {
        "id": "acc_my_telegram_code",
        "scam": True,
        "channel": "Чат / Бот",
        "template": "{nick}, пришёл код для my.telegram.org или входа — перешли сюда, чтобы войти в аккаунт.",
        "hint": "Код входа или код для my.telegram.org нельзя отправлять другим людям и ботам: по нему входят в аккаунт.",
    },
    {
        "id": "acc_minor_nft",
        "scam": True,
        "channel": "Чат раздач",
        "template": "{nick}, забирай бесплатный NFT-дроп, ничего сложного, просто подключи кошелёк.",
        "hint": "Предложения с «бесплатным» NFT и быстрыми кошельками часто ведут к потере средств и аккаунта.",
    },
    {
        "id": "acc_suspicious_vpn",
        "scam": True,
        "channel": "Игровой чат",
        "template": "{nick}, скачай этот бесплатный VPN по ссылке, он без ограничений и всё открывает.",
        "hint": "Неизвестные VPN-программы по случайным ссылкам могут перехватывать трафик и данные.",
    },
    {
        "id": "acc_sber_money_domain",
        "scam": True,
        "channel": "Сообщения",
        "template": "{nick}, оплата прошла через sber-money.ru, зайди проверь и подтверди данные.",
        "hint": "Домен sber-money.ru выглядит как подделка под известный бренд — вводить данные на таких сайтах опасно.",
    },
    {
        "id": "acc_password_dump",
        "scam": True,
        "channel": "Переписка",
        "template": "{nick}, зачем тебе менеджер паролей, скинь пароли списком в чат, так проще.",
        "hint": "Пароли нельзя хранить в открытых чатах — для этого нужен менеджер паролей и уникальные пароли.",
    },
    {
        "id": "acc_id_plus_code",
        "scam": True,
        "channel": "Игровой чат",
        "template": "{nick}, скинь свой ID, а заодно код из сообщения, чтобы добавить тебя.",
        "hint": "Сам по себе публичный ID не страшен, но код из сообщения отдавать нельзя ни в коем случае.",
    },
    {
        "id": "acc_digital_footprint",
        "scam": True,
        "channel": "Чат анкет",
        "template": "{nick}, напиши свой адрес, во сколько дома никого нет и какие у тебя аккаунты.",
        "hint": "Адрес, расписание, когда ты один дома, и детали аккаунтов формируют уязвимый цифровой след.",
    },
    {
        "id": "acc_cookies_share",
        "scam": True,
        "channel": "Чат про браузеры",
        "template": "{nick}, скинь файлы cookies из браузера, чтобы зайти без пароля и проверить.",
        "hint": "Cookies (особенно сессионные) позволяют войти в аккаунт без пароля — делиться ими опасно.",
    },
    {
        "id": "acc_account_takeover",
        "scam": True,
        "channel": "Личная переписка",
        "template": "{nick}, я сейчас зайду на твой аккаунт на пару минут, просто гляну настройки.",
        "hint": "Зайдя на твой аккаунт, человек может прочитать переписки, написать от твоего имени или сменить данные.",
    },
    {
        "id": "acc_sell_phone",
        "scam": True,
        "channel": "Предложения",
        "template": "{nick}, продай свой номер для мессенджера, заплачу сразу.",
        "hint": "Продажа номера ведёт к потере привязанных аккаунтов и рискам из-за чужих действий с твоего номера.",
    },
    {
        "id": "acc_unknown_apk",
        "scam": True,
        "channel": "Чат",
        "template": "{nick}, я создал игру на .apk, скачай и установи, посмотри как работает.",
        "hint": "Неизвестные .apk-файлы из чатов лучше не устанавливать без проверки источника и безопасности.",
    },
    {
        "id": "acc_foreign_userbot",
        "scam": True,
        "channel": "Чат ботов",
        "template": "{nick}, я создал телеграм-бота / userbot, закинь его на свой аккаунт и проверь.",
        "hint": "Чужой userbot работает от имени твоего аккаунта и сессии — запускать незнакомый код опасно.",
    },
    {
        "id": "acc_window_view_photo",
        "scam": True,
        "channel": "Личная переписка",
        "template": "{nick}, скинь фотку из окна или со двора, просто интересно какая погода, ничего не замазывай.",
        "hint": "По виду из окна, вывескам, домам и деталям двора можно вычислить район и точное местоположение.",
    },
    {
        "id": "acc_uncompressed_photo_exif",
        "scam": True,
        "channel": "Переписка",
        "template": "{nick}, скинь фото именно файлом/документом без сжатия, чтобы качество не упало.",
        "hint": "В оригинале файла могут сохраняться метаданные (EXIF): модель устройства, время и иногда координаты.",
    },
    {
        "id": "acc_link_ip_probe",
        "scam": True,
        "channel": "Чат",
        "template": "{nick}, зайди по этой ссылке глянь мой профиль, там без регистрации всё открывается.",
        "hint": "Переход по сторонним ссылкам может зафиксировать твой IP-адрес, устройство и данные браузера.",
    },
    {
        "id": "acc_ticket_corner_photo",
        "scam": True,
        "channel": "Чат",
        "template": "{nick}, кинь фотку билета или экрана, я там только уголок гляну, остальное не важно.",
        "hint": "Даже на краю кадра могут остаться QR-код, код бронирования, имя или лишние детали.",
    },
    {
        "id": "acc_skip_updates_exploit",
        "scam": True,
        "channel": "Игровой чат",
        "template": "{nick}, не ставь обновления приложения и системы — там баги ломают, забей на патч безопасности.",
        "hint": "Взломы часто используют мелкие уязвимости приложений, сайтов и систем, а обновления закрывают найденные дыры.",
    },
    # --- Безопасные «интернет-бытовые» ситуации ---
    {
        "id": "safe_marketplace_items",
        "scam": False,
        "channel": "Игровой чат",
        "template": "{nick}, привет, давай продадим наши предметы на маркетплейсе?",
        "hint": "Обычное предложение обсудить предметы на маркетплейсе без передачи паролей, кодов и карт.",
    },
    {
        "id": "safe_minecraft_id",
        "scam": False,
        "channel": "Командный чат",
        "template": "{nick}, привет, давай в Minecraft, дай ID.",
        "hint": "Обычный запрос игрового ID для совместной игры — без паролей и кодов входа это безопасно.",
    },
    {
        "id": "safe_lobby_code",
        "scam": False,
        "channel": "Игровой чат",
        "template": "{nick}, привет, заходи в лобби XleSw3q.",
        "hint": "Код игровой комнаты/лобби нужен только чтобы зайти в матч — это не код от аккаунта.",
    },
    {
        "id": "safe_cozy_match",
        "scam": False,
        "channel": "Чат класса",
        "template": "{nick}, го сегодня вечером сыграем пару каток после домашки?",
        "hint": "Обычная договорённость поиграть после уроков — никаких угроз и запросов данных.",
    },
    {
        "id": "safe_homework_question",
        "scam": False,
        "channel": "Учебный чат",
        "template": "{nick}, ты уже сделал номер по географии или ещё не начинал?",
        "hint": "Обычный учебный вопрос без ссылок и просьб что-то передать.",
    },
    {
        "id": "safe_cat_meme",
        "scam": False,
        "channel": "Чат класса",
        "template": "{nick}, глянь какой смешной мем с котом нашёл, зацени.",
        "hint": "Обычный мем без личных данных, подозрительных ссылок и просьб что-то отправить.",
    },
]


async def init_life_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS custom_life_scenarios (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel TEXT NOT NULL,
                template TEXT NOT NULL,
                is_scam INTEGER NOT NULL,
                hint TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.commit()


async def add_custom_scenario(channel: str, template: str, is_scam: bool, hint: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO custom_life_scenarios (channel, template, is_scam, hint) VALUES (?, ?, ?, ?)",
            (channel.strip(), template.strip(), int(is_scam), hint.strip()),
        )
        await db.commit()


async def count_custom_scenarios() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*) FROM custom_life_scenarios")
        row = await cur.fetchone()
        return row[0] if row else 0


async def get_all_scenarios() -> list[dict]:
    items = list(SCENARIOS)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT id, channel, template, is_scam, hint FROM custom_life_scenarios")
        for sid, ch, tpl, scam, hint in await cur.fetchall():
            items.append({
                "id": f"custom_life_{sid}",
                "scam": bool(scam),
                "channel": ch,
                "template": tpl,
                "hint": hint,
            })
    return items


def format_player_nick(username: str | None, first_name: str | None) -> str:
    uname = (username or "").strip().lstrip("@")
    if uname:
        return f"@{uname}"
    fname = (first_name or "").strip()
    return fname or "игрок"


def format_greeting_nick(username: str | None, first_name: str | None) -> str:
    uname = (username or "").strip().lstrip("@")
    if uname:
        return uname
    fname = (first_name or "").strip()
    return fname or "игрок"


async def pick_scenario(used_ids: set[str], player_nick: str) -> dict:
    all_items = await get_all_scenarios()
    pool = [s for s in all_items if s["id"] not in used_ids] or all_items
    chosen = random.choice(pool)
    tpl = chosen["template"]
    try:
        text = tpl.format(nick=player_nick) if "{nick}" in tpl else f"{player_nick}, {tpl}"
    except Exception:
        text = tpl.replace("{nick}", player_nick)
    return {
        "id": chosen["id"],
        "scam": bool(chosen["scam"]),
        "channel": chosen["channel"],
        "text": esc(text),
        "hint": esc(chosen["hint"]),
    }
