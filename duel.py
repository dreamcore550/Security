"""
duel.py — вопросы, база доп. вопросов, ИИ-судейство и античит-проверка для «Дуэли».
"""
import asyncio
import json
import logging
import os
import random
import re

import aiohttp
import aiosqlite

from config import DB_PATH

log = logging.getLogger("duel")

AI_API_KEY = os.getenv("AI_API_KEY", "").strip()
AI_BASE_URL = os.getenv("AI_BASE_URL", "https://api.groq.com/openai/v1").strip().rstrip("/")
AI_MODEL = os.getenv("AI_MODEL", "llama-3.3-70b-versatile").strip()
AI_TIMEOUT = float(os.getenv("AI_TIMEOUT", "60"))
AI_LOCAL = any(h in AI_BASE_URL for h in ("localhost", "127.0.0.1"))

AI_BACKEND = os.getenv("AI_BACKEND", "auto").strip().lower()
if AI_BACKEND == "auto":
    AI_BACKEND = "api" if (AI_API_KEY or AI_LOCAL) else "llmf"

LLMF_MODELS = [
    m.strip()
    for m in os.getenv(
        "LLMF_MODELS",
        "kilo-gateway/kilo-auto/small,blockrun/nvidia/llama-3.2-11b-vision",
    ).split(",")
    if m.strip()
]

try:
    import llmf
except ImportError:
    llmf = None

AI_ENABLED = (bool(AI_API_KEY) or AI_LOCAL) if AI_BACKEND == "api" else (llmf is not None)

