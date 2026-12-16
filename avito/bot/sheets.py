import re
import uuid
from datetime import datetime, timedelta, timezone

import gspread
from google.oauth2.service_account import Credentials

from config import CREDENTIALS_FILE, SPREADSHEET_ID

# ---------- повторы при временных сбоях Google ----------
# 17.11 15:34 Google ответил 503 «The service is currently unavailable» — процесс упал, бот лежал до следующего
# запуска cron. Теперь каждый запрос к таблице при 429/5xx или обрыве связи повторяется: через 1, 3, 7 и 15 с.
# Повторять записи безопасно: бот пишет в конкретные ячейки (а _append ещё и проверяет, что строка пуста).
import time  # noqa: E402

import google.auth.exceptions  # noqa: E402
import requests  # noqa: E402

RETRY_DELAYS = [1, 3, 7, 15]
RETRY_CODES = {429, 500, 502, 503, 504}
retry_stats = {"retries": 0, "last": ""}


def _with_retries(orig):
    def request(self, *args, **kwargs):
        for attempt, delay in enumerate(RETRY_DELAYS + [None]):
            try:
                return orig(self, *args, **kwargs)
            except gspread.exceptions.APIError as e:
                code = getattr(getattr(e, "response", None), "status_code", None)
                if code not in RETRY_CODES or delay is None:
                    raise
                why = f"Google {code}"
            # TransportError — обрыв при получении токена доступа Google (oauth2.googleapis.com), 18.11 на ноутбуке
            except (requests.ConnectionError, requests.Timeout, google.auth.exceptions.TransportError) as e:
                if delay is None:
                    raise
                why = type(e).__name__
            retry_stats["retries"] += 1
            retry_stats["last"] = f"{datetime.now():%d.%m %H:%M} {why}, повтор через {delay} с"
            print("SHEETS RETRY:", retry_stats["last"])
            time.sleep(delay)
    return request


# gspread 5 (хостинг) — Client.request, gspread 6 (ноутбук) — HTTPClient.request
RETRY_PATCHED = []
for _mod, _cls in (("client", "Client"), ("http_client", "HTTPClient")):
    _klass = getattr(getattr(gspread, _mod, None), _cls, None)
    if _klass is not None and "request" in _klass.__dict__ and not getattr(_klass.request, "_retries", False):
        _klass.request = _with_retries(_klass.request)
        _klass.request._retries = True
        RETRY_PATCHED.append(f"gspread {gspread.__version__} {_cls}")

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

CONTACTS_SHEET = "Обращения"
CONTACTS_HEADERS = [
    "Дата", "Время", "Имя", "Город", "Категория", "Сообщение клиента",
    "Черновик ответа", "Статус",
    "id", "chat_id", "avito_msg_id", "telegram_msg_id",  # технические, не трогать
]

BOOKINGS_SHEET = "Записаны на пробный"
BOOKINGS_HEADERS = [
    "Дата и время", "Имя", "Телефон", "chat_id", "Когда пробный урок", "Класс/цель",
]

STATE_SHEET = "Состояние"
STATE_HEADERS = ["key", "value"]

# Бот — единственный, кто пишет в таблицу, поэтому читаем листы один раз при запуске и дальше держим их в памяти.
# Одно чтение Google Таблицы с хостинга занимает секунды, а кнопки в Telegram должны отвечать сразу.
# Правки, сделанные в таблице руками, бот увидит после перезапуска (не реже раза в час).


# 14.12: в 05:48 бот завис на 14 часов — повтор запроса к таблице после ConnectionError так и не вернулся.
# У gspread по умолчанию нет таймаута (ждёт ответа вечно). Теперь: 10 с на соединение, 60 с на ответ;
# Timeout ловится _with_retries выше и повторяется, как обрыв связи.
GOOGLE_TIMEOUT = (10, 60)


def _client():
    creds = Credentials.from_service_account_file(CREDENTIALS_FILE, scopes=SCOPES)
    client = gspread.authorize(creds)
    if hasattr(client, "set_timeout"):
        client.set_timeout(GOOGLE_TIMEOUT)
    else:  # старые gspread 5.x без set_timeout читают атрибут timeout
        client.timeout = GOOGLE_TIMEOUT
    return client


_sheet_cache = {}

# RAW: иначе Google превращает "02.11.2026" в дату и бот перестаёт узнавать сегодняшний день
RAW = "RAW"


def _set_cell(sheet, row: int, col: int, value: str) -> None:
    sheet.update(values=[[value]], range_name=gspread.utils.rowcol_to_a1(row, col), value_input_option=RAW)


