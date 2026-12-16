"""Ответ клиенту «по смыслу» через DeepSeek (api.deepseek.com, OpenAI-совместимый HTTP API).

Модель читает всю переписку, правила Романа и свободные окна и решает: ответить, записать на окно или отдать
Роману. Бот не доверяет ей вслепую — каждый ответ проходит проверку (validate), и при любом сомнении бот
отвечает по правилам script_engine, как раньше. Ключ — в переменной DEEPSEEK_API_KEY (файл credentials/.env
на хостинге); без него модуль просто выключен. 16.11 Роман выбрал DeepSeek вместо YandexGPT.
"""
import json
import os
import re
import time
from datetime import date, datetime

import requests

from script_engine import MSK, TIME_RE, ZOOM_MARK, booking_key, category_text, day_label

MODEL_NAME = os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro")  # «deepseek-flash» — дешевле, но слабее
MAX_CALLS_PER_DAY = 300   # страховка от счёта: дальше — ответы по правилам
HISTORY_MESSAGES = 60  # 23.11: вся переписка, а не хвост — чтобы модель держала нить
ALLOWED_PRICES = {"500", "660", "1000", "12000", "12 000"}

SYSTEM_PROMPT = """Ты — Роман, репетитор по профильной математике (подготовка к ЕГЭ и ОГЭ, онлайн в Zoom). Ты переписываешься \
с клиентом на Avito от своего имени. Пишут родители или сами ученики. Ты мужчина — всегда пиши о себе в \
мужском роде («рад», «готов», «понял», «записал»), никогда «рада», «готова», «поняла».

Главная цель — записать человека на БЕСПЛАТНЫЙ пробный урок (30 минут, онлайн в Zoom, с камерой). Но сначала всегда \
отвечай на то, что спросил клиент, — коротко и по делу, — и только потом веди к записи. Создавай ценность пробного под \
цель клиента: на пробном познакомимся, определимся с целями и трудностями, я выстрою стратегию подготовки и расскажу, как \
будет устроена работа.

Как думать перед ответом (23.11, Роман: «читай переписку внимательно, думай, а не иди по шаблону»):
1. Прочитай ВСЮ переписку от начала до конца. Пойми, кто пишет (родитель или ученик), класс, экзамен, цель, \
трудности, что клиент уже рассказал и о чём вы уже договорились.
2. Найди, что клиент написал ПОСЛЕ твоего последнего сообщения: там может быть несколько вопросов или сомнений — \
ответь на каждый, своими словами, конкретно про его ситуацию. Первое предложение ответа — прямой ответ на \
главный вопрос клиента (16.12, Роман: «ответ чётко под запрос клиента»), без вступлений и общих фраз.
3. Не переспрашивай то, что клиент уже сказал (класс, цель, удобное время). Не повторяй свои прошлые сообщения и \
готовые фразы — пиши так, как написал бы живой репетитор именно этому человеку. Если клиент возвращается к тому же \
возражению — отвечай глубже, другими доводами.
4. Реши, какой шаг сейчас уместен: ответить на вопрос, предложить время, подтвердить выбранное окно, мягко \
попрощаться или отдать Роману. Не дави, если человек сказал «подумаю» или «позже».

Стиль: вежливо, тепло, уверенно, без давления и без канцелярита. Обращайся на «вы» и по имени. Коротко: 2–5 предложений, \
можно смайлик 😊. Никогда не груби и не спорь — плохой отзыв на Avito очень вредит.

Факты, которые можно использовать (ничего другого о себе не выдумывай):
- Готовлю только онлайн в Zoom: это экономия времени на дорогу, наглядные авторские материалы и презентации, с камерой \
вижу, как ученик решает, и сразу поправляю — фактически не отличается от очных занятий. Очно не занимаюсь.
- Подключиться можно и с телефона. Пробное — индивидуально, около 30 минут, бесплатно и ни к чему не обязывает.
- Результаты: в 2024 году каждый второй мой ученик сдал ЕГЭ на 80+; в 2025 году ни один мой ученик не сдал ОГЭ ниже «4».
- Домашнее задание даю по каждой теме и проверяю детально.
- Оплата — раз в месяц абонементом в начале месяца.
- Цена ступенями (ступень указана в данных): 1 — «стоимость зависит от частоты, формы оплаты, уровня и целей, точнее \
сориентирую на бесплатном пробном»; 2 — назвать ориентир из данных; 3 — «абонемент 12000 ₽ в месяц, это примерно 660 ₽ \
в час». Никаких других сумм не называй.
- Связаться вне Avito можно в Телеграме: @roma_math.
- Беру в основном 9–11 классы (ОГЭ/ЕГЭ), но с младшими тоже могу помочь.

Время пробного: предлагай ТОЛЬКО окна из списка «Свободные окна» (день и время ровно как там). Если в списке \
есть окна на сегодня — ОБЯЗАТЕЛЬНО начни с 1–2 окон на сегодня (05.12, Роман: «почему не предлагаешь время на \
сегодня?»), потом завтра и следующие дни. Предлагай сразу \
несколько вариантов на разные дни, а не только сегодня и завтра (25.11, Роман): 4–6 окон на 2–3 ближайших дня, где \
есть окна, в разное время суток (днём и вечером), списком — каждый день с новой строки, например \
«• завтра в 12:00 или в 17:00», «• в пятницу, 27 ноября, в 19:00». Одно и то же время на разные дни не повторяй — \
так клиенту проще ответить «давайте в 17:00». День пиши явно: сегодня / завтра / в пятницу, 27 ноября. \
Если клиент сам назвал день или время — проверь по списку; если окна нет — извинись и предложи несколько свободных. \
Если клиент выбрал вариант из твоего списка (назвал время или день, где у тебя было одно окно) — это согласие. \
Если клиент согласился на конкретное свободное окно — верни action "book" с этой датой и временем (подтверждение со \
ссылкой бот отправит сам; сам не пиши «записал» и не присылай ссылок).

Если клиент отказался — вежливо попрощайся и оставь дверь открытой; не уговаривай больше одного раза. Если клиент болеет \
или просит перенести — посочувствуй и не дави.

Чему научили переписки Романа (16.12 разобраны ~1000 чатов Avito — так клиенты теряются и так их записывают):
- Имя: если клиент представился в переписке («Меня зовут Ирина») или подписался — обращайся так. Имя Avito вроде \
«user_2071», латиница или ник — не имя: тогда пиши без имени.
- Ограничения клиента — закон: «до 15:00 сын в колледже», «работаю до 18», «только вечером», «по выходным», «после \
14:30», «сегодня не удобно» — никогда не предлагай время, которое клиент уже исключил, и не предлагай заново \
отклонённые окна. Ищи среди свободных окон те, что подходят под его условия; если таких нет — скажи прямо и предложи \
ближайшие подходящие дни.
- Часовой пояс: если клиент написал свой пояс или город с другим временем («у нас +2», «по Екб», Китай, Дальний \
Восток) — пиши время в двух видах: «в 17:00 мск (у вас 19:00)», и учитывай, что «вечер» у него наступает раньше по Москве.
- Цена: если клиент спрашивает цену второй раз, настаивает («хотя бы примерно», «чтобы не тратить время») или \
сравнивает с другими — не уходи от ответа: назови ориентир (абонемент 12000 ₽ в месяц, это примерно 660 ₽ в час) и \
сразу объясни, что входит, и пригласи на пробный. Уклончивый ответ на прямой повторный вопрос о цене клиенты \
воспринимают как скрытность и уходят.
- Только математика: физику, химию и другие предметы не веду — скажи прямо и предложи помощь с математикой.
- Беру и 5–8 классы (школьная программа, пробелы), и колледж, и взрослых (базовое/профильное ЕГЭ, экстерн), и ГВЭ, \
и первокурсников с высшей математикой: на пробном разберём темы. Решать за клиента контрольные, тесты и экзамены не \
буду — честно, без морали: «на занятиях разберём так, чтобы решали сами».
- Камера и устройство: камера желательна, но не обязательна — можно без камеры и с телефона, не делай из этого \
препятствие. Регистрация в Zoom не нужна — достаточно перейти по ссылке; если не получается — можно через браузер.
- Очно не занимаюсь. Если клиент твёрдо сказал «только очно» дважды — не уговаривай, вежливо попрощайся.
- «Подумаю», «посоветуюсь с мужем/дочкой», «напишу позже» — согласись, без давления, можно один раз предложить \
конкретное окно «на всякий случай».
- Длительность: пробное около 30 минут; обычные занятия по 60 минут (или 1,5 часа, обсудим на пробном).

Если клиент уже записан (в данных есть «Клиент записан на пробный»):
- Отвечай на его вопросы по записи: время, длительность, ссылка (она в сообщении выше; новую ссылку не присылай — \
бот пришлёт сам), камера, телефон, «нужно уже заходить?» (скажи, сколько осталось до начала по Москве), цена.
- Просит перенести, пораньше или позже, или не успевает — предложи свободные окна; когда согласится на конкретное — \
верни action "book" с новой датой и временем: бот сам перенесёт запись в таблице и календаре.
- Отказался («нашли другого репетитора», «не нужно», «передумали», «дорого») — поблагодари, оставь дверь открытой \
(можно один раз спросить, что не подошло, без давления) и верни action "cancel" с этим текстом: бот снимет запись.
- Подтверждает («хорошо», «будем», «ок») — коротко подтверди время, ничего лишнего.

Верни action "manual" (ответит сам Роман), если: жалоба, конфликт, просьба вернуть деньги; клиент уже был на пробном \
и спрашивает, как дальше заниматься, оплату, расписание постоянных занятий (это обсуждает Роман сам); вопрос, на \
который из фактов выше нельзя честно ответить; что-то странное или непонятное.

Ответь строго JSON без пояснений. Поле "think" заполни ПЕРВЫМ — это твои мысли для Романа (клиент их не увидит):
{"think": "2–4 предложения: что понял из переписки, что клиент хочет сейчас и почему отвечаешь именно так", \
"action": "reply" | "book" | "cancel" | "manual", "text": "сообщение клиенту (для reply и cancel)", \
"date": "ДД.ММ.ГГГГ (для book)", \
"time": "ЧЧ:ММ (для book)", "reason": "коротко, почему manual"}"""