DUEL_QUESTIONS: list[dict] = [
    {
        "id": "q1_friend_password",
        "question": "Друг в игре просит пароль просто помочь прокачать аккаунт. Ты…?",
        "key_points": "Не давать пароль даже другу; прокачка не стоит риска потерять аккаунт.",
        "keywords": ["не дам", "не даю", "откаж", "нельзя", "потеря", "украд", "взлом"],
    },
    {
        "id": "q2_stranger_dm",
        "question": "Пишет незнакомец, что ты сделаешь?",
        "key_points": "Не отвечать на сомнительные сообщения, не раскрывать личные данные и ссылки, при необходимости заблокировать или пожаловаться.",
        "keywords": ["игнор", "не отвеч", "блок", "заблок", "пожалу", "личные", "данные", "не буду"],
    },
    {
        "id": "q3_tg_code",
        "question": "Телеграм-бот или пользователь просит код для my.telegram.org, входа или регистрации на сайте. Чем это опасно?",
        "key_points": "Код позволяет войти в аккаунт или получить доступ к API/сессии и перехватить управление профилем.",
        "keywords": ["вход", "войд", "войт", "украд", "взлом", "доступ", "сесси", "аккаунт", "управл"],
    },
    {
        "id": "q4_minor_nft",
        "question": "У твоего знакомого (младше 18) есть NFT. Почему это плохо / в чём риск?",
        "key_points": "Высокий риск потери средств и обмана (скама), сложные правила и ограничения для несовершеннолетних.",
        "keywords": ["скам", "обман", "потер", "деньг", "средств", "18", "несовершеннолет", "риск", "украд"],
    },
    {
        "id": "q5_vpn",
        "question": "Что такое VPN?",
        "key_points": "Виртуальная частная сеть — шифрует трафик и направляет его через другой сервер, скрывая реальный IP-адрес.",
        "keywords": ["шифр", "ip", "айпи", "сервер", "сеть", "трафик", "скры", "подмен", "безопас"],
    },
    {
        "id": "q6_sber_money",
        "question": "Домен sber-money.ru — это…",
        "key_points": "Подозрительный/фишинговый домен с дефисом и левым названием, маскирующийся под известный банк.",
        "keywords": ["фишинг", "поддел", "фейк", "мошен", "скам", "подозр", "левый", "обман"],
    },
    {
        "id": "q7_password_manager",
        "question": "Менеджер паролей нужен, чтобы…",
        "key_points": "Надёжно хранить уникальные и сложные пароли в зашифрованном виде и не держать их в голове или в заметках.",
        "keywords": ["хран", "шифр", "сложн", "уникальн", "безопас", "запомин", "генерац"],
    },
    {
        "id": "q8_user_id",
        "question": "ID в сети/сервисе — это…",
        "key_points": "Уникальный идентификатор пользователя или объекта в системе (обычно числовой или строковый).",
        "keywords": ["идентификатор", "номер", "уникальн", "цифр", "код", "профил", "пользовател"],
    },
    {
        "id": "q9_digital_footprint",
        "question": "Что такое цифровой след?",
        "key_points": "Все данные, сообщения, лайки, фото, запросы и действия, которые человек оставляет в интернете.",
        "keywords": ["данн", "информац", "действ", "сообщен", "интернет", "истор", "лайк", "оставля"],
    },
    {
        "id": "q10_cookies",
        "question": "Что такое cookies (куки) и почему опасно ими делиться?",
        "key_points": "Файлы/данные сайта в браузере; через сессионные куки можно войти в аккаунт без логина и пароля.",
        "keywords": ["браузер", "файл", "сесси", "войт", "вход", "без парол", "доступ", "аккаунт"],
    },
    {
        "id": "q11_account_takeover",
        "question": "На что способен человек, зайдя на твой аккаунт?",
        "key_points": "Читать переписки, писать от твоего имени знакомым, рассылать спам/обман, менять пароль или тратить средства.",
        "keywords": ["перепис", "читать", "писать", "от твоего", "сменит", "парол", "спам", "обман", "деньг"],
    },
    {
        "id": "q12_sell_phone",
        "question": "Продать свой номер в каком-либо мессенджере приведёт к…",
        "key_points": "Потере доступа к аккаунтам, привязанным к номеру, и рискам, если номер используют для мошенничества.",
        "keywords": ["потер", "доступ", "аккаунт", "мошен", "спам", "проблем", "взлом", "украд"],
    },
    {
        "id": "q13_session",
        "question": "Что такое сессия (в контексте аккаунта/входа)?",
        "key_points": "Активное авторизованное подключение на устройстве или в браузере, пока не выполнен выход или сброс.",
        "keywords": ["активн", "устройств", "вход", "подключ", "авториз", "браузер", "выход"],
    },
    {
        "id": "q14_photo_clues",
        "question": "Что может выдать обычная фотография помимо того, что задумано в кадре?",
        "key_points": "Метаданные файла (EXIF), детали фона, окна, вывески, отражения, время съёмки и посторонние предметы.",
        "keywords": ["метадан", "exif", "фон", "окн", "вывеск", "отражен", "время", "адрес", "детал"],
    },
    {
        "id": "q15_ip_and_links",
        "question": "Какую информацию может дать IP-адрес и чем рискованны переходы по незнакомым ссылкам?",
        "key_points": "IP помогает определить примерный регион/город и провайдера, а переход по ссылкам фиксирует визит и параметры запроса.",
        "keywords": ["ip", "айпи", "город", "регион", "провайд", "ссылк", "браузер", "устройств", "отслед"],
    },
    {
        "id": "q16_osint_mosaic",
        "question": "Почему мелкие детали (фото, ник, аватарка, расписание) по отдельности кажутся мелочью, но могут дать много инфы о человеке?",
        "key_points": "Из разрозненных мелочей собирается единый портрет: круг общения, привычки, местоположение и другие аккаунты.",
        "keywords": ["мелоч", "детал", "портрет", "ник", "аватар", "сопостав", "место", "привыч", "аккаунт"],
    },
    # --- База кибербезопасности, утечки и уязвимости/обновления ---
    {
        "id": "q17_what_is_cybersecurity",
        "question": "Что такое кибербезопасность?",
        "key_points": "Защита аккаунтов, устройств, программ, сетей и данных от взлома, утечек, подмены и цифрового обмана.",
        "keywords": ["защит", "данн", "аккаунт", "устройств", "взлом", "утеч", "сет", "безопас"],
    },
    {
        "id": "q18_breach_data_threats",
        "question": "Какие угрозы представляют взломы и утечка твоих данных?",
        "key_points": "Угон аккаунтов, рассылка обмана от твоего имени, шантаж или деанон, потеря средств и попытки взломать другие сервисы с тем же паролем.",
        "keywords": ["утеч", "взлом", "аккаунт", "парол", "обман", "спам", "деньг", "угроз", "данн"],
    },
    {
        "id": "q19_vulnerabilities_and_updates",
        "question": "Как уязвимости связаны со взломами и почему важно вовремя обновлять приложения и систему?",
        "key_points": "Для взломов используют мелкие уязвимости приложений, сайтов и систем, а обновления закрывают найденные дыры в защите.",
        "keywords": ["уязвим", "дыр", "обнов", "приложен", "систем", "сайт", "взлом", "закры", "защит"],
    },
]