def _append(sheet, values: list, key_in_a: bool = False) -> int:
    """Дописывает строку в первую пустую строку после последней заполненной и возвращает её номер.
    append_row от Google здесь не используем: 08.11 он раз за разом писал в строку 13 ПОВЕРХ существующей
    заявки (проверено на копии листа) — две заявки затирали друг друга, и бот слал карточку каждую минуту."""
    # не по колонке A: в строках, вписанных руками, она бывает пустой (23.11 так терялись записи на пробный).
    # Лист «Состояние» большой, а ключ в A есть всегда, — для него быстрый способ.
    row_num = (len(sheet.col_values(1)) if key_in_a else len(sheet.get_all_values())) + 1
    if row_num > sheet.row_count:
        sheet.add_rows(200)
    if any(c.strip() for c in sheet.row_values(row_num)):  # страховка: в занятую строку не пишем
        raise RuntimeError(f"Строка {row_num} листа «{sheet.title}» неожиданно занята — не записываю поверх")
    sheet.update(values=[values], range_name=f"A{row_num}", value_input_option=RAW)
    return row_num


def _get_or_create_sheet(spreadsheet, name: str, headers: list, any_order: bool = False):
    """any_order — колонки можно переставлять руками (лист читается и пишется по названиям колонок)."""
    if name in _sheet_cache:
        return _sheet_cache[name]
    try:
        sheet = spreadsheet.worksheet(name)
    except gspread.exceptions.WorksheetNotFound:
        sheet = spreadsheet.add_worksheet(title=name, rows=2000, cols=len(headers))
        sheet.append_row(headers)
        _sheet_cache[name] = sheet
        return sheet
    first = sheet.row_values(1)
    if not first:
        sheet.update(values=[headers], range_name="A1", value_input_option=RAW)
    elif first != headers and not (any_order and set(headers) <= set(first)):
        # Раньше здесь лист очищался целиком — так можно потерять все заявки. Теперь только останавливаемся.
        raise RuntimeError(f"В листе «{name}» изменена первая строка (заголовки) — данные не трогаю. "
                           f"Нужно: {', '.join(headers)}")
    _sheet_cache[name] = sheet
    return sheet


def _find_row(sheet, value: str, col: int) -> int | None:
    """Где строка с этим значением в колонке сейчас на самом деле (её могли сдвинуть, удалив строки вручную)."""
    cell = sheet.find(value, in_column=col)  # gspread 5.x и 6.x: None, если не нашлось
    return cell.row if cell else None


_ss_cache = None


def _spreadsheet():
    global _ss_cache
    if _ss_cache is None:
        _ss_cache = _client().open_by_key(SPREADSHEET_ID)
    return _ss_cache


_IDX = {h: i for i, h in enumerate(CONTACTS_HEADERS)}

# ---------- обращения ----------

_contacts = None  # номер строки в таблице -> список значений


def _contacts_sheet():
    return _get_or_create_sheet(_spreadsheet(), CONTACTS_SHEET, CONTACTS_HEADERS)


def _load_contacts() -> dict:
    global _contacts
    if _contacts is None:
        rows = _contacts_sheet().get_all_values()[1:]
        _contacts = {}
        for i, r in enumerate(rows, start=2):
            _contacts[i] = (r + [""] * len(CONTACTS_HEADERS))[:len(CONTACTS_HEADERS)]
    return _contacts


def new_row_id() -> str:
    return str(uuid.uuid4())[:8]


def get_logged_msg_ids() -> set:
    i = _IDX["avito_msg_id"]
    return {r[i] for r in _load_contacts().values() if r[i]}


def all_contacts() -> list[dict]:
    return [dict(zip(CONTACTS_HEADERS, r)) for _, r in sorted(_load_contacts().items())]


def log_contact(chat_id: str, avito_msg_id: str, name: str, city: str, category: str, client_text: str, draft: str,
                 telegram_msg_id: int | None, status: str = "ожидает", row_id: str | None = None) -> str:
    contacts = _load_contacts()
    row_id = row_id or new_row_id()
    now = datetime.now()
    row = [""] * len(CONTACTS_HEADERS)
    row[_IDX["Дата"]] = now.strftime("%d.%m.%Y")
    row[_IDX["Время"]] = now.strftime("%H:%M")
    row[_IDX["Имя"]] = name or "—"
    row[_IDX["Город"]] = city or "—"
    row[_IDX["Категория"]] = category or "—"
    row[_IDX["Сообщение клиента"]] = client_text or ""
    row[_IDX["Черновик ответа"]] = draft or ""
    row[_IDX["Статус"]] = status
    row[_IDX["id"]] = row_id
    row[_IDX["chat_id"]] = chat_id
    row[_IDX["avito_msg_id"]] = avito_msg_id
    row[_IDX["telegram_msg_id"]] = str(telegram_msg_id or "")
    row_num = _append(_contacts_sheet(), row) or (max(contacts, default=1) + 1)
    contacts[row_num] = row
    return row_id