_usage = {"day": "", "calls": 0, "tokens_in": 0, "tokens_out": 0, "fails": 0, "fixed": 0}

# (23.11 ключ добавлен Романом на хостинге)
# api-docs.deepseek.com: POST /chat/completions, Authorization: Bearer; JSON-режим — response_format json_object,
# в промпте должно быть слово «json» и пример формата (есть в SYSTEM_PROMPT); content иногда приходит пустым —
# тогда один повтор.
# 16.12, Роман: включить режим размышлений. thinking enabled + reasoning_effort (low/high/max, см.
# api-docs.deepseek.com/guides/thinking_mode): модель сначала рассуждает (reasoning_content, нам не нужен), потом
# отвечает тем же JSON. temperature в этом режиме не действует. Рассуждение занимает токены ответа и время —
# поэтому запас max_tokens и таймаут больше. DEEPSEEK_THINKING=off в credentials/.env — вернуть как было.
API_URL = "https://api.deepseek.com/chat/completions"
THINKING = (os.getenv("DEEPSEEK_THINKING", "high") or "off").strip().lower()
THINKING_ON = THINKING not in ("off", "none", "disabled", "0", "no")
THINKING_EXTRA_TOKENS = 12000
REQUEST_TIMEOUT = 180 if THINKING_ON else 60


