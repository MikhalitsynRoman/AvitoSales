import difflib
import hashlib
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone

sys.path.append(os.path.join(os.path.dirname(__file__), ".."))

from config import ADMIN_ID  # noqa: E402  (грузит avito/bot/.env до импорта клиента Avito)
import client as avito_client  # noqa: E402
import sheets  # noqa: E402
import telegram_api as tg  # noqa: E402
import ai_reply  # noqa: E402
import calendar_image  # noqa: E402
import gcal  # noqa: E402
import amo_crm  # noqa: E402
from script_engine import (AGREE_RE, MONTHS, REFUSE_RE, TIME_RE, ZOOM_MARK, _client_time, _requested_date,  # noqa: E402
                           analyze_dialog, auto_decision, booking_key,
                           category_text, confirm_block, day_label, expand_slots, generate_variants, is_past)

MSK = timezone(timedelta(hours=3))
MAX_CHATS_TO_SCAN = 40
AVITO_CHECK_INTERVAL = 60
# 0 = один проход (локальный запуск); на хостинге задаётся ~3300 секунд
RUN_SECONDS = int(os.getenv("RUN_SECONDS", "0") or "0")

HELP_TEXT = (
    "Что я умею:\n"
    "• Присылаю каждое новое сообщение с Avito с кнопками «✅ Отправить» / «❌ Исправить».\n"
    "• Свободное время на сегодня — напишите часы (15:00, 18:00) или промежуток (15:00-18:00): "
    "в каждый час записываю до 2 человек по 30 минут.\n"
    "• Когда клиент выбрал время, черновиком будет ваше сообщение со ссылкой на Zoom; "
    "после отправки сам внесу его в «Записаны на пробный».\n"
    "• Свой ответ клиенту — ответьте (reply) на карточку клиента или просто напишите текст, "
    "я спрошу кнопками, кому его отправить.\n\n"
    "Команды:\n"
    "/status — работает ли бот, заявки и записи за сегодня, свободные окна\n"
    "/schedule — неделя картинкой, как в Google Календаре: свободные окна и записанные пробные\n"
    "/gcal — пробные из таблицы сами появляются в вашем Google Календаре (/gcal ID_календаря — подключить)\n"
    "/hours 11-22 — рабочие часы для пробных: свободное время бот берёт из Google Календаря внутри этих часов\n"
    "/auto on | /auto off — отвечать клиентам самому (в понятных ситуациях) или только через вас\n"
    "/ai on | /ai off — отвечать по смыслу через DeepSeek или только по правилам\n"
    "/amo on | /amo off — вести заявки сделками в amoCRM («Продажа курса») или нет\n"
    "/week — расписание на неделю (показать или задать: /week ср 14:00-16:00 пт 16-22 сб 11-22)\n"
    "/price около 1000 ₽ за час — что отвечать на вопрос о цене (/price без текста — не называть цену)\n"
    "/zoom https://… — ссылка Zoom для подтверждения записи\n"
    "/book — записать клиента на пробный кнопками (или «📅 Записать на пробный» в карточке клиента)\n"
    "/booked Имя | Телефон | Когда | Класс | chat_id — записать на пробный\n"
    "/team — кто ещё получает заявки. Помощнику: открыть этого бота и отправить /join, вам придёт запрос"
)

MEMBER_HELP = (
    "Вы подключены к рабочему боту Романа: сюда приходят те же заявки с Avito и уведомления, что и ему.\n"
    "• «✅ Отправить» — ответ сразу уходит клиенту в Avito.\n"
    "• «❌ Исправить» — другие варианты ответа.\n"
    "• Свой текст — ответьте (reply) на карточку клиента.\n"
    "• /status — как сейчас работает бот.\n"
    "• /schedule — свободные окна и записанные пробные на неделю картинкой.\n"
    "Роман видит, что вы отправили клиентам. Настройки и доступы меняет только он."
)
# команды, которые меняют настройки бота, — только для Романа
OWNER_ONLY = ("/auto", "/ai", "/amo", "/week", "/zoom", "/price", "/team", "/gcal", "/hours")

# Статистика процесса для /status (в памяти, сбрасывается при перезапуске)
_stats = {"started": "", "host": "", "last_check": 0.0, "check_secs": 0.0, "avito_fails": 0, "errors": []}
_variant_msgs = {}  # row_id -> message_id уже открытого экрана вариантов (чтобы не слать его повторно)
_notified_msgs = set()  # id сообщений Avito, по которым карточка уже ушла в этом процессе


# ---------- Помощники: получают всё то же, что и Роман (16.11, по просьбе Романа) ----------
# Человек пишет боту /join → Роману приходит запрос с кнопками → после «Открыть доступ» его id попадает
# в state "team", и telegram_api копирует ему всё, что бот пишет Роману.

def _team() -> dict:
    try:
        return {int(k): v for k, v in json.loads(sheets.get_state("team", "") or "{}").items()}
    except (ValueError, AttributeError, TypeError):
        return {}


def _save_team(team: dict) -> None:
    sheets.set_state("team", json.dumps({str(k): v for k, v in team.items()}, ensure_ascii=False))


tg.team_ids = lambda: list(_team())


def _person_name(frm: dict) -> str:
    name = " ".join(x for x in (frm.get("first_name"), frm.get("last_name")) if x) or "Без имени"
    return name + (f" (@{frm['username']})" if frm.get("username") else "")


def _handle_stranger(msg: dict) -> None:
    chat = msg.get("chat", {})
    cid = chat.get("id")
    if chat.get("type") != "private" or not cid:
        return
    text = (msg.get("text") or "").strip()
    if not text.startswith("/join"):
        if text.startswith("/start"):
            tg.send_direct(cid, "Это рабочий бот Романа для заявок с Avito. Если Роман попросил вас помогать, "
                                "отправьте /join — он получит запрос и откроет доступ.")
        return
    if _same_day(sheets.get_state(f"join_{cid}", "").split("|")[0], today_str()):
        tg.send_direct(cid, "Запрос уже у Романа. Как только он откроет доступ, я напишу сюда.")
        return
    name = _person_name(msg.get("from") or {})
    sheets.set_state(f"join_{cid}", f"{today_str()}|{name}")
    tg.send_direct(
        ADMIN_ID,
        f"👤 {name} (id {cid}) просит доступ к боту.\n\n"
        "Если открыть, он будет получать всё то же, что и вы: карточки клиентов с перепиской, записи, "
        "предупреждения. И сможет нажимать кнопки, то есть отправлять ответы клиентам в Avito.\n"
        "Настройки (/auto, /ai, /week, /zoom, /price, свободное время) и доступы останутся только у вас.",
        tg.inline_keyboard([("✅ Открыть доступ", f"team_ok:{cid}"), ("❌ Отказать", f"team_no:{cid}")]),
    )
    tg.send_direct(cid, "Отправил запрос Роману. Как только он откроет доступ, я напишу сюда.")


def _team_text() -> str:
    team = _team()
    if not team:
        return ("Сейчас заявки получаете только вы.\n"
                "Чтобы подключить помощника: пусть он откроет этого бота и отправит /join — вам придёт запрос.")
    return ("Кроме вас заявки получают:\n" + "\n".join(f"• {n}" for n in team.values()) +
            "\n\nНовый помощник: открыть этого бота и отправить /join.")


def _team_buttons() -> dict | None:
    team = _team()
    if not team:
        return None
    return tg.keyboard_rows([[(f"🚫 Закрыть доступ: {n[:30]}", f"team_rm:{cid}")] for cid, n in team.items()])


def _team_callback(cq: dict, action: str, rest: str, message_id: int) -> None:
    try:
        cid = int(rest)
    except ValueError:
        tg.answer_callback_query(cq["id"])
        return
    team = _team()
    name = sheets.get_state(f"join_{cid}", "").partition("|")[2] or team.get(cid) or f"id {cid}"
    if action == "team_ok":
        if cid not in team:
            team[cid] = name
            _save_team(team)
            tg.send_direct(cid, "✅ Роман открыл вам доступ.\n\n" + MEMBER_HELP)
        tg.answer_callback_query(cq["id"], "Доступ открыт")
        tg.edit_message_text(ADMIN_ID, message_id, f"✅ Доступ открыт: {name}. Теперь он получает всё то же, "
                                                   "что и вы.\nЗакрыть доступ: /team", {"inline_keyboard": []})
    elif action == "team_no":
        tg.answer_callback_query(cq["id"], "Отказано")
        tg.edit_message_text(ADMIN_ID, message_id, f"❌ Не дал доступ: {name}.", {"inline_keyboard": []})
    elif action == "team_rm":
        if team.pop(cid, None) is not None:
            _save_team(team)
            tg.send_direct(cid, "Роман закрыл вам доступ к заявкам — больше сюда ничего не придёт.")
        tg.answer_callback_query(cq["id"], "Доступ закрыт")
        tg.edit_message_text(ADMIN_ID, message_id, f"🚫 Закрыл доступ: {name}.\n\n" + _team_text(),
                             _team_buttons() or {"inline_keyboard": []})


def _member_message(chat_id: int, who: str, msg: dict) -> dict | None:
    """Сообщение помощника: на справку/статус отвечаем только ему; настройки не даём; reply на копию карточки
    переводим на карточку Романа. Возвращает сообщение для обычной обработки или None, если уже ответили."""
    text = (msg.get("text") or "").strip()
    if not text:
        return None
    if text.startswith(("/start", "/help", "/join")):
        tg.send_direct(chat_id, MEMBER_HELP)
        return None
    if text.startswith("/status"):
        tg.send_direct(chat_id, status_text())
        return None
    if text.startswith(OWNER_ONLY):
        tg.send_direct(chat_id, "Это меняет только Роман.")
        return None
    reply_to = msg.get("reply_to_message")
    if reply_to:
        orig = tg.to_admin_message(chat_id, reply_to.get("message_id"))
        if not orig:
            tg.send_direct(chat_id, "Не понял, к какой заявке это ответ. Ответьте (reply) на карточку клиента.")
            return None
        if str(orig) == sheets.get_state("slots_prompt_msg_id", ""):
            tg.send_direct(chat_id, "Свободное время задаёт только Роман.")
            return None
        msg = {**msg, "reply_to_message": {**reply_to, "message_id": orig}}
    # Роман не видит, что помощник пишет боту, — показываем ему (ответ бота придёт обоим)
    tg.send_direct(ADMIN_ID, f"👤 {who} пишет боту: «{text[:300]}»")
    return msg


def _now() -> str:
    return datetime.now(MSK).strftime("%d.%m.%Y %H:%M:%S")


def _hhmm() -> str:
    return datetime.now(MSK).strftime("%H:%M")


def today_str() -> str:
    return datetime.now(MSK).strftime("%d.%m.%Y")


def _same_day(value: str, today: str) -> bool:
    # Таблица может отдать "2.11.2026" вместо "02.11.2026" — сравниваем числа, а не строки
    try:
        return [int(p) for p in value.strip().split(".")] == [int(p) for p in today.split(".")]
    except ValueError:
        return False


def slots_override() -> dict | None:
    """Временное расписание по датам (state slots_only = {"until": "дд.мм.гггг", "days": {"дд.мм.гггг": "14:00-21:00"}}):
    пока не прошла дата until, приглашаем только в эти дни и часы, остальные дни — без окон.
    20.11, Роман: «на сегодня больше не приглашай, приглашай только на завтра с 14 до 21»."""
    try:
        o = json.loads(sheets.get_state("slots_only", "") or "{}")
        until = datetime.strptime(o.get("until", ""), "%d.%m.%Y").date()
    except (ValueError, TypeError, AttributeError):
        return None
    return (o.get("days") or {}) if datetime.now(MSK).date() <= until else None


def today_slots() -> str:
    o = slots_override()
    if o is not None:
        return o.get(today_str(), "")
    if not _same_day(sheets.get_state("slots_date", ""), today_str()):
        return ""
    return sheets.get_state("slots_text", "")


# 16.12: год может быть отделён пробелом — «13.12 2026 16.30 Я» (бот не понимал, строка уезжала в конец листа)
_WHEN_RE = re.compile(r"^\s*(\d{1,2})\s*[.,/ю]\s*(\d{1,2})(?:(?:\s*[.,/ю]\s*|\s+)(\d{2,5}))?\D+?(\d{1,2})\s*[:.,]\s*(\d{2})")


def norm_when(value: str) -> str:
    """«19.11.2026 20.30» / «19.11.2026 9:00» → «19.11.2026 20:30» / «19.11.2026 09:00» (записи, внесённые руками).
    27.11: в листе встречались «25.11.2026 17:00:00», «26.11ю2026 17.00», «24.11.2026 17.30екб», «20.11.20206 20.00» —
    бот их не понимал и не напоминал. Теперь лишнее после времени и опечатки в разделителях и годе не мешают."""
    m = _WHEN_RE.match(value or "")
    if not m:
        return (value or "").strip()
    d, mo, y, h, mi = m.groups()
    today = datetime.now(MSK).date()
    year = int(y) if y and len(y) == 4 else (2000 + int(y) if y and len(y) == 2 else today.year)
    if not (y and len(y) in (2, 4)) and (int(mo), int(d)) < (today.month, today.day) and today.month == 12 and int(mo) == 1:
        year += 1  # «05.01» в декабре — это следующий год
    if not (1 <= int(d) <= 31 and 1 <= int(mo) <= 12 and int(h) <= 23 and int(mi) <= 59):
        return (value or "").strip()
    if re.search(r"ек[бa]|екат|yekat|ekb", (value or "")[m.end():].lower()):
        # «17.30екб» — время Екатеринбурга (МСК+2): 24.11 Екатерина подключилась в 15:37 по Москве
        try:
            t = datetime(year, int(mo), int(d), int(h), int(mi)) - timedelta(hours=2)
        except ValueError:
            return (value or "").strip()
        return f"{t:%d.%m.%Y %H:%M}"
    return f"{int(d):02d}.{int(mo):02d}.{year} {int(h):02d}:{mi}"


# 16.12: бот сам отменяет пробный (клиент отказался) — в «Результат» пишет «Отменил (бот)»; такая строка окно не
# занимает, напоминаний по ней нет, а событие в календаре остаётся с пометкой «❌ отменил».
CANCELLED_RE = re.compile(r"отмен|отказ", re.I)


def _cancelled(b: dict) -> bool:
    return bool(CANCELLED_RE.search(b.get("Результат") or ""))


def booked_set(exclude: frozenset = frozenset()) -> set:
    """Занятые окна «дд.мм.гггг ЧЧ:ММ» из листа «Записаны на пробный» (без exclude — записей самого клиента)."""
    return {norm_when(b.get("Когда пробный урок", "")) for b in sheets.get_bookings() if not _cancelled(b)} - set(exclude)


def _own_keys(chat_id: str, name: str) -> frozenset:
    """Окна, на которые записан сам этот клиент: по chat_id, а в строках, вписанных руками без chat_id, — по имени.
    23.11 Анастасия подтвердила время, о котором договорились по телефону («Да, всё верно»), а бот ответил
    «уже занято» — занято было ею же — и перезаписал её на другое время."""
    first = (name or "").strip().lower().split()[:1]
    return frozenset(norm_when(b.get("Когда пробный урок", "")) for b in sheets.get_bookings()
                     if not _cancelled(b) and ((b.get("chat_id") or "").strip() == chat_id
                     or ((b.get("chat_id") or "").strip() in ("", "—") and first
                         and (b.get("Имя") or "").strip().lower().split()[:1] == first)))


WEEKDAY_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
SCHEDULE_DAYS = 7


def week_slots() -> dict:
    """Обычное расписание Романа по дням недели: {0..6: "14:00-16:00, 18:30-22:00"} (0 — понедельник)."""
    try:
        return {int(k): v for k, v in json.loads(sheets.get_state("week_slots", "") or "{}").items()}
    except ValueError:
        return {}


def _override_until():
    try:
        return datetime.strptime(json.loads(sheets.get_state("slots_only", "") or "{}").get("until", ""),
                                 "%d.%m.%Y").date()
    except (ValueError, TypeError, AttributeError):
        return None


CAL_HOURS_DEFAULT = "11:00-22:00"


def _calendar_mode() -> bool:
    """05.12, Роман: «моё расписание смотри из Google Календаря — там всё есть, оттуда бери свободное время».
    Если календарь подключён, свободно всё, что внутри рабочих часов (/hours, по умолчанию 11:00–22:00) и не занято
    событиями календаря (и «Учебы»); старое недельное расписание (/week) не используется."""
    return bool(sheets.get_state("gcal_id", "")) and sheets.get_state("avail_mode", "calendar") == "calendar"


def day_slots_text(d) -> str:
    """Часы на день: на сегодня — то, что Роман прислал утром (если прислал), иначе — недельное расписание.
    Расписание по датам (slots_only) — только до своей даты until, дальше снова недельное."""
    if _calendar_mode():
        # 05.12, Роман: «на понедельник пробные не ставь, только на вечер 21:30» — часы по дням недели
        # (state cal_days {"0": "21:30-22:00"}, команда /hours пн 21:30), иначе общие рабочие часы
        try:
            by_day = json.loads(sheets.get_state("cal_days", "") or "{}")
        except ValueError:
            by_day = {}
        if str(d.weekday()) in by_day:
            return by_day[str(d.weekday())]
        return sheets.get_state("cal_hours", "") or CAL_HOURS_DEFAULT
    o = slots_override()
    if o is not None and d <= (_override_until() or d):
        return o.get(d.strftime("%d.%m.%Y"), "")
    if d == datetime.now(MSK).date() and today_slots():
        return today_slots()
    return week_slots().get(d.weekday(), "")


def schedule(exclude: frozenset = frozenset()) -> dict | None:
    """Свободные окна по 30 минут на ближайшие дни {дата: [...]}: без занятых и прошедших (+15 мин на ответ).
    None — расписания нет совсем (ни недельного, ни на сегодня): тогда бот спрашивает клиента, когда удобно."""
    if not week_slots() and not today_slots() and not _calendar_mode():
        return None
    now = datetime.now(MSK)
    booked = booked_set(exclude)
    # запись не по сетке (Денис в 21:50, вписано руками) занимает и соседние окна: пробный — 30 минут
    taken = [t for t in (_parse_msk(b) for b in booked) if t]
    return {d: _free_on(d, now, booked, taken)
            for d in ((now + timedelta(days=i)).date() for i in range(SCHEDULE_DAYS))}


def _free_on(d, now, booked: set, taken: list) -> list[str]:
    busy = _calendar_busy()
    out = []
    for s in expand_slots(day_slots_text(d)):
        # 05.12: на сегодня — не раньше чем через 40 минут: клиенту и Роману нужно время подготовиться
        if is_past(d, s, now, margin_min=40) or booking_key(d, s) in booked:
            continue
        start = datetime.strptime(booking_key(d, s), "%d.%m.%Y %H:%M").replace(tzinfo=MSK)
        if any(abs((start - t).total_seconds()) < 1800 for t in taken):
            continue
        # 26.11: в Google Календаре Романа в это время что-то есть (урок, группа, дела) — не предлагаем
        if any(start < ev["end"] and start + timedelta(minutes=30) > ev["start"] for ev in busy):
            continue
        out.append(s)
    return out


# ---------- события Google Календаря Романа (26.11): занятое время не предлагаем клиентам ----------
CAL_REFRESH = 5 * 60
CAL_DAYS = 35
_cal_cache = {"at": 0.0, "events": [], "error": "", "ok_at": 0.0}


def _gcal_read_ids() -> list[str]:
    """27.11, Роман: «Да, и «Учеба»» — календари, из которых бот только берёт занятое время (state gcal_read)."""
    try:
        return [x for x in json.loads(sheets.get_state("gcal_read", "") or "[]") if isinstance(x, str) and x]
    except ValueError:
        return []


def _calendar_busy() -> list[dict]:
    """События календарей на 5 недель вперёд, кэш 5 минут: основной (gcal_id, туда пишутся пробные) и дополнительные
    (gcal_read). Календарь недоступен — берём его последний удачный список, если он не старше часа."""
    cals = ([sheets.get_state("gcal_id", "")] if sheets.get_state("gcal_id", "") else []) + _gcal_read_ids()
    if not cals:
        return []
    if time.time() - _cal_cache["at"] < CAL_REFRESH:
        return _cal_cache["events"]
    _cal_cache["at"] = time.time()
    now = datetime.now(MSK)
    own = {v.get("id") for v in _gcal_map().values()}
    per = _cal_cache.setdefault("per", {})
    errors = []
    for cal in dict.fromkeys(cals):
        try:
            per[cal] = (time.time(), gcal.busy_events(cal, now - timedelta(days=7), now + timedelta(days=CAL_DAYS), own))
        except Exception as e:
            errors.append(f"{cal[:24]}: {str(e)[:120]}")
            _note_error("чтение Google Календаря", e)
            if cal in per and time.time() - per[cal][0] > 3600:
                per.pop(cal)
    for cal in list(per):
        if cal not in cals:
            per.pop(cal)
    _cal_cache["events"] = [ev for _, evs in per.values() for ev in evs]
    _cal_cache["error"] = f"{_hhmm()} " + "; ".join(errors) if errors else ""
    return _cal_cache["events"]


# ---------- Google Календарь (24.11, Роман): записи на пробный → события в его календаре ----------
# Ключ события — «дд.мм.гггг ЧЧ:ММ|имя». Новая строка в листе → событие; строку удалили или перенесли время → событие
# бота убираем (только своё, из gcal_map; чужие события календаря бот не трогает). Прошедшие записи не создаём.
# Страховка: если лист вдруг пришёл пустым или пропало сразу много записей — ничего не удаляем, пишем Роману.

_gcal_retry_at = [0.0]
GCAL_MAX_DELETE = 3


def _gcal_map() -> dict:
    try:
        return json.loads(sheets.get_state("gcal_map", "") or "{}")
    except ValueError:
        return {}


def _gcal_desc(b: dict) -> str:
    lines = ["Бесплатный пробный урок, 30 минут, онлайн в Zoom."]
    note = (b.get("Класс/цель") or "").strip()
    phone = (b.get("Телефон") or "").strip()
    chat = (b.get("chat_id") or "").strip()
    if note and note != "—":
        lines.append(f"Класс/цель: {note}")
    if phone and phone != "—":
        lines.append(f"Телефон: {phone}")
    if chat.startswith("u2i-"):
        lines.append(f"Чат Avito: {AVITO_CHAT_URL.format(chat)}")
    zoom = sheets.get_state("zoom_link", "")
    if zoom:
        lines.append(f"Zoom: {zoom}")
    brief = sheets.get_state(f"brief_{chat}", "") if chat else ""
    if brief:  # 16.12, Роман: «делай в календаре пометки» — как бот понял клиента: цель, трудности, пожелания
        lines.append(f"\nЗаметки бота о клиенте: {brief}")
    lines.append("\nСоздано ботом из листа «Записаны на пробный». Перенести или отменить — в таблице: событие "
                 "обновится само.")
    return "\n".join(lines)


def _gcal_title(name: str, note: str) -> str:
    """27.11, Роман: «пиши просто ОГЭ Анастасия — класс и имя». Экзамен, иначе класс (9 — ОГЭ, 10–11 — ЕГЭ),
    иначе короткая пометка из «Класс/цель» («коледж»)."""
    note = (note or "").strip().strip("—").strip()
    name = (name or "клиент").strip()
    low = note.lower()
    m = re.search(r"\b(\d{1,2})\s*-?\s*(?:й\s*)?кл", low)
    if "огэ" in low:
        label = "ОГЭ"
    elif "егэ" in low:
        label = "ЕГЭ"
    elif m and m.group(1) == "9":
        label = "ОГЭ"
    elif m and m.group(1) in ("10", "11"):
        label = "ЕГЭ"
    elif m:
        label = f"{m.group(1)} класс"
    elif note and len(note) <= 20 and "(" not in note:
        label = note
    else:
        label = ""
    return f"{label} {name}".strip()