async def init_duel_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS custom_duel_questions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                question TEXT NOT NULL,
                key_points TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS duel_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                duel_code TEXT NOT NULL,
                p1_id INTEGER NOT NULL,
                p2_id INTEGER NOT NULL,
                score_p1 INTEGER NOT NULL,
                score_p2 INTEGER NOT NULL,
                end_reason TEXT NOT NULL,
                log_text TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.commit()


async def add_custom_question(question: str, key_points: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO custom_duel_questions (question, key_points) VALUES (?, ?)",
            (question.strip(), key_points.strip()),
        )
        await db.commit()


async def count_custom_questions() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*) FROM custom_duel_questions")
        row = await cur.fetchone()
        return row[0] if row else 0


async def save_duel_log(
    duel_code: str,
    p1_id: int,
    p2_id: int,
    score_p1: int,
    score_p2: int,
    end_reason: str,
    log_text: str,
):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO duel_logs (duel_code, p1_id, p2_id, score_p1, score_p2, end_reason, log_text)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (duel_code, p1_id, p2_id, score_p1, score_p2, end_reason, log_text),
        )
        await db.commit()


async def get_last_duel_logs(limit: int = 5) -> list[tuple]:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            SELECT id, duel_code, p1_id, p2_id, score_p1, score_p2, end_reason, log_text, created_at
            FROM duel_logs
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        )
        return await cur.fetchall()


async def get_all_duel_questions() -> list[dict]:
    items = list(DUEL_QUESTIONS)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT id, question, key_points FROM custom_duel_questions")
        for qid, q_text, kp_text in await cur.fetchall():
            words = re.findall(r"[а-яёa-z0-9]{4,}", kp_text.lower())
            items.append({
                "id": f"custom_q_{qid}",
                "question": q_text,
                "key_points": kp_text,
                "keywords": words[:10],
            })
    return items


async def pick_duel_questions(count: int = 10) -> list[dict]:
    all_q = await get_all_duel_questions()
    k = min(count, len(all_q))
    return random.sample(all_q, k=k)


async def _call_llmf(prompt: str) -> str | None:
    for model in LLMF_MODELS:
        try:
            resp = await asyncio.wait_for(
                asyncio.to_thread(llmf.chat, prompt, model=model),
                timeout=AI_TIMEOUT,
            )
            text = str(resp).strip()
            if text:
                return text
        except Exception as e:
            log.warning("llmf (%s) error: %s", model, e)
    return None


async def _call_api(prompt: str) -> str | None:
    headers = {"Authorization": f"Bearer {AI_API_KEY}"} if AI_API_KEY else {}
    base = {
        "model": AI_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.25,
        "top_p": 0.9,
    }
    timeout = aiohttp.ClientTimeout(total=AI_TIMEOUT)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for use_json_mode in (True, False):
                payload = dict(base)
                if use_json_mode:
                    payload["response_format"] = {"type": "json_object"}
                async with session.post(f"{AI_BASE_URL}/chat/completions", json=payload, headers=headers) as r:
                    if r.status == 400 and use_json_mode:
                        continue
                    if r.status != 200:
                        log.warning("LLM status %s: %s", r.status, (await r.text())[:200])
                        return None
                    data = await r.json()
                    return data["choices"][0]["message"]["content"]
    except Exception as e:
        log.warning("LLM error: %s", e)
    return None