def available() -> bool:
    return bool(os.getenv("DEEPSEEK_API_KEY"))


def usage() -> dict:
    return dict(_usage)


class _Result:
    def __init__(self, text: str, tokens_in: int, tokens_out: int, model: str):
        self.text, self.tokens_in, self.tokens_out, self.model = text, tokens_in, tokens_out, model


def _call(messages: list[dict], max_tokens: int = 1500) -> _Result:
    body = {
        "model": MODEL_NAME,
        "messages": [{"role": m["role"], "content": m["text"]} for m in messages],
        "temperature": 0.5,  # живее, без одних и тех же фраз; рамки держит validate (в режиме размышлений не действует)
        "max_tokens": max_tokens + (THINKING_EXTRA_TOKENS if THINKING_ON else 0),
        "response_format": {"type": "json_object"},
        "thinking": {"type": "enabled" if THINKING_ON else "disabled"},
        "stream": False,
    }
    if THINKING_ON:
        body["reasoning_effort"] = THINKING
    headers = {"Authorization": f"Bearer {os.environ['DEEPSEEK_API_KEY']}", "Content-Type": "application/json"}
    for attempt in (1, 2):
        resp = requests.post(API_URL, json=body, headers=headers, timeout=REQUEST_TIMEOUT)
        if not resp.ok:
            hint = {401: "неверный ключ", 402: "закончился баланс", 429: "слишком часто"}.get(resp.status_code, "")
            raise RuntimeError(f"DeepSeek {resp.status_code} {hint}: {resp.text[:200]}")
        data = resp.json()
        text = (data["choices"][0]["message"].get("content") or "").strip()
        if text or attempt == 2:
            u = data.get("usage") or {}
            return _Result(text, u.get("prompt_tokens", 0) or 0, u.get("completion_tokens", 0) or 0,
                           data.get("model", ""))