def gcal_sync(report: bool = True) -> tuple[list, list]:
    cal = sheets.get_state("gcal_id", "")
    if not cal or time.time() < _gcal_retry_at[0]:
        return [], []
    if sheets.get_state("gcal_color", "") != gcal.COLOR_TRIAL + "-title":
        # 27.11: уже созданные события пробных — фиолетовые и с названием «ОГЭ Анастасия»
        try:
            rows = {f"{norm_when(b.get('Когда пробный урок', ''))}|"
                    f"{(b.get('Имя') or '').strip().strip('—').strip().lower()}": b for b in sheets.get_bookings()}
            for k, v in _gcal_map().items():
                b = rows.get(k, {})
                gcal.set_color(cal, v["id"], title=_gcal_title(v.get("name") or b.get("Имя", ""),
                                                               b.get("Класс/цель", "")))
            sheets.set_state("gcal_color", gcal.COLOR_TRIAL + "-title")
        except Exception as e:
            _note_error("Google Календарь: цвет и названия событий", e)
    now = datetime.now(MSK)
    current = {}
    for b in sheets.get_bookings():
        when = norm_when(b.get("Когда пробный урок", ""))
        dt = _parse_msk(when)
        name = (b.get("Имя") or "").strip().strip("—").strip()
        if not dt or not now - timedelta(hours=12) <= dt <= now + timedelta(days=120):
            continue
        current[f"{when}|{name.lower()}"] = (dt, name, b)
    mp = _gcal_map()
    created, removed = [], []
    try:
        for key, (dt, name, b) in current.items():  # 16.12: отменённый пробный — пометка в календаре, а не удаление
            if _cancelled(b) and key in mp and not mp[key].get("x"):
                gcal.set_color(cal, mp[key]["id"], "8", title="❌ отменил · " + _gcal_title(name, b.get("Класс/цель") or ""))
                mp[key]["x"] = 1
                sheets.set_state("gcal_map", json.dumps(mp, ensure_ascii=False))
                removed.append(f"• {dt:%d.%m %H:%M} {name} — пометил «❌ отменил»")
        for key, (dt, name, b) in sorted(current.items(), key=lambda x: x[1][0]):
            if key in mp or dt < now or _cancelled(b):
                continue
            title = _gcal_title(name, b.get("Класс/цель") or "")
            mp[key] = {"id": gcal.create_event(cal, dt, title, _gcal_desc(b)), "when": f"{dt:%d.%m.%Y %H:%M}",
                       "name": name}
            sheets.set_state("gcal_map", json.dumps(mp, ensure_ascii=False))
            created.append(f"• {dt:%d.%m %H:%M} {name}")
        gone = [(k, v) for k, v in mp.items() if k not in current and (_parse_msk(v["when"]) or now) > now]
        if gone and (not current or len(gone) > GCAL_MAX_DELETE):
            if sheets.get_state("gcal_warn", "") != str(sorted(k for k, _ in gone)):
                sheets.set_state("gcal_warn", str(sorted(k for k, _ in gone)))
                tg.send_message(ADMIN_ID, "📆 Из таблицы пропали сразу несколько записей на пробный ("
                                + ", ".join(f"{v['when'][:5]} {v['when'][11:]} {v.get('name', '')}" for _, v in gone)
                                + ") — похоже на сбой чтения листа. На всякий случай события в Google Календаре "
                                  "не удаляю — уберите их сами, если записи правда отменены.")
        else:
            for k, v in gone:
                gcal.delete_event(cal, v["id"])
                mp.pop(k)
                sheets.set_state("gcal_map", json.dumps(mp, ensure_ascii=False))
                removed.append(f"• {v['when'][:5]} {v['when'][11:]} {v.get('name', '')}")
        old = [k for k, v in mp.items() if (_parse_msk(v["when"]) or now) < now - timedelta(days=30)]
        if old:
            for k in old:
                mp.pop(k)
            sheets.set_state("gcal_map", json.dumps(mp, ensure_ascii=False))
    except Exception as e:
        _gcal_retry_at[0] = time.time() + 600  # не долбим API каждую минуту
        _note_error("Google Календарь", e)
        if sheets.get_state("gcal_alert_day", "") != today_str():
            sheets.set_state("gcal_alert_day", today_str())
            tg.send_message(ADMIN_ID, f"⚠️ Не получилось обновить Google Календарь: {str(e)[:300]}")
    if report and (created or removed):
        tg.send_message(ADMIN_ID, "📆 Google Календарь:"
                        + (("\nДобавил пробные:\n" + "\n".join(created)) if created else "")
                        + (("\nУбрал или пометил:\n" + "\n".join(removed)) if removed else ""))
    return created, removed


def _gcal_command(arg: str) -> None:
    email = gcal.service_email()
    if arg[:1] in "+-" and arg[1:].strip():  # /gcal + ID — ещё один календарь только для занятого времени
        cal, extra = arg[1:].strip().split()[0], _gcal_read_ids()
        if arg[0] == "-":
            sheets.set_state("gcal_read", json.dumps([x for x in extra if x != cal]))
            _cal_cache["at"] = 0
            tg.send_message(ADMIN_ID, "📆 Этот календарь больше не учитываю.")
            return
        try:
            title = gcal.check_access(cal)
        except Exception as e:
            tg.send_message(ADMIN_ID, f"📆 Не вижу календарь {cal}: {str(e)[:250]}\n\nОткройте его для {email} "
                                      "(достаточно «Просматривать все сведения о мероприятиях»).")
            return
        sheets.set_state("gcal_read", json.dumps(extra + ([cal] if cal not in extra else [])))
        _cal_cache["at"] = 0
        n = len([1 for _ in _calendar_busy()])
        tg.send_message(ADMIN_ID, f"📆 Учитываю календарь «{title}»: в его события клиентам время не предлагаю. "
                                  f"Всего вижу занятых событий: {n}. /gcal - {cal} — перестать учитывать.")
        return
    if arg.lower() == "off":
        sheets.set_state("gcal_id", "")
        tg.send_message(ADMIN_ID, "📆 Больше не добавляю пробные в Google Календарь. Уже созданные события остались.")
        return
    if not arg:
        cal = sheets.get_state("gcal_id", "")
        tg.send_message(ADMIN_ID, (f"📆 Пробные добавляю в календарь {cal}." if cal else "📆 Google Календарь не подключён.")
                        + "\n\nКак подключить:\n1. В Google Календаре: настройки нужного календаря → «Открыть доступ» → "
                          f"добавить {email} с правом «Вносить изменения в мероприятия».\n"
                          "2. Там же, «Интеграция календаря» → скопировать «Идентификатор календаря» "
                          "(у основного календаря это ваш адрес Gmail).\n3. Прислать сюда: /gcal идентификатор\n\n"
                          "Ещё календари, в чьи события не предлагать время (например «Учеба»): /gcal + идентификатор "
                          "(доступ — «Просматривать все сведения о мероприятиях»).\n"
                          + (f"Сейчас учитываю ещё: {', '.join(_gcal_read_ids())}\n" if _gcal_read_ids() else "")
                          + "/gcal off — перестать добавлять пробные.")
        return
    cal = arg.split()[0]
    try:
        title = gcal.check_access(cal)
    except Exception as e:
        tg.send_message(ADMIN_ID, f"📆 Не получилось подключить календарь {cal}: {str(e)[:300]}\n\n"
                                  f"Проверьте, что календарь открыт для {email} с правом «Вносить изменения в мероприятия».")
        return
    sheets.set_state("gcal_id", cal)
    _gcal_retry_at[0] = 0
    created, _ = gcal_sync(report=False)
    tg.send_message(ADMIN_ID, f"📆 Подключил календарь «{title}». Теперь каждая запись на пробный из таблицы сама "
                              "появляется в нём (30 минут, с классом, чатом Avito и ссылкой Zoom); перенесли или удалили "
                              "строку — событие обновится."
                    + (("\n\nДобавил будущие пробные:\n" + "\n".join(created)) if created else
                       "\n\nБудущих пробных в таблице сейчас нет."))


# ---------- /schedule (23.11): неделя картинкой «как в Google Календаре» ----------

def _schedule_week(offset: int = 0):
    """Свободные окна и записанные пробные на неделю (пн–вс), offset — сколько недель вперёд."""
    now = datetime.now(MSK)
    monday = now.date() - timedelta(days=now.weekday()) + timedelta(weeks=offset)
    days = [monday + timedelta(days=i) for i in range(7)]
    booked = booked_set()
    taken = [t for t in (_parse_msk(b) for b in booked) if t]
    free = {d: _free_on(d, now, booked, taken) for d in days}
    busy = {}
    for ev in _calendar_busy():
        s, e = ev["start"].astimezone(MSK), ev["end"].astimezone(MSK)
        if monday <= s.date() <= days[-1]:
            busy.setdefault(s.date(), []).append((s, min(e, datetime.combine(s.date(), datetime.max.time(), MSK)),
                                                  ev["title"]))
    trials = {}
    for b in sheets.get_bookings():
        dt = _parse_msk(norm_when(b.get("Когда пробный урок", "")))
        if dt and monday <= dt.date() <= days[-1]:
            note = (b.get("Класс/цель") or "").strip().strip("—").strip()
            trials.setdefault(dt.date(), []).append((dt, (b.get("Имя") or "").strip().strip("—").strip(), note))
    return monday, now, free, trials, busy


def _schedule_caption(monday, free: dict, trials: dict) -> str:
    lines = [f"🗓 Пробные · {calendar_image.week_title(monday)}"]
    for i in range(7):
        d = monday + timedelta(days=i)
        blocks = calendar_image.free_blocks(free.get(d, []))
        parts = [f"{calendar_image._hm(s)}–{calendar_image._hm(e)}" if e - s > 30 else calendar_image._hm(s)
                 for s, e in blocks]
        booked = ", ".join(f"{dt:%H:%M} {name}".strip() for dt, name, _ in sorted(trials.get(d, [])))
        if parts or booked:
            lines.append(f"{WEEKDAY_SHORT[d.weekday()].capitalize()} {d:%d.%m}: "
                         + (", ".join(parts) if parts else "свободных нет")
                         + (f" · 📌 {booked}" if booked else ""))
    if len(lines) == 1:
        lines.append("На этой неделе свободных окон нет.")
    return "\n".join(lines)


def send_schedule(chat_id: int, offset: int = 0) -> None:
    monday, now, free, trials, busy = _schedule_week(offset)
    if chat_id != ADMIN_ID:  # помощникам — без названий личных событий Романа
        busy = {d: [(s, e, "Занято") for s, e, _ in evs] for d, evs in busy.items()}
    caption = _schedule_caption(monday, free, trials)
    nav = [("◀ Пред. неделя", f"sch:{offset - 1}")] if offset > 0 else []
    nav += [("След. неделя ▶", f"sch:{offset + 1}")] if offset < 4 else []
    try:
        png = calendar_image.render_week(monday, now, free, trials, busy)
        tg.send_photo(chat_id, png, caption, tg.inline_keyboard(nav) if nav else None)
    except Exception as e:  # картинка не получилась — хотя бы текстом
        _note_error("картинка расписания", e)
        tg.send_direct(chat_id, caption, tg.inline_keyboard(nav) if nav else None)


def free_slots_today(exclude: frozenset = frozenset()) -> list[str]:
    return (schedule(exclude) or {}).get(datetime.now(MSK).date(), [])


def _build_variants(name: str, client_text: str, a: dict, own: frozenset = frozenset()) -> list[str]:
    return generate_variants(name, client_text, ", ".join(free_slots_today(own)), a, booked_set(own),
                             sheets.get_state("price_hint", ""), sheets.get_state("zoom_link", ""),
                             schedule=schedule(own))


def parse_week(text: str) -> dict:
    """«ср 14:00-16:00, 18:30-22:00 / вт 21:30 / чт 14-16, 19, 19:30 / сб 11-22» → {2: "...", 1: "...", ...}.
    Одиночное время — одно окно на 30 минут; «14-16» понимаем как 14:00-16:00."""
    names = {"пн": 0, "пон": 0, "вт": 1, "втор": 1, "ср": 2, "сред": 2, "чт": 3, "чет": 3, "пт": 4, "пят": 4,
             "сб": 5, "суб": 5, "вс": 6, "вос": 6}
    pattern = r"(?<![а-яё])(пн|понедельн\w*|вт|вторн\w*|ср|сред\w*|чт|четв\w*|пт|пятн\w*|сб|суббот\w*|вс|воскрес\w*)(?![а-яё])"
    parts = re.split(pattern, text.lower())
    result = {}
    for i in range(1, len(parts) - 1, 2):
        key = next((v for k, v in names.items() if parts[i].startswith(k)), None)
        body = parts[i + 1]
        if key is None:
            continue
        body = re.sub(r"(?<![:.\d])(\d{1,2})\s+(00|30)(?![:.\d])", r"\1:\2", body)  # «19 30» → 19:30
        body = re.sub(r"(?<![:.\d])(\d{1,2})(?![:.\d])", r"\1:00", body)  # «с 14 до 16» → 14:00 … 16:00
        body = re.sub(r"(\d{1,2}[:.]\d{2})\s*(?:-|–|—|до)\s*(\d{1,2}[:.]\d{2})", r"\1-\2", body.replace("с ", " "))
        windows = []
        for m in re.finditer(r"(\d{1,2}[:.]\d{2})(?:-(\d{1,2}[:.]\d{2}))?", body):
            start = m.group(1).replace(".", ":").zfill(5)
            if m.group(2):
                windows.append(f"{start}-{m.group(2).replace('.', ':').zfill(5)}")
            else:
                h, mm = map(int, start.split(":"))
                end = h * 60 + mm + 30
                windows.append(f"{start}-{end // 60:02d}:{end % 60:02d}")
        if windows:
            result[key] = ", ".join(windows)
    return result


def week_text(week: dict) -> str:
    return "\n".join(f"{WEEKDAY_SHORT[d]}: {week[d]}" for d in sorted(week)) or "не задано"


def _save_meta(row_id: str, a: dict, own: frozenset = frozenset()) -> None:
    """Что пригодится при отправке: о каком времени договорились (для записи на пробный) и телефон."""
    book = ""
    if a.get("confirmed"):
        d, hhmm = a["confirmed"]
        key = booking_key(d or datetime.now(MSK).date(), hhmm)
        book = "" if key in booked_set(own) else key
    sheets.set_state(f"meta_{row_id}", json.dumps({"book": book, "phone": a.get("phone") or ""}, ensure_ascii=False))


def _note_error(where: str, err) -> None:
    _stats["errors"] = (_stats["errors"] + [f"{_hhmm()} {where}: {tg.clean_error(err)[:200]}"])[-5:]


# ---------- кто пишет клиенту: бот или человек (23.11, Роман) ----------
# «Если есть уже не твой ответ — эту заявку не трогаешь»: Светлана (менеджер) и Роман иногда отвечают клиенту
# прямо в Avito, а бот потом отвечал ещё раз, и клиент путался. Avito не различает, кто писал (автор у всех
# сообщений — аккаунт Романа), поэтому бот запоминает номер каждого своего сообщения (state bs_{чат}). Исходящее
# сообщение, которого бот не отправлял, — значит, пишет человек: чат попадает в human_chats навсегда, и бот в нём
# больше сам не отвечает и не напоминает (карточки Роману приходят как раньше, кнопки работают — это решение Романа).
# Сообщения до запуска этой проверки (bot_sent_since) разобраны один раз вручную и тоже лежат в human_chats.

def _text_hash(text: str) -> str:
    return hashlib.md5(re.sub(r"\s+", " ", text or "").strip().lower().encode("utf-8")).hexdigest()[:12]


def _avito_send(user_id: int, chat_id: str, text: str) -> dict:
    """Все сообщения бота клиентам — только здесь: так бот знает, какие сообщения в чате его."""
    try:
        res = avito_client.send_message(user_id, chat_id, text) or {}
    except Exception as e:
        if "402" in str(e):
            _locked[chat_id] = time.time()
        raise
    key = f"bs_{chat_id[:24]}"
    try:
        mine = json.loads(sheets.get_state(key, "") or "[]")
    except ValueError:
        mine = []
    mine = [x for x in mine if time.time() - x[1] < 30 * 86400][-40:]
    mine.append([res.get("id", "") if isinstance(res, dict) else "", time.time(), _text_hash(text)])
    sheets.set_state(key, json.dumps(mine))
    return res


def _human_chats() -> dict:
    try:
        return json.loads(sheets.get_state("human_chats", "") or "{}")
    except ValueError:
        return {}


def _human_text(chat_id: str, dialog: list[dict]) -> str:
    """Писал ли клиенту в этом чате человек (не бот). Возвращает, что и когда, или ""."""
    human = _human_chats()
    if chat_id in human:
        return human[chat_id]
    try:
        since = float(sheets.get_state("bot_sent_since", "") or 0)
    except ValueError:
        since = 0
    if not since:
        return ""
    try:
        mine = json.loads(sheets.get_state(f"bs_{chat_id[:24]}", "") or "[]")
    except ValueError:
        mine = []
    ids, hashes = {x[0] for x in mine if x[0]}, {x[2] for x in mine}
    for m in dialog:
        if (m["direction"] == "out" and not m.get("system") and m["text"].strip() and m["created"] >= since
                and m.get("id") not in ids and _text_hash(m["text"]) not in hashes):
            reason = f"{datetime.fromtimestamp(m['created'], MSK):%d.%m %H:%M} «{m['text'].strip()[:80]}»"
            human[chat_id] = reason
            sheets.set_state("human_chats", json.dumps(human, ensure_ascii=False))
            return reason
    return ""


HUMAN_WHY = "в этом чате клиенту уже отвечали вы или Светлана — бот сам не пишет, переписку ведёте вы"
# 24.11, Роман: «да, через 15 минут» — если в «человеческом» чате клиенту никто не ответил 15 минут, отвечает бот
HUMAN_WAIT = 15 * 60


# ---------- карточки ----------

HISTORY_ON_CARD = 8


# 03.12: Avito закрыл API мессенджера без подписки — примерно на половину чатов отвечает 402 «Перейдите на подписку
# с API мессенджера, чтобы получить доступ к чатам». В таком чате бот не может ни прочитать переписку, ни написать:
# не отвечаем по одному последнему сообщению, а говорим Роману ответить самому (и даём текст напоминания).
_locked = {}  # chat_id -> когда Avito ответил 402
LOCKED_STUB = "Перейдите на подписку с API мессенджера"
LOCKED_WHY = ("🔒 Avito не даёт боту доступ к этому чату — нужна подписка «API мессенджера». Бот видит только последнее "
              "сообщение и не может ответить. Ответьте клиенту сами в Avito: ")


def _is_locked(chat_id: str) -> bool:
    return time.time() - _locked.get(chat_id, 0) < 3600


def _load_dialog(user_id: int, chat_id: str) -> list[dict]:
    """Переписка с клиентом из Avito, от старых сообщений к новым (системные помечены)."""
    try:
        raw = avito_client.get_messages(user_id, chat_id, limit=40).get("messages", [])
    except Exception as e:
        if "402" in str(e):
            _locked[chat_id] = time.time()
        _note_error("переписка Avito", e)
        return []
    _locked.pop(chat_id, None)
    return [{"direction": m.get("direction"), "text": (m.get("content") or {}).get("text") or "",
             "created": m.get("created", 0), "system": m.get("type") == "system", "id": m.get("id", "")}
            for m in reversed(raw)]


def _history_lines(dialog: list[dict], name: str) -> str:
    msgs = [m for m in dialog if m["text"].strip() and not m.get("system")][-HISTORY_ON_CARD:]
    lines = []
    for m in msgs:
        when = datetime.fromtimestamp(m["created"], MSK).strftime("%d.%m %H:%M")
        who = f"👤 {name}" if m["direction"] == "in" else "🧑‍🏫 Вы"
        text = m["text"].strip().replace("\n", " ")
        lines.append(f"{when} {who}: {text[:180] + '…' if len(text) > 180 else text}")
    return "\n".join(lines)


def _card_text(v: dict, dialog: list[dict] | None = None, phone: str | None = None,
               title: str = "Новое сообщение на Avito") -> str:
    history = _history_lines(dialog or [], v["Имя"])
    return (
        f"{title}\n"
        f"От: {v['Имя']} ({v['Город']})\n"
        f"Категория: {v['Категория']}\n"
        + (f"📞 Телефон из переписки: {phone}\n" if phone else "")
        + f"Пишет сейчас: {v['Сообщение клиента']}\n\n"
        + (f"Переписка (последние сообщения):\n{history}\n\n" if history else "")
        + f"Черновик ответа:\n{v['Черновик ответа']}"
    )


def _retire_old_cards(row_id: str, old_card_id: str | None) -> None:
    """Клиент написал ещё раз: кнопки старой карточки и экрана вариантов больше не нужны."""
    note = tg.inline_keyboard([("↪️ Клиент написал ещё — новая карточка ниже", "noop")])
    for msg_id in {old_card_id, _variant_msgs.pop(row_id, None)}:
        if msg_id:
            tg.edit_message_reply_markup(ADMIN_ID, int(msg_id), note)


def _sent_card_text(v: dict, sent_text: str) -> str:
    return (
        f"✅ ОТПРАВЛЕНО КЛИЕНТУ в {_hhmm()}\n\n"
        f"{v['Имя']} ({v['Город']}) писал(а):\n{v['Сообщение клиента']}\n\n"
        f"Ваш ответ:\n{sent_text}"
    )


def _card_buttons(row_id: str) -> dict:
    return tg.keyboard_rows([[("✅ Отправить", f"send:{row_id}"), ("❌ Исправить", f"edit:{row_id}")],
                             [_book_button(row_id)]])


def _book_button(row_id: str) -> tuple[str, str]:
    return ("📅 Записать на пробный", f"bk:{row_id}")


def _book_only(row_id: str, note: tuple[str, str] | None = None) -> dict:
    return tg.keyboard_rows(([[note]] if note else []) + [[_book_button(row_id)]])


# ---------- варианты ответа ----------

def _variants_for(row_id: str, values: dict) -> list[str]:
    stored = sheets.get_state(f"var_{row_id}", "")
    if stored:
        return json.loads(stored)
    variants = generate_variants(values["Имя"], values["Сообщение клиента"], today_slots())
    sheets.set_state(f"var_{row_id}", json.dumps(variants, ensure_ascii=False))
    return variants


def _variant_screen(row_id: str, name: str, variants: list[str], idx: int) -> tuple[str, dict]:
    n = len(variants)
    text = f"Ответ для {name} — вариант {idx + 1} из {n}:\n\n{variants[idx]}"
    markup = tg.keyboard_rows([
        [("◀️", f"nav:{row_id}:{(idx - 1) % n}"), (f"{idx + 1}/{n}", "noop"), ("▶️", f"nav:{row_id}:{(idx + 1) % n}")],
        [("✅ Отправить этот вариант", f"sv:{row_id}:{idx}")],
        [("✍️ Написать свой текст", f"own:{row_id}")],
    ])
    return text, markup


def _stale_reason(text: str, v: dict, row_id: str) -> str:
    """Почему черновик нельзя отправлять как есть: время в нём уже прошло. Пустая строка — можно.
    Черновик готовится в момент прихода сообщения, а нажать «Отправить» могут через несколько часов."""
    now = datetime.now(MSK)
    try:
        meta = json.loads(sheets.get_state(f"meta_{row_id}", "") or "{}")
    except ValueError:
        meta = {}
    if ZOOM_MARK in text and meta.get("book"):
        when = datetime.strptime(meta["book"], "%d.%m.%Y %H:%M").replace(tzinfo=MSK)
        if when < now:
            return f"это запись на {meta['book']}, а это время уже прошло"
    if "сегодня" in text.lower():
        # 24.11: «сегодня в 21:30 или завтра в 12:00» — 12:00 относится к завтра. Раньше бот считал сегодняшними
        # все времена в тексте, где есть слово «сегодня», и не отправил Кристине ответ DeepSeek («12:00 прошло»).
        times = _today_times(text)
        drafted_today = _same_day(v.get("Дата", ""), today_str())
        if times and not drafted_today:
            return f"черновик писался {v.get('Дата')}, и «сегодня в {times[0]}» уже не про сегодня"
        past = [t for t in times if is_past(now.date(), t.zfill(5), now, margin_min=0)]
        if past:
            return f"время {', '.join(past)} сегодня уже прошло"
    return ""


_DAY_WORD_RE = re.compile(r"сегодня|послезавтра|завтра|понедельник|вторник|сред[уае]|четверг|пятниц|суббот|"
                          r"воскресен|\b\d{1,2}\s+(?:ноябр|декабр|январ|феврал|март|апрел|ма[яй]|июн|июл|август|"
                          r"сентябр|октябр)", re.I)


def _today_times(text: str) -> list[str]:
    """Времена, которые в тексте относятся к «сегодня»: ближайшее слово дня перед временем — «сегодня»
    (а если перед временем дня нет — ближайшее после него)."""
    days = [(m.start(), m.group(0).lower()) for m in _DAY_WORD_RE.finditer(text)]
    out = []
    for m in TIME_RE.finditer(text):
        before = [w for p, w in days if p < m.start()]
        after = [w for p, w in days if p > m.start()]
        word = before[-1] if before else (after[0] if after else "")
        if word == "сегодня":
            out.append(m.group(0).replace(".", ":"))
    return out


def _refuse_if_stale(cq_id: str, text: str, v: dict, row_id: str) -> bool:
    reason = _stale_reason(text, v, row_id)
    if not reason:
        return False
    tg.answer_callback_query(cq_id, "Не отправил — время в черновике устарело")
    tg.send_message(ADMIN_ID, f"⚠️ Не отправил {v['Имя']}: {reason}.\n"
                              "Нажмите «❌ Исправить» — перечитаю переписку и предложу актуальное время.")
    return True


