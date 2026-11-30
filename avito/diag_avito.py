"""Разовая проверка доступа к Avito API (запуск на хостинге, вывод — в ~/avito_diag.txt).
Печатает только коды ответов и тексты ошибок Avito: без ключей, токенов и переписки клиентов."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "bot"))
import config  # noqa: E402,F401  (грузит credentials/.env)
import client  # noqa: E402
import requests  # noqa: E402


def call(name, method, path, **kw):
    try:
        r = requests.request(method, client.BASE_URL + path, timeout=30,
                             headers={"Authorization": "Bearer " + client.get_token()}, **kw)
        body = r.text[:400].replace("\n", " ")
        print(f"{name}: HTTP {r.status_code} {body if not r.ok or name.startswith('tariff') else '(ok)'}")
        return r
    except Exception as e:  # noqa: BLE001
        print(f"{name}: ошибка {type(e).__name__}: {str(e)[:200]}")


print("token:", "ok" if client.get_token() else "нет")
me = call("self", "GET", "/core/v1/accounts/self")
uid = me.json().get("id") if me is not None and me.ok else 164940381
call("tariff", "GET", "/tariff/info/1")
chats = call("chats_v2", "GET", f"/messenger/v2/accounts/{uid}/chats", params={"limit": 1})
if chats is not None and chats.ok and chats.json().get("chats"):
    cid = chats.json()["chats"][0]["id"]
    call("messages_v3", "GET", f"/messenger/v3/accounts/{uid}/chats/{cid}/messages", params={"limit": 1})
call("balance", "GET", f"/core/v1/accounts/{uid}/balance/")