def get_contact_by_id(row_id: str) -> dict | None:
    idx = _IDX["id"]
    for i, r in _load_contacts().items():
        if r[idx] == row_id:
            return {"row": i, "values": dict(zip(CONTACTS_HEADERS, r))}
    return None


def find_contact_by_chat(chat_id: str) -> dict | None:
    idx = _IDX["chat_id"]
    for i, r in sorted(_load_contacts().items(), reverse=True):
        if r[idx] == chat_id:
            return {"row": i, "values": dict(zip(CONTACTS_HEADERS, r))}
    return None


def _reload_contacts() -> None:
    global _contacts
    _contacts = None
    _load_contacts()


def update_contact(row_id: str, fields: dict) -> None:
    """Переписывает строку клиента одним запросом (новое сообщение того же клиента — та же строка).
    Перед записью проверяем, что по запомненному номеру всё ещё этот клиент: если строки удаляли или
    двигали руками, номер сдвигается, и без проверки данные одного клиента легли бы поверх другого
    (03.11 так пропала строка Веры)."""
    found = get_contact_by_id(row_id)
    if not found:
        return
    sheet = _contacts_sheet()
    row_num = found["row"]
    width = len(CONTACTS_HEADERS)
    current = (sheet.row_values(row_num) + [""] * width)[:width]
    if current[_IDX["id"]] != row_id:
        _reload_contacts()
        again = get_contact_by_id(row_id)
        if not again:  # строку удалили вручную — не воскрешаем и, главное, не пишем в чужую
            print(f"WARN: строки {row_id} больше нет в таблице — запись пропущена")
            return
        row_num = again["row"]
        current = (sheet.row_values(row_num) + [""] * width)[:width]
    # за основу — то, что сейчас в таблице: ручные правки Романа в других ячейках сохраняются
    values = list(current)
    for k, v in fields.items():
        values[_IDX[k]] = "" if v is None else str(v)
    _load_contacts()[row_num] = values
    end_col = gspread.utils.rowcol_to_a1(row_num, len(CONTACTS_HEADERS))
    sheet.update(values=[values], range_name=f"A{row_num}:{end_col}", value_input_option=RAW)


def dedupe_contacts() -> int:
    """Один клиент — одна строка. Склеивает строки с одинаковым chat_id: остаётся первая по месту,
    в ней — данные самой свежей (имя и город берутся из любой, где они есть). Возвращает, сколько строк удалено.
    Вызывать только при старте бота: номера строк в памяти после удаления пересчитываются."""
    global _contacts
    sheet = _contacts_sheet()
    rows = sheet.get_all_values()[1:]
    groups = {}
    for i, r in enumerate(rows, start=2):
        r = (r + [""] * len(CONTACTS_HEADERS))[:len(CONTACTS_HEADERS)]
        if r[_IDX["chat_id"]]:
            groups.setdefault(r[_IDX["chat_id"]], []).append((i, r))
    to_delete = []
    dup_rows = sum(len(items) - 1 for items in groups.values() if len(items) > 1)
    if dup_rows > 5:
        # столько повторов разом — признак сбоя, а не обычных дублей; удалять строки в таком случае опасно
        raise RuntimeError(f"В «Обращениях» {dup_rows} повторов клиентов — склейку не делаю, нужна проверка")
    for items in groups.values():
        if len(items) < 2:
            continue
        keep_row = items[0][0]
        merged = list(items[-1][1])
        for col in ("Имя", "Город"):
            if merged[_IDX[col]] in ("", "—"):
                merged[_IDX[col]] = next((r[_IDX[col]] for _, r in reversed(items) if r[_IDX[col]] not in ("", "—")), "—")
        end_col = gspread.utils.rowcol_to_a1(keep_row, len(CONTACTS_HEADERS))
        sheet.update(values=[merged], range_name=f"A{keep_row}:{end_col}", value_input_option=RAW)
        to_delete += [i for i, _ in items[1:]]
    for i in sorted(to_delete, reverse=True):
        sheet.delete_rows(i)
    _contacts = None  # перечитать с новыми номерами строк
    return len(to_delete)