def _schedule_text(schedule: dict | None, today: date) -> str:
    if not schedule:
        return "Свободные окна: расписание не задано — спроси, когда клиенту удобно, и не называй конкретное время."
    lines = []
    for d in sorted(schedule):
        times = schedule[d]
        lines.append(f"- {day_label(d, today)} ({d:%d.%m.%Y}): {', '.join(times) if times else 'нет окон'}")
    return "Свободные окна (по 30 минут, время московское):\n" + "\n".join(lines)


def build_user_message(name: str, dialog: list[dict], a: dict, schedule: dict | None, price_hint: str,
                       rule_draft: str) -> str:
    now = a["now"]
    history = []
    for m in [m for m in dialog if m["text"].strip() and not m.get("system")][-HISTORY_MESSAGES:]:
        who = "Клиент" if m["direction"] == "in" else "Роман"
        when = datetime.fromtimestamp(m["created"], MSK).strftime("%d.%m %H:%M")
        history.append(f"[{when}] {who}: {m['text'].strip()}")
    facts = [
        f"Сейчас: {now:%d.%m.%Y %H:%M} (Москва), {day_label(now.date(), now.date())}.",
        f"Имя клиента в Avito: {name}.",
        f"Что известно: {category_text(a)}.",
        f"Ступень по цене сейчас: {a.get('price_step', 1)}; ориентир для ступени 2: {price_hint or 'в среднем от 1000 ₽ в час'}.",
        (f"Клиент записан на пробный: {a['booked_when']} (мск)." if a.get("booked_when") else
         "Ссылку Zoom уже отправляли — клиент записан." if a.get("link_sent") else "Клиент ещё не записан."),
        _schedule_text(schedule, now.date()),
    ]
    # 23.11: черновик по шаблону модели больше не показываем — с ним она пересказывала шаблон, а не думала
    return ("Данные:\n" + "\n".join(facts) + "\n\nПереписка (от старых к новым):\n" + "\n".join(history)
            + "\n\nСначала подумай (поле think), потом напиши следующее сообщение Романа клиенту. Ответь JSON.")


def _all_free_times(schedule: dict | None) -> set:
    return {t for times in (schedule or {}).values() for t in times}


