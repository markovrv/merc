#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
REST API и одностраничное приложение (React) для CRUD-операций с товарами
Сервера ККМ Инкотекс.

Запуск:
    python app.py            # http://127.0.0.1:5000
    python app.py --port 8000
"""
import argparse
import io
import json
import os
import secrets
import sys
import time
from datetime import timedelta
from functools import wraps

from flask import Flask, jsonify, request, send_file, send_from_directory, session

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import incotex_lk
import cas_client
import labels


def _startup_banner():
    """Пишет версию в stderr при старте воркера — видно в docker logs."""
    sys.stderr.write(
        "incotex_lk: version=%s auto_relogin_403=%s\n"
        % (getattr(incotex_lk, "__version__", "unknown"),
           hasattr(incotex_lk.IncotexLk, "_request"))
    )
    sys.stderr.flush()


_startup_banner()

app = Flask(__name__, static_folder=None)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def ensure_secret_key():
    """Постоянный ключ для подписи cookie сессии — иначе при каждом
    перезапуске сервера все пользователи разлогинивались бы."""
    key = os.environ.get("APP_SECRET_KEY")
    if key:
        return key
    key = secrets.token_hex(32)
    try:
        with open(os.path.join(BASE_DIR, ".env"), "a", encoding="utf-8") as f:
            f.write(f"\nAPP_SECRET_KEY={key}\n")
    except OSError:
        pass
    os.environ["APP_SECRET_KEY"] = key
    return key


app.secret_key = ensure_secret_key()
app.config.update(
    PERMANENT_SESSION_LIFETIME=timedelta(days=400),  # максимум, который приняли браузеры (Chrome ограничивает 400 днями)
    SESSION_COOKIE_SAMESITE="Lax",
)

# URL устройства фиксирован и задаётся в .env — в интерфейсе больше не редактируется.
DEVICE_URL = os.environ.get("DEVICE_URL", "")


def get_device_url():
    if not DEVICE_URL:
        raise incotex_lk.IncotexError("DEVICE_URL не задан в .env")
    return DEVICE_URL


# ---------- Кэш товаров ККМ ----------
# Полный список с деталями стоит дорого (запрос на КАЖДЫЙ товар), поэтому
# результат кладём в JSON на диске на неделю. При обновлении (ручном или по
# истечении срока) детали повторно запрашиваются только для новых id —
# для уже известных используются сохранённые ранее.
WARES_CACHE_PATH = os.path.join(BASE_DIR, "wares_cache.json")
WARES_CACHE_TTL = 7 * 24 * 3600  # неделя


def load_wares_cache():
    try:
        with open(WARES_CACHE_PATH, "r", encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, ValueError):
        return None
    if cache.get("device_url") != DEVICE_URL:
        return None
    return cache


def cache_is_fresh(cache):
    return cache is not None and (time.time() - cache.get("updated_at", 0)) < WARES_CACHE_TTL


def write_wares_cache(cache):
    try:
        with open(WARES_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
    except OSError:
        pass


def save_wares_cache(wares, ware_fields, ware_selects):
    cache = {
        "device_url": DEVICE_URL,
        "updated_at": time.time(),
        "wares": wares,
        "ware_fields": ware_fields,
        "ware_selects": ware_selects,
    }
    write_wares_cache(cache)
    return cache


def patch_wares_cache_item(ware):
    """Заменяет (или добавляет) один товар в кэше — после точечного изменения."""
    cache = load_wares_cache()
    if cache is None:
        return
    wares = cache.get("wares", [])
    for i, w in enumerate(wares):
        if w.get("id") == ware.get("id"):
            wares[i] = ware
            break
    else:
        wares.append(ware)
    cache["wares"] = wares
    write_wares_cache(cache)


def remove_wares_cache_item(wid):
    cache = load_wares_cache()
    if cache is None:
        return
    cache["wares"] = [w for w in cache.get("wares", []) if w.get("id") != str(wid)]
    write_wares_cache(cache)


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("authenticated"):
            return jsonify({"ok": False, "error": "Требуется авторизация"}), 401
        return view(*args, **kwargs)
    return wrapped


# Единый клиент ЛК. Вход выполняется лениво при первом обращении.
_client = None


def get_client():
    global _client
    if _client is None:
        _client = incotex_lk.IncotexLk(
            os.environ.get("INCO_TEX_LOGIN", ""),
            os.environ.get("INCO_TEX_PASSWORD", ""),
        )
    if not _client.logged_in:
        _client.login()
    return _client


# Единый клиент сервера весов CAS. Вход выполняется лениво при первом обращении.
_cas_client = None
CAS_CLIENT_ID = os.environ.get("CAS_CLIENT_ID", "")


def get_cas_client():
    global _cas_client
    if _cas_client is None:
        _cas_client = cas_client.CasClient(
            os.environ.get("CAS_BASE_URL", ""),
            os.environ.get("CAS_LOGIN", ""),
            os.environ.get("CAS_PASSWORD", ""),
        )
    return _cas_client


def get_cas_client_id():
    if not CAS_CLIENT_ID:
        raise cas_client.CasError("CAS_CLIENT_ID не задан в .env")
    return CAS_CLIENT_ID


@app.errorhandler(incotex_lk.LoginError)
def on_login_error(e):
    return jsonify({"ok": False, "error": str(e)}), 401


@app.errorhandler(incotex_lk.IncotexError)
def on_incotex_error(e):
    return jsonify({"ok": False, "error": str(e)}), 400


@app.errorhandler(cas_client.CasError)
def on_cas_error(e):
    return jsonify({"ok": False, "error": str(e)}), 400


@app.errorhandler(labels.LabelError)
def on_label_error(e):
    return jsonify({"ok": False, "error": str(e)}), 400


@app.get("/")
def index():
    return send_from_directory(BASE_DIR, "index.html")


@app.get("/api/session")
def api_session():
    return jsonify({"ok": True, "authenticated": bool(session.get("authenticated"))})


@app.post("/api/login")
def api_login():
    body = request.get_json(silent=True) or {}
    login = str(body.get("login", ""))
    password = str(body.get("password", ""))
    expected_login = os.environ.get("APP_LOGIN", "")
    expected_password = os.environ.get("APP_PASSWORD", "")
    valid = (
        expected_login
        and expected_password
        and secrets.compare_digest(login.encode(), expected_login.encode())
        and secrets.compare_digest(password.encode(), expected_password.encode())
    )
    if not valid:
        return jsonify({"ok": False, "error": "Неверный логин или пароль"}), 401
    session.clear()
    session["authenticated"] = True
    session.permanent = True
    return jsonify({"ok": True})


@app.post("/api/logout")
def api_logout():
    session.clear()
    return jsonify({"ok": True})


@app.get("/api/wares")
@login_required
def api_wares():
    url = get_device_url()
    force = request.args.get("refresh") in ("1", "true", "yes")
    cache = load_wares_cache()
    if not force and cache_is_fresh(cache):
        return jsonify({
            "ok": True,
            "device_url": url,
            "ware_fields": cache.get("ware_fields", {}),
            "ware_selects": cache.get("ware_selects", {}),
            "wares": cache.get("wares", []),
        })

    client = get_client()
    known_details = {}
    if cache:
        for w in cache.get("wares", []):
            if w.get("id"):
                known_details[w["id"]] = w.get("details", {})
    wares = client.get_wares(url, details=True, known_details=known_details)
    # ware_fields/ware_selects — статичные подписи и опции формы; клиент
    # заполняет их только для реально запрошенных (новых) товаров, поэтому
    # домерживаем поверх того, что уже было в кэше.
    ware_fields = {**((cache or {}).get("ware_fields") or {}), **getattr(client, "ware_fields", {})}
    ware_selects = {**((cache or {}).get("ware_selects") or {}), **getattr(client, "ware_selects", {})}
    save_wares_cache(wares, ware_fields, ware_selects)

    return jsonify({
        "ok": True,
        "device_url": url,
        "ware_fields": ware_fields,
        "ware_selects": ware_selects,
        "wares": wares,
    })


@app.post("/api/wares")
@login_required
def api_create():
    body = request.get_json(silent=True) or {}
    url = get_device_url()
    data = body.get("data") or {}
    ok = get_client().create_ware(url, data)
    return jsonify({"ok": ok})


@app.get("/api/wares/<int:wid>")
@login_required
def api_ware_one(wid):
    ware = get_client().get_ware(wid)
    patch_wares_cache_item(ware)
    return jsonify({"ok": True, "ware": ware})


@app.get("/api/device")
@login_required
def api_device():
    url = get_device_url()
    info, tasks = get_client().get_device_info(url)
    return jsonify({"ok": True, "device_url": url, "info": info, "tasks": tasks})


@app.post("/api/tasks/<action>/<int:task_id>")
@login_required
def api_task_action(action, task_id):
    if action not in ("pause", "delete"):
        raise incotex_lk.IncotexError("Неизвестное действие над задачей")
    url = get_device_url()
    ok = get_client().task_action(url, task_id, action)
    return jsonify({"ok": ok})


@app.post("/api/wares/send")
@login_required
def api_send():
    url = get_device_url()
    ok = get_client().send_to_cash(url)
    return jsonify({"ok": ok})


@app.put("/api/wares/<int:wid>")
@login_required
def api_update(wid):
    body = request.get_json(silent=True) or {}
    data = body.get("data") or {}
    ok = get_client().update_ware(wid, data)
    return jsonify({"ok": ok})


@app.delete("/api/wares/<int:wid>")
@login_required
def api_delete(wid):
    url = get_device_url()
    ok = get_client().delete_ware(url, wid)
    remove_wares_cache_item(wid)
    return jsonify({"ok": ok})


# ---------- Весы (CAS) — статус и CRUD товаров (PLU). Пока без UI. ----------

@app.get("/api/scale/status")
@login_required
def api_scale_status():
    status = get_cas_client().get_status(get_cas_client_id())
    return jsonify({"ok": True, "status": status})


@app.get("/api/scale/wares")
@login_required
def api_scale_wares():
    wares = get_cas_client().get_wares()
    return jsonify({"ok": True, "wares": wares})


@app.post("/api/scale/wares")
@login_required
def api_scale_wares_create():
    body = request.get_json(silent=True) or {}
    ware = get_cas_client().create_ware(get_cas_client_id(), body)
    return jsonify({"ok": True, "ware": ware})


@app.put("/api/scale/wares/<int:plu_id>")
@login_required
def api_scale_wares_update(plu_id):
    body = request.get_json(silent=True) or {}
    ware = get_cas_client().update_ware(get_cas_client_id(), plu_id, body)
    return jsonify({"ok": True, "ware": ware})


@app.delete("/api/scale/wares/<int:plu_id>")
@login_required
def api_scale_wares_delete(plu_id):
    get_cas_client().delete_ware(plu_id)
    return jsonify({"ok": True})


@app.post("/api/scale/wares/<int:number>/pull")
@login_required
def api_scale_wares_pull(number):
    get_cas_client().download_ware(get_cas_client_id(), number)
    return jsonify({"ok": True})


@app.get("/api/scale/commands")
@login_required
def api_scale_commands():
    commands = get_cas_client().get_commands(get_cas_client_id())
    return jsonify({"ok": True, "commands": commands})


@app.delete("/api/scale/commands/<int:command_id>")
@login_required
def api_scale_commands_delete(command_id):
    get_cas_client().delete_command(command_id)
    return jsonify({"ok": True})


# ---------- Этикетки — PDF для термопринтера по JSON-шаблону ----------

@app.get("/api/labels/templates")
@login_required
def api_label_templates():
    return jsonify({"ok": True, "templates": labels.list_templates()})


@app.get("/api/labels/templates/<tid>")
@login_required
def api_label_template_download(tid):
    return send_file(labels.template_file(tid), mimetype="application/json",
                     as_attachment=True, download_name=tid + ".json")


@app.post("/api/labels/templates")
@login_required
def api_label_template_upload():
    f = request.files.get("file")
    if not f:
        raise labels.LabelError("Файл шаблона не передан")
    template = labels.save_template(f.filename, f.read())
    return jsonify({"ok": True, "template": template})


@app.delete("/api/labels/templates/<tid>")
@login_required
def api_label_template_delete(tid):
    labels.delete_template(tid)
    return jsonify({"ok": True})


@app.post("/api/labels/pdf")
@login_required
def api_labels_pdf():
    body = request.get_json(silent=True) or {}
    tpl = labels.load_template(body.get("template") or "")
    pdf = labels.render_pdf(tpl, body.get("items") or [], body.get("width"), body.get("height"))
    return send_file(io.BytesIO(pdf), mimetype="application/pdf", download_name="labels.pdf")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()
    app.run(host=args.host, port=args.port, debug=args.debug)


if __name__ == "__main__":
    sys.exit(main())