def find_row_id_by_telegram_msg_id(telegram_msg_id: int) -> str | None:
    idx = _IDX["telegram_msg_id"]
    for r in _load_contacts().values():
        if r[idx] == str(telegram_msg_id):
            return r[_IDX["id"]]
    return None


def mark_status_cached(row_id: str, status: str, new_draft: str | None = None) -> None:
    """Только в памяти и мгновенно; в таблицу затем пишет update_contact_status."""
    found = get_contact_by_id(row_id)
    if found:
        cached = _load_contacts()[found["row"]]
        cached[_IDX["Статус"]] = status
        if new_draft is not None:
            cached[_IDX["Черновик ответа"]] = new_draft


def update_contact_status(row_id: str, status: str, new_draft: str | None = None) -> None:
    fields = {"Статус": status}
    if new_draft is not None:
        fields["Черновик ответа"] = new_draft
    update_contact(row_id, fields)


_bookings = None  # строки листа «Записаны на пробный» (в памяти, как и остальные листы)


def tidy_bookings(sort_key, remove_empty: bool = True, stable: dict | None = None) -> tuple[int, int, bool]:
    """04.12, Роман: «каждую ночь — сортировка по дате пробного и без пустых строк». Удаляет строки без имени и без
    времени (остаётся только chat_id/«—» — так выглядят строки, очищенные руками), затем сортирует остальные по
    sort_key(«Когда пробный урок») средствами Google (строки переезжают вместе с цветами и пометками).
    Сортируем через временный столбец справа и сразу его удаляем.
    16.12: remove_empty=False — только сортировка (днём). stable — словарь, где между вызовами хранится подпись листа:
    сортируем, только если лист с прошлого вызова не менялся (никто не печатает в нём прямо сейчас).
    Возвращает (удалено строк, всего записей, переставляли ли строки)."""
    global _bookings
    ss = _spreadsheet()
    ws = ss.worksheet(BOOKINGS_SHEET)
    vals = ws.get_all_values()
    if len(vals) < 2:
        return 0, 0, False
    head = vals[0]
    iw, ina = head.index("Когда пробный урок"), head.index("Имя")
    if stable is not None:
        sig = hash(tuple(tuple(r) for r in vals))
        changed, stable["sig"] = stable.get("sig") != sig, sig
        keys = [sort_key(r[iw]) for r in vals[1:] if r[iw].strip()]
        if changed or keys == sorted(keys):
            return 0, len(vals) - 1, False
    empty = [i for i, r in enumerate(vals) if i > 0 and not r[iw].strip()
             and not r[ina].strip().strip("—").strip()] if remove_empty else []
    if empty:
        ss.batch_update({"requests": [{"deleteDimension": {"range": {
            "sheetId": ws.id, "dimension": "ROWS", "startIndex": i, "endIndex": i + 1}}}
            for i in sorted(empty, reverse=True)]})
        vals = ws.get_all_values()
    n, ncol = len(vals), len(head)
    keys = [sort_key(r[iw]) for r in vals[1:]]
    moved = n > 2 and keys != sorted(keys)
    if moved:
        if ws.col_count < ncol + 1:
            ws.add_cols(1)
        try:
            ss.batch_update({"requests": [
                {"updateCells": {"range": {"sheetId": ws.id, "startRowIndex": 1, "endRowIndex": n,
                                           "startColumnIndex": ncol, "endColumnIndex": ncol + 1},
                                 "rows": [{"values": [{"userEnteredValue": {"stringValue": k}}]} for k in keys],
                                 "fields": "userEnteredValue"}},
                {"sortRange": {"range": {"sheetId": ws.id, "startRowIndex": 1, "endRowIndex": n,
                                         "startColumnIndex": 0, "endColumnIndex": ncol + 1},
                               "sortSpecs": [{"dimensionIndex": ncol, "sortOrder": "ASCENDING"}]}}]})
        finally:
            ws = ss.worksheet(BOOKINGS_SHEET)
            if ws.col_count > ncol:
                ss.batch_update({"requests": [{"deleteDimension": {"range": {
                    "sheetId": ws.id, "dimension": "COLUMNS", "startIndex": ncol, "endIndex": ws.col_count}}}]})
    if moved or empty:
        _bookings = None  # перечитаем лист при следующем обращении
    return len(empty), n - 1, moved
_bookings_head = list(BOOKINGS_HEADERS)  # порядок колонок в листе: 16.11 «Класс/цель» перенесли во 2-й столбец