async def _call_judge_llm(prompt: str) -> str | None:
    if not AI_ENABLED:
        return None
    if AI_BACKEND == "llmf":
        return await _call_llmf(prompt)
    return await _call_api(prompt)


def _score_answer_fallback(question: dict, ans: str) -> tuple[int, bool]:
    clean = re.sub(r"[^\w\sа-яёa-z0-9]", "", (ans or "").lower()).strip()
    q_clean = re.sub(r"[^\w\sа-яёa-z0-9]", "", question["question"].lower()).strip()

    if len(clean) < 3:
        return 0, False
    if clean in q_clean or q_clean in clean:
        return 0, False

    keywords = question.get("keywords") or []
    hits = sum(1 for kw in keywords if kw in clean)
    if hits == 0 and len(clean.split()) < 3:
        return 0, False
    score = hits * 10 + min(len(clean.split()), 12)
    return score, hits > 0


def _build_single_feedback_fallback(question: dict, ans: str, has_hit: bool) -> str:
    clean_ans = (ans or "").strip() or "(пусто)"
    kp = question["key_points"]
    if not has_hit:
        return (
            f"Ответ неправильный, ты сказал: «{clean_ans}».\n"
            f"Что неправильно ведь по смыслу вопроса важно: {kp}"
        )
    return (
        f"Ответ хороший, ты сказал про «{clean_ans}».\n"
        f"Но !не хватило полного раскрытия: {kp}"
    )


def _heuristic_judge(question: dict, ans_a: str, ans_b: str) -> tuple[str, str, str, str]:
    s1, hit1 = _score_answer_fallback(question, ans_a)
    s2, hit2 = _score_answer_fallback(question, ans_b)
    fb1 = _build_single_feedback_fallback(question, ans_a, hit1)
    fb2 = _build_single_feedback_fallback(question, ans_b, hit2)

    if s1 == 0 and s2 == 0:
        return "draw", fb1, fb2, "Оба ответа не раскрыли суть вопроса."
    if s1 > s2:
        return "p1", fb1, fb2, "Первый ответ точнее раскрыл суть вопроса."
    if s2 > s1:
        return "p2", fb1, fb2, "Второй ответ точнее раскрыл суть вопроса."
    return "draw", fb1, fb2, "Оба ответа раскрыли суть примерно одинаково."


async def judge_round(question: dict, ans_a: str, ans_b: str) -> tuple[str, str, str, str]:
    prompt = (
        "Ты строгий и живой судья викторины по цифровой безопасности для школьников.\n"
        f"Вопрос: {question['question']}\n"
        f"Опорный правильный смысл: {question['key_points']}\n"
        f"Ответ Игрока 1: {ans_a}\n"
        f"Ответ Игрока 2: {ans_b}\n\n"
        "Определи победителя раунда ('p1', 'p2' или 'draw'). "
        "Повторение слов из вопроса без объяснения, небезопасные советы ('напишу в ответ', 'дам пароль') и отписки — плохие ответы.\n\n"
        "Сформируй ОТДЕЛЬНО фидбек для Игрока 1 ('feedback_p1') и для Игрока 2 ('feedback_p2') на русском языке.\n"
        "ВАЖНО: в 'feedback_p1' пиши ТОЛЬКО про ответ Игрока 1, не упоминай второго игрока и его ответ.\n"
        "В 'feedback_p2' пиши ТОЛЬКО про ответ Игрока 2, не упоминай первого игрока и его ответ.\n"
        "Выбери один из трёх стилей под конкретный ответ игрока:\n"
        "1) Если ответ в целом верный: начни с 'Ответ хороший, ты сказал про ...', затем с новой строки напиши 'Но !...' с кратким пояснением, что упущено или какой есть нюанс.\n"
        "2) Если ответ неверный/опасный/пустой: начни с 'Ответ неправильный, ты сказал ...', затем с новой строки напиши 'Что неправильно ведь ...' с коротким объяснением почему.\n"
        "3) Если часть сказана верно, а часть ошибочна или неполна: начни с 'Часть ответа верная (...), но ...' и коротко поясни, что не так или чего не хватает.\n"
        "Без смайлов, коротко и по делу.\n"
        'Верни ТОЛЬКО JSON: {"winner": "p1|p2|draw", "feedback_p1": "...", "feedback_p2": "...", "log_summary": "..."}'
    )
    raw = await _call_judge_llm(prompt)
    if raw:
        start, end = raw.find("{"), raw.rfind("}")
        if start != -1 and end != -1:
            try:
                data = json.loads(raw[start : end + 1])
                winner = str(data.get("winner", "")).strip().lower()
                fb1 = str(data.get("feedback_p1", "")).strip()
                fb2 = str(data.get("feedback_p2", "")).strip()
                log_s = str(data.get("log_summary", "")).strip()
                if winner in ("p1", "p2", "draw") and fb1 and fb2:
                    return (
                        winner,
                        fb1[:450],
                        fb2[:450],
                        (log_s[:250] or f"Эталон: {question['key_points']}"),
                    )
            except Exception:
                pass
    return _heuristic_judge(question, ans_a, ans_b)