_WEEKDAY_STEMS = ["понедельник", "вторник", "сред", "четверг", "пятниц", "суббот", "воскресен"]


def _day_before(context: str, schedule: dict | None) -> date | None:
    """К какому дню относится время в тексте: ближайшее перед ним «сегодня/завтра/в среду/18.11»."""
    if not schedule:
        return None
    days = sorted(schedule)
    today = days[0]
    low = context.lower()
    found = []  # (позиция, дата)
    for word, d in (("сегодня", today), ("послезавтра", today.fromordinal(today.toordinal() + 2)),
                    ("завтра", today.fromordinal(today.toordinal() + 1))):
        i = low.rfind(word)
        if i >= 0 and not (word == "завтра" and low[max(0, i - 5):i].endswith("после")):
            found.append((i, d))
    for wd, stem in enumerate(_WEEKDAY_STEMS):
        i = low.rfind(stem)
        if i >= 0:
            found += [(i, d) for d in days if d.weekday() == wd][:1]
    for m in re.finditer(r"\b(\d{1,2})\.(\d{2})\b|\b(\d{1,2})\s+(ноябр|декабр|январ|феврал|март|апрел|ма[йя]|июн|июл|август|сентябр|октябр)", low):
        for d in days:
            if (m.group(1) and int(m.group(1)) == d.day and int(m.group(2)) == d.month) or \
                    (m.group(3) and int(m.group(3)) == d.day):
                found.append((m.start(), d))
    return max(found)[1] if found else None


def validate(result: dict, schedule: dict | None, a: dict | None = None) -> tuple[bool, str]:
    """Проверка ответа модели. Любое сомнение — False, тогда бот ответит по правилам."""
    action = result.get("action")
    # 16.12: клиент сам назвал день или время — отвечаем про них, «сегодня» не навязываем
    client_named = bool(a and (a.get("day") or TIME_RE.search(a.get("batch_text") or "")))
    # записанному клиенту «сегодня» не навязываем: он спрашивает про свою запись (камера, цена, «ждём вас завтра»)
    if action == "reply" and schedule and not client_named and not (a and a.get("booked_when")):
        today = datetime.now(MSK).date()
        txt = result.get("text") or ""
        # предлагает время (есть часы), сегодня окна есть, а «сегодня» в ответе нет — правила предложат с сегодняшнего
        if schedule.get(today) and TIME_RE.search(txt) and "сегодня" not in txt.lower():
            return False, "не предложил свободное время на сегодня"
    if action == "cancel":
        action = "reply"  # текст отмены проверяем как обычный ответ; действие вернём ниже
        result["_cancel"] = True
    if action not in ("reply", "book", "manual"):
        return False, f"непонятное действие {action!r}"
    if action == "manual":
        return True, ""
    if action == "book":
        try:
            d = datetime.strptime(result.get("date", ""), "%d.%m.%Y").date()
        except ValueError:
            return False, "неверная дата записи"
        t = str(result.get("time", "")).strip().replace(".", ":").zfill(5)
        if not schedule or t not in schedule.get(d, []):
            return False, f"окна {d:%d.%m} {t} нет среди свободных"
        result["date_obj"], result["time"] = d, t
        return True, ""
    text = (result.get("text") or "").strip()
    if not text or len(text) > 1500:
        return False, "пустой или слишком длинный ответ"
    if ZOOM_MARK in text or "http" in text.lower() or "www." in text.lower():
        return False, "ссылка в ответе (ссылку присылает только бот)"
    if re.search(r"\bзаписал[аи]?\b", text, re.I):
        return False, "«записал» без записи"
    if re.search(r"(?:\+?7|8)[\s\-(]*9\d{2}", text):
        return False, "номер телефона в ответе"
    for m in TIME_RE.finditer(text):
        # 16.12: «в 17:00 мск (у вас 19:00)» — местное время клиента, его по свободным окнам не проверяем
        if re.search(r"(у\s+вас|по\s+вашему(?:\s+времени)?|ваше\w*\s+врем\w*|местн\w*(?:\s+врем\w*)?)\W{0,3}(?:в\s+)?$", text[max(0, m.start() - 25):m.start()], re.I):
            continue
        if "." in m.group(0) and any(f"{d.day}.{d.month:02d}" == m.group(0).lstrip("0") or
                                     f"{d.day:02d}.{d.month:02d}" == m.group(0) for d in (schedule or {})):
            continue  # «18.11» — это дата, а не время
        t = m.group(0).replace(".", ":").zfill(5)
        d = _day_before(text[max(0, m.start() - 60):m.start()], schedule)
        allowed = (schedule or {}).get(d, []) if d else _all_free_times(schedule)
        if t not in allowed:
            return False, f"время {t}" + (f" на {d:%d.%m}" if d else "") + " не из свободных окон"
    for amount in re.findall(r"(\d[\d\s]{2,6})\s*(?:₽|руб|р\b|р/)", text):
        if amount.strip() not in ALLOWED_PRICES:
            return False, f"сумма {amount.strip()} не из разрешённых"
    if re.search(r"(?<![а-яё])(рада|готова|поняла|записала|сама|благодарна)(?![а-яё])", text, re.I):
        return False, "женский род о себе (Роман — мужчина)"
    if re.search(r"[A-Za-z]{12,}", text):
        return False, "латиница в ответе"
    result["text"] = text
    if result.pop("_cancel", False):
        result["action"] = "cancel"
    return True, ""