def get_bookings() -> list[dict]:
    global _bookings, _bookings_head
    if _bookings is None:
        sheet = _get_or_create_sheet(_spreadsheet(), BOOKINGS_SHEET, BOOKINGS_HEADERS, any_order=True)
        values = sheet.get_all_values()
        _bookings_head = values[0] if values and values[0] else list(BOOKINGS_HEADERS)
        _bookings = [dict(zip(_bookings_head, r)) for r in values[1:]]
    return _bookings


def log_booking(name: str, phone: str, chat_id: str, when: str, goal: str) -> None:
    """when — «05.11.2026 16:30»: по нему бот понимает, что это окно занято."""
    bookings = get_bookings()
    msk = datetime.now(timezone(timedelta(hours=3)))  # время записи по Москве: по нему считаются напоминания
    row = [msk.strftime("%d.%m.%Y %H:%M"), name or "—", phone or "—", chat_id, when or "—", goal or "—"]
    data = dict(zip(BOOKINGS_HEADERS, row))
    _append(_get_or_create_sheet(_spreadsheet(), BOOKINGS_SHEET, BOOKINGS_HEADERS, any_order=True),
            [data.get(h, "") for h in _bookings_head])
    bookings.append(data)


def update_booking(chat_id: str, when: str, fields: dict, norm_when=None) -> bool:
    """16.12: бот сам переносит или отменяет пробный — меняет поля строки клиента (chat_id + «Когда пробный урок»).
    Строку ищем в самом листе, а не в кэше: Роман мог переставить строки руками. Нет нужной колонки — не создаём."""
    global _bookings
    sheet = _get_or_create_sheet(_spreadsheet(), BOOKINGS_SHEET, BOOKINGS_HEADERS, any_order=True)
    values = sheet.get_all_values()
    if not values:
        return False
    head = values[0]
    norm = lambda x: re.sub(r"\s+", " ", (x or "").strip())
    nw = norm_when or norm
    for i, r in enumerate(values[1:], start=2):
        row = dict(zip(head, r))
        if norm(row.get("chat_id")) == chat_id and nw(row.get("Когда пробный урок") or "") == nw(when):
            for k, v in fields.items():
                if k in head:
                    _set_cell(sheet, i, head.index(k) + 1, v)
            _bookings = None  # перечитаем лист при следующем обращении
            return True
    return False


# ---------- состояние (ключ -> значение) ----------

_state = None  # key -> [номер строки, значение]


def _state_sheet():
    return _get_or_create_sheet(_spreadsheet(), STATE_SHEET, STATE_HEADERS)


def _load_state() -> dict:
    global _state
    if _state is None:
        rows = _state_sheet().get_all_values()[1:]
        _state = {}
        for i, r in enumerate(rows, start=2):
            if r and r[0] and r[0] not in _state:
                _state[r[0]] = [i, r[1] if len(r) > 1 else ""]
    return _state


def compact_state(keep_row_ids: set) -> int:
    """Убирает служебные ключи заявок, которых больше нет в «Обращениях» (var_/meta_/vardate_/card_),
    и пустые txt_. Вызывать только при старте бота. Возвращает, сколько строк убрано."""
    global _state
    sheet = _state_sheet()
    rows = sheet.get_all_values()[1:]
    keep, seen = [], set()
    for r in rows:
        key, value = (r[0] if r else ""), (r[1] if len(r) > 1 else "")
        if not key or key in seen:
            continue
        m = re.match(r"(var|meta|vardate)_(\w+)$", key)
        if (m and m.group(2) not in keep_row_ids) or (key.startswith("card_") and value not in keep_row_ids) \
                or (key.startswith("txt_") and not value):
            continue
        seen.add(key)
        keep.append([key, value])
    removed = len(rows) - len(keep)
    if removed > 0:
        sheet.update(values=[STATE_HEADERS] + keep, range_name="A1", value_input_option=RAW)
        sheet.batch_clear([f"A{len(keep) + 2}:B{len(rows) + 1}"])
    _state = None
    return removed


def get_state(key: str, default: str = "") -> str:
    found = _load_state().get(key)
    return found[1] if found else default


def set_state(key: str, value: str) -> None:
    global _state
    state = _load_state()
    found = state.get(key)
    if found:
        if found[1] == value:
            return
        sheet = _state_sheet()
        if sheet.cell(found[0], 1).value != key:  # строки сдвинули руками — перечитываем, а не пишем мимо
            _state = None
            set_state(key, value)
            return
        _set_cell(sheet, found[0], 2, value)
        found[1] = value
        return
    row_num = _append(_state_sheet(), [key, value], key_in_a=True) or (max((v[0] for v in state.values()), default=1) + 1)
    state[key] = [row_num, value]