def _is_sent(v: dict) -> bool:
    return v["Статус"].startswith("отправлено")


def _send_to_client(user_id: int, row_id: str, text: str, status: str) -> bool:
    """Отправляет клиенту и всегда явно сообщает Роману результат: карточка становится «✅ ОТПРАВЛЕНО» или приходит «❌ НЕ ОТПРАВЛЕНО»."""
    contact = sheets.get_contact_by_id(row_id)
    if not contact:
        tg.send_message(ADMIN_ID, "❌ НЕ ОТПРАВЛЕНО: не нашёл эту заявку в таблице.")
        return False
    v = contact["values"]
    if _is_sent(v):
        tg.send_message(ADMIN_ID, f"Клиенту {v['Имя']} уже отправлено раньше — второй раз не отправляю.")
        return False
    try:
        _avito_send(user_id, v["chat_id"], text)
    except Exception as e:
        _note_error("отправка в Avito", e)
        sheets.update_contact_status(row_id, f"ошибка: {str(e)[:100]}")
        tg.send_message(
            ADMIN_ID,
            f"❌ НЕ ОТПРАВЛЕНО клиенту {v['Имя']}.\nПричина: {str(e)[:200]}\n\n"
            "Нажмите кнопку ещё раз через минуту или ответьте клиенту прямо в Avito.",
        )
        return False

    # клиент уже получил сообщение: сразу помечаем это в памяти, чтобы повторное нажатие не отправило второй раз,
    # даже если Telegram сейчас недоступен. Затем показываем результат, затем медленная запись в таблицу.
    sheets.mark_status_cached(row_id, status, text)
    try:
        _show_sent(row_id, v, text)
    finally:
        sheets.update_contact_status(row_id, status, new_draft=text)
        lead = _amo_lead(row_id)
        if lead:
            who = "Бот ответил сам" if "бот сам" in status else "Ответ из Telegram"
            if not _amo_safe("чат в сделке", amo_crm.has_chat, lead):
                _amo_safe("ответ клиенту", amo_crm.note, lead, f"{who} в Avito:\n{text}")
        if ZOOM_MARK in text:
            _log_trial_booking(row_id, v, text)
        else:
            _apply_ai_cancel(row_id, v)
    return True


def _apply_ai_cancel(row_id: str, v: dict) -> None:
    """Ответ на отказ ушёл — отменяем пробный: «Отменил (бот)» в «Результат», окно свободно, в календаре пометка."""
    try:
        meta = json.loads(sheets.get_state(f"meta_{row_id}", "") or "{}")
    except ValueError:
        return
    when = meta.pop("cancel", "")
    if not when:
        return
    sheets.set_state(f"meta_{row_id}", json.dumps(meta, ensure_ascii=False))
    try:
        ok = sheets.update_booking(v["chat_id"], when, {"Результат": f"Отменил (бот, {_now()[:5]})"}, norm_when)
    except Exception as e:
        ok = False
        _note_error("отмена пробного", e)
    tg.send_message(ADMIN_ID, f"❌ {v['Имя']} ({v['Город']}) отказался от пробного {when}. "
                    + ("Отметил «Отменил» в листе «Записаны на пробный», окно снова свободно, в календаре пометка."
                       if ok else "Не нашёл строку в листе «Записаны на пробный» — отметьте отмену сами."))


def _log_trial_booking(row_id: str, v: dict, text: str = "") -> None:
    """Ушла ссылка на Zoom — значит, человек записан: заносим в «Записаны на пробный», окно становится занятым."""
    try:
        meta = json.loads(sheets.get_state(f"meta_{row_id}", "") or "{}")
    except ValueError:
        meta = {}
    # 25.11, Роман: «обязательно записывай в таблицу». Окно бот запоминает, когда готовит ответ; если не запомнил
    # (ответ написали руками в Telegram), берём день и время из самого сообщения со ссылкой
    guess = _time_in_text(text, datetime.now(MSK)) if text and not meta.get("book") else None
    when = meta.get("book") or (f"{guess:%d.%m.%Y %H:%M}" if guess else "время не определил — уточните в таблице")
    moved = meta.pop("move_from", "")
    if moved and when[:2].isdigit():
        try:
            if sheets.update_booking(v["chat_id"], moved, {"Когда пробный урок": when, "Дата и время": _now()[:16]},
                                     norm_when):
                moved = f"перенёс с {moved}"
            else:
                moved = ""
        except Exception as e:
            _note_error("перенос пробного", e)
            moved = ""
    if moved:
        row_note = f"В листе «Записаны на пробный» {moved} — событие в календаре обновится само."
    elif when in _own_keys(v["chat_id"], v["Имя"]):
        row_note = "Эта запись уже есть в листе «Записаны на пробный» — вторую строку не добавлял."
    else:
        try:
            _log_booking(v["Имя"], meta.get("phone") or "—", v["chat_id"], when, v["Категория"])
            row_note = "Строка добавлена в лист «Записаны на пробный»."
        except Exception as e:
            _note_error("запись в лист «Записаны на пробный»", e)
            tg.send_message(ADMIN_ID, f"❌ Записал {v['Имя']} ({v['Город']}) на {when}, но НЕ смог внести строку в лист "
                                      f"«Записаны на пробный»: {tg.clean_error(e)[:150]}\nВнесите её вручную — иначе "
                                      "не будет напоминаний и окно останется свободным.")
            row_note = ""
    meta["book"] = ""
    sheets.set_state(f"meta_{row_id}", json.dumps(meta, ensure_ascii=False))

    _amo_safe("запись на пробный", _amo_set_booked, row_id, v, meta.get("phone"), when, "Ссылка Zoom отправлена.")
    tg.send_message(ADMIN_ID, f"📅 Записал на пробный: {v['Имя']} ({v['Город']}) — {when}"
                              + (f", тел. {meta['phone']}" if meta.get("phone") else "")
                              + (f"\n{row_note}" if row_note else ""))


def _amo_set_booked(row_id: str, v: dict, phone: str | None, when: str, how: str) -> int:
    """Сделка клиента (строка «Обращений» row_id) → «Назначен пробный урок», заметка и «· пробный …» в комментарии.
    Сделку не создаём: её заводит интеграция Avito ↔ amoCRM; не нашли — одно сообщение Роману."""
    if sheets.get_state(f"amo_skip_{row_id}", ""):
        return 0  # Роман попросил этого клиента в amoCRM не добавлять
    lead = _amo_lead(row_id)
    if not lead:
        lead = amo_crm.find_lead(v["Имя"], phone, _amo_first_note(v["Имя"], v["Город"], v["Категория"], v["chat_id"], ""),
                                 stage="booked", client_text=v.get("Сообщение клиента", ""), taken=_amo_taken(),
                                 city=v.get("Город", ""))
        _amo_save_log()
        if not lead:
            tg.send_message(ADMIN_ID, f"📇 Не нашёл в amoCRM сделку {v['Имя']} от интеграции Avito — этап "
                                      "«Назначен пробный урок» не поставил. Если сделка есть, поставьте его вручную.")
            return 0
        sheets.set_state(f"amo_{row_id}", str(lead))
    amo_crm.advance(lead, "booked")
    amo_crm.note(lead, f"Записан на пробный урок: {when} (мск). {how}")
    written = _amo_written(row_id)
    base = written.get("Комментарий", "").split(" · пробный ")[0]
    _amo_save_written(row_id, amo_crm.fill_fields(lead, None, None, (base + " · " if base else "")
                                                  + f"пробный {when}", written))
    return lead


def _show_sent(row_id: str, v: dict, text: str) -> None:
    if v.get("telegram_msg_id"):
        try:
            tg.edit_message_text(ADMIN_ID, int(v["telegram_msg_id"]), _sent_card_text(v, text), _book_only(row_id))
        except Exception:
            tg.send_message(ADMIN_ID, _sent_card_text(v, text))
    else:
        tg.send_message(ADMIN_ID, _sent_card_text(v, text))
    screen_id = _variant_msgs.pop(row_id, None)
    if screen_id:
        try:
            tg.edit_message_text(ADMIN_ID, screen_id, f"✅ Отправлено клиенту {v['Имя']} — см. карточку выше.",
                                 {"inline_keyboard": []})
        except Exception:
            pass


# ---------- запись на пробный кнопками (23.11, Роман: вместо ручного ввода строки в таблицу) ----------
# «📅 Записать на пробный» в карточке или /book → день → время из свободных окон (или своё) → «Записать и отправить
# ссылку» / «Только внести запись». Бот сам: строка в «Записаны на пробный» (chat_id, время в нужном формате),
# этап в amoCRM, подтверждение клиенту со ссылкой Zoom, потом напоминания за 3 часа и за 30 минут.

def _book_day_label(d, today) -> str:
    if d == today:
        return "Сегодня"
    if d == today + timedelta(days=1):
        return "Завтра"
    return f"{WEEKDAY_SHORT[d.weekday()]} {d:%d.%m}"


def _future_booking(v: dict) -> str:
    """Ближайшая будущая запись этого клиента (по chat_id) — «25.11.2026 17:30» или ""."""
    now = datetime.now(MSK)
    times = sorted(w for b in sheets.get_bookings() if (b.get("chat_id") or "").strip() == v.get("chat_id")
                   for w in [_parse_msk(norm_when(b.get("Когда пробный урок", "")))] if w and w > now)
    return f"{times[0]:%d.%m.%Y %H:%M}" if times else ""


def _book_days_screen(row_id: str, v: dict) -> tuple[str, dict]:
    today = datetime.now(MSK).date()
    sched = schedule() or {}
    days = [(_book_day_label(d, today) + f" ({len(sched[d])})", f"bkd:{row_id}:{d:%d%m%Y}")
            for d in sorted(sched) if sched[d]]
    rows = [days[i:i + 2] for i in range(0, len(days), 2)]
    rows.append([("✍️ Другое время", f"bkown:{row_id}"), ("✖️ Отмена", f"bkx:{row_id}")])
    cur = _future_booking(v)
    text = (f"📅 Запись на пробный: {v['Имя']} ({v['Город']})\n"
            + (f"Уже записан(а) на {cur} — новая запись заменит её в напоминаниях (старую строку удалите из "
               "листа, чтобы окно освободилось).\n" if cur else "")
            + ("Выберите день (в скобках — свободных окон):" if days
               else "Свободных окон в расписании нет — нажмите «✍️ Другое время»."))
    return text, tg.keyboard_rows(rows)


def _book_times_screen(row_id: str, v: dict, d) -> tuple[str, dict]:
    times = (schedule() or {}).get(d, [])
    btn = [(t, f"bkt:{row_id}:{d:%d%m%Y}{t.replace(':', '')}") for t in times]
    rows = [btn[i:i + 4] for i in range(0, len(btn), 4)]
    rows.append([("◀️ Другой день", f"bk:{row_id}:e"), ("✍️ Другое время", f"bkown:{row_id}")])
    label = _book_day_label(d, datetime.now(MSK).date()).lower()
    return (f"📅 {v['Имя']} ({v['Город']}): {label} — выберите время" if times
            else f"📅 {label}: свободных окон уже нет"), tg.keyboard_rows(rows)


def _book_client_text(dt: datetime) -> str:
    return (confirm_block(sheets.get_state("zoom_link", ""))
            + f"\n\nЖду вас {day_label(dt.date(), datetime.now(MSK).date())} в {dt:%H:%M} мск!")


def _book_confirm_screen(row_id: str, v: dict, dt: datetime) -> tuple[str, dict]:
    key = f"{dt:%d%m%Y%H%M}"
    zoom = ZOOM_MARK in sheets.get_state("zoom_link", "")
    taken = f"{dt:%d.%m.%Y %H:%M}" in booked_set()
    text = (f"📅 Запись на пробный: {v['Имя']} ({v['Город']}) — {day_label(dt.date(), datetime.now(MSK).date())} "
            f"в {dt:%H:%M}. Записываю?"
            + ("\n⚠️ На это время уже есть запись." if taken else "")
            + (f"\n\nКлиенту в Avito уйдёт:\n«{_book_client_text(dt)}»" if zoom
               else "\n\n⚠️ Ссылка Zoom не задана (/zoom) — могу только внести запись, без сообщения клиенту."))
    rows = ([[("✅ Записать и отправить ссылку", f"bko:{row_id}:{key}:1")]] if zoom else []) + [
        [("📋 Только внести запись", f"bko:{row_id}:{key}:0")],
        [("◀️ Назад", f"bkd:{row_id}:{dt:%d%m%Y}"), ("✖️ Отмена", f"bkx:{row_id}")]]
    return text, tg.keyboard_rows(rows)