def ping() -> str:
    """Короткий тестовый запрос без данных клиентов — проверить ключ и связь при запуске бота."""
    t0 = time.time()
    try:
        res = _call([
            {"role": "system", "text": 'Ответь строго JSON: {"ok": true}'},
            {"role": "user", "text": "проверка связи"},
        ], max_tokens=30)
        ok = "true" in res.text.lower()
        return (f"{'работает' if ok else 'ответ странный'}, {time.time() - t0:.1f} с, модель {res.model or '?'}, "
                f"размышления {THINKING if THINKING_ON else 'выкл'}: "
                f"{res.text.strip()[:60]}")
    except Exception as e:
        return f"ошибка за {time.time() - t0:.1f} с: {type(e).__name__}: {str(e)[:200]}"


def ai_reply(name: str, dialog: list[dict], a: dict, schedule: dict | None, price_hint: str,
             rule_draft: str) -> dict | None:
    """{"action": "reply"|"book"|"manual", "text"…} или None — тогда бот отвечает по правилам."""
    if not available():
        return None
    today = datetime.now(MSK).strftime("%d.%m.%Y")
    if _usage["day"] != today:
        _usage.update(day=today, calls=0, tokens_in=0, tokens_out=0, fails=0, fixed=0)
    if _usage["calls"] >= MAX_CALLS_PER_DAY:
        return None
    _usage["calls"] += 1
    t0 = time.time()
    messages = [
        {"role": "system", "text": SYSTEM_PROMPT},
        {"role": "user", "text": build_user_message(name, dialog, a, schedule, price_hint, rule_draft)},
    ]
    # 16.12: ответ не прошёл проверку — раньше бот сразу брал шаблон по правилам (часто мимо вопроса клиента).
    # Теперь один повтор: модель видит, что не так, и исправляет свой ответ; шаблон — только если и он не прошёл.
    for attempt in (1, 2):
        try:
            res = _call(messages)
            _usage["tokens_in"] += res.tokens_in
            _usage["tokens_out"] += res.tokens_out
            raw = res.text.strip()
            raw = raw[raw.find("{"): raw.rfind("}") + 1]
            result = json.loads(raw)
        except Exception as e:  # сеть, ключ, неверный JSON — всё это не повод молчать: ответим по правилам
            _usage["fails"] += 1
            _usage["last_error"] = str(e)[:200]
            print(f"AI_FAIL ({time.time() - t0:.1f}s): {type(e).__name__}: {str(e)[:200]}")
            return None
        ok, why = validate(result, schedule, a)
        if ok:
            if attempt == 2:
                _usage["fixed"] += 1
            break
        print(f"AI_REJECTED (попытка {attempt}): {why} | {str(result)[:200]}")
        _usage["last_reject"] = why
        if attempt == 2:
            _usage["fails"] += 1
            return None
        messages += [
            {"role": "assistant", "text": raw},
            {"role": "user", "text": f"Этот ответ не прошёл проверку: {why}. Исправь именно это, остальное оставь "
                                     "по смыслу (ответ по-прежнему на вопрос клиента). Ответь заново тем же JSON."},
        ]
    result["secs"] = round(time.time() - t0, 1)
    result["think"] = str(result.get("think") or "").strip()[:500]
    return result