def _heuristic_fairness_check(samples: list[dict]) -> tuple[bool, str]:
    if not samples:
        return False, "Недостаточно ответов для анализа."

    ai_markers = (
        "виртуальная частная сеть",
        "в современном цифровом мире",
        "следует отметить",
        "таким образом,",
        "во-первых,",
        "во-вторых,",
        "злоумышленники могут",
        "несанкционированный доступ",
        "конфиденциальной информации",
    )
    ai_hits = 0
    nonsense_hits = 0

    for item in samples:
        ans = (item.get("answer") or "").strip().lower()
        q_text = (item.get("question") or "").strip().lower()
        if any(m in ans for m in ai_markers) or len(ans) > 220:
            ai_hits += 1
        clean = re.sub(r"[^\w\sа-яёa-z0-9]", "", ans).strip()
        q_clean = re.sub(r"[^\w\sа-яёa-z0-9]", "", q_text).strip()
        if len(clean) < 3 or clean == q_clean or len(set(clean)) <= 2:
            nonsense_hits += 1

    if ai_hits >= 2:
        return True, "Обнаружены шаблонные формулировки и структура текста, характерные для генерации ИИ."
    if nonsense_hits >= 3:
        return True, "Большинство ответов не содержат смысла или не связаны с вопросами."
    return False, "Явных признаков ИИ или бессвязного текста не обнаружено."


async def analyze_player_fairness(samples: list[dict]) -> tuple[bool, str]:
    if not samples:
        return False, "Ответы игрока пока отсутствуют."

    formatted = "\n".join(
        f"Раунд {i + 1}. Вопрос: {s['question']} | Ответ игрока: {s['answer']}"
        for i, s in enumerate(samples)
    )
    prompt = (
        "Ты античит-аналитик в викторине для школьников по цифровой безопасности.\n"
        "Проанализируй ответы игрока за 5 раундов:\n"
        f"{formatted}\n\n"
        "Нужно определить, есть ли явное нарушение честной игры:\n"
        "1) Ответы похожи на копипасту из нейросети / ИИ (канцелярит, длинные энциклопедические абзацы, идеальные списки, нетипичные для живого школьника в чате).\n"
        "2) Ответы представляют собой совершенно не связанный по смыслу текст, случайный набор букв, троллинг или бессмысленные отписки вместо попытки ответить.\n"
        "Если игрок просто отвечает своими словами (пусть даже коротко или с ошибками, но по теме) — это ЧЕСТНАЯ игра (violation: false).\n"
        "Напиши вывод на русском в 1–2 предложения без смайлов.\n"
        'Верни ТОЛЬКО JSON: {"violation": true|false, "reason": "..."}'
    )
    raw = await _call_judge_llm(prompt)
    if raw:
        start, end = raw.find("{"), raw.rfind("}")
        if start != -1 and end != -1:
            try:
                data = json.loads(raw[start : end + 1])
                violation = bool(data.get("violation", False))
                reason = str(data.get("reason", "")).strip()
                if reason:
                    return violation, reason[:300]
            except Exception:
                pass
    return _heuristic_fairness_check(samples)