def _parse_book_time(text: str, now: datetime) -> datetime | None:
    """«25.11 17:30», «25.11.2026 в 17.30», «завтра в 18:00», «25 ноября 17:30», «18:30» (ближайшее)."""
    m = re.search(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?\s*(?:в\s*)?(\d{1,2})[:.,](\d{2})", text)
    if m:
        d, mo, y, h, mi = m.groups()
        year = (int(y) + (2000 if len(y) == 2 else 0)) if y else now.year
        try:
            dt = datetime(year, int(mo), int(d), int(h), int(mi), tzinfo=MSK)
        except ValueError:
            return None
        if not y and dt < now - timedelta(days=7):
            dt = dt.replace(year=dt.year + 1)
        return dt
    return _time_in_text(re.sub(r"(\d{1,2}),(\d{2})", r"\1:\2", text), now)


def _book_do(user_id: int, row_id: str, v: dict, dt: datetime, send: bool, message_id: int) -> None:
    now = datetime.now(MSK)
    when = f"{dt:%d.%m.%Y %H:%M}"
    if dt < now - timedelta(minutes=5):
        tg.edit_message_text(ADMIN_ID, message_id, f"⚠️ {when} уже прошло — выберите другое время.",
                             _book_only(row_id))
        return
    if any((b.get("chat_id") or "").strip() == v["chat_id"] and norm_when(b.get("Когда пробный урок", "")) == when
           for b in sheets.get_bookings()):
        tg.edit_message_text(ADMIN_ID, message_id, f"✅ {v['Имя']} уже записан(а) на {when}.", {"inline_keyboard": []})
        return
    try:
        meta = json.loads(sheets.get_state(f"meta_{row_id}", "") or "{}")
    except ValueError:
        meta = {}
    phone = meta.get("phone") or ""
    if send:
        text = _book_client_text(dt)
        try:
            _avito_send(user_id, v["chat_id"], text)
        except Exception as e:
            _note_error("запись: отправка в Avito", e)
            tg.edit_message_text(ADMIN_ID, message_id, f"❌ Не отправил {v['Имя']} подтверждение: {str(e)[:150]}\n"
                                                       "Запись не внёс — нажмите ещё раз через минуту.",
                                 _book_confirm_screen(row_id, v, dt)[1])
            return
        _cancel_auto(row_id)
        status = "отправлено (запись из Telegram)"
        sheets.mark_status_cached(row_id, status, text)
        sheets.update_contact_status(row_id, status, new_draft=text)
        if v.get("telegram_msg_id"):
            tg.edit_message_reply_markup(ADMIN_ID, int(v["telegram_msg_id"]),
                                         _book_only(row_id, (f"✅ Записан(а) на {dt:%d.%m %H:%M}", "noop")))
        lead = _amo_lead(row_id)
        if lead:
            if not _amo_safe("чат в сделке", amo_crm.has_chat, lead):
                _amo_safe("ответ клиенту", amo_crm.note, lead, f"Ответ из Telegram в Avito:\n{text}")
    try:
        _log_booking(v["Имя"], phone or "—", v["chat_id"], when, v["Категория"])
    except Exception as e:
        _note_error("запись в лист «Записаны на пробный»", e)
        tg.edit_message_text(ADMIN_ID, message_id, f"❌ Не смог внести {v['Имя']} на {when} в лист «Записаны на "
                                                   f"пробный»: {tg.clean_error(e)[:150]}\n"
                                                   + ("Подтверждение клиенту уже ушло — внесите строку вручную."
                                                      if send else "Нажмите ещё раз через минуту."),
                             {"inline_keyboard": []} if send else _book_confirm_screen(row_id, v, dt)[1])
        return
    lead = _amo_safe("запись на пробный", _amo_set_booked, row_id, v, phone or None, when,
                     "Записан кнопкой в Telegram." + (" Ссылка Zoom отправлена." if send else ""))
    soon = dt - now <= timedelta(minutes=30)
    tg.edit_message_text(
        ADMIN_ID, message_id,
        f"📅 Записал {v['Имя']} ({v['Город']}) {day_label(dt.date(), now.date())} в {dt:%H:%M}"
        + (" — клиенту отправил подтверждение со ссылкой Zoom." if send else " — клиенту ничего не отправлял.")
        + ("" if soon else "\nНапомню клиенту за 3 часа и за 30 минут.")
        + ("\namoCRM: «Назначен пробный урок»." if lead else "")
        + "\nСтрока добавлена в «Записаны на пробный».", {"inline_keyboard": []})


def _book_callback(user_id: int, cq: dict, action: str, rest: str, v: dict, row_id: str, message_id: int) -> None:
    parts = rest.split(":")
    if action == "bk":
        tg.answer_callback_query(cq["id"])
        text, markup = _book_days_screen(row_id, v)
        if len(parts) > 1 and parts[1] == "e":
            tg.edit_message_text(ADMIN_ID, message_id, text, markup)
        else:
            tg.send_message(ADMIN_ID, text, reply_markup=markup)
        return
    if action == "bkx":
        tg.answer_callback_query(cq["id"])
        tg.edit_message_text(ADMIN_ID, message_id, f"✖️ Запись {v['Имя']} отменена — ничего не менял.",
                             {"inline_keyboard": []})
        return
    if action == "bkown":
        tg.answer_callback_query(cq["id"])
        prompt = tg.send_message(ADMIN_ID, f"✍️ Когда пробный у {v['Имя']} ({v['Город']})? Ответьте (reply) на это "
                                           "сообщение: например «25.11 17:30» или «завтра в 18:00».")
        sheets.set_state(f"bkask_{prompt.get('message_id')}", row_id)
        return
    if action == "bkd":
        tg.answer_callback_query(cq["id"])
        d = datetime.strptime(parts[1], "%d%m%Y").date()
        tg.edit_message_text(ADMIN_ID, message_id, *_book_times_screen(row_id, v, d))
        return
    if action == "bkt":
        tg.answer_callback_query(cq["id"])
        dt = datetime.strptime(parts[1], "%d%m%Y%H%M").replace(tzinfo=MSK)
        tg.edit_message_text(ADMIN_ID, message_id, *_book_confirm_screen(row_id, v, dt))
        return
    if action == "bko":
        tg.answer_callback_query(cq["id"], "Записываю…")
        dt = datetime.strptime(parts[1], "%d%m%Y%H%M").replace(tzinfo=MSK)
        _book_do(user_id, row_id, v, dt, parts[2] == "1", message_id)
        return


def _book_list_text() -> tuple[str, dict | None]:
    """/book — клиенты, писавшие за последнюю неделю (новые сверху)."""
    now = datetime.now(MSK)
    recent = sorted(((w, c) for c in sheets.all_contacts() if c.get("Имя") not in ("", "—") and c.get("chat_id")
                     and not sheets.get_state(f"amo_skip_{c.get('id', '')}", "")
                     for w in [_parse_msk(f"{c.get('Дата', '')} {c.get('Время', '')}")]
                     if w and now - w <= timedelta(days=7)), key=lambda x: x[0], reverse=True)[:10]
    if not recent:
        return "За неделю никто не писал — записывать некого.", None
    rows = [[(f"{c['Имя']} ({c['Город']}, {w:%d.%m})", f"bk:{c['id']}")] for w, c in recent]
    return "📅 Кого записать на пробный?", tg.keyboard_rows(rows)


# ---------- Telegram ----------

def handle_callback(user_id: int, cq: dict) -> None:
    data = cq.get("data", "")
    msg = cq.get("message") or {}
    chat_id = msg.get("chat", {}).get("id")
    message_id = msg.get("message_id")

    if data == "noop":
        tg.answer_callback_query(cq["id"])
        return
    action, _, rest = data.partition(":")

    if action == "sch":  # листать неделю в /schedule — и Роману, и помощникам (только просмотр)
        tg.answer_callback_query(cq["id"])
        if chat_id == ADMIN_ID or chat_id in _team():
            send_schedule(chat_id, max(0, min(4, int(rest or 0))))
        return

    if chat_id == ADMIN_ID and action in ("team_ok", "team_no", "team_rm"):
        _team_callback(cq, action, rest, message_id)
        return
    if chat_id != ADMIN_ID:
        who = _team().get(chat_id)
        if not who or action.startswith("team"):
            tg.answer_callback_query(cq["id"])
            return
        if action == "slots":
            tg.answer_callback_query(cq["id"], "Свободное время задаёт только Роман")
            return
        orig = tg.to_admin_message(chat_id, message_id)
        if not orig:
            tg.answer_callback_query(cq["id"], "Эта карточка пришла до вашего доступа — дождитесь новой")
            return
        chat_id, message_id = ADMIN_ID, orig  # дальше — как будто нажал Роман: карточка обновится у всех
        if action in ("send", "sv", "to", "now"):
            v0 = (sheets.get_contact_by_id(rest.split(":")[0]) or {}).get("values") or {}
            if v0 and not _is_sent(v0):
                tg.send_direct(ADMIN_ID, f"👤 {who} отправляет ответ клиенту {v0.get('Имя', '')}.")

    if action in ("slots", "tcancel"):  # кнопки вопроса «Кому отправить этот текст?»
        tg.answer_callback_query(cq["id"])
        text = sheets.get_state(f"txt_{rest}", "")
        if action == "slots" and text:
            tg.edit_message_text(ADMIN_ID, message_id, f"🕐 Сохранил как свободное время: {text}", {"inline_keyboard": []})
            _save_slots(text)
        else:
            tg.edit_message_text(ADMIN_ID, message_id, f"✖️ Никому не отправлял:\n«{text}»", {"inline_keyboard": []})
        sheets.set_state(f"txt_{rest}", "")
        return

    row_id = rest.split(":")[0]
    contact = sheets.get_contact_by_id(row_id)  # из памяти — мгновенно
    if not contact:
        tg.answer_callback_query(cq["id"], "Не нашёл эту заявку")
        return
    v = contact["values"]

    if action in ("bk", "bkd", "bkt", "bko", "bkown", "bkx"):
        _book_callback(user_id, cq, action, rest, v, row_id, message_id)
        return

    if action in ("trok", "trno"):  # «Пробный прошёл?» → amoCRM
        lead = _amo_lead(row_id)
        if not lead or not _amo_on():
            tg.answer_callback_query(cq["id"], "amoCRM сейчас не подключён")
            return
        tg.answer_callback_query(cq["id"], "Отмечаю в amoCRM…")
        if action == "trok":
            def held():
                moved = amo_crm.advance(lead, "trial_done")
                amo_crm.note(lead, "Пробный урок проведён.")
                # 23.11, Роман: после пробного — задача узнать решение (свою ставим, чужие задачи не трогаем)
                amo_crm.task(lead, f"Узнать решение после пробного: {v['Имя']} ({v['Город']}) — связаться, "
                                   "ответить на вопросы, предложить занятия", hours=48)
                return moved
            ok = _amo_safe("пробный прошёл", held)
            text = (f"✅ Пробный с {v['Имя']} проведён — в amoCRM «Проведен пробный урок», через 2 дня задача "
                    "«Узнать решение»." if ok
                    else f"⚠️ Не получилось отметить в amoCRM пробный с {v['Имя']} — подробности в /status.")
        else:
            def not_held():
                moved = amo_crm.back_to_qualified(lead)
                amo_crm.note(lead, "Пробный урок не проведён (клиент не пришёл)."
                             + (" Сделка возвращена на «Квалифицирован»." if moved == "перевёл" else ""))
                amo_crm.task(lead, f"Назначить пробный урок: {v['Имя']} не пришёл на пробный — связаться и "
                                   "договориться о новом времени", hours=2)
                return moved
            moved = _amo_safe("не пришёл на пробный", not_held)
            ok = moved is not None
            text = (f"🚫 {v['Имя']} не пришёл на пробный — в amoCRM "
                    + ("вернул сделку на «Квалифицирован» и " if moved == "перевёл" else f"этап не менял ({moved}), ")
                    + "поставил задачу «Назначить пробный урок»." if ok
                    else f"⚠️ Не получилось отметить в amoCRM — подробности в /status.")
        # не получилось — кнопки оставляем, можно нажать ещё раз
        tg.edit_message_text(ADMIN_ID, message_id, text, {"inline_keyboard": []} if ok else tg.inline_keyboard(
            [("✅ Прошёл", f"trok:{row_id}"), ("🚫 Не пришёл", f"trno:{row_id}")]))
        return

    if action in ("send", "sv", "edit", "to", "now") and _is_sent(v):
        tg.answer_callback_query(cq["id"], "Этому клиенту уже отправлено ✅")
        return

    # любое ваше действие с карточкой отменяет автоответ: дальше решаете вы
    if action in ("send", "sv", "edit", "own", "to", "noauto"):
        cancelled = _cancel_auto(row_id)
        if action == "noauto":
            tg.answer_callback_query(cq["id"], "Не отправляю — ответьте сами" if cancelled else "Автоответа уже нет")
            tg.edit_message_reply_markup(ADMIN_ID, message_id, _card_buttons(row_id))
            return

    if action == "now":
        item = _pending_auto.get(row_id)
        if not item:
            tg.answer_callback_query(cq["id"], "Автоответа уже нет")
            return
        tg.answer_callback_query(cq["id"], "Отправляю клиенту…")
        _send_auto(user_id, row_id, item)
        return

    if action == "to":
        pid = rest.split(":")[1]
        text = sheets.get_state(f"txt_{pid}", "")
        if not text:
            tg.answer_callback_query(cq["id"], "Этот текст уже обработан")
            return
        tg.answer_callback_query(cq["id"], "Отправляю клиенту…")
        sheets.set_state(f"txt_{pid}", "")  # второй тап по кнопке не отправит текст ещё раз
        if _send_to_client(user_id, row_id, text, "отправлено (свой текст)"):
            tg.edit_message_text(ADMIN_ID, message_id, f"✅ Отправлено: {v['Имя']} ({v['Город']})\n\n«{text}»",
                                 {"inline_keyboard": []})
        else:
            sheets.set_state(f"txt_{pid}", text)  # не ушло — кнопки остаются, можно нажать ещё раз
        return

    if action == "send":
        if _refuse_if_stale(cq["id"], v["Черновик ответа"], v, row_id):
            return
        tg.answer_callback_query(cq["id"], "Отправляю клиенту…")
        _send_to_client(user_id, row_id, v["Черновик ответа"], "отправлено")
        return

    if action == "edit":
        if row_id in _variant_msgs:
            tg.answer_callback_query(cq["id"], "Варианты уже открыты ниже ⬇️")
            return
        tg.answer_callback_query(cq["id"], "Читаю переписку…")
        # перечитываем переписку заново: с момента карточки могли написать и клиент, и вы прямо в Avito,
        # а свободные окна могли заняться
        dialog = _load_dialog(user_id, v["chat_id"])
        if dialog:
            a = analyze_dialog(dialog)
            own = _own_keys(v["chat_id"], v["Имя"])
            variants = _build_variants(v["Имя"], a["batch_text"] or v["Сообщение клиента"], a, own)
            booked = _future_own(own)
            a = {**a, "booked_when": booked}
            ai = None
            if _ai_enabled() and not _hard_manual_reason(a, True):
                ai = ai_reply.ai_reply(v["Имя"], dialog, a, schedule(own), sheets.get_state("price_hint", ""), variants[0])
                if ai and ai["action"] == "cancel" and not booked:
                    ai["action"] = "reply"
                if ai and ai["action"] in ("reply", "cancel"):
                    variants = [ai["text"]] + [x for x in variants if x != ai["text"]][:2]
                elif ai and ai["action"] == "book":
                    a = {**a, "confirmed": (ai["date_obj"], ai["time"])}
                    variants = [confirm_block(sheets.get_state("zoom_link", "")) + f"\n\nЖду вас "
                                f"{day_label(ai['date_obj'], datetime.now(MSK).date())} в {ai['time']} мск!"] + variants[:2]
            sheets.set_state(f"var_{row_id}", json.dumps(variants, ensure_ascii=False))
            sheets.set_state(f"vardate_{row_id}", today_str())
            _save_meta(row_id, a, own)
            _ai_meta(row_id, ai, booked)
        else:
            variants = _variants_for(row_id, v)
        text, markup = _variant_screen(row_id, v["Имя"], variants, 0)
        sent = tg.send_message(ADMIN_ID, text, reply_markup=markup)
        _variant_msgs[row_id] = sent.get("message_id")
        return

    if action == "nav":
        tg.answer_callback_query(cq["id"])
        idx = int(rest.split(":")[1])
        variants = _variants_for(row_id, v)
        text, markup = _variant_screen(row_id, v["Имя"], variants, idx)
        tg.edit_message_text(ADMIN_ID, message_id, text, markup)
        _variant_msgs[row_id] = message_id
        return

    if action == "sv":
        idx = int(rest.split(":")[1])
        chosen = _variants_for(row_id, v)[idx]
        # экран вариантов мог пролежать долго; «сегодня» в нём — про день, когда его открыли
        if _refuse_if_stale(cq["id"], chosen, {**v, "Дата": sheets.get_state(f"vardate_{row_id}", v["Дата"])}, row_id):
            return
        tg.answer_callback_query(cq["id"], "Отправляю клиенту…")
        _variant_msgs[row_id] = message_id
        _send_to_client(user_id, row_id, chosen, f"отправлено (вариант {idx + 1})")
        return

    if action == "own":
        tg.answer_callback_query(cq["id"])
        prompt = tg.send_message(
            ADMIN_ID, f"Напишите свой текст для {v['Имя']} ответом (reply) на ЭТО сообщение — отправлю его клиенту."
        )
        sheets.set_state(f"reply_{prompt.get('message_id')}", row_id)
        return

    tg.answer_callback_query(cq["id"])


def status_text() -> str:
    lines = []
    ago = int(time.time() - _stats["last_check"]) if _stats["last_check"] else None
    healthy = ago is not None and ago < 5 * 60 and _stats["avito_fails"] == 0
    lines.append(("🟢 Бот работает" if healthy else "🟠 Бот запущен, но есть проблемы") + f" · {_stats['host']}")
    lines.append(f"Запущен: {_stats['started'][11:16]}")
    day_auto = len([t for t, _ in _auto_sent_log if time.time() - t < 86400])
    lines.append(f"🤖 Автоответ: {'включён' if _auto_enabled() else 'выключен'} · отправил сам после запуска: {day_auto}"
                 f" · ждут отправки: {len(_pending_auto)}")
    u = ai_reply.usage()
    if not ai_reply.available():
        lines.append("🧠 DeepSeek: не подключён (нет ключа DEEPSEEK_API_KEY) — отвечаю по правилам")
    else:
        lines.append(f"🧠 DeepSeek: {'включён' if _ai_enabled() else 'выключен (/ai on)'} · сегодня запросов {u['calls']}, "
                     f"исправил со 2-й попытки {u.get('fixed', 0)}, не удалось {u['fails']}, токенов {u['tokens_in']}+{u['tokens_out']}")
    cal = sheets.get_state("gcal_id", "")
    extra = _gcal_read_ids()
    lines.append(f"📆 Google Календарь: {'пробные добавляю в ' + cal if cal else 'не подключён (/gcal)'}"
                 + (f" · событий бота: {len(_gcal_map())}" if cal else "")
                 + (f" · ещё календарей: {len(extra)}" if extra else "")
                 + (f" · ваших занятых событий вижу: {len(_calendar_busy())}" if cal or extra else "")
                 + (f" · ошибка чтения: {_cal_cache['error']}" if _cal_cache["error"] else ""))
    s = amo_crm.stats
    if not amo_crm.available():
        lines.append("📇 amoCRM: не подключён (нет AMO_DOMAIN / AMO_TOKEN)")
    elif not amo_crm.ready():
        lines.append("📇 amoCRM: не веду сделки — " + sheets.get_state("amo_diag", "")[21:150])
    else:
        lines.append(f"📇 amoCRM: {'веду сделки' if _amo_on() else 'выключен (/amo on)'} · после запуска: нашёл сделок "
                     f"{s['created']}, создал {s['made']}, перевёл {s['moved']}, задач {s['tasks']}, ошибок {s['errors']}"
                     + (f"\n   последняя ошибка: {s['last_error']}" if s["last_error"] else ""))
    if ago is None:
        lines.append("Avito ещё не проверялся после запуска")
    else:
        lines.append(f"Avito проверен {ago} с назад (проверка заняла {_stats['check_secs']:.1f} с)")
    sched = schedule()
    if sched is None:
        lines.append("Расписание не задано — пришлите часы на сегодня или неделю командой /week")
    else:
        now_d = datetime.now(MSK).date()
        o = slots_override()
        if o is not None:
            lines.append(f"Расписание по датам до {json.loads(sheets.get_state('slots_only', '{}')).get('until', '')} "
                         "(после — обычное недельное)")
        lines.append("Свободные окна (по 30 мин):")
        for d in sorted(sched)[:4]:
            times = sched[d]
            lbl = "сегодня" if d == now_d else WEEKDAY_SHORT[d.weekday()] + d.strftime(" %d.%m")
            lines.append(f"  {lbl}: {', '.join(times[:8]) + (' …' if len(times) > 8 else '') if times else '—'}")

    def _when_dt(b):
        try:
            return datetime.strptime(b, "%d.%m.%Y %H:%M").replace(tzinfo=MSK)
        except ValueError:
            return None
    upcoming = sorted((w, b) for b in booked_set() if (w := _when_dt(b)) and w > datetime.now(MSK) - timedelta(hours=1))
    if upcoming:
        lines.append(f"Записаны на пробный: {', '.join(b[:5] + ' ' + b[11:] for _, b in upcoming[:8])}")

    today = today_str()
    todays = [c for c in sheets.all_contacts() if _same_day(c["Дата"], today) and c["Имя"] != "—"]
    lines.append("")
    lines.append(f"Заявки за сегодня: {len(todays)}")
    for c in todays:
        mark = "✅" if _is_sent(c) else ("❌" if c["Статус"].startswith("ошибка") else "⏳")
        lines.append(f"{mark} {c['Время']} {c['Имя']} ({c['Город']}) — {c['Статус']}")
    waiting = [c for c in sheets.all_contacts() if c["Статус"] == "ожидает" and not _same_day(c["Дата"], today)]
    if waiting:
        lines.append(f"\nЕщё ждут ответа с прошлых дней: {len(waiting)}")
        for c in waiting[-5:]:
            lines.append(f"⏳ {c['Дата']} {c['Имя']} ({c['Город']})")

    s = tg.stats
    lines.append("")
    lines.append(f"Связь с Telegram: запросов {s['calls']}, не прошло {s['fails']}, медленных (>3 с) {s['slow']}, "
                 f"самый долгий {s['max_secs']:.1f} с")
    if _stats["errors"]:
        lines.append("⚠️ Последние ошибки:")
        lines.extend(_stats["errors"])
    else:
        lines.append("Ошибок нет")
    return "\n".join(lines)


def _save_week(week: dict) -> None:
    sheets.set_state("week_slots", json.dumps({str(k): v for k, v in week.items()}, ensure_ascii=False))
    nxt = []
    for d, times in sorted((schedule() or {}).items()):
        if times:
            nxt.append(f"{WEEKDAY_SHORT[d.weekday()]} {d:%d.%m}: {times[0]}–{times[-1]} ({len(times)} окон)")
    tg.send_message(ADMIN_ID, "Принял расписание на неделю:\n" + week_text(week) +
                    "\n\nБлижайшие свободные окна:\n" + ("\n".join(nxt[:5]) or "—") +
                    "\n\nПробный — 30 минут, в час записываю до двух человек. Дни, которых нет в списке, — выходные.")


def _save_slots(text: str) -> None:
    sheets.set_state("slots_text", text)
    sheets.set_state("slots_date", today_str())
    free = free_slots_today()
    tg.send_message(ADMIN_ID, f"Принял свободное время на сегодня: {text}\n"
                              f"Окна по 30 минут (по 2 человека в час): {', '.join(free) if free else 'все уже прошли'}\n"
                              "Буду предлагать клиентам ближайшие свободные.")


def handle_message(user_id: int, msg: dict) -> None:
    chat_id = msg.get("chat", {}).get("id")
    owner = chat_id == ADMIN_ID
    if not owner:
        team = _team()
        if chat_id not in team:
            _handle_stranger(msg)
            return
        msg = _member_message(chat_id, team[chat_id], msg)
        if msg is None:
            return
    text = (msg.get("text") or "").strip()
    if not text:
        return

    if text in ("/start", "/help"):
        tg.send_message(ADMIN_ID, HELP_TEXT)
        return

    if text.startswith("/status"):
        tg.send_message(ADMIN_ID, status_text())
        return

    if text.split("@")[0] in ("/schedule", "/calendar", "/расписание"):
        send_schedule(chat_id)
        return

    if text.startswith("/hours"):
        raw = text[len("/hours"):].strip()
        try:
            by_day = json.loads(sheets.get_state("cal_days", "") or "{}")
        except ValueError:
            by_day = {}
        days = parse_week(raw) if re.search(r"[а-яё]", raw.lower()) else {}
        if days:  # «/hours пн 21:30» — отдельные часы для дня недели; «/hours пн сброс» — как все дни
            for wd, slots in days.items():
                by_day[str(wd)] = slots
            sheets.set_state("cal_days", json.dumps(by_day, ensure_ascii=False))
        elif re.search(r"(пн|вт|ср|чт|пт|сб|вс).*сброс", raw.lower()):
            for k, v in {"пн": 0, "вт": 1, "ср": 2, "чт": 3, "пт": 4, "сб": 5, "вс": 6}.items():
                if k in raw.lower():
                    by_day.pop(str(v), None)
            sheets.set_state("cal_days", json.dumps(by_day, ensure_ascii=False))
        else:
            m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?-(\d{1,2})(?::(\d{2}))?", raw.replace(" ", ""))
            if m:
                h1, m1, h2, m2 = int(m.group(1)), int(m.group(2) or 0), int(m.group(3)), int(m.group(4) or 0)
                sheets.set_state("cal_hours", f"{h1:02d}:{m1:02d}-{h2:02d}:{m2:02d}")
        names = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
        special = "; ".join(f"{names[int(k)]}: {v}" for k, v in sorted(by_day.items()))
        tg.send_message(ADMIN_ID, f"🕐 Рабочие часы для пробных: {sheets.get_state('cal_hours', '') or CAL_HOURS_DEFAULT}"
                                  + (f", отдельно — {special}" if special else "")
                                  + ". Внутри них свободным считаю всё, что не занято в Google Календаре (и «Учебе»).\n"
                                    "Изменить: /hours 11-22 · /hours пн 21:30 · /hours пн сброс")
        return

    if text.startswith("/gcal"):
        _gcal_command(text[len("/gcal"):].strip())
        return

    if text.startswith("/team"):
        tg.send_direct(ADMIN_ID, _team_text(), _team_buttons())
        return

    if text.startswith("/join"):
        tg.send_direct(ADMIN_ID, "Это команда для помощника: он отправляет /join в этом боте, а вам приходит "
                                 "запрос.\n\n" + _team_text())
        return

    if text.startswith("/week"):
        body = text[len("/week"):].strip()
        if body:
            week = parse_week(body)
            if not week:
                tg.send_message(ADMIN_ID, "Не разобрал дни. Пример: /week ср 14:00-16:00, 18:30-22:00 пт 16-22 сб 11-22")
                return
            _save_week(week)
        else:
            tg.send_message(ADMIN_ID, "Расписание на неделю:\n" + week_text(week_slots()) +
                            "\n\nИзменить: /week ср 14:00-16:00, 18:30-22:00 пт 16-22 сб 11-22 (дни, которых нет, — выходные)")
        return

    if text.startswith("/ai"):
        arg = text[len("/ai"):].strip().lower()
        if arg in ("on", "off"):
            sheets.set_state("ai_mode", arg)
        if not ai_reply.available():
            tg.send_message(ADMIN_ID, "🧠 DeepSeek не подключён: на хостинге нет ключа (DEEPSEEK_API_KEY в "
                                      "credentials/.env). Пока отвечаю по правилам.")
        else:
            tg.send_message(ADMIN_ID, f"🧠 DeepSeek {'включён' if _ai_enabled() else 'выключен'}. Когда включён — "
                                      "отвечаю по смыслу переписки, а если модель не справилась — по правилам.\n"
                                      "/ai on — включить, /ai off — только правила.")
        return

    if text.startswith("/amo"):
        arg = text[len("/amo"):].strip().lower()
        if arg in ("on", "off"):
            sheets.set_state("amo_mode", arg)
        if not amo_crm.ready():
            tg.send_message(ADMIN_ID, "📇 amoCRM не подключён: " + (sheets.get_state("amo_diag", "")[21:250] or "нет ключа"))
        else:
            tg.send_message(ADMIN_ID, f"📇 amoCRM {'включён' if _amo_on() else 'выключен'}. Когда включён — новые "
                                      "заявки с Avito становятся сделками в «Продажа курса» и сами идут по этапам.\n"
                                      "/amo on — включить, /amo off — выключить.")
        return

    if text.startswith("/auto"):
        arg = text[len("/auto"):].strip().lower()
        if arg in ("on", "off", "вкл", "выкл"):
            mode = "on" if arg in ("on", "вкл") else "off"
            sheets.set_state("auto_mode", mode)
            if mode == "off":
                for rid in list(_pending_auto):
                    _cancel_auto(rid)
        state = "включён" if _auto_enabled() else "выключен"
        tg.send_message(ADMIN_ID, f"🤖 Автоответ {state}.\n"
                                  "Когда включён: в понятных ситуациях отвечаю клиенту сам сразу и присылаю вам карточку "
                                  "с тем, что ответил; нестандартное — вам.\n"
                                  "/auto on — включить, /auto off — выключить.")
        return

    if text.startswith("/zoom"):
        link = text[len("/zoom"):].strip()
        if ZOOM_MARK not in link:
            tg.send_message(ADMIN_ID, "Пришлите так: /zoom https://us06web.zoom.us/j/…")
            return
        sheets.set_state("zoom_link", link)
        tg.send_message(ADMIN_ID, "Сохранил ссылку Zoom — буду отправлять её, когда клиент выберет время.")
        return

    if text.startswith("/price"):
        hint = text[len("/price"):].strip()
        sheets.set_state("price_hint", hint)
        tg.send_message(ADMIN_ID, f"На вопрос о цене буду отвечать: «По стоимости — {hint}: точнее сориентирую на "
                                  "пробном уроке…»" if hint else
                        "Цену больше не называю: отвечаю, что стоимость зависит от частоты и целей.")
        return

    if text == "/book" or text.startswith("/book "):
        body, markup = _book_list_text()
        tg.send_message(ADMIN_ID, body, reply_markup=markup)
        return

    if text.startswith("/booked"):
        fields = [p.strip() for p in text[len("/booked"):].split("|")]
        fields += ["—"] * (5 - len(fields))
        name, phone, when, goal, chat_id = fields[:5]
        _log_booking(name, phone, chat_id, when, goal)
        tg.send_message(ADMIN_ID, f"Записал в таблицу бронирований: {name}, {phone}, {when}")
        return

    reply_to = msg.get("reply_to_message")
    if reply_to:
        replied_id = reply_to.get("message_id")
        if str(replied_id) == sheets.get_state("slots_prompt_msg_id", ""):
            _save_slots(text)
            return
        book_row = sheets.get_state(f"bkask_{replied_id}", "")
        if book_row:
            bc = sheets.get_contact_by_id(book_row)
            dt = _parse_book_time(text, datetime.now(MSK))
            if not bc or not dt:
                tg.send_message(ADMIN_ID, "Не понял дату и время. Напишите, например, «25.11 17:30» — ответом на "
                                          "сообщение с вопросом.")
                return
            screen, markup = _book_confirm_screen(book_row, bc["values"], dt)
            tg.send_message(ADMIN_ID, screen, reply_markup=markup)
            return
        row_id = (sheets.find_row_id_by_telegram_msg_id(replied_id) or sheets.get_state(f"card_{replied_id}", "")
                  or sheets.get_state(f"reply_{replied_id}", ""))
        if not row_id:
            tg.send_message(ADMIN_ID, "Не понял, к какой заявке это ответ. Ответьте (reply) на карточку клиента.")
            return
        tg.send_message(ADMIN_ID, "Отправляю клиенту…")
        _send_to_client(user_id, row_id, text, "отправлено (свой текст)")
        return

    # Только часы («15:00, 18:30», «сегодня 13:00 и 15:00») — это свободное время. Любой другой текст скорее всего
    # ответ клиенту, написанный без reply, — спрашиваем кнопками, кому его отправить.
    # «в среду с 14 до 16, в пятницу с 16 до 22…» — расписание на неделю (минимум два дня с часами)
    week = parse_week(text) if owner else {}
    if len(week) >= 2:
        _save_week(week)
        return
    leftover = re.sub(r"[^a-zа-яё]", "", TIME_RE.sub("", text.lower()))
    if owner and TIME_RE.search(text) and len(leftover) <= 12:
        _save_slots(text)
        return
    _ask_whom(text)


def _pending_contacts(limit: int = 4) -> list[dict]:
    pending = [c for c in sheets.all_contacts()
               if c["Имя"] != "—" and (c["Статус"] == "ожидает" or c["Статус"].startswith("ошибка"))]
    return pending[::-1][:limit]


def _ask_whom(text: str) -> None:
    pending = _pending_contacts()
    has_times = bool(TIME_RE.search(text))
    if not pending and not has_times:
        tg.send_message(ADMIN_ID, "Не понял сообщение 🙂 Сейчас нет клиентов, которые ждут ответа.\n\n" + HELP_TEXT)
        return
    question = tg.send_message(ADMIN_ID, f"Кому отправить этот текст?\n\n«{text}»")
    pid = question.get("message_id")
    sheets.set_state(f"txt_{pid}", text)
    rows = [[(f"➡️ {c['Имя']} ({c['Город']}, {c['Дата'][:5]} {c['Время']})", f"to:{c['id']}:{pid}")] for c in pending]
    if has_times:
        rows.append([("🕐 Это моё свободное время на сегодня", f"slots:{pid}")])
    rows.append([("✖️ Никому, отмена", f"tcancel:{pid}")])
    tg.edit_message_reply_markup(ADMIN_ID, pid, tg.keyboard_rows(rows))


def process_telegram_updates(user_id: int, offset: int, timeout: int) -> int:
    updates = tg.get_updates(offset=offset + 1 if offset else None, timeout=timeout)
    new_offset = offset
    for upd in updates:
        new_offset = max(new_offset, upd["update_id"])
        # след каждого обработанного обновления — чтобы снаружи было видно, что бот получил и ответил
        if "callback_query" in upd:
            what = f"кнопка {upd['callback_query'].get('data', '')}"
        else:
            m = upd.get("message") or {}
            what = f"сообщение из чата {m.get('chat', {}).get('id')}: {(m.get('text') or '')[:40]}"
        try:
            if "callback_query" in upd:
                handle_callback(user_id, upd["callback_query"])
            elif "message" in upd:
                handle_message(user_id, upd["message"])
            sheets.set_state("last_update", f"{_now()} {what} → обработано")
        except Exception as e:
            print("ERROR handling update:", tg.clean_error(traceback.format_exc()))
            # лог на хостинге не виден снаружи — оставляем след в таблице и предупреждаем Романа
            _note_error(what, e)
            try:
                sheets.set_state("last_update_error",
                                 f"{_now()} [{what}] {tg.clean_error(traceback.format_exc())[-1500:]}")
                tg.send_message(ADMIN_ID, f"⚠️ Не получилось обработать ({what}): {tg.clean_error(e)[:200]}\n"
                                          "Попробуйте нажать ещё раз.")
            except Exception:
                pass
    if new_offset != offset:
        sheets.set_state("telegram_last_update_id", str(new_offset))
    return new_offset


# ---------- Avito ----------

_asked_today = ""  # страховка внутри процесса: даже если таблица подведёт, спросим не чаще раза в день

# ---------- утренняя сводка (23.11, Роман: одно сообщение в день вместо поиска по /status) ----------
# Пробные сегодня и завтра, итоги вчера и кто ждёт ответа. Отказы («договорились с другим», «не интересно») и
# короткие «хорошо / спасибо» в список ждущих не попадают — статусы в таблице при этом не меняем.
NOT_WAITING_RE = re.compile(r"договорил\w*\s+с\s+друг|(?<![а-яё])не\s+ин?т[еи]р[еи]сн|(все|всё)\s+понятно", re.I)
ACK_RE = re.compile(r"^\W*(хорошо|ок|окей|ok|спасибо|благодарю|понял\w*|ясно|отлично|договорились|принято|супер|"
                    r"ладно|до\s+свидания)\b", re.I)


def _still_waiting(c: dict, books: list) -> bool:
    if sheets.get_state(f"amo_skip_{c.get('id', '')}", ""):
        return False  # Роман просил этого клиента не вести (Полина, ОПРАВА)
    first = (c.get("Имя") or "").strip().lower().split()[:1]
    seen = _parse_msk(f"{c.get('Дата', '')} 00:00")
    for b in books:  # уже записан на пробный после этого сообщения — «в 17.00 / хорошо» ответа не ждут
        made = _parse_msk(b.get("Дата и время", "")) or _parse_msk(norm_when(b.get("Когда пробный урок", "")))
        ch = (b.get("chat_id") or "").strip()
        if made and seen and made >= seen and (ch == c.get("chat_id") or (
                ch in ("", "—") and (b.get("Имя") or "").strip().lower().split()[:1] == first)):
            return False
    t = (c.get("Сообщение клиента") or "").split(" / ")[-1].strip()
    if REFUSE_RE.search(t) or NOT_WAITING_RE.search(t):
        return False
    return not (len(t) <= 40 and ACK_RE.search(t))


def morning_summary_text() -> str:
    now = datetime.now(MSK)
    today, yday = now.date(), (now - timedelta(days=1)).date()
    books = sheets.get_bookings()
    trials = sorted((w, b.get("Имя", "")) for b in books
                    for w in [_parse_msk(norm_when(b.get("Когда пробный урок", "")))] if w)
    tod = [f"{w:%H:%M} {n}" for w, n in trials if w.date() == today]
    tom = [f"{w:%H:%M} {n}" for w, n in trials if w.date() == today + timedelta(days=1)]
    lines = [f"☀️ Доброе утро! Сводка на {today:%d.%m}", "",
             "📅 Пробные сегодня: " + (", ".join(tod) if tod else "нет"),
             "Завтра: " + (", ".join(tom) if tom else "нет")]
    contacts = [c for c in sheets.all_contacts() if c.get("Имя") not in ("", "—")]
    wrote = len([c for c in contacts if (_parse_msk(f"{c.get('Дата', '')} 00:00") or now).date() == yday])
    booked = len([b for b in books if (_parse_msk(b.get("Дата и время", "")) or now).date() == yday])
    held = len([1 for w, _ in trials if w.date() == yday])
    lines += ["", f"📨 Вчера: писали {wrote}, записались на пробный {booked}, пробных было назначено {held}"]
    waiting = sorted(((w, c) for c in contacts if c.get("Статус") == "ожидает" and _still_waiting(c, books)
                      for w in [_parse_msk(f"{c.get('Дата', '')} {c.get('Время', '')}")]
                      if w and timedelta(hours=1) <= now - w <= timedelta(days=10)), key=lambda x: x[0])
    if waiting:
        lines += ["", f"⏳ Ждут вашего ответа ({len(waiting)}):"]
        for w, c in waiting[:10]:
            last = (c.get("Сообщение клиента") or "").split(" / ")[-1].strip().replace("\n", " ")
            lines.append(f"• {w:%d.%m} {c['Имя']} ({c['Город']}): «{last[:70]}{'…' if len(last) > 70 else ''}»")
        lines.append("Ответить — reply на карточку клиента или прямо в Avito.")
    else:
        lines += ["", "⏳ Ждущих ответа нет 👍"]
    return "\n".join(lines)


TIDY_DAY_EVERY = 600  # днём проверяем порядок в листе записей раз в 10 минут
_tidy_day = {"t": 0.0}  # время последней дневной проверки + подпись листа (sheets.tidy_bookings)


def _booking_sort_key(raw: str) -> str:
    dt = _parse_msk(raw)
    return dt.strftime("%Y-%m-%d %H:%M") if dt else "9999 " + (raw or "")


def maybe_tidy_bookings() -> None:
    """Порядок в листе «Записаны на пробный» (sheets.tidy_bookings).
    Ночью после 3:00 — раз в сутки: убрать пустые строки и отсортировать по дате пробного.
    16.12, Роман: «чтобы все пробные сортировались по дате автоматически» — днём раз в 10 минут тоже сортируем,
    но пустые строки не трогаем и сортируем, только если лист не менялся с прошлой проверки: пока Светлана
    вписывает новую запись, строки под ней не прыгают."""
    today = today_str()
    if datetime.now(MSK).hour >= 3 and not _same_day(sheets.get_state("tidy_date", ""), today):
        sheets.set_state("tidy_date", today)  # сначала отметка: при сбое не повторяем каждую минуту
        removed, total, _ = sheets.tidy_bookings(_booking_sort_key)
        sheets.set_state("tidy_last", f"{_now()}: удалил пустых строк {removed}, записей {total}, отсортировал по дате")
        return
    if time.time() - _tidy_day["t"] < TIDY_DAY_EVERY:
        return
    _tidy_day["t"] = time.time()
    _, total, moved = sheets.tidy_bookings(_booking_sort_key, remove_empty=False, stable=_tidy_day)
    if moved:
        sheets.set_state("tidy_day_last", f"{_now()}: отсортировал по дате ({total} записей)")


def maybe_morning_summary() -> None:
    """Сводка раз в день с 9:00 — если её ещё не было в утреннем сообщении о расписании."""
    today = today_str()
    if datetime.now(MSK).hour < 9 or _same_day(sheets.get_state("summary_date", ""), today):
        return
    sheets.set_state("summary_date", today)
    tg.send_message(ADMIN_ID, morning_summary_text())


def maybe_ask_daily_slots() -> None:
    global _asked_today
    today = today_str()
    if _asked_today == today:
        return
    if _same_day(sheets.get_state("slots_prompt_date", ""), today) or _same_day(sheets.get_state("slots_date", ""), today):
        _asked_today = today
        return
    if datetime.now(MSK).hour < 9:
        return
    _asked_today = today
    week = week_slots()
    if week:
        # есть недельное расписание — не спрашиваем, а напоминаем, что предлагаем сегодня; в выходной молчим
        todays = day_slots_text(datetime.now(MSK).date())
        if not todays:
            sheets.set_state("slots_prompt_date", today)
            return  # выходной — сводку пришлёт maybe_morning_summary
        sheets.set_state("summary_date", today)
        prompt = tg.send_message(
            ADMIN_ID,
            morning_summary_text() + f"\n\n🕐 Сегодня по расписанию записываю на пробные: {todays}.\n"
            "Если что-то изменилось — пришлите новое время на сегодня (например 15:00-18:00).",
        )
    else:
        sheets.set_state("summary_date", today)
        prompt = tg.send_message(
            ADMIN_ID,
            morning_summary_text() + "\n\n🕐 Какое время сегодня свободно для пробных уроков?\n"
            "Напишите свободные часы (15:00, 18:00) или промежуток (15:00-18:00) — "
            "в каждый час запишу до 2 человек по 30 минут.",
        )
    sheets.set_state("slots_prompt_date", today)
    sheets.set_state("slots_prompt_msg_id", str(prompt.get("message_id", "")))


def check_new_avito_messages(user_id: int) -> None:
    slots_text = today_slots()
    bootstrapped = sheets.get_state("bootstrapped", "") == "1"
    seen_ids = sheets.get_logged_msg_ids()

    chats = avito_client.get_all_chats(user_id, max_chats=MAX_CHATS_TO_SCAN)
    global _last_chats
    _last_chats = chats
    for chat in chats:
        last = chat.get("last_message") or {}
        if last.get("direction") != "in":
            # наше напоминание о пробном — это не ответ на вопрос клиента: заявку «ожидает» не гасим
            if not _is_reminder((last.get("content") or {}).get("text", "")):
                _mark_answered_in_avito(chat["id"])
            continue
        avito_msg_id = last.get("id", "")
        if not avito_msg_id or avito_msg_id in seen_ids:
            continue

        if not bootstrapped:
            sheets.log_contact(
                chat["id"], avito_msg_id, "", "", "", "", "", None,
                status="пропущено (старое, до запуска бота)",
            )
            continue

        # Старое сообщение — не новая заявка: чат просто поднялся в списке Avito (03.11 так «пришли» 11 переписок
        # 21–27 октября, где давно всё решилось). Запоминаем, что видели, и молчим.
        created = last.get("created") or 0
        if created and time.time() - created > OLD_MESSAGE_SECONDS:
            existing = sheets.find_contact_by_chat(chat["id"])
            if existing and existing["values"]["id"]:
                sheets.update_contact(existing["values"]["id"], {"avito_msg_id": avito_msg_id})
            else:
                sheets.log_contact(chat["id"], avito_msg_id, "", "", "", "", "", None,
                                   status="пропущено (старое сообщение)")
            seen_ids.add(avito_msg_id)
            continue

        client_user = next((u for u in chat.get("users", []) if u["id"] != user_id), None)
        name = client_user["name"] if client_user else "—"
        item = chat.get("context", {}).get("value", {})
        city = (item.get("location") or {}).get("title", "—")
        last_text = (last.get("content") or {}).get("text", "")
        if last.get("type") in ("voice", "image", "video", "file", "location") or not (last_text or "").strip():
            # 05.12 Виктория прислала голосовые — бот их не слышит и трижды переспросил одно и то же
            kind = {"voice": "🎤 голосовое", "image": "🖼 фото", "video": "🎬 видео", "file": "📎 файл",
                    "location": "📍 геолокация"}.get(last.get("type"), "сообщение без текста")
            if avito_msg_id in _notified_msgs:
                continue
            _notified_msgs.add(avito_msg_id)
            _notify_client(user_id, chat["id"], name, city, avito_msg_id, f"[{kind} — бот не может прочитать]",
                           slots_text, title=f"Клиент прислал {kind}", allow_auto=False)
            seen_ids.add(avito_msg_id)
            continue
        # Одно сообщение клиента — одна карточка, что бы ни случилось с таблицей: 08.11 из-за сбоя записи
        # в таблицу бот не узнавал заявку и присылал её каждую минуту (~1500 карточек).
        if avito_msg_id in _notified_msgs:
            continue
        _notified_msgs.add(avito_msg_id)
        _notify_client(user_id, chat["id"], name, city, avito_msg_id, last_text, slots_text)
        seen_ids.add(avito_msg_id)

    if not bootstrapped:
        sheets.set_state("bootstrapped", "1")


# ---------- напоминания о пробном (17.11, по просьбе Романа) ----------
# По листу «Записаны на пробный»: за 3 часа и за 30 минут до начала бот сам пишет клиенту в Avito.
# Окно: «за 3 часа» — пока до урока от 3 ч до 2 ч, «за 30 минут» — от 30 до 10 мин (если бот был выключен
# и окно прошло, поздно не напоминаем). Только что записавшемуся (меньше часа / 15 мин назад) не пишем —
# подтверждение со ссылкой и так перед глазами. Если после записи в чате звучала отмена или перенос — не пишем,
# а говорим Роману.
REMINDERS = (("3h", timedelta(hours=3), timedelta(hours=2), timedelta(hours=1)),
             ("30m", timedelta(minutes=30), timedelta(minutes=10), timedelta(minutes=15)))
REMINDER_MARKS = ("Напоминаю, что", "начинаем пробное занятие")
CANCEL_RE = re.compile(r"отмен|перенес|перенос|не\s+смож|не\s+получ|не\s+успева|не\s+прид|не\s+будем|"
                       r"заболе|боле(ет|ю|ла|л)\b|температур|передума|нет,?\s+спасибо|"
                       # 16.12 клиент: «мы вчера определились с другим репетитором» — а бот прислал ссылку за 30 минут
                       r"нашл[иа]\s+(друг|репет)|наш[её]л\s+(друг|репет)|выбрал[иа]?\s+друг|определил\w*\s+с\s+друг|"
                       r"договорил\w*\s+с\s+друг|(пробн\w*|заняти\w*|урок\w*)\s+(нам\s+)?не\s+(нужн|надо)|"
                       r"нам\s+не\s+нужн|не\s+актуальн", re.I)
# наши сообщения: «в 16:00, к сожалению, не получится, могу предложить…» — не отмена; отмена — только явная
# 19.11 Ольга: «занятие можем перенести на 21.00?» → «нет, спасибо» — любое «перенести/отменить» после ссылки = не напоминаем
OUR_CANCEL_RE = re.compile(r"отмен|перенес|перенос", re.I)
_reminded = set()  # ключи уже отправленных напоминаний в этом процессе (и в «Состоянии» — между процессами)


def _is_reminder(text: str) -> bool:
    return any(m in (text or "") for m in REMINDER_MARKS)


def _reminder_text(kind: str, name: str, dt: datetime, now: datetime) -> str:
    first = name.split()[0] if name and name.strip() not in ("", "—") else ""
    day = "сегодня" if dt.date() == now.date() else "завтра" if dt.date() == now.date() + timedelta(days=1) \
        else dt.strftime("%d.%m")
    if kind == "3h":
        h = now.hour
        word = "доброе утро" if 5 <= h < 12 else "добрый день" if 12 <= h < 18 else "добрый вечер"
        hello = f"{first}, {word}!" if first else f"{word.capitalize()}!"
        return (f"{hello} Напоминаю, что {day} в {dt:%H:%M} мск у нас пробное занятие по математике в Zoom 🙂\n"
                "За 30 минут до начала пришлю ссылку ещё раз.")
    zoom = sheets.get_state("zoom_link", "")
    return (f"{first + ', ' if first else ''}через 30 минут, в {dt:%H:%M} мск, начинаем пробное занятие 🙂\n"
            + (f"Ссылка для подключения:\n{zoom}\n\n" if zoom else "Ссылка для подключения — в сообщении выше.\n\n")
            + "До встречи!")


def _parse_msk(value: str) -> datetime | None:
    try:
        return datetime.strptime(norm_when(value), "%d.%m.%Y %H:%M").replace(tzinfo=MSK)
    except ValueError:
        return None


_chat_guess = {}  # (имя, когда) -> chat_id или "" (не понял)
_chat_miss = {}  # (имя, когда) -> когда подбор без уведомления не нашёл клиента (повторим через 30 минут)


def _booking_chat(user_id: int, b: dict, dt: datetime, notify: bool = True) -> str:
    """chat_id записи. Если его нет (Роман внёс запись руками) — ищем в «Обращениях» клиента с этим именем, которому
    за последние 4 дня отправляли ссылку Zoom; если таких несколько — того, с кем в переписке звучало это время.
    Не уверен — "" и одно сообщение Роману: напоминать наугад чужому человеку нельзя."""
    chat = (b.get("chat_id") or "").strip()
    name = re.sub(r"\s+", " ", (b.get("Имя") or "").strip().lower())
    if chat and chat != "—":
        # 24.11: строку бота (Евгения) перезаписали руками под Оксану, а chat_id в дальней колонке остался —
        # напоминание ушло бы Евгении. Верим chat_id, только если имя в строке похоже на клиента этого чата.
        c = sheets.find_contact_by_chat(chat)
        owner = re.sub(r"\s+", " ", (c["values"].get("Имя") or "").strip().lower()) if c else ""
        if not owner or not name or owner.split()[:1] == name.split()[:1] or \
                difflib.SequenceMatcher(None, owner, name).ratio() >= 0.8:
            return chat
    name = re.sub(r"\s+", " ", (b.get("Имя") or "").strip().lower())
    key = (name, f"{dt:%d%m%H%M}")
    if not name:
        return ""
    if key in _chat_guess:
        return _chat_guess[key]
    if not notify and time.time() - _chat_miss.get(key, 0) < 1800:
        return ""
    st_key = f"bchat2_{dt:%d%m%H%M}_{name.replace(' ', '_')[:30]}"  # v2 (24.11): старые «?» пересчитываем
    saved = sheets.get_state(st_key, "")
    if saved:
        _chat_guess[key] = "" if saved == "?" else saved
        return _chat_guess[key]
    first = name.split()[0]
    def similar(other: str) -> bool:
        other = re.sub(r"\s+", " ", other.strip().lower())
        if other == name or (" " not in name and other.split()[:1] == [first]):
            return True
        # «Яна Варфоломеева» в листе записей и «Яна Ворфоламеева» в Avito — тот же человек
        return other.split()[:1] == [first] and difflib.SequenceMatcher(None, other, name).ratio() >= 0.8
    cands = [c for c in sheets.all_contacts() if c.get("chat_id") and similar(c["Имя"])]
    since = time.time() - 4 * 86400
    with_link, with_time, talked, active = [], [], [], []
    marks = (f"{dt:%H:%M}", f"{dt:%H.%M}", f"{dt:%H,%M}", f"{dt.hour}:{dt:%M}", f"{dt.hour}.{dt:%M}",
             f"{dt.hour},{dt:%M}", f"в {dt.hour}")
    for c in cands:
        dialog = _load_dialog(user_id, c["chat_id"])
        recent = [m for m in dialog if m["created"] >= since]
        said_time = any(mk in m["text"] for m in recent for mk in marks)
        if any(m["direction"] == "out" and ZOOM_MARK in m["text"] for m in recent):
            with_link.append(c)
            if said_time:
                with_time.append(c)
        if said_time:
            talked.append(c)
        if any(m["created"] >= time.time() - 14 * 86400 for m in dialog):
            active.append(c)
    # 24.11: Светлана часто записывает по телефону и ссылку не шлёт — тогда ищем по времени в переписке,
    # а если клиент с таким именем за 2 недели вообще один — это он
    pick = (with_time if len(with_time) == 1 else with_link if len(with_link) == 1 else
            talked if len(talked) == 1 else active if len(active) == 1 and not with_link else [])
    chat = pick[0]["chat_id"] if pick else ""
    if not chat and not notify:
        _chat_miss[key] = time.time()
        return ""
    sheets.set_state(st_key, chat or "?")
    _chat_guess[key] = chat
    if not chat:
        who = ", ".join(f"{c['Имя']} ({c['Город']})" for c in (with_link or cands)[:4]) or "никого с таким именем"
        tg.send_message(ADMIN_ID, f"🔔 Не смогу напомнить «{b.get('Имя', '')}» о пробном {dt:%d.%m в %H:%M}: в листе "
                                  f"«Записаны на пробный» у этой строки нет chat_id, а по имени не понял, кто это "
                                  f"(подходят: {who}). Впишите в строку chat_id из листа «Обращения».")
    return chat


def _booking_cancel(user_id: int, chat: str, b: dict, dt: datetime, made: datetime) -> str:
    """Текст, которым после записи отменили или перенесли пробный (клиент или мы), или ""."""
    dialog = _load_dialog(user_id, chat)
    if not _parse_msk(b.get("Дата и время", "")):  # запись внесена руками — считаем от последней ссылки Zoom
        links = [m["created"] for m in dialog if m["direction"] == "out" and ZOOM_MARK in m["text"]
                 and m["created"] <= dt.timestamp()]
        made = datetime.fromtimestamp(links[-1], MSK) if links else made
    after = [m for m in dialog if m["created"] > made.timestamp() + 60 and not _is_reminder(m["text"])]
    # 24.11 Анастасия: «мы не успеваем в 16:30 — есть в пятницу на 19:00?» → «да, 19.00», и в листе уже 19:00.
    # Перенос на то время, что в листе, — не отмена: отменой считаем только то, что было после последнего
    # упоминания времени из листа.
    marks = (f"{dt:%H:%M}", f"{dt:%H.%M}", f"{dt:%H,%M}", f"{dt.hour}:{dt:%M}", f"{dt.hour}.{dt:%M}",
             f"{dt.hour},{dt:%M}") + ((f"на {dt.hour}", f"в {dt.hour}") if dt.minute == 0 else ())
    def cancels(m):
        return ((m["direction"] == "in" and (CANCEL_RE.search(m["text"]) or analyze_dialog([m])["declined"]))
                or (m["direction"] == "out" and OUR_CANCEL_RE.search(m["text"])))

    said = [i for i, m in enumerate(after) if not cancels(m) and any(
        re.search(rf"(?<!\d){re.escape(mk)}(?!\d|[:.,]\d)", m["text"]) for mk in marks)]
    if said:
        after = after[said[-1] + 1:]
    return next((m["text"] for m in after if cancels(m)), "")


_last_chats = []  # чаты последней проверки Avito
_link_seen = {}  # chat_id -> id последнего сообщения, после которого уже искали ссылку Zoom
DATE_WORD_RE = re.compile(r"(\d{1,2})\s+(" + "|".join(MONTHS) + r")", re.I)


def _time_in_text(text: str, sent: datetime) -> datetime | None:
    """Когда пробный по нашему сообщению: «записала вас на субботу, 21 ноября в 13.00», «сегодня в 13.00», «завтра в 18:30»."""
    t = re.sub(r"https?://\S+", " ", text)
    t = re.sub(r"\b(\d{1,2}),(\d{2})\b", r"\1:\2", t)  # «на 14,30»
    hhmm = _client_time(t)
    if not hhmm:
        return None
    h, mi = map(int, hhmm.split(":"))
    m = DATE_WORD_RE.search(t)
    if m:
        try:
            d = sent.replace(month=MONTHS.index(m.group(2).lower()) + 1, day=int(m.group(1))).date()
        except ValueError:
            return None
        if d < sent.date() - timedelta(days=7):  # «5 января», написанное в декабре
            d = d.replace(year=d.year + 1)
    else:
        d = _requested_date(t, sent)
        if d is None:  # только время: ближайшее после отправки
            d = sent.date() if (h, mi) > (sent.hour, sent.minute) else sent.date() + timedelta(days=1)
    return datetime(d.year, d.month, d.day, h, mi, tzinfo=MSK)


def avito_link_bookings(user_id: int) -> None:
    """21.11: Надюшку Алексеевну записали прямо в Avito (ссылку Zoom отправили не через бота) — строки в «Записаны на
    пробный» не было, и бот не напомнил о пробном. Теперь: в чате появилась наша ссылка Zoom не от бота — понимаем
    по нашим сообщениям, на какое время, и сами добавляем запись (напоминания, amoCRM). Не поняли — пишем Роману."""
    now = datetime.now(MSK)
    for chat in _last_chats:
        last = chat.get("last_message") or {}
        cid = chat.get("id", "")
        if not cid or now.timestamp() - (last.get("created") or 0) > 3 * 86400 or _link_seen.get(cid) == last.get("id"):
            continue
        _link_seen[cid] = last.get("id")
        c = sheets.find_contact_by_chat(cid)
        if not c:
            continue
        dialog = _load_dialog(user_id, cid)
        links = [i for i, m in enumerate(dialog) if now.timestamp() - m["created"] <= 3 * 86400
                 and not _is_reminder(m["text"]) and _booking_signal(cid, dialog, i)]
        if not links:
            continue
        i = links[-1]
        link = dialog[i]
        key = f"avlink_{cid[:24]}_{int(link['created'])}"
        if sheets.get_state(key, ""):
            continue
        sent = datetime.fromtimestamp(link["created"], MSK)
        v = c["values"]
        books = sheets.get_bookings()
        # ссылку отправил бот — запись он уже сделал сам (в ту же минуту)
        if any((b.get("chat_id") or "").strip() == cid and (_parse_msk(b.get("Дата и время", "")) or now) >= sent - timedelta(minutes=10)
               for b in books):
            sheets.set_state(key, "запись уже есть (бот)")
            continue
        # время ищем в самой ссылке, потом в наших сообщениях за 12 часов до неё, потом в ответах клиента
        # («Сегодня в 17,00 договорились?» — «Да в 17.00»); «сегодня/завтра» — от даты того сообщения
        before = [m for m in dialog[max(0, i - 12):i] if link["created"] - m["created"] <= 12 * 3600 and m["text"].strip()]
        dt = _time_in_text(link["text"], sent)
        for m in sorted(reversed(before), key=lambda m: m["direction"] != "out"):
            dt = dt or _time_in_text(m["text"], datetime.fromtimestamp(m["created"], MSK))
        if not dt:
            conf = analyze_dialog(dialog[:i + 1]).get("confirmed")
            if conf:
                h, mi = map(int, conf[1].split(":"))
                d = conf[0] or sent.date()
                dt = datetime(d.year, d.month, d.day, h, mi, tzinfo=MSK)
        if not dt:
            sheets.set_state(key, "время не понял")
            if now - sent <= timedelta(hours=12):
                tg.send_message(ADMIN_ID, f"📅 В Avito отправили ссылку Zoom {v['Имя']} ({v['Город']}), но я не понял, на "
                                          "какое время пробный. Впишите запись в лист «Записаны на пробный» — тогда "
                                          "напомню клиенту за 3 часа и за 30 минут.")
            continue
        when = f"{dt:%d.%m.%Y %H:%M}"
        first = (v.get("Имя") or "").strip().lower().split()[:1]
        if dt < now - timedelta(hours=3) or any(
                norm_when(b.get("Когда пробный урок", "")) == when and ((b.get("chat_id") or "").strip() == cid or (
                    (b.get("chat_id") or "").strip() in ("", "—") and (b.get("Имя") or "").strip().lower().split()[:1] == first))
                for b in books):
            sheets.set_state(key, f"не добавлял: {when}")
            continue
        try:
            _log_booking(v["Имя"], "—", cid, when, v.get("Категория", ""))
        except Exception as e:
            _note_error("запись в лист «Записаны на пробный»", e)
            tg.send_message(ADMIN_ID, f"❌ Вижу запись {v['Имя']} ({v['Город']}) на {when} в Avito, но НЕ смог внести её "
                                      f"в лист «Записаны на пробный»: {tg.clean_error(e)[:150]}. Внесите вручную.")
            sheets.set_state(key, f"ошибка записи: {when}")
            continue
        sheets.set_state(key, f"добавил {when}")
        how = "Ссылка Zoom отправлена в Avito." if ZOOM_MARK in link["text"] else \
            "Записали в чате Avito (менеджер или Роман)."
        _amo_safe("запись в Avito", _amo_set_booked, v["id"], v, None, when, how)
        late = dt - now < timedelta(minutes=10)
        tg.send_message(ADMIN_ID, f"📅 Вижу запись в Avito: {v['Имя']} ({v['Город']}), пробный "
                                  f"{day_label(dt.date(), now.date())} в {dt:%H:%M}. Добавил в «Записаны на пробный»"
                                  + (". Напомнить клиенту уже не успел." if late else
                                     ", напомню клиенту за 3 часа и за 30 минут.")
                                  + " Если время другое — поправьте в листе.")


# 27.11, Роман: «Светлана звонит и назначает пробные, пишет о них в чате — бот этого не читает и не записывает».
# Признак записи в чате: наша ссылка Zoom (не напоминание); или НЕ бот написал утверждение о записи
# («Записала вас на пятницу в 17:00», «Ждём вас завтра в 19.00», «Договорились: суббота 12:00»); или НЕ бот спросил
# «Записываю на пробный?», а клиент ответил «да». Время берём из этих сообщений (сегодня/завтра — от их даты).
BOOK_SAID_RE = re.compile(r"записал[аи]?\b|записываю\s+вас|вы\s+записаны|жд[уё]м?\s+вас|буд[уе]м\s+ждать|"
                          r"договорились|до\s+встречи|подтвержда\w*\s+(?:запись|пробн)|"
                          r"пробн\w*\s+(?:урок|заняти\w*)\s+(?:назначен|будет|состоится)", re.I)
BOOK_ASK_RE = re.compile(r"запис(?:ываю|ать|ывать|ать\s+вас)\b|запишу", re.I)
NOT_BOOK_RE = re.compile(r"(?<![а-яё])не\s+(?:записал|сможем|получится)|отмен|перенес", re.I)


def _is_bot_message(chat_id: str, m: dict) -> bool:
    try:
        mine = json.loads(sheets.get_state(f"bs_{chat_id[:24]}", "") or "[]")
    except ValueError:
        mine = []
    return m.get("id") in {x[0] for x in mine if x[0]} or _text_hash(m["text"]) in {x[2] for x in mine}


def _booking_signal(chat_id: str, dialog: list[dict], i: int) -> bool:
    m = dialog[i]
    if m["direction"] == "out" and ZOOM_MARK in m["text"]:
        return True
    if m["direction"] == "out" and BOOK_SAID_RE.search(m["text"]) and "?" not in m["text"] \
            and not NOT_BOOK_RE.search(m["text"]) and _client_time(m["text"]) and not _is_bot_message(chat_id, m):
        return True
    if m["direction"] == "in" and AGREE_RE.search(m["text"]) and len(m["text"]) <= 60 and i > 0:
        prev = dialog[i - 1]
        # «Записываю на пробный?» / «Давайте в 16.30 запишу в пятницу» → «Да, отлично» / «Давайте»
        return (prev["direction"] == "out" and BOOK_ASK_RE.search(prev["text"]) and not NOT_BOOK_RE.search(prev["text"])
                and not _is_bot_message(chat_id, prev))
    return False


# ---------- записи бота не теряются (27.11) ----------
# В листе «Записаны на пробный» строки бота очищали руками: стирали имя и время, chat_id в последней колонке оставался
# (Ольга, Пенза, 27.11 16:30 — запись пропала, напоминания не было бы). Бот помнит каждую свою запись (state mybook).
# Строки нет, а в чате нет отмены или переноса — один раз возвращаем её и говорим Роману; стёрли повторно — значит,
# так и задумано: больше не возвращаем.

def _mybook() -> list[dict]:
    try:
        return [x for x in json.loads(sheets.get_state("mybook", "") or "[]") if isinstance(x, dict)]
    except ValueError:
        return []


def _log_booking(name: str, phone: str, chat_id: str, when: str, goal: str) -> None:
    sheets.log_booking(name, phone, chat_id, when, goal)
    if _parse_msk(when):
        keep = [x for x in _mybook() if (_parse_msk(x.get("when", "")) or datetime.now(MSK)) > datetime.now(MSK)
                - timedelta(days=2) and not (x.get("chat") == chat_id and x.get("when") == when)]
        keep.append({"chat": chat_id, "name": name, "when": norm_when(when), "goal": goal, "restored": 0})
        sheets.set_state("mybook", json.dumps(keep[-60:], ensure_ascii=False))


def restore_erased_bookings(user_id: int) -> None:
    now = datetime.now(MSK)
    books = sheets.get_bookings()
    mine, changed = _mybook(), False
    for x in list(mine):
        dt = _parse_msk(x.get("when", ""))
        if not dt or dt < now:
            mine.remove(x)
            changed = True
            continue
        first = (x.get("name") or "").strip().lower().split()[:1]

        def same_client(b):
            # по имени; по chat_id — только если имени в строке нет: в перезаписанных руками строках остаётся чужой
            # chat_id (Berkovich в строке с chat_id Оксаны)
            bname = (b.get("Имя") or "").strip().lower().split()[:1]
            return bool(first and bname == first) or (not bname and (b.get("chat_id") or "").strip() == x["chat"])
        rows = [b for b in books if same_client(b) and _parse_msk(b.get("Когда пробный урок", ""))]
        if any(norm_when(b.get("Когда пробный урок", "")) == x["when"] for b in rows):
            continue  # строка на месте
        if any(_parse_msk(b.get("Когда пробный урок", "")) > now for b in rows):
            mine.remove(x)  # у клиента в листе другое будущее время — перенесли руками
            changed = True
            continue
        b0 = {"Имя": x.get("name", ""), "chat_id": x["chat"], "Когда пробный урок": x["when"], "Дата и время": ""}
        cancel = _booking_cancel(user_id, x["chat"], b0, dt, dt - timedelta(days=3))
        if cancel or x.get("restored"):
            mine.remove(x)
            changed = True
            tg.send_message(ADMIN_ID, f"🗑 Запись {x.get('name')} на {dt:%d.%m в %H:%M} убрали из листа "
                            + (f"(в чате: «{cancel[:120]}»)" if cancel else "второй раз")
                            + " — считаю пробный отменённым и не напоминаю.")
            continue
        try:
            sheets.log_booking(x.get("name", ""), "—", x["chat"], x["when"], x.get("goal", ""))
        except Exception as e:
            _note_error("возврат записи в лист", e)
            continue
        x["restored"] = 1
        changed = True
        c = sheets.find_contact_by_chat(x["chat"])
        city = f" ({c['values']['Город']})" if c else ""
        tg.send_message(ADMIN_ID, f"↩️ Из листа «Записаны на пробный» пропала запись {x.get('name')}{city} — пробный "
                                  f"{day_label(dt.date(), now.date())} в {dt:%H:%M}. Отмены в чате не было, поэтому вернул "
                                  "строку и напомню клиенту. Если пробного нет — удалите строку ещё раз, второй раз "
                                  "возвращать не буду.")
    if changed:
        sheets.set_state("mybook", json.dumps(mine, ensure_ascii=False))


def booking_rows_check() -> None:
    """Строки «Записаны на пробный», где бот не понял время, — один раз Роману: без времени нет напоминаний."""
    for b in sheets.get_bookings():
        raw = (b.get("Когда пробный урок") or "").strip()
        if not raw or _parse_msk(raw):
            continue
        key = f"badwhen_{_text_hash(raw + (b.get('Имя') or ''))}"
        if sheets.get_state(key, ""):
            continue
        sheets.set_state(key, _now())
        tg.send_message(ADMIN_ID, f"⚠️ В листе «Записаны на пробный» не понял время у «{(b.get('Имя') or '').strip() or '—'}»: "
                                  f"«{raw}». Напишите как дд.мм.гггг ЧЧ:ММ (например 28.11.2026 17:30) — иначе не смогу "
                                  "напомнить клиенту о пробном.")


def _trial_reminders(user_id: int) -> None:
    now = datetime.now(MSK)
    latest = {}  # chat_id -> (когда урок, когда записали, строка): напоминаем только о последней записи клиента
    for b in sheets.get_bookings():
        if _cancelled(b):
            continue
        dt = _parse_msk(b.get("Когда пробный урок", ""))
        # chat ищем только для близких уроков: подбор по имени читает переписки
        if not dt or not timedelta(0) <= dt - now <= timedelta(hours=3, minutes=5):
            continue
        chat = _booking_chat(user_id, b, dt)
        if not chat:
            continue
        made = _parse_msk(b.get("Дата и время", "")) or dt - timedelta(days=1)
        if chat not in latest or made >= latest[chat][1]:
            latest[chat] = (dt, made, b)
    for chat, (dt, made, b) in latest.items():
        for kind, before, until, fresh in REMINDERS:
            left = dt - now
            if not until <= left <= before or now - made < fresh:
                continue
            key = f"rem{kind}_{chat}_{dt:%d%m%H%M}"
            if key in _reminded or sheets.get_state(key, ""):
                continue
            _reminded.add(key)
            name = b.get("Имя", "")
            cancel = _booking_cancel(user_id, chat, b, dt, made)
            if cancel:
                for k2 in (k for k, *_ in REMINDERS):  # ни одного напоминания по этой записи, предупреждение одно
                    _reminded.add(f"rem{k2}_{chat}_{dt:%d%m%H%M}")
                    sheets.set_state(f"rem{k2}_{chat}_{dt:%d%m%H%M}", f"не отправлено: {_now()}")
                tg.send_message(ADMIN_ID, f"⏸ Не напомнил {name} о пробном {dt:%d.%m в %H:%M}: после записи в чате было "
                                          f"«{cancel[:200]}». Проверьте, в силе ли пробный, — если перенесли, "
                                          "поменяйте время в листе «Записаны на пробный».")
                continue
            # 24.11, Роман: «напоминай всем клиентам из таблицы пробных … за 3 часа и за 30 минут» — и в чатах,
            # где переписку вели он или Светлана (с 23.11 там напоминания не уходили)
            text = _reminder_text(kind, name, dt, now)
            try:
                _avito_send(user_id, chat, text)
            except Exception as e:
                if "402" in str(e):
                    sheets.set_state(key, f"не отправлено (Avito 402): {_now()}")
                    tg.send_message(ADMIN_ID, f"🔔 Не могу напомнить {name} о пробном {dt:%d.%m в %H:%M}: Avito закрыл боту "
                                              "этот чат (нужна подписка «API мессенджера»). Напомните, пожалуйста, сами — "
                                              f"{AVITO_CHAT_URL.format(chat)}\n\nТекст можно скопировать:\n{text}")
                    continue
                _reminded.discard(key)  # не ушло — попробуем при следующей проверке, пока окно не прошло
                _note_error("напоминание о пробном", e)
                continue
            sheets.set_state(key, _now())
            when = f"{'сегодня' if dt.date() == now.date() else dt.strftime('%d.%m')} в {dt:%H:%M}"
            tg.send_message(ADMIN_ID, f"🔔 Напомнил {name} о пробном {when} "
                                      f"({'за 3 часа' if kind == '3h' else 'за 30 минут, со ссылкой Zoom'}).")
            c = sheets.find_contact_by_chat(chat)
            lead = _amo_lead(c["values"]["id"]) if c else None
            if lead:
                _amo_safe("напоминание", amo_crm.note, lead, f"Бот напомнил о пробном ({kind}):\n{text}")


def _mark_answered_in_avito(chat_id: str) -> None:
    """Последнее сообщение в чате наше, а заявка всё ещё «ожидает» — значит, Роман ответил прямо в Avito.
    Отмечаем это и гасим кнопки карточки, иначе «Отправить» ушёл бы клиенту вторым ответом."""
    existing = sheets.find_contact_by_chat(chat_id)
    if not existing or existing["values"]["Статус"] != "ожидает":
        return
    v = existing["values"]
    sheets.update_contact(v["id"], {"Статус": "отвечено (в Avito)"})
    for msg_id in {v.get("telegram_msg_id"), _variant_msgs.pop(v["id"], None)}:
        if msg_id:
            tg.edit_message_reply_markup(ADMIN_ID, int(msg_id), _book_only(v["id"], ("✍️ Вы уже ответили в Avito", "noop")))


# ---------- автоответ ----------
# Роман просил отвечать клиентам без него. Бот отвечает сам только там, где ситуация распознана уверенно
# (script_engine.auto_decision), через AUTO_DELAY после карточки (0 — сразу; при задержке есть «Не отправлять»),
# и в жёстких лимитах: сбой не должен превратиться в рассылку клиентам (08.11 сбой таблицы дал 1500 карточек).

AUTO_DELAY = 0  # 14.11 Роман попросил отвечать сразу (было 120 с на «Не отправлять»)
AUTO_MAX_PER_CHAT_DAY = 5
AUTO_MAX_PER_HOUR = 20
_pending_auto = {}   # row_id -> {"due", "chat_id", "msg_id", "text", "card"}
_auto_sent_log = []  # (время, chat_id) отправленных автоответов — для лимитов


def _auto_enabled() -> bool:
    return sheets.get_state("auto_mode", "on") == "on"


def _auto_limits_ok(chat_id: str, a: dict, existing: dict | None) -> tuple[bool, str]:
    now = time.time()
    day = [t for t, c in _auto_sent_log if c == chat_id and now - t < 86400]
    hour = [t for t, _ in _auto_sent_log if now - t < 3600]
    if len(day) >= AUTO_MAX_PER_CHAT_DAY:
        return False, f"этому клиенту бот уже ответил сам {len(day)} раз за сутки — дальше лучше вы"
    if len(hour) >= AUTO_MAX_PER_HOUR:
        return False, "слишком много автоответов за час — бот приостановил их, проверьте, всё ли в порядке"
    # Роман сейчас сам ведёт этот диалог (его сообщение в Avito за последние 20 минут, а не наш автоответ)
    last_out, last_ts = a.get("our_last_text", ""), a.get("our_last_ts", 0)
    bot_text = (existing or {}).get("values", {}).get("Черновик ответа", "")
    if last_out and now - last_ts < 20 * 60 and last_out.strip() != bot_text.strip():
        return False, "вы сейчас сами ведёте этот диалог"
    return True, ""


def _auto_buttons(row_id: str) -> dict:
    return tg.keyboard_rows([
        [("✅ Отправить сейчас", f"now:{row_id}"), ("🚫 Не отправлять", f"noauto:{row_id}")],
        [("❌ Исправить", f"edit:{row_id}")],
        [_book_button(row_id)],
    ])


def _schedule_auto(row_id: str, chat_id: str, msg_id: str, text: str, card_id: int | None,
                   due: float | None = None) -> None:
    item = {"due": due or time.time() + AUTO_DELAY, "chat_id": chat_id, "msg_id": msg_id, "text": text,
            "card": card_id, "human_wait": bool(due)}
    _pending_auto[row_id] = item
    sheets.set_state(f"auto_{row_id}", json.dumps(item, ensure_ascii=False))  # переживёт перезапуск


def _cancel_auto(row_id: str) -> bool:
    if row_id not in _pending_auto:
        return False
    _pending_auto.pop(row_id, None)
    sheets.set_state(f"auto_{row_id}", "")
    return True


def _load_pending_auto() -> None:
    try:
        _auto_sent_log[:] = [tuple(x) for x in json.loads(sheets.get_state("auto_log", "") or "[]")]
    except ValueError:
        pass
    for key, (_, value) in list(sheets._load_state().items()):
        if key.startswith("auto_") and key not in ("auto_mode", "auto_log") and value:
            try:
                _pending_auto[key[5:]] = json.loads(value)
            except ValueError:
                pass


def _send_auto(user_id: int, row_id: str, item: dict) -> None:
    """Перед отправкой ещё раз смотрим в чат: если клиент дописал или Роман ответил сам — не отправляем."""
    _cancel_auto(row_id)
    contact = sheets.get_contact_by_id(row_id)
    if not contact or _is_sent(contact["values"]):
        return
    v = contact["values"]
    raw = avito_client.get_messages(user_id, item["chat_id"], limit=3).get("messages", [])
    if raw and raw[0].get("id") != item["msg_id"]:
        who = "клиент дописал — пришлю новую карточку" if raw[0].get("direction") == "in" else "вы уже ответили сами"
        if item.get("card"):
            tg.edit_message_reply_markup(ADMIN_ID, int(item["card"]), tg.inline_keyboard(
                [(f"⏸ Автоответ не отправлен: {who}", "noop")]))
        return
    if _stale_reason(item["text"], {**v, "Дата": today_str()}, row_id):
        tg.send_message(ADMIN_ID, f"⏸ Не отправил автоответ {v['Имя']}: время в нём устарело. Нажмите «❌ Исправить».")
        return
    if not item.get("human_wait") and _human_text(item["chat_id"], _load_dialog(user_id, item["chat_id"])):
        if item.get("card"):
            tg.edit_message_reply_markup(ADMIN_ID, int(item["card"]), tg.keyboard_rows(
                [[("⏸ Автоответ не отправлен: в чате пишет человек", "noop")]] + _card_buttons(row_id)["inline_keyboard"]))
        return
    ok, why = _auto_limits_ok(item["chat_id"], {}, None)
    if not ok:
        tg.send_message(ADMIN_ID, f"⏸ Не отправил автоответ {v['Имя']}: {why}.")
        return
    if _send_to_client(user_id, row_id, item["text"], "отправлено (бот сам)"):
        _auto_sent_log.append((time.time(), item["chat_id"]))
        _auto_sent_log[:] = [x for x in _auto_sent_log if time.time() - x[0] < 86400]
        sheets.set_state("auto_log", json.dumps(_auto_sent_log))
        print(f"AUTO_SENT: {v['Имя']}")


def process_due_autos(user_id: int) -> None:
    for row_id, item in list(_pending_auto.items()):
        if time.time() - item.get("due", 0) > 30 * 60:
            # назначен давно (бот был выключен) — такой ответ уже не к месту, решает Роман
            _cancel_auto(row_id)
            if item.get("card"):
                tg.edit_message_reply_markup(ADMIN_ID, int(item["card"]), _card_buttons(row_id))
            continue
        if time.time() >= item.get("due", 0):
            try:
                _send_auto(user_id, row_id, item)
            except Exception as e:
                _note_error("автоответ", e)


def _ai_enabled() -> bool:
    # включается командой /ai on (state ai_mode); работает, только если на хостинге есть DEEPSEEK_API_KEY
    return sheets.get_state("ai_mode", "off") == "on" and ai_reply.available()


# ---------- amoCRM (17.11): заявки → сделки в «Продажа курса», схема этапов — в amo_crm.py ----------

AVITO_CHAT_URL = "https://www.avito.ru/profile/messenger/channel/{}"


def _amo_on() -> bool:
    return sheets.get_state("amo_mode", "on") == "on" and amo_crm.ready()


def _amo_safe(what: str, fn, *args):
    """amoCRM — дополнение: если он недоступен, заявки, ответы и записи работают как раньше."""
    if not _amo_on():
        return None
    try:
        return fn(*args)
    except Exception as e:
        amo_crm._fail(e)
        _note_error(f"amoCRM ({what})", e)
        print("ERROR amo:", what, str(e)[:300])
        try:
            sheets.set_state("amo_last_error", f"{_now()} {what}: {str(e)[:300]}")
            if ("amoCRM 401" in str(e) or "amoCRM 402" in str(e)) and sheets.get_state("amo_alert_day", "") != today_str():
                sheets.set_state("amo_alert_day", today_str())
                tg.send_message(ADMIN_ID, "⚠️ amoCRM не пускает бота: " + ("токен не подходит или истёк — создайте новый "
                                "и замените AMO_TOKEN" if "401" in str(e) else "аккаунт amoCRM не оплачен")
                                + ". Заявки и ответы клиентам работают как обычно, только без amoCRM.")
        except Exception:
            pass
        return None


def _amo_lead(row_id: str) -> int | None:
    v = sheets.get_state(f"amo_{row_id}", "")
    return int(v) if v.isdigit() else None


def _amo_written(row_id: str) -> dict:
    try:
        return json.loads(sheets.get_state(f"amo_f_{row_id}", "") or "{}")
    except ValueError:
        return {}


def _amo_save_written(row_id: str, written: dict) -> None:
    if written:
        sheets.set_state(f"amo_f_{row_id}", json.dumps(written, ensure_ascii=False))


def _amo_comment(city: str, a: dict) -> str:
    """Коротко, что известно о запросе: для поля «Комментарий» в карточке сделки."""
    parts = [f"Avito, {city}" if city and city != "—" else "Avito"]
    if a.get("target"):
        parts.append(f"цель {a['target']}+")
    if a.get("freq"):
        parts.append(f"{a['freq']} раза в неделю")
    elif a.get("once_week_q"):
        parts.append("хочет 1 занятие в неделю")
    if a.get("offline_only"):
        parts.append("спрашивал(а) про очно")
    if a.get("phone"):
        parts.append(f"тел. {a['phone']}")
    return ", ".join(parts)


def _amo_save_log() -> None:
    sheets.set_state("amo_match_log", "\n".join(amo_crm.match_log))


def _amo_taken() -> set:
    """Сделки, уже привязанные к другим клиентам из таблицы, — их не берём для нового клиента."""
    return {int(v[1]) for k, v in sheets._load_state().items() if k.startswith("amo_") and str(v[1]).isdigit()}


def _amo_label(a: dict) -> str:
    """«ОГЭ, 9 класс» / «ЕГЭ» / «7 класс» — для названия сделки в amoCRM."""
    exam = a.get("category") if a.get("category") in ("ЕГЭ", "ОГЭ") else ""
    grade = f"{a['grade']} класс" if a.get("grade") else ""
    return ", ".join(x for x in (exam, grade) if x)


def _amo_first_note(name: str, city: str, category: str, chat_id: str, client_text: str) -> str:
    return (f"Заявка с Avito\nКлиент: {name}, {city}\nКатегория: {category}\nЧат: {AVITO_CHAT_URL.format(chat_id)}"
            + (f"\n\nКлиент пишет:\n{client_text}" if client_text else ""))


def _amo_message(row_id: str, is_new: bool, name: str, city: str, category: str, chat_id: str, a: dict,
                 client_text: str, manual_why: str, create: bool = False, near_ts: float | None = None) -> None:
    def run():
        if sheets.get_state(f"amo_skip_{row_id}", ""):
            return  # Роман попросил этого клиента в amoCRM не добавлять
        lead = _amo_lead(row_id)
        if not lead:  # сделку создаёт интеграция Avito ↔ amoCRM — находим её (может появиться не сразу)
            lead = amo_crm.find_lead(name, a.get("phone"), _amo_first_note(name, city, category, chat_id, client_text),
                                     client_text=client_text, taken=_amo_taken(), create_city=city if create else None,
                                     near_ts=near_ts or time.time(), city=city, label=_amo_label(a))
            _amo_save_log()
            if not lead:
                return
            sheets.set_state(f"amo_{row_id}", str(lead))
            if (not sheets.get_state("amo_integr_ok", "") and amo_crm.match_log
                    and "создал сам" not in amo_crm.match_log[-1] and amo_crm.has_chat(lead)):
                sheets.set_state("amo_integr_ok", _now())  # один раз: интеграция снова заводит сделки с чатом
                tg.send_message(ADMIN_ID, f"✅ Интеграция Avito снова работает: сделка {name} ({city}) #{lead} пришла "
                                          "с чатом — в карточке слева пишет клиент, справа мы.")
        else:
            if not amo_crm.has_chat(lead):  # чат интеграции и так виден в карточке — не дублируем заметкой
                amo_crm.note(lead, f"Клиент пишет в Avito:\n{client_text}")
            if _amo_label(a):  # класс/экзамен стали известны позже — дописываем в название сделки
                amo_crm.rename_default(lead, name, city, _amo_label(a))
        written = _amo_written(row_id)
        booked = written.get("Комментарий", "").partition(" · пробный ")[2]
        comment = _amo_comment(city, a) + (f" · пробный {booked}" if booked else "")
        exam = a.get("category") if a.get("category") in ("ЕГЭ", "ОГЭ") else None
        _amo_save_written(row_id, amo_crm.fill_fields(lead, a.get("grade"), exam, comment, written))
        if a.get("declined"):
            if amo_crm.close_lost(lead) == "закрыл":
                amo_crm.note(lead, "Бот закрыл сделку: клиент отказался (см. сообщение выше).")
        elif a.get("category") in ("ЕГЭ", "ОГЭ") and (a.get("grade") or a.get("exam")) and a.get("has_our_msgs"):
            amo_crm.advance(lead, "qualified")
        # если Роман сам переписывается с клиентом, задача «ответить» ему не нужна
        if manual_why and "сами ведёте" not in manual_why and sheets.get_state(f"amo_task_{row_id}", "") != today_str():
            amo_crm.task(lead, f"Ответить клиенту {name} в Avito: {manual_why}"[:900], hours=1)
            sheets.set_state(f"amo_task_{row_id}", today_str())
    _amo_safe("заявка", run)


AMO_SYNC_VERSION = "bookings-v1"


def amo_sync_bookings_once() -> None:
    """17.11: Роман спросил, почему Анастасии (записана 16.11, до подключения amoCRM) нет на «Назначен пробный урок».
    Один раз переносим в amoCRM всех, у кого пробный сегодня или позже: находим их сделку (канал Avito / принятая /
    по телефону) или создаём, ставим на «Назначен пробный урок»."""
    if not _amo_on() or sheets.get_state("amo_synced", "") == AMO_SYNC_VERSION:
        return
    sheets.set_state("amo_synced", AMO_SYNC_VERSION)
    now = datetime.now(MSK)
    latest = {}
    for b in sheets.get_bookings():
        chat, dt = (b.get("chat_id") or "").strip(), _parse_msk(b.get("Когда пробный урок", ""))
        made = _parse_msk(b.get("Дата и время", "")) or now
        if chat and chat != "—" and dt and dt >= now - timedelta(hours=2) and (chat not in latest or made >= latest[chat][1]):
            latest[chat] = (dt, made, b)
    report = []
    for chat, (dt, _, b) in sorted(latest.items(), key=lambda x: x[1][0]):
        c = sheets.find_contact_by_chat(chat)
        if not c or _amo_lead(c["values"]["id"]):
            continue
        v, when = c["values"], b["Когда пробный урок"]
        phone = b.get("Телефон", "") if any(ch.isdigit() for ch in b.get("Телефон", "")) else None

        def run():
            lead = amo_crm.find_lead(v["Имя"], phone, _amo_first_note(v["Имя"], v["Город"], v["Категория"], chat, ""),
                                     stage="booked", client_text=v.get("Сообщение клиента", ""), taken=_amo_taken(),
                                     city=v.get("Город", ""))
            if not lead:
                return "сделки от интеграции Avito не нашёл"
            sheets.set_state(f"amo_{v['id']}", str(lead))
            amo_crm.advance(lead, "booked")
            amo_crm.note(lead, f"Записан на пробный урок: {when} (мск). Ссылка Zoom отправлена.")
            return amo_crm.match_log[-1].split(": ", 1)[-1] if amo_crm.match_log else f"сделка #{lead}"
        res = _amo_safe("перенос записанных", run)
        report.append(f"• {v['Имя']} — пробный {when}: " + (res or "не получилось, см. /status"))
    _amo_save_log()
    if report:
        tg.send_message(ADMIN_ID, "📇 Перенёс в amoCRM уже записанных на пробный (они записались до подключения "
                                  "amoCRM), этап «Назначен пробный урок»:\n" + "\n".join(report))


def amo_manual_bookings(user_id: int) -> None:
    """19.11, «Да, сделай»: запись, которую Роман внёс в «Записаны на пробный» руками (без chat_id), тоже ставит сделку
    на «Назначен пробный урок». Клиента узнаём по имени, как для напоминаний; по каждой записи — один раз."""
    if not _amo_on():
        return
    now = datetime.now(MSK)
    for b in sheets.get_bookings():
        if (b.get("chat_id") or "").strip() not in ("", "—"):
            continue  # запись сделал бот — сделку он уже передвинул
        when = norm_when(b.get("Когда пробный урок") or "")
        dt = _parse_msk(when)
        if not dt or not -timedelta(hours=2) <= dt - now <= timedelta(days=14):
            continue
        name = re.sub(r"\s+", "_", (b.get("Имя") or "").strip().lower())[:30]
        done_key = f"amob_{dt:%d%m%H%M}_{name}"
        if not name or sheets.get_state(done_key, ""):
            continue
        chat = _booking_chat(user_id, b, dt, notify=False)
        c = sheets.find_contact_by_chat(chat) if chat else None
        if not c:
            continue  # ещё не узнали клиента — попробуем позже (за 3 часа до урока бот сам напишет, если не узнает)
        v = c["values"]
        cancel = _booking_cancel(user_id, chat, b, dt, _parse_msk(b.get("Дата и время", "")) or dt - timedelta(days=1))
        if cancel:  # после записи в чате отменили/перенесли — этап не трогаем (о напоминании Роману напишет отдельно)
            sheets.set_state(done_key, f"{_now()} не ставил: в чате «{cancel[:100]}»")
            continue
        phone = b.get("Телефон", "") if any(ch.isdigit() for ch in b.get("Телефон", "")) else None
        lead = _amo_safe("запись вручную", _amo_set_booked, v["id"], v, phone, when,
                         "Запись внесена вручную в лист «Записаны на пробный».")
        if lead is None:
            continue  # amoCRM недоступен или ошибка — повторим при следующей проверке
        sheets.set_state(done_key, f"{_now()} " + (f"#{lead}" if lead else "сделку не нашёл"))
        if lead:
            tg.send_message(ADMIN_ID, f"📇 {v['Имя']} ({v['Город']}): запись на пробный {when} из таблицы — "
                                      "сделку в amoCRM поставил на «Назначен пробный урок».")


def _amo_history_note(row_id: str, lead: int, dialog: list[dict], name: str) -> None:
    """20.11, Роман: «почему у этих клиентов не видно переписки в амо?» Чат Avito в карточке amoCRM показывает только
    у сделок от интеграции; в сделку, которую создал бот, кладём всю переписку до неё одной заметкой (один раз)."""
    if sheets.get_state(f"amo_hist_{row_id}", ""):
        return
    msgs = [m for m in dialog if m["text"].strip() and not m.get("system")][-40:]
    if not msgs:
        return
    lines = [f"{datetime.fromtimestamp(m['created'], MSK):%d.%m %H:%M} "
             f"{(name or 'Клиент') if m['direction'] == 'in' else 'Мы'}: {m['text'].strip()}" for m in msgs]
    text = "Переписка в Avito до создания сделки:\n\n" + "\n\n".join(lines)
    try:
        amo_crm.note(lead, text[-15000:])
    except RuntimeError as e:
        if "226" not in str(e):
            raise
        # amoCRM не принял какой-то символ — оставляем только буквы, цифры и обычную пунктуацию
        amo_crm.note(lead, re.sub(r"[^\w\s.,:;!?()«»\"'+\-–—/№%₽@#]", "·", text[-15000:]))
    sheets.set_state(f"amo_hist_{row_id}", _now())


AMO_RETRY = 120  # секунд между поисками сделки интеграции для одного клиента
# 03.12, Роман: «чтобы все клиенты сразу в амо появлялись». Интеграция Avito заводит сделку с опозданием (Дарья:
# написала 18:58, сделка интеграции — 19:45), а бот считал 15 минут от ПОСЛЕДНЕГО сообщения: пока клиент пишет,
# отсчёт начинался заново. Теперь — 3 минуты от первого сообщения клиента (state amo_first_{row}).
AMO_WAIT = timedelta(minutes=10)  # 04.12: сделка интеграции несёт чат Avito (слева клиент, справа мы) — даём ей
# время; бот создаёт свою (без чата) только если интеграция за 10 минут сделку не завела
_amo_searched = {}  # row_id -> когда последний раз искали


def _amo_stage_report() -> str:
    """Клиенты за 7 дней: сделка, её этап и ответственный; есть ли будущая/недавняя запись на пробный."""
    names = {}
    for p in amo_crm.pipelines():
        for st in p["statuses"]:
            names[st["id"]] = st["name"]
    names.update({amo_crm.WON: "Успешно реализовано", amo_crm.LOST: "Закрыто и не реализовано"})
    now = datetime.now(MSK)
    booked = {}
    for b in sheets.get_bookings():
        dt = _parse_msk(b.get("Когда пробный урок", ""))
        if dt and dt >= now - timedelta(days=3):
            booked[(b.get("chat_id") or "").strip()] = dt
            booked[(b.get("Имя") or "").strip().lower().split(" ")[0]] = dt
    lines = []
    for c in sheets.all_contacts():
        seen = _parse_msk(f"{c.get('Дата', '')} {c.get('Время', '')}")
        if not seen or now - seen > timedelta(days=7) or not c.get("chat_id"):
            continue
        lead = _amo_lead(c["id"])
        dt = booked.get(c["chat_id"]) or booked.get((c.get("Имя") or "").strip().lower().split(" ")[0])
        if not lead:
            lines.append(f"• {c.get('Имя')} ({c.get('Город')}): СДЕЛКИ НЕТ" + (" [skip]" if sheets.get_state(f"amo_skip_{c['id']}", "") else ""))
            continue
        full = amo_crm._get(f"leads/{lead}")
        stage = names.get(full.get("status_id"), str(full.get("status_id")))
        warn = " ⚠️ записан на пробный, а этап раньше" if dt and stage in ("Новая заявка", "Квалифицирован") else ""
        lines.append(f"• {c.get('Имя')} ({c.get('Город')}): #{lead} {stage}" + (f" · пробный {dt:%d.%m %H:%M}" if dt else "") + warn)
    return "\n".join(lines) or "клиентов за неделю нет"


_amo_reconciled = [0.0]


def amo_reconcile_bookings() -> None:
    """03.12: Дарина записана на 01.12 17:30, а сделка осталась на «Квалифицирован» — запись была раньше, чем бот
    связал клиента со сделкой. Раз в 10 минут: у каждой записи на пробный (вчера и позже) со связанной сделкой этап
    не раньше «Назначен пробный урок». advance двигает только вперёд и не трогает закрытые/другие воронки."""
    if not _amo_on() or not amo_crm.ready() or time.time() - _amo_reconciled[0] < 600:
        return
    _amo_reconciled[0] = time.time()
    now = datetime.now(MSK)
    for b in sheets.get_bookings():
        when = norm_when(b.get("Когда пробный урок", ""))
        dt = _parse_msk(when)
        chat = (b.get("chat_id") or "").strip()
        if not dt or dt < now - timedelta(days=1) or not chat.startswith("u2i-"):
            continue
        c = sheets.find_contact_by_chat(chat)
        if not c:
            continue
        v = c["values"]
        first = (v.get("Имя") or "").strip().lower().split()[:1]
        if first and (b.get("Имя") or "").strip().lower().split()[:1] not in ([], first):
            continue  # в строке чужой chat_id (строку перезаписали руками)
        lead = _amo_lead(v["id"])
        key = f"amorec_{lead}_{dt:%d%m%H%M}"
        if not lead or sheets.get_state(key, ""):
            continue
        sheets.set_state(key, _now())
        if amo_crm.advance(lead, "booked") == "перевёл":
            amo_crm.note(lead, f"Записан на пробный урок: {when} (мск). Этап поставлен при сверке с листом записей.")


def amo_duplicates_check() -> None:
    """Бот создал сделку сам, а интеграция Avito потом завела вторую — говорим Роману (не удаляем: удаление — только
    по его прямой просьбе). Проверяем 6 часов после создания, раз в 10 минут."""
    if not _amo_on() or not amo_crm.ready():
        return
    for key, (_, value) in list(sheets._load_state().items()):
        if not key.startswith("amo_mine_") or "|" not in str(value):
            continue
        row_id = key[len("amo_mine_"):]
        lead, ts = str(value).split("|", 1)
        if time.time() - int(ts) > 6 * 3600 or time.time() - _amo_dup_checked.get(row_id, 0) < 600:
            continue
        _amo_dup_checked[row_id] = time.time()
        c = sheets.get_contact_by_id(row_id)
        if not c:
            continue
        v = c["values"]
        for dup, dname in _amo_safe("поиск дублей", amo_crm.later_duplicates, v.get("Имя", ""), int(lead)) or []:
            if sheets.get_state(f"amo_dup_{dup}", ""):
                continue
            sheets.set_state(f"amo_dup_{dup}", _now())
            tg.send_message(ADMIN_ID, f"📇 {v.get('Имя', '')} ({v.get('Город', '')}): интеграция Avito завела вторую "
                                      f"сделку #{dup} «{dname}», а бот уже вёл сделку #{lead}. Дубль я не трогаю — "
                                      f"удалите его в amoCRM или напишите мне «удали дубли».")


_amo_dup_checked = {}


def amo_catch_up(user_id: int) -> None:
    """Клиент из «Обращений» за 3 дня, а его сделка от интеграции Avito ↔ amoCRM ещё не найдена: ищем её снова раз
    в 10 минут, не дожидаясь нового сообщения клиента. Нашли — заполняем поля и ставим этап по переписке и записи.
    Через 15 минут сделки интеграции всё нет — создаём сами (21.11, Роман: «они всегда должны попадать в амо»),
    с перепиской из Avito заметкой. Клиентов, которых Роман просил не добавлять (amo_skip_), не трогаем."""
    if not _amo_on() or not amo_crm.ready():
        return
    now = datetime.now(MSK)
    done = 0
    for c in sheets.all_contacts():
        row_id, chat = c.get("id", ""), c.get("chat_id", "")
        seen = _parse_msk(f"{c.get('Дата', '')} {c.get('Время', '')}")
        if (not row_id or not chat or not seen or not timedelta(0) <= now - seen <= timedelta(days=3)
                or _amo_lead(row_id) or sheets.get_state(f"amo_skip_{row_id}", "")
                or time.time() - _amo_searched.get(row_id, 0) < AMO_RETRY):
            continue
        first = _parse_msk(sheets.get_state(f"amo_first_{row_id}", ""))
        if not first:
            first = seen
            sheets.set_state(f"amo_first_{row_id}", f"{seen:%d.%m.%Y %H:%M}")
        seen = min(seen, first)  # ждём от первого сообщения клиента, а не от последнего
        if done >= 5:  # не больше 5 за проверку: остальных — через минуту
            break
        done += 1
        _amo_searched[row_id] = time.time()
        dialog = _load_dialog(user_id, chat)
        a = analyze_dialog(dialog) if dialog else {}
        if a.get("spam"):
            sheets.set_state(f"amo_skip_{row_id}", "реклама")
            continue
        made_before = amo_crm.stats["made"]
        _amo_message(row_id, True, c.get("Имя", ""), c.get("Город", ""), c.get("Категория", ""), chat, a,
                     a.get("batch_text") or c.get("Сообщение клиента", ""), "", create=now - seen >= AMO_WAIT,
                     near_ts=seen.timestamp())
        if (not _amo_lead(row_id) and now - seen >= AMO_WAIT and "вторую не создаю" in (amo_crm.match_log[-1:] or [""])[0]
                and not sheets.get_state(f"amo_amb_{row_id}", "")):
            sheets.set_state(f"amo_amb_{row_id}", _now())
            tg.send_message(ADMIN_ID, f"📇 {c.get('Имя', '')} ({c.get('Город', '')}): в amoCRM несколько открытых сделок "
                                      "с таким именем, не понял, какая этого клиента, — поля не заполнил и вторую не "
                                      "создавал. Привяжите вручную или напишите мне, какая.")
        if _amo_lead(row_id) and amo_crm.stats["made"] > made_before:
            sheets.set_state(f"amo_mine_{row_id}", f"{_amo_lead(row_id)}|{int(time.time())}")
            # 04.12: чат Avito в карточке сделки даёт только интеграция — если она не успела, Роману одно
            # предупреждение в день, чтобы проверил amoМаркет → Avito
            if sheets.get_state("amo_integr_alert", "") != today_str():
                sheets.set_state("amo_integr_alert", today_str())
                tg.send_message(ADMIN_ID, f"📇 Интеграция Avito за 10 минут не завела сделку для {c.get('Имя', '')} "
                                          f"({c.get('Город', '')}) — создал её сам (#{_amo_lead(row_id)}), но без чата: "
                                          "переписка будет только заметками. Проверьте в amoCRM: amoМаркет → Avito — "
                                          "подключена ли интеграция и нет ли ошибки.")
            _amo_safe("переписка в сделку", _amo_history_note, row_id, _amo_lead(row_id), dialog, c.get("Имя", ""))
        booking = next((b for b in reversed(sheets.get_bookings()) if (b.get("chat_id") or "").strip() == chat), None)
        dt = _parse_msk(norm_when(booking.get("Когда пробный урок", ""))) if booking else None
        if _amo_lead(row_id) and dt and dt >= now - timedelta(hours=2):
            _amo_safe("запись на пробный", _amo_set_booked, row_id, c, None, norm_when(booking["Когда пробный урок"]),
                      "Ссылка Zoom отправлена.")


AMO_REMOVE = {"b3858ece": 38637043, "7b120b3c": 38637047}  # 20.11, Роман: «Полину удали и больше не добавляй, ОПРАВУ тоже удали»


def amo_remove_once() -> None:
    if not _amo_on() or not amo_crm.ready() or sheets.get_state("amo_removed", "") == "v1":
        return
    sheets.set_state("amo_removed", "v1")
    report = []
    for row_id, lead in AMO_REMOVE.items():
        sheets.set_state(f"amo_skip_{row_id}", "Роман: удалить и больше не добавлять")
        sheets.set_state(f"amo_{row_id}", "")
        c = sheets.get_contact_by_id(row_id)
        res = _amo_safe("удаление сделки", amo_crm.delete_lead, lead) or "не удалось (см. /status)"
        report.append(f"• {c['values']['Имя'] if c else row_id} #{lead}: {res}")
    sheets.set_state("amo_removed_report", "\n".join(report))
    left = [r for r in report if not r.endswith(": удалил")]
    tg.send_message(ADMIN_ID, "📇 amoCRM: этих клиентов больше не веду и в amoCRM не добавляю:\n" + "\n".join(report)
                    + ("\n\nСделки, которые не удалились, удалите в amoCRM вручную." if left else ""))


BOT_MADE_LEADS = {38637043, 38637047, 38637049, 38637053}  # 20.11 15:32–15:33 сделки создал бот (Полина, ОПРАВА, Тетя-мотя, Наташа)
_hist_tries = {}


def amo_rename_once() -> None:
    """Один раз (23.11): сделки интеграции, уже привязанные к клиентам, называем «Имя — Avito (город)»."""
    if not _amo_on() or not amo_crm.ready() or sheets.get_state("amo_rename_done", "") == "v1":
        return
    for c in sheets.all_contacts():
        lead = _amo_lead(c.get("id", ""))
        if lead and not sheets.get_state(f"amo_skip_{c['id']}", ""):
            amo_crm.rename_default(lead, c.get("Имя", ""), c.get("Город", ""))
    sheets.set_state("amo_rename_done", "v1")
    _amo_save_log()


def amo_history_backfill_once(user_id: int) -> None:
    """Один раз: переписка из Avito в сделки, которые бот создал 20.11, пока интеграция не создавала сделок."""
    if not _amo_on() or not amo_crm.ready() or sheets.get_state("amo_hist_done", "") == "v2":
        return
    for c in sheets.all_contacts():
        lead = _amo_lead(c.get("id", ""))
        if lead not in BOT_MADE_LEADS or sheets.get_state(f"amo_hist_{c['id']}", "") or _hist_tries.get(c["id"], 0) >= 3:
            continue
        _hist_tries[c["id"]] = _hist_tries.get(c["id"], 0) + 1
        dialog = _load_dialog(user_id, c["chat_id"])
        if dialog:
            _amo_safe("переписка в сделку", _amo_history_note, c["id"], lead, dialog, c.get("Имя", ""))
        if not sheets.get_state(f"amo_hist_{c['id']}", "") and _hist_tries[c["id"]] < 3:
            return  # не получилось — повторим при следующей проверке (всего 3 попытки)
    sheets.set_state("amo_hist_done", "v2")


_user_id_for_amo = 0  # id аккаунта Avito — main() подставляет при старте (нужен, чтобы читать переписку)


AMO_FIELDS_VERSION = "cleanup-v1"


def amo_fields_once(user_id: int) -> None:
    """19.11, по «удали все 14» Романа: один раз удаляем лишние поля сделки и заполняем «Класс», «Экзамен»,
    «Комментарий», «Бюджет» у сделок, которые бот уже ведёт. Итог — Роману в Telegram."""
    if not _amo_on() or sheets.get_state("amo_fields_done", "") == AMO_FIELDS_VERSION:
        return
    sheets.set_state("amo_fields_done", AMO_FIELDS_VERSION)
    deleted = _amo_safe("удаление полей", amo_crm.delete_fields) or ["не получилось — подробности в /status"]
    filled = []
    for key, (_, value) in list(sheets._load_state().items()):
        if not (key.startswith("amo_") and str(value).isdigit()):
            continue
        row_id = key[len("amo_"):]
        c = sheets.get_contact_by_id(row_id)
        if not c:
            continue
        v = c["values"]
        dialog = _load_dialog(user_id, v["chat_id"])
        if not dialog:
            continue
        a = analyze_dialog(dialog)
        booked = next((norm_when(b.get("Когда пробный урок", "")) for b in reversed(sheets.get_bookings())
                       if (b.get("chat_id") or "").strip() == v["chat_id"]), "")
        comment = _amo_comment(v["Город"], a) + (f" · пробный {booked}" if booked else "")
        exam = a.get("category") if a.get("category") in ("ЕГЭ", "ОГЭ") else None
        done = _amo_safe("заполнение полей", amo_crm.fill_fields, int(value), a.get("grade"), exam, comment,
                         _amo_written(row_id))
        if done:
            _amo_save_written(row_id, done)
            filled.append(f"• {v['Имя']}: " + ", ".join(f"{k} {x}" for k, x in done.items() if k != "Комментарий"))
    sheets.set_state("amo_fields_report", f"{_now()}\n" + amo_crm.fields_report())
    tg.send_message(ADMIN_ID, "📇 amoCRM, поля сделки:\n" + "\n".join(deleted)
                    + "\n\nЗаполнил «Класс», «Экзамен», «Комментарий», «Бюджет» у сделок, которые веду:\n"
                    + ("\n".join(filled) or "• пока нечего заполнять"))


def _amo_trial_followups() -> None:
    """Через 35 минут после начала пробного спрашиваем Романа, прошёл ли он, — отмечаем в amoCRM."""
    if not _amo_on():
        return
    now = datetime.now(MSK)
    for b in sheets.get_bookings():
        when = norm_when(b.get("Когда пробный урок") or "")
        dt = _parse_msk(when)
        if not dt or not timedelta(minutes=35) <= now - dt <= timedelta(days=2):
            continue
        c = sheets.find_contact_by_chat(_booking_chat(_user_id_for_amo, b, dt, notify=False))
        row_id = c["values"]["id"] if c else ""
        if not row_id or not _amo_lead(row_id) or sheets.get_state(f"amo_trial_{row_id}", "") == when:
            continue
        sheets.set_state(f"amo_trial_{row_id}", when)
        tg.send_message(ADMIN_ID, f"🎓 Пробный с {b.get('Имя', '')} {when} — прошёл?\nОтмечу в amoCRM.",
                        tg.inline_keyboard([("✅ Прошёл", f"trok:{row_id}"), ("🚫 Не пришёл", f"trno:{row_id}")]))


# 16.12, Роман: «бот полностью автономный, на все ситуации». С DeepSeek только жалобы, звонок и подключение к идущему
# уроку остаются Роману; записанным клиентам (вопросы, перенос, отмена), вузу/колледжу/задачам отвечает модель.
COMPLAINT_RE = re.compile(r"обман|жалоб|плох\w+\s+отзыв|верните|хамств|ужас|позор|мошенн|деньги\s+назад", re.I)


def _hard_manual_reason(a: dict, ai: bool = False) -> str:
    """Где отвечает только Роман: урок идёт, реклама, жалобы, звонок; без модели — ещё задачи/вуз и записанные."""
    if a.get("call_request"):
        return "клиент просит перезвонить"
    if a.get("connecting"):
        return "клиент на связи по уроку"
    if a.get("spam"):
        return "реклама"
    if a.get("manual_only") and (not ai or COMPLAINT_RE.search(a.get("batch_text") or "")):
        return "нестандартная просьба (задача, вуз, жалоба)" if not ai else "похоже на жалобу"
    if a.get("link_sent") and not a.get("ack_only") and not ai:
        return "клиент уже записан"
    return ""


def _future_own(own: frozenset) -> str:
    """Ближайшая будущая запись клиента на пробный («дд.мм.гггг ЧЧ:ММ») или ""."""
    now = datetime.now(MSK)
    later = sorted(w for w in own if (d := _parse_msk(w)) and d > now - timedelta(minutes=30))
    return later[0] if later else ""


def _ai_meta(row_id: str, ai: dict | None, booked: str) -> None:
    """После _save_meta: что сделать после отправки ответа модели — перенести запись или отменить её."""
    if not ai or not booked or ai["action"] not in ("book", "cancel"):
        return
    try:
        meta = json.loads(sheets.get_state(f"meta_{row_id}", "") or "{}")
    except ValueError:
        meta = {}
    if ai["action"] == "cancel":
        meta["cancel"] = booked
    elif f"{ai['date_obj']:%d.%m.%Y} {ai['time']}" != booked:
        meta["move_from"] = booked
    sheets.set_state(f"meta_{row_id}", json.dumps(meta, ensure_ascii=False))


def _notify_client(user_id: int, chat_id: str, name: str, city: str, avito_msg_id: str, last_text: str,
                   slots_text: str, title: str = "Новое сообщение на Avito", when: tuple | None = None,
                   allow_auto: bool = True) -> None:
    # смотрим всю переписку, а не одно последнее сообщение: класс, цель, о чём уже договорились
    if LOCKED_STUB in (last_text or ""):
        last_text = "(текст скрыт Avito — нужна подписка «API мессенджера»)"
    dialog = _load_dialog(user_id, chat_id) or [{"direction": "in", "text": last_text, "created": time.time()}]
    locked = _is_locked(chat_id)
    if locked:
        allow_auto = False  # по одному последнему сообщению не отвечаем, да и отправить Avito не даст
    a = analyze_dialog(dialog)
    client_text = a["batch_text"] or last_text
    category = category_text(a)
    own = _own_keys(chat_id, name)
    variants = _build_variants(name, client_text, a, own)
    draft = variants[0]

    # один клиент — одна строка: если он уже писал, обновляем его строку, а старую карточку гасим
    existing = sheets.find_contact_by_chat(chat_id)
    row_id = existing["values"]["id"] if existing and existing["values"]["id"] else sheets.new_row_id()
    # 🧠 DeepSeek отвечает по смыслу всей переписки; правила — страховка и запасной вариант, если модель
    # недоступна или её ответ не прошёл проверку (ai_reply.validate)
    human = _human_text(chat_id, dialog)
    booked = _future_own(own)
    a = {**a, "booked_when": booked}
    ai, ai_tag, hard = None, "", _hard_manual_reason(a, _ai_enabled())
    if allow_auto and _ai_enabled() and not hard:
        ai = ai_reply.ai_reply(name, dialog, a, schedule(own), sheets.get_state("price_hint", ""), variants[0])
        if ai and ai["action"] == "cancel" and not booked:
            ai["action"] = "reply"  # отменять нечего — просто вежливый ответ
        if not ai:
            hard = _hard_manual_reason(a)  # модель не ответила — по записанным и задачам решает Роман, как раньше
        err = ai_reply.usage().get("last_error", "")
        if not ai and ("402" in err or "401" in err) and sheets.get_state("ai_alert_day", "") != today_str():
            sheets.set_state("ai_alert_day", today_str())  # не чаще раза в день
            tg.send_message(ADMIN_ID, "⚠️ DeepSeek не отвечает: " + ("закончился баланс — пополните на "
                            "platform.deepseek.com/top_up" if "402" in err else "ключ не подходит — проверьте DEEPSEEK_API_KEY")
                            + ". Пока отвечаю клиентам по правилам.")
    if ai and ai["think"]:
        sheets.set_state(f"brief_{chat_id}", ai["think"][:400])  # заметка о клиенте — в событие календаря
    if ai and ai["action"] in ("reply", "book", "cancel"):
        if ai["action"] == "book":
            d, t = ai["date_obj"], ai["time"]
            draft = (confirm_block(sheets.get_state("zoom_link", ""))
                     + f"\n\nЖду вас {day_label(d, datetime.now(MSK).date())} в {t} мск!")
            a = {**a, "confirmed": (d, t)}  # чтобы _save_meta запомнил окно и после отправки бот записал в таблицу
        else:
            draft = ai["text"]
        variants = [draft] + [v for v in variants if v != draft][:2]
        ai_tag = "🧠 "
    card = {"Имя": name, "Город": city, "Категория": category, "Сообщение клиента": client_text,
            "Черновик ответа": draft}

    # отвечать ли самому: только в распознанных ситуациях, при включённом автоответе и в пределах лимитов
    auto_ok, why = (False, "")
    if allow_auto and _auto_enabled():
        if hard:
            auto_ok, why = False, hard
        elif ai and ai["action"] == "manual":
            auto_ok, why = False, "DeepSeek считает, что лучше ответить вам: " + (ai.get("reason") or "нестандартный вопрос")
        elif ai:
            auto_ok, why = True, ""
        else:
            auto_ok, why = auto_decision(a, ", ".join(free_slots_today(own)), schedule(own))
        if auto_ok:
            # в «человеческом» чате человек и так ведёт диалог — вместо проверки «вы сейчас сами ведёте» ждём 15 минут
            auto_ok, why = _auto_limits_ok(chat_id, {} if human else a, existing)
    last_in_ts = max([m["created"] for m in dialog if m["direction"] == "in"] or [time.time()])
    wait_due = max(time.time(), last_in_ts + HUMAN_WAIT) if human and auto_ok else 0
    auto_title = (f" — отвечу сам через {AUTO_DELAY // 60} мин" if AUTO_DELAY else " — отвечаю сам")
    if wait_due:
        auto_title = (f" — в чате отвечали вы или Светлана; если до {datetime.fromtimestamp(wait_due, MSK):%H:%M} "
                      "никто не ответит, отвечу сам")
    card_text = _card_text(card, dialog, a.get("phone"), ai_tag + "🤖 " + title + auto_title if auto_ok
                           else ai_tag + title)
    if allow_auto and _auto_enabled() and not auto_ok and why:
        card_text += f"\n\n✋ Нужен ваш ответ: {why}"
    if ai and ai.get("think"):  # Роману видно, как модель поняла переписку и почему ответила так
        card_text += f"\n\n🧠 Как понял переписку: {ai['think']}"
    if ai and booked and ai["action"] == "cancel":
        card_text += f"\n\n❌ После ответа отменю пробный {booked} (в таблице и календаре)."
    elif ai and booked and ai["action"] == "book":
        card_text += f"\n\n🔁 После ответа перенесу пробный с {booked}."
    if locked:
        card_text += "\n\n" + LOCKED_WHY + AVITO_CHAT_URL.format(chat_id)
    # без задержки отменять нечего — кнопки обычные (останутся, только если отправка вдруг не удалась)
    buttons = _auto_buttons(row_id) if auto_ok and (AUTO_DELAY or wait_due) else _card_buttons(row_id)
    sent = tg.send_message(ADMIN_ID, card_text, reply_markup=buttons)
    if auto_ok:
        _schedule_auto(row_id, chat_id, avito_msg_id, draft, sent.get("message_id"), due=wait_due or None)
    print(f"NEW_MESSAGE: {name} ({city}) -> notified")
    date, hhmm = when or (today_str(), _hhmm())
    if existing and existing["values"]["id"]:
        _retire_old_cards(row_id, existing["values"].get("telegram_msg_id"))
        sheets.update_contact(row_id, {
            "Дата": date, "Время": hhmm, "Имя": name, "Город": city, "Категория": category,
            "Сообщение клиента": client_text, "Черновик ответа": draft, "Статус": "ожидает",
            "avito_msg_id": avito_msg_id, "telegram_msg_id": sent.get("message_id"),
        })
    else:
        sheets.log_contact(chat_id, avito_msg_id, name, city, category, client_text, draft,
                           sent.get("message_id"), row_id=row_id)
    sheets.set_state(f"var_{row_id}", json.dumps(variants, ensure_ascii=False))
    sheets.set_state(f"card_{sent.get('message_id')}", row_id)
    sheets.set_state(f"vardate_{row_id}", today_str())
    _save_meta(row_id, a, own)
    _ai_meta(row_id, ai, booked)
    # amoCRM — до автоответа, чтобы ответ бота тоже лёг в сделку примечанием
    _amo_message(row_id, not (existing and existing["values"]["id"]), name, city, category, chat_id, a, client_text,
                 why if (allow_auto and _auto_enabled() and not auto_ok) else "")
    if auto_ok and not AUTO_DELAY and not wait_due and row_id in _pending_auto:
        # отвечаем сразу — уже после того, как заявка и время записи сохранены в таблицу
        _send_auto(user_id, row_id, _pending_auto[row_id])


OLD_MESSAGE_SECONDS = 48 * 3600


def skip_old_pending_once(user_id: int) -> None:
    """Один раз: заявки «ожидает», где последнее сообщение клиента старше двух суток, — это не новые обращения.
    Помечаем «пропущено», гасим кнопки (чтобы не отправить им черновик с прошедшим временем), Роману — список."""
    if sheets.get_state("cleanup_old", "") == "v1":
        return
    sheets.set_state("cleanup_old", "v1")
    skipped = []
    for c in sheets.all_contacts():
        if c["Статус"] != "ожидает" or c["Имя"] == "—":
            continue
        last_in = [m for m in _load_dialog(user_id, c["chat_id"]) if m["direction"] == "in" and m["text"].strip()]
        if not last_in or time.time() - last_in[-1]["created"] <= OLD_MESSAGE_SECONDS:
            continue
        when = datetime.fromtimestamp(last_in[-1]["created"], MSK)
        sheets.update_contact(c["id"], {"Статус": f"пропущено (старое сообщение от {when:%d.%m})",
                                        "Дата": when.strftime("%d.%m.%Y"), "Время": when.strftime("%H:%M")})
        if c.get("telegram_msg_id"):
            tg.edit_message_reply_markup(ADMIN_ID, int(c["telegram_msg_id"]), tg.inline_keyboard(
                [(f"🕓 Старое сообщение от {when:%d.%m} — пропущено", "noop")]))
        _variant_msgs.pop(c["id"], None)
        skipped.append(f"• {c['Имя']} — последнее сообщение {when:%d.%m}")
    if skipped:
        tg.send_message(ADMIN_ID, "Разобрался с карточками, пришедшими в 18:27: это не новые заявки, а старые переписки "
                                  "(клиенты писали больше двух суток назад). Пометил их «пропущено» и отключил кнопки, "
                                  "чтобы случайно не отправить черновик с прошедшим временем:\n" + "\n".join(skipped)
                                  + "\n\nЕсли кому-то хотите написать — ответьте (reply) на его карточку.")


REFRESH_VERSION = "dialog-v2"  # v2 (08.11): «не хочу» = отказ, «напишу во вторник» = ждём, без вопроса о времени


def refresh_pending_once(user_id: int) -> None:
    """После перехода на разбор всей переписки: один раз пересчитать заявки, которые ждут ответа,
    и прислать по ним новые карточки (у старых были неверная категория и черновик)."""
    if sheets.get_state("refreshed", "") == REFRESH_VERSION:
        return
    sheets.set_state("refreshed", REFRESH_VERSION)  # сначала отметка — чтобы при сбое не слать карточки каждый час
    pending = [c for c in sheets.all_contacts() if c["Статус"] == "ожидает" and c["Имя"] != "—"]
    if not pending:
        return
    tg.send_message(ADMIN_ID, f"Пересчитал заявки, которые ждут ответа ({len(pending)}), с учётом всей переписки "
                              "в Avito — новые карточки ниже, старые кнопки отключены.")
    for c in pending:
        _notify_client(user_id, c["chat_id"], c["Имя"], c["Город"], c["avito_msg_id"], c["Сообщение клиента"],
                       today_slots(), title="Заявка ждёт ответа (обновлено по всей переписке)",
                       when=(c["Дата"], c["Время"]), allow_auto=False)


_phase = {}


def _timed(name: str, fn, *args) -> None:
    t = time.time()
    try:
        fn(*args)
    except Exception as e:
        _note_error(name, e)
    finally:
        _phase[name] = round(time.time() - t, 1)


def _housekeeping(user_id: int) -> None:
    """Всё, кроме ответов клиентам: запись из чатов, напоминания, лист записей, календарь, amoCRM. Между шагами —
    быстрая проверка новых сообщений, чтобы клиент не ждал, пока идёт долгая работа с amoCRM."""
    _timed("запись из Avito", avito_link_bookings, user_id)
    _timed("напоминания", _trial_reminders, user_id)
    _quick_messages(user_id)
    _timed("лист записей", booking_rows_check)
    _timed("возврат записей", restore_erased_bookings, user_id)
    _timed("календарь", gcal_sync)
    _quick_messages(user_id)
    for name, fn, args in (("amo: разовые", amo_sync_bookings_once, ()), ("amo: поля", amo_fields_once, (user_id,)),
                           ("amo: ручные записи", amo_manual_bookings, (user_id,)), ("amo: удаление", amo_remove_once, ()),
                           ("amo: сделки", amo_catch_up, (user_id,)), ("amo: дубли", amo_duplicates_check, ()), ("amo: сверка записей", amo_reconcile_bookings, ()),
                           ("amo: история", amo_history_backfill_once, (user_id,)), ("amo: имена", amo_rename_once, ()),
                           ("amo: после пробного", _amo_trial_followups, ())):
        _timed(name, fn, *args)
    _quick_messages(user_id)


_last_quick = [0.0]
QUICK_EVERY = 20  # секунд: так часто смотрим новые сообщения, даже посреди долгой проверки


def _quick_messages(user_id: int) -> None:
    if time.time() - _last_quick[0] < QUICK_EVERY:
        return
    _last_quick[0] = time.time()
    _timed("новые сообщения", check_new_avito_messages, user_id)
    _timed("автоответы", process_due_autos, user_id)


def _run_avito_check(user_id: int) -> None:
    t = time.time()
    try:
        maybe_ask_daily_slots()
        try:
            maybe_morning_summary()
        except Exception as e:
            _note_error("утренняя сводка", e)
        _timed("порядок в листе записей", maybe_tidy_bookings)
        _last_quick[0] = time.time()
        _phase.clear()
        t0 = time.time()
        check_new_avito_messages(user_id)
        _phase["новые сообщения"] = round(time.time() - t0, 1)
        _housekeeping(user_id)
    except Exception as e:
        print("ERROR avito check:", traceback.format_exc())
        _note_error("проверка Avito", e)
        _stats["avito_fails"] += 1
        if _stats["avito_fails"] == 3:  # одно предупреждение, а не каждую минуту
            try:
                tg.send_message(ADMIN_ID, f"⚠️ Уже 3 раза подряд не получается проверить Avito: {tg.clean_error(e)[:200]}")
            except Exception:
                pass
        return
    if _stats["avito_fails"] >= 3:
        tg.send_message(ADMIN_ID, "✅ Проверка Avito снова работает.")
    _stats["avito_fails"] = 0
    _stats["last_check"] = time.time()
    _stats["check_secs"] = time.time() - t
    s = tg.stats
    slow = ", ".join(f"{k} {v:g}" for k, v in sorted(_phase.items(), key=lambda x: -x[1]) if v >= 1)
    sheets.set_state("last_alive", f"{_now()} ({_stats['host']}) | Telegram: запросов {s['calls']}, "
                                   f"не прошло {s['fails']}, медленных {s['slow']}, макс {s['max_secs']:.1f} с"
                                   f" | цикл {_stats['check_secs']:.0f} с" + (f" ({slow})" if slow else ""))


# ---------- главный цикл ----------

def _code_signature() -> tuple:
    here = os.path.dirname(os.path.abspath(__file__))
    files = [os.path.join(here, f) for f in os.listdir(here) if f.endswith(".py")]
    files.append(os.path.join(here, "..", "client.py"))
    return tuple(sorted((f, os.path.getmtime(f)) for f in files if os.path.exists(f)))


def _telegram_diag() -> str:
    """Сколько занимает установка соединения с api.telegram.org с этой машины (по IPv4)."""
    import socket
    parts = []
    addrs = sorted({(a[0], a[4][0]) for a in socket.getaddrinfo("api.telegram.org", 443, type=socket.SOCK_STREAM)})
    for family, ip in addrs:
        res = []
        for _ in range(3):
            t = time.time()
            try:
                s = socket.socket(family, socket.SOCK_STREAM)
                s.settimeout(5)
                s.connect((ip, 443))
                s.close()
                res.append(f"{time.time() - t:.2f}с")
            except OSError as e:
                res.append(f"нет за {time.time() - t:.0f}с ({e.__class__.__name__})")
        parts.append(f"{ip}: {', '.join(res)}")
    return "; ".join(parts)


_selftest = {"thread": None, "out": None}


def _maybe_ai_selftest() -> None:
    """16.12: ai_selftest_req = 1 в «Состоянии» — один раз прогоняем ai_reply.selftest() в фоне (около 2–5 минут,
    бот в это время работает как обычно) и пишем ответы модели в ai_selftest."""
    import threading
    t = _selftest["thread"]
    if t is None:
        if not _ai_enabled() or sheets.get_state("ai_selftest_req", "") != "1":
            return
        sheets.set_state("ai_selftest_req", f"идёт с {_now()}")
        def run():
            try:
                _selftest["out"] = ai_reply.selftest()
            except Exception as e:
                _selftest["out"] = {"ошибка": str(e)[:300]}
        _selftest["thread"] = threading.Thread(target=run, daemon=True)
        _selftest["thread"].start()
    elif not t.is_alive() and _selftest["out"] is not None:
        sheets.set_state("ai_selftest", f"{_now()} " + json.dumps(_selftest["out"], ensure_ascii=False)[:45000])
        sheets.set_state("ai_selftest_req", f"готово {_now()}")
        _selftest["out"] = None


def main() -> None:
    host = os.uname().nodename if hasattr(os, "uname") else "local"
    sheets.set_state("tg_diag", f"{_now()} соединение с Telegram: {_telegram_diag()}")
    _stats["host"] = "хостинг reg.ru" if "reg.ru" in host else host
    _stats["started"] = _now()
    sheets.set_state("last_start", f"{_now()} ({host})")
    if not sheets.get_state("bot_sent_since", ""):
        sheets.set_state("bot_sent_since", str(int(time.time())))
    sheets.set_state("sheets_diag", f"{_now()}: повторы при сбоях Google: "
                     + (", ".join(sheets.RETRY_PATCHED) or "НЕ ВКЛЮЧЕНЫ"))
    # 06.11 бот упал при запуске на коротком обрыве связи с Avito — даём ему три попытки, а не одну
    for attempt in range(3):
        try:
            user_id = avito_client.get_self_account()["id"]
            globals()["_user_id_for_amo"] = user_id
            break
        except Exception:
            if attempt == 2:
                raise
            time.sleep(10)
    if RUN_SECONDS:  # только на хостинге: склейка удаляет строки, второй процесс сбил бы номера строк
        removed = sheets.dedupe_contacts()
        if removed:
            sheets.set_state("last_dedupe", f"{_now()}: склеил повторы клиентов, убрал строк: {removed}")
    sheets.get_logged_msg_ids()  # прогреваем кэш таблицы до первых нажатий
    # уже отправленные карточки (есть в таблице) второй раз не шлём и после перезапуска
    _notified_msgs.update(sheets.get_logged_msg_ids())
    _load_pending_auto()  # автоответы, назначенные до перезапуска
    # видно в «Состоянии»: есть ли ключ DeepSeek и отвечает ли модель (сам ключ не пишем)
    test = ai_reply.ping() if _ai_enabled() else "не проверял (DeepSeek выключен)"
    sheets.set_state("ai_diag", f"{_now()}: HTTP API; ключ {'есть' if ai_reply.available() else 'нет'}; "
                                f"тестовый запрос: {test}")
    try:  # amoCRM: пока только проверка ключа и чтение воронок (сам токен не пишем)
        amo_short, amo_pipes = amo_crm.diag()
        sheets.set_state("amo_diag", f"{_now()}: {amo_short}")
        if amo_pipes:
            sheets.set_state("amo_pipelines", amo_pipes)
        q = sheets.get_state("amo_lookup_q", "")
        if q and amo_crm.ready():  # разовая проверка: запрос кладётся в «Состояние», ответ — туда же
            sheets.set_state("amo_lookup_result", f"{_now()} «{q}»:\n" + "\n\n".join(
                amo_crm.lookup(part.strip()) for part in q.split("|") if part.strip()))
            sheets.set_state("amo_lookup_q", "")
        if amo_crm.ready():
            try:  # 24.11: кто ответственный (только чтение) — проверить, что бот нашёл Романа
                if sheets.get_state("amo_reassign_done", "") != "potapov-v1":
                    sheets.set_state("amo_reassign_done", "potapov-v1")  # сначала отметка: один раз, даже при сбое
                    moved = amo_crm.reassign_open("потапов")
                    tg.send_message(ADMIN_ID, "📇 amoCRM: перевёл на вас открытые сделки Потапова Александра "
                                              f"({len(moved)}):\n" + ("\n".join("• " + m for m in moved) or "• не нашёл")
                                    + "\nЭтапы и задачи не менял.")
                sheets.set_state("amo_owners", f"{_now()}\n{amo_crm.owners_report()}")
            except Exception as e:
                sheets.set_state("amo_owners", f"{_now()}: ошибка {str(e)[:200]}")
            try:  # 03.12: этапы сделок за неделю против записей на пробный — только чтение, для проверки
                sheets.set_state("amo_stage_report", f"{_now()}\n" + _amo_stage_report())
            except Exception as e:
                sheets.set_state("amo_stage_report", f"{_now()}: ошибка {str(e)[:200]}")
            try:  # 04.12: видна ли в сделках переписка из чата Avito (интеграция) — только чтение
                rows = []
                for c in sheets.all_contacts()[-25:]:
                    lead = _amo_lead(c.get("id", ""))
                    if lead:
                        rows.append(f"• {c.get('Имя')} ({c.get('Город')}) #{lead}: {amo_crm.chat_info(lead)}")
                uns = amo_crm._get("leads/unsorted", {"limit": 50})
                rows.append(f"Неразобранное: {len((uns.get('_embedded') or {}).get('unsorted', []))}")
                sheets.set_state("amo_chat_report", f"{_now()}\n" + "\n".join(rows))
            except Exception as e:
                sheets.set_state("amo_chat_report", f"{_now()}: ошибка {str(e)[:200]}")
        if amo_crm.ready():
            sheets.set_state("amo_fields_diag", f"{_now()}: {amo_crm.ensure_fields()}")
            sheets.set_state("amo_fields_report", f"{_now()}\n" + amo_crm.fields_report())
        if amo_crm.ready():
            known = {c["Имя"].strip().lower() for c in sheets.all_contacts() if c.get("Имя")}
            sheets.set_state("amo_avito_diag", f"{_now()}\n" + amo_crm.avito_channel_diag(known))
    except Exception as e:
        _note_error("проверка amoCRM", e)
    if RUN_SECONDS and len(sheets._load_state()) > 1500:
        try:
            cleaned = sheets.compact_state({c["id"] for c in sheets.all_contacts() if c["id"]})
            sheets.set_state("last_compact", f"{_now()}: убрал служебных строк: {cleaned}")
        except Exception as e:
            _note_error("уборка «Состояния»", e)
    if RUN_SECONDS:
        try:
            refresh_pending_once(user_id)
            skip_old_pending_once(user_id)
        except Exception as e:
            _note_error("пересчёт заявок", e)
    sheets.set_state("last_run", f"{_now()} ({host})")
    offset = int(sheets.get_state("telegram_last_update_id", "0") or "0")
    deadline = time.time() + RUN_SECONDS
    until_second = os.getenv("RUN_UNTIL_SECOND")
    if until_second:
        now = time.time()
        deadline = max(now - now % 60 + int(until_second), now + 5)
    last_avito_check = 0.0
    code_sig = _code_signature()

    while True:
        _maybe_ai_selftest()
        if RUN_SECONDS and _code_signature() != code_sig:
            print("Код обновился — завершаюсь, cron перезапустит с новой версией")
            break
        remaining = deadline - time.time()
        # к следующей проверке Avito просыпаемся вовремя, но нажатия кнопок long-poll отдаёт мгновенно
        until_check = AVITO_CHECK_INTERVAL - (time.time() - last_avito_check)
        until_quick = QUICK_EVERY - (time.time() - _last_quick[0])
        try:
            poll_timeout = int(max(0, min(25, remaining, until_check, until_quick))) if RUN_SECONDS else 0
            offset = process_telegram_updates(user_id, offset, poll_timeout)
            process_due_autos(user_id)
        except Exception as e:
            print("ERROR telegram poll:", tg.clean_error(traceback.format_exc()))
            _note_error("Telegram", e)
            time.sleep(2)

        if time.time() - last_avito_check >= AVITO_CHECK_INTERVAL:
            # 03.12: интервал — от НАЧАЛА проверки (раньше от конца: долгая проверка + 60 с ожидания)
            last_avito_check = time.time()
            _run_avito_check(user_id)
        elif last_avito_check and RUN_SECONDS:
            _quick_messages(user_id)  # новые сообщения клиентов — каждые 20 секунд, а не раз в цикл

        if time.time() >= deadline:
            break
    sheets.set_state("last_end", _now())


if __name__ == "__main__":
    try:
        main()
    except Exception:
        err = tg.clean_error(traceback.format_exc())
        print("ERROR fatal:", err)
        try:
            sheets.set_state("last_error", f"{_now()}: {err[-600:]}")
        except Exception:
            pass
        raise