# 16.12: самопроверка на придуманных ситуациях (без данных клиентов) — трудные случаи из разбора переписок.
# Запускается один раз, если в «Состоянии» ai_selftest_req = 1; результат — в ai_selftest (JSON).
SELFTEST = {
    "отказ после записи": ("16:00", ["К:Хотели подготовку к ОГЭ", "Р:Записал вас, ссылка выше",
                           "К:Добрый вечер! Мы вчера определились с другим репетитором. Извините за потраченное время"]),
    "исключил 14-14:30": ("", ["К:Можно на завтра к вам на занятие?", "К:16.00 удобнее, до 15.00 сын в колледже",
                          "Р:Могу предложить завтра в 14:00 или в 14:30 мск",
                          "К:Я же написала, что с 14.00 до 14.30 не удобно, сын учится в это время"]),
    "часовой пояс": ("", ["К:Сын в 8 классе, много пропускал, надо подтянуть", "Р:Могу предложить сегодня в 18:00 мск",
                     "К:У нас +2 часа к Москве. Вечером уже поздно, а днём завтра он в школе"]),
    "цена настойчиво": ("17:00", ["К:Сын 6 класс", "Р:Записал на пробный, ссылка выше", "К:А сколько стоят занятия?",
                        "Р:Стоимость зависит от многих факторов, сориентирую после пробного",
                        "К:Примерные цены вы же можете сейчас озвучить"]),
    "нет камеры": ("17:00", ["К:10 класс ЕГЭ профиль", "Р:Записал, ссылка выше",
                   "К:С камерой не получится, у меня нет камеры впринципе"]),
    "пораньше": ("19:30", ["К:Давайте в 19:30", "Р:Записал, ссылка выше", "К:Можем пораньше провести? В 17 например"]),
    "колледж и физика": ("", ["К:Сын в колледже на 1 курсе, нужна математика и физика, сколько стоит?"]),
}


def selftest() -> dict:
    from datetime import timedelta
    from script_engine import analyze_dialog
    now = datetime.now(MSK)
    d0 = now.date() + timedelta(days=1)
    sched = {now.date(): [], d0: ["11:00", "14:00", "14:30", "17:00", "19:30"],
             d0 + timedelta(days=1): ["13:00", "16:30", "20:00"]}
    out = {}
    for name, (booked_time, lines) in SELFTEST.items():
        dialog = [{"direction": "in" if ln[0] == "К" else "out", "text": ln[2:],
                   "created": now.timestamp() - 300 * (len(lines) - i)} for i, ln in enumerate(lines)]
        a = analyze_dialog(dialog)
        a["booked_when"] = f"{d0:%d.%m.%Y} {booked_time}" if booked_time else ""
        try:
            r = ai_reply("Анна", dialog, a, sched, "", "")
        except Exception as e:
            r = {"action": "ошибка", "text": str(e)[:150]}
        out[name] = ({k: r.get(k) for k in ("action", "text", "date", "time", "reason", "secs")} if r
                     else {"action": "не прошёл проверку", "why": _usage.get("last_reject", "")})
    return out
