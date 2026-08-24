#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Управление личным кабинетом «Сервер ККМ Инкотекс» (rd.incotexkkm.ru).

Возможности:
  * вход в ЛК (обход защиты Antibot модуля Drupal);
  * загрузка прайс-листа (базы товаров) на устройство в формате JSON;
  * (заготовка) выгрузка текущей базы товаров с устройства в JSON.

Формат базы товаров описан на странице:
  https://rd.incotexkkm.ru/support/doc/format/tovar/json

Пример прайс-листа (price указывается В КОПЕЙКАХ):
    {
      "baseVer": "0.5",
      "base": [
        {"code": 100, "name": "Товар 1", "price": 10000},
        {"code": 302, "name": "Товар 2", "price": 30200}
      ]
    }

Зависимости: pip install requests beautifulsoup4
"""

import argparse
import json
import logging
import os
import re
import sys

import requests
from bs4 import BeautifulSoup

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

BASE_URL = "https://rd.incotexkkm.ru"
LOGIN_URL = BASE_URL + "/user/login"

# Стратегии обработки дублей кода товара при загрузке (значения опции формы).
DUP_MODE_CLEAR = "clear"    # очистить и добавить заново
DUP_MODE_SKIP = "skip"      # вставка с пропуском (не трогать существующие)
DUP_MODE_UPDATE = "update"  # вставка с обновлением

LOG = logging.getLogger("incotex_lk")

__version__ = "2.1.0"
print("incotex_lk: версия %s (проверьте, что она актуальна в контейнере)" % __version__,
      flush=True)


class LoginError(Exception):
    pass


class IncotexError(Exception):
    pass


# Соответствие полей формы редактирования товара -> (ключ в JSON, тип).
# Типы: str, int, price (рубли->копейки), int_gt0, int_ge0, int_ge1, bool.
WARE_FIELD_MAP = {
    "wcode": ("code", "int"),
    "wname": ("name", "str"),
    "wbarcode": ("barcode", "int"),
    "wprice": ("price_kop", "price"),
    "wsection": ("section", "int_gt0"),
    "wtypecode": ("typeCode", "int_ge0"),
    "wundivided": ("undivided", "bool"),
    "wtaxsystem": ("taxSystem", "int_ge0"),
    "wtaxcode": ("taxCode", "int_ge0"),
    "wagentnum": ("agentNum", "int_ge1"),
    "wexciseamount": ("exciseAmount", "int"),
    "wcustomsdeclaration": ("customsDeclaration", "str"),
    "wcountryoforigin": ("countryOfOrigin", "str"),
    "wmeasureunit": ("measureUnit", "int_ge0"),
    "wpartscount": ("partsCount", "int"),
    "wpartprice": ("partPrice", "int"),
    "walcohol": ("alcohol", "bool"),
    "wjewelry": ("jewelry", "bool"),
}

# Расшифровка (подписи из формы редактирования) ключей дополнительных данных.
WARE_FIELD_LABELS = {
    "code": "Код (PLU)",
    "name": "Имя (128 знаков)",
    "barcode": "Штрихкод",
    "price_kop": "Цена",
    "section": "Отдел",
    "typeCode": "Тип",
    "undivided": "Штучный",
    "taxSystem": "Налогообложение",
    "taxCode": "НДС",
    "agentNum": "Плат.агент",
    "exciseAmount": "Сумма акциза",
    "customsDeclaration": "Рег. номер ТД",
    "countryOfOrigin": "ОКСИМ страны",
    "measureUnit": "Мера кол-ва",
    "partsCount": "Кол. частей",
    "partPrice": "Цена 1 части",
    "alcohol": "Алкоголь ФСМ",
    "jewelry": "Ювел.украшение",
    "wtemplate": "Сохранить как шаблон",
}

# Обратное соответствие: ключ JSON -> имя поля формы (wcode и т.д.).
WARE_FORM_FIELD = {key: fname for fname, (key, _kind) in WARE_FIELD_MAP.items()}
# Обратное соответствие: ключ JSON -> тип поля.
WARE_FIELD_KIND = {key: kind for _fname, (key, kind) in WARE_FIELD_MAP.items()}
# Типы, соответствующие <select> в форме — у них нет пустого варианта, поэтому
# null нельзя превращать в "" (сервер отклонит как «Сделан недопустимый выбор»).
WARE_SELECT_KINDS = {"bool", "int_gt0", "int_ge0", "int_ge1"}


def compute_antibot_key(key: str) -> str:
    """
    Повторяет логику antibot.js:
        key.split("").reverse().join("").match(/.{1,2}/g)
            .map(v => v.split("").reverse().join("")).join("")
    Эквивалентно развороту порядка пар символов без разворота внутри пары.
    """
    groups = [key[i:i + 2] for i in range(0, len(key), 2)]
    return "".join(reversed(groups))


def extract_settings(html: str) -> dict:
    """
    Извлекает JSON-объект из строки:
        jQuery.extend(Drupal.settings, {...});
    с корректной обработкой вложенных скобок и экранирования (\/).
    """
    marker = "jQuery.extend(Drupal.settings, "
    idx = html.find(marker)
    if idx == -1:
        return {}
    start = idx + len(marker)
    depth = 0
    for i in range(start, len(html)):
        if html[i] == "{":
            depth += 1
        elif html[i] == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(html[start:i + 1])
                except json.JSONDecodeError:
                    return {}
    return {}


class IncotexLk:
    """Клиент личного кабинета Сервера ККМ Инкотекс."""

    def __init__(self, username: str, password: str, base_url: str = BASE_URL):
        self.username = username
        self.password = password
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "incotex-lk/1.0"})
        self.logged_in = False

    # ------------------------------------------------------------------ #
    # Авторизация
    # ------------------------------------------------------------------ #
    def login(self) -> bool:
        """Выполняет вход. Возвращает True при успехе."""
        r = self.session.get(self.base_url + "/user/login")
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        form = soup.find("form", id="user-login")
        if form is None:
            raise LoginError("Форма входа не найдена на странице")

        action = form.get("action") or "/user/login"

        fields = {}
        for inp in form.select("input[name]"):
            fields[inp["name"]] = inp.get("value", "")

        settings = extract_settings(r.text)
        antibot = settings.get("antibot", {})
        cfg = (antibot.get("forms") or {}).get("user-login", {})
        if cfg.get("action"):
            action = cfg["action"]
        if cfg.get("key"):
            fields["antibot_key"] = compute_antibot_key(cfg["key"])

        btn = form.find("button", attrs={"name": "op"})
        if btn is not None:
            fields["op"] = btn.get("value", "Вход")

        fields["name"] = self.username
        fields["pass"] = self.password

        post_url = self.base_url + action if action.startswith("/") else action
        resp = self.session.post(post_url, data=fields, allow_redirects=True)
        resp.raise_for_status()

        # Успешный вход: сессия авторизована, формы входа на странице нет.
        self.logged_in = "user-login" not in resp.text
        if not self.logged_in:
            raise LoginError("Не удалось войти: проверьте логин/пароль")
        LOG.info("Вход выполнен: %s", self.username)
        return True

    # ------------------------------------------------------------------ #
    # Запросы с авто-ре-логином при Forbidden (403)
    # ------------------------------------------------------------------ #
    def _request(self, method: str, url: str, retried: bool = False, **kwargs):
        """
        Выполняет HTTP-запрос через сессию. Если сервер отвечает 403 Forbidden
        (сессия протухла на стороне incotexkkm.ru), принудительно выполняет
        повторный вход и один раз повторяет запрос.
        """
        try:
            resp = self.session.request(method, url, **kwargs)
        except requests.HTTPError as exc:
            if (not retried and exc.response is not None
                    and exc.response.status_code == 403):
                return self._relogin_and_retry(method, url, **kwargs)
            raise
        if resp.status_code == 403 and not retried:
            return self._relogin_and_retry(method, url, **kwargs)
        return resp

    def _relogin_and_retry(self, method: str, url: str, **kwargs):
        """Сбрасывает сессию, входит заново и повторяет запрос один раз."""
        LOG.warning("Получен 403 Forbidden — принудительный повторный вход и повтор запроса")
        self.logged_in = False
        self.login()
        return self._request(method, url, retried=True, **kwargs)

    # ------------------------------------------------------------------ #
    # Прайс-лист (база товаров)
    # ------------------------------------------------------------------ #
    def _ensure_login(self):
        if not self.logged_in:
            self.login()

    def _url(self, path):
        """Превращает относительный путь/URL в абсолютный."""
        if path.startswith("http"):
            return path
        return self.base_url + (path if path.startswith("/") else "/" + path)

    @staticmethod
    def _parse_price(text: str) -> int:
        """'1 500,00' (руб) -> 150000 (коп.). None при пустом значении."""
        s = text.replace(" ", "").replace("\u00a0", "").strip()
        if not s:
            return None
        try:
            rub, kop = s.replace(",", ".").split(".")
            return int(rub) * 100 + int(kop)
        except ValueError:
            s = s.replace(",", "")
            return int(s) if s else None

    def _parse_wares_page(self, html):
        """Разбирает таблицу товаров на одной странице."""
        soup = BeautifulSoup(html, "html.parser")
        form = soup.find("form", id="wares-table-form")
        rows = []
        if form is not None:
            for tr in form.select("table tbody tr"):
                cells = tr.find_all("td", recursive=False)
                if len(cells) < 5:
                    continue
                wid = None
                cb = tr.find("input", attrs={"name": re.compile(r"form_tableselect")})
                if cb is not None:
                    wid = cb.get("value")
                rows.append({
                    "id": wid,
                    "code": cells[1].get_text(strip=True),
                    "name": cells[2].get("title") or cells[2].get_text(strip=True),
                    "barcode": cells[3].get_text(strip=True),
                    "price_kop": self._parse_price(cells[4].get_text()),
                })
        return rows, soup

    @staticmethod
    def _next_page(soup):
        """Возвращает URL следующей страницы (или None)."""
        ul = soup.select_one(".page-pagination ul.pagination")
        if ul is None:
            return None
        nxt = ul.select_one("li.next a")
        if nxt is not None:
            return nxt.get("href")
        # Fallback: все ссылки номеров, не активные
        for a in ul.select("li.number a"):
            return a.get("href")
        return None

    @staticmethod
    def _convert_ware_value(value, kind):
        """Приводит сырое значение поля формы к целевому типу."""
        if kind == "str":
            return value or None
        if value in (None, "", "-1"):
            return None
        if kind == "bool":
            return value == "1"
        if kind == "price":
            return IncotexLk._parse_price(value)
        try:
            n = int(value)
        except (TypeError, ValueError):
            return None
        if kind == "int":
            return n
        if kind == "int_gt0":
            return n if n > 0 else None
        if kind == "int_ge0":
            return n if n >= 0 else None
        if kind == "int_ge1":
            return n if n >= 1 else None
        return n

    @classmethod
    def _parse_edit_form(cls, ajax_html):
        """Извлекает поля формы редактирования из AJAX-ответа (команда modal_display)."""
        try:
            data = json.loads(ajax_html)
        except json.JSONDecodeError:
            return {}
        output = None
        for cmd in data:
            if isinstance(cmd, dict) and cmd.get("command") == "modal_display":
                output = cmd.get("output")
                break
        if output is None:
            return {}

        soup = BeautifulSoup(output, "html.parser")
        form = soup.find("form")
        if form is None:
            return {}, {}, {}

        values = {}
        labels = {}
        options = {}
        for el in form.find_all(["input", "select", "textarea"], recursive=True):
            name = el.get("name")
            if not name or name.startswith("form_") or name == "op":
                continue
            if name in WARE_FIELD_MAP:
                key, kind = WARE_FIELD_MAP[name]
            else:
                key, kind = name, "str"

            labels[key] = WARE_FIELD_LABELS.get(key, key)

            if el.name == "select":
                sel = el.find("option", selected=True)
                values[key] = sel.get("value") if sel is not None else None
                options[key] = {
                    o.get("value"): o.get_text(strip=True)
                    for o in el.find_all("option")
                }
            elif el.name == "textarea":
                values[key] = el.get_text() or None
            else:
                values[key] = cls._convert_ware_value(el.get("value"), kind)

        return values, labels, options

    def get_ware_details(self, wid):
        """Данные о товаре из формы редактирования.

        Возвращает (values, labels, options):
            values  — dict поле -> значение (для select — код выбранной опции);
            labels  — dict поле -> подпись (расшифровка названия);
            options — dict поле -> {код: текст} для select-полей.
        """
        resp = self._request("GET", self._url("/device/wares/edit/ajax/" + str(wid)))
        resp.raise_for_status()
        return self._parse_edit_form(resp.text)

    def get_ware(self, wid) -> dict:
        """Данные одного товара (форма редактирования), в той же форме, что и
        элементы get_wares(): {id, code, name, barcode, price_kop, details}.
        Не сканирует таблицу — только один запрос к форме редактирования.
        """
        values, _labels, _options = self.get_ware_details(wid)
        item = {
            "id": str(wid),
            "code": values.pop("code", None),
            "name": values.pop("name", None),
            "barcode": values.pop("barcode", None),
            "price_kop": values.pop("price_kop", None),
        }
        item["details"] = values
        return item

    # ------------------------------------------------------------------ #
    # CRUD: добавление, изменение, удаление товара
    # ------------------------------------------------------------------ #
    @staticmethod
    def _device_id(device_url: str) -> str:
        m = re.search(r"/device/(\d+)(?:/|$)", device_url)
        if not m:
            raise IncotexError("Не удалось определить ID устройства из URL: %s" % device_url)
        return m.group(1)

    @staticmethod
    def _fmt_price(kop) -> str:
        """150000 -> '1500,00'. None/пусто -> ''."""
        if kop in (None, ""):
            return ""
        kop = int(kop)
        return "%d,%02d" % (kop // 100, kop % 100)

    def _form_ctx(self, ajax_html):
        """Из AJAX-ответа модальной формы возвращает (action, payload-поля)."""
        data = json.loads(ajax_html)
        output = None
        for cmd in data:
            if isinstance(cmd, dict) and cmd.get("command") == "modal_display":
                output = cmd.get("output")
                break
        if output is None:
            raise IncotexError("Форма не найдена в AJAX-ответе")
        soup = BeautifulSoup(output, "html.parser")
        form = soup.find("form")
        if form is None:
            raise IncotexError("Форма не найдена в HTML")
        payload = {}
        for el in form.find_all(["input", "select", "textarea"], recursive=True):
            name = el.get("name")
            if not name:
                continue
            if el.name == "select":
                sel = el.find("option", selected=True)
                if sel is not None:
                    payload[name] = sel.get("value")
                else:
                    # Нет выбранной опции — используем первую (обычно «не уст.»),
                    # иначе сервер вернёт «Сделан недопустимый выбор».
                    first = el.find("option")
                    payload[name] = first.get("value") if first is not None else ""
            elif el.name == "textarea":
                payload[name] = el.get_text()
            else:
                payload[name] = el.get("value", "")
        btn = (form.find("button", attrs={"name": "op"})
               or form.find("input", attrs={"name": "op"}))
        payload["op"] = btn.get("value", "Сохранить") if btn is not None else "Сохранить"
        return form.get("action") or "/", payload

    def _apply_ware_overrides(self, payload: dict, data: dict):
        """Применяет данные (в ключах JSON) к полям формы (wcode, wname, ...).

        Для полей-<select> (bool/int_gt0/int_ge0/int_ge1) null означает
        «не менять» — пустой строки как валидного варианта у них нет, а её
        отправка сервер молча (без ошибки в .messages.error) не сохраняет,
        либо отклоняет как «Сделан недопустимый выбор». Оставляем то значение,
        что уже стоит в форме по умолчанию (см. _form_ctx).
        """
        for key, value in data.items():
            if key == "price_kop":
                payload[WARE_FORM_FIELD["price_kop"]] = self._fmt_price(value)
            elif key in WARE_FORM_FIELD:
                if value is None and WARE_FIELD_KIND.get(key) in WARE_SELECT_KINDS:
                    continue
                payload[WARE_FORM_FIELD[key]] = "" if value is None else str(value)
            elif key in payload:
                payload[key] = "" if value is None else str(value)

    def _check_form_result(self, html: str):
        """Проверяет ответ после отправки формы; кидает ошибку при отказе."""
        soup = BeautifulSoup(html, "html.parser")
        errors = soup.select(".messages.error, .messages.warning")
        if errors:
            raise IncotexError("Сервер: %s" % " | ".join(e.get_text(strip=True)
                                                          for e in errors))
        return True

    def get_edit_form(self, wid) -> str:
        """Возвращает HTML формы редактирования товара."""
        resp = self._request("GET", self._url("/device/wares/edit/ajax/" + str(wid)))
        resp.raise_for_status()
        return resp.text

    def update_ware(self, wid, data: dict) -> bool:
        """Обновляет товар. data — поля в ключах JSON (code, name, price_kop, ...)."""
        action, payload = self._form_ctx(self.get_edit_form(wid))
        self._apply_ware_overrides(payload, data)
        resp = self._request("POST", self._url(action), data=payload)
        resp.raise_for_status()
        return self._check_form_result(resp.text)

    def create_ware(self, device_url: str, data: dict) -> bool:
        """Добавляет товар на устройство. data — поля в ключах JSON."""
        did = self._device_id(device_url)
        resp = self._request("GET", self._url("/device/wares/add/ajax/" + did))
        resp.raise_for_status()
        action, payload = self._form_ctx(resp.text)
        self._apply_ware_overrides(payload, data)
        r = self._request("POST", self._url(action), data=payload)
        r.raise_for_status()
        return self._check_form_result(r.text)

    def delete_ware(self, device_url: str, wid) -> bool:
        """Удаляет товар через табличную форму (чекбокс + 'Удалить выделенные').

        Товар валидируется только на странице, где он отображается
        (пагинация по ~20 позиций), поэтому сначала находится нужная страница.
        """
        visited = set()
        current = device_url
        for _ in range(1000):
            if current in visited:
                break
            visited.add(current)

            page = self._request("GET", self._url(current))
            page.raise_for_status()
            soup = BeautifulSoup(page.text, "html.parser")
            form = soup.find("form", id="wares-table-form")
            if form is None:
                raise IncotexError("Форма списка товаров не найдена")

            if 'name="form_tableselect[%s]"' % wid in page.text:
                payload = {}
                for inp in form.select("input[name][type=hidden]"):
                    payload[inp["name"]] = inp.get("value", "")
                payload["form_tableselect[%s]" % wid] = wid
                payload["op"] = " Удалить выделенные"
                action = form.get("action") or current
                resp = self._request("POST", self._url(action), data=payload)
                resp.raise_for_status()
                if 'name="form_tableselect[%s]"' % wid in resp.text:
                    self._check_form_result(resp.text)
                    return False
                return True

            nxt = self._next_page(soup)
            if not nxt:
                break
            current = self._url(nxt)
        return False

    def send_to_cash(self, device_url: str) -> bool:
        """Отправляет все позиции из таблицы в кассу (кнопка «Отправить в кассу»)."""
        page = self._request("GET", self._url(device_url))
        page.raise_for_status()
        soup = BeautifulSoup(page.text, "html.parser")
        form = soup.find("form", id="form-wares-action")
        if form is None:
            raise IncotexError("Форма действий с товарами не найдена")
        payload = {}
        for inp in form.select("input[name][type=hidden]"):
            payload[inp["name"]] = inp.get("value", "")
        payload["op"] = "Отправить в кассу"
        action = form.get("action") or device_url
        resp = self._request("POST", self._url(action), data=payload)
        resp.raise_for_status()

        # Ответ может быть полной страницей или AJAX-командой.
        text = resp.text
        if text.lstrip().startswith("["):
            data = json.loads(text)
            for cmd in data:
                if isinstance(cmd, dict) and cmd.get("command") == "modal_display":
                    text = cmd.get("output", "")
                    break
        self._check_form_result(text)
        return True

    # ------------------------------------------------------------------ #
    # Журнал задач и информация об устройстве
    # ------------------------------------------------------------------ #
    def get_device_info(self, device_url: str):
        """Возвращает (info, tasks) со страницы устройства.

        info  — dict характеристик (ID, Модель, Зав.№, Рег.№, Связь, ...);
        tasks — список задач журнала [{id, name, date, status, actions}],
                где actions = [{action, title, url}] (pause/delete и др.).
        """
        # Журнал задач и характеристики живут на базовой странице устройства,
        # поэтому URL вида …/device/<id>/wares приводим к …/device/<id>.
        base_url = self.base_url + "/device/" + self._device_id(device_url)
        page = self._request("GET", self._url(base_url))
        page.raise_for_status()
        soup = BeautifulSoup(page.text, "html.parser")

        info = {}
        for tab in soup.select("table.characteristics"):
            for tr in tab.find_all("tr"):
                tds = tr.find_all("td", recursive=False)
                if len(tds) >= 2:
                    info[tds[0].get_text(" ", strip=True)] = tds[1].get_text(" ", strip=True)

        tasks = []
        for tr in soup.select("tr[id^=tid-]"):
            tid = tr.get("id").replace("tid-", "")
            if not tid.isdigit():
                continue
            tds = tr.find_all("td", recursive=False)
            name = tds[0].get_text(" ", strip=True) if len(tds) > 0 else ""
            date = tds[1].get_text(" ", strip=True) if len(tds) > 1 else ""
            status = tds[2].get_text(" ", strip=True) if len(tds) > 2 else ""
            controls = tds[3] if len(tds) > 3 else None
            actions = []
            if controls is not None:
                for a in controls.find_all("a", href=re.compile(r"/device/task/")):
                    m = re.search(r"/device/task/(?:ajax|nojs)/(\d+)/(\w+)", a.get("href") or "")
                    if m:
                        actions.append({
                            "action": m.group(2),
                            "title": a.get("title") or "",
                            "url": a.get("href"),
                        })
            tasks.append({
                "id": tid, "name": name, "date": date, "status": status,
                "actions": actions,
            })
        return info, tasks

    def task_action(self, device_url: str, task_id, action: str) -> bool:
        """Выполняет действие над задачей журнала (pause/delete и др.)."""
        _info, tasks = self.get_device_info(device_url)
        task = next((t for t in tasks if t["id"] == str(task_id)), None)
        if task is None:
            raise IncotexError("Задача не найдена: %s" % task_id)
        act = next((a for a in task["actions"] if a["action"] == action), None)
        if act is None:
            raise IncotexError("Действие «%s» недоступно для задачи %s"
                               % (action, task_id))
        url = act["url"].replace("/nojs/", "/ajax/")
        resp = self._request("GET", self._url(url))
        resp.raise_for_status()
        return True

    def get_wares(self, device_url: str, max_pages: int = 100,
                  details: bool = False, known_details: dict = None) -> list:
        """
        Возвращает список товаров устройства со всех страниц таблицы.

        Каждый элемент: {id, code, name, barcode, price_kop}.
        Если details=True — к каждому добавляются поля формы редактирования
        (section, typeCode, undivided, taxSystem, taxCode, agentNum, measureUnit,
        alcohol, jewelry и т.д.) с запросом к /device/wares/edit/ajax/<id>.

        known_details — необязательный dict {id: details} с уже известными
        деталями (например, из кэша). Для товаров с id из этого словаря
        повторный запрос за деталями не делается — они просто копируются.
        Реальный запрос уходит только за товарами с новым (неизвестным) id.
        self.ware_fields/self.ware_selects при этом заполняются только тем,
        что реально было запрошено — старое значение (из кэша) вызывающий
        код должен домержить сам.
        """
        self._ensure_login()
        visited = set()
        result = []
        current = device_url
        for _ in range(max_pages):
            if current in visited:
                break
            visited.add(current)

            resp = self._request("GET", self._url(current))
            resp.raise_for_status()
            rows, soup = self._parse_wares_page(resp.text)
            result.extend(rows)

            nxt = self._next_page(soup)
            if not nxt:
                break
            current = self._url(nxt)

        # Дедупликация по id (если сервер повторит строку между страницами)
        uniq = {}
        for item in result:
            uniq.setdefault(item["id"], item)

        if details:
            self.ware_fields = {}
            self.ware_selects = {}
            known_details = known_details or {}
            for item in uniq.values():
                if not item["id"]:
                    continue
                if item["id"] in known_details:
                    item["details"] = known_details[item["id"]]
                    continue
                values, labels, options = self.get_ware_details(item["id"])
                self.ware_fields.update(labels)
                self.ware_selects.update(options)
                # Не дублируем поля, уже присутствующие в строке таблицы.
                for dup in ("code", "name", "barcode", "price_kop"):
                    values.pop(dup, None)
                item["details"] = values

        LOG.info("Товаров получено: %d", len(uniq))
        return list(uniq.values())

    @staticmethod
    def build_base(base_ver: str, products) -> dict:
        """Формирует тело базы товаров в документированном формате."""
        return {"baseVer": base_ver, "base": products}

    def upload_price_list(self, device_url: str, price_list: dict,
                          dup_mode: str = DUP_MODE_UPDATE,
                          base_ver: str = "0.5") -> bool:
        """
        Загружает прайс-лист на устройство.

        device_url  — URL страницы устройства (раздел «Мои устройства»);
        price_list  — dict вида {"base": [...]} либо {"baseVer":..., "base": [...]};
        dup_mode    — стратегия дублей кода товара.
        """
        self._ensure_login()

        if "baseVer" not in price_list:
            price_list = {"baseVer": base_ver, "base": price_list.get("base", price_list)}

        page = self._request("GET", device_url)
        page.raise_for_status()
        soup = BeautifulSoup(page.text, "html.parser")

        form = self._find_upload_form(soup)
        if form is None:
            raise IncotexError(
                "Форма загрузки базы товаров не найдена. "
                "Откройте вкладку «Товары» устройства в браузере и проверьте URL."
            )

        action = form.get("action") or device_url
        data = {}
        for inp in form.select("input[name][type=hidden]"):
            data[inp["name"]] = inp.get("value", "")

        # Стратегия дублей — обычно select[name=...]; перебираем вероятные имена.
        mode_set = False
        for sel in form.select("select[name]"):
            opts = [o.get("value") for o in sel.find_all("option")]
            if dup_mode in opts:
                data[sel["name"]] = dup_mode
                mode_set = True
                break
        if not mode_set:
            LOG.warning("Не найдено поле выбора стратегии дублей; продолжено без него")

        data["op"] = "Загрузить"
        files = {"files[]": ("price_list.json", json.dumps(price_list, ensure_ascii=False),
                             "application/json")}

        # Защита Antibot на форме загрузки (если есть).
        settings = extract_settings(page.text)
        antibot = settings.get("antibot", {})
        for fid, cfg in (antibot.get("forms") or {}).items():
            if form.get("id") == fid and cfg.get("action"):
                action = cfg["action"]
                if cfg.get("key"):
                    data["antibot_key"] = compute_antibot_key(cfg["key"])

        post_url = self.base_url + action if action.startswith("/") else action
        resp = self._request("POST", post_url, data=data, files=files,
                             allow_redirects=True)
        resp.raise_for_status()

        if self._upload_succeeded(resp.text):
            LOG.info("Прайс-лист загружен: %d позиций",
                     len(price_list.get("base", [])))
            return True
        raise IncotexError("Загрузка не подтверждена сервером")

    @staticmethod
    def _find_upload_form(soup):
        """Ищет форму загрузки базы товаров (по наличию файлового поля)."""
        for form in soup.find_all("form"):
            if form.find("input", attrs={"type": "file"}):
                return form
        return None

    @staticmethod
    def _upload_succeeded(html: str) -> bool:
        """Грубая проверка результата загрузки по тексту страницы."""
        soup = BeautifulSoup(html, "html.parser")
        msgs = soup.select(".messages.status, .messages.ok, .messages.success")
        if msgs and any("ошиб" not in m.get_text().lower() for m in msgs):
            return True
        errors = soup.select(".messages.error, .messages.warning")
        if errors:
            LOG.error("Ответ сервера: %s", " | ".join(e.get_text(strip=True)
                                                      for e in errors))
            return False
        return "Загрузить" not in html


def parse_price_list(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def main(argv=None):
    if load_dotenv is not None:
        load_dotenv()

    parser = argparse.ArgumentParser(
        prog="incotex_lk",
        description="Вход в ЛК Сервера ККМ Инкотекс, список и загрузка прайс-листа.",
    )
    parser.add_argument("command", nargs="?", default="upload",
                        choices=["upload", "get"],
                        help="действие: upload — загрузка прайс-листа (по умолч.), "
                             "get — список товаров")
    parser.add_argument("--login", default=os.environ.get("INCO_TEX_LOGIN"),
                        help="логин (имя пользователя), по умолчанию из .env")
    parser.add_argument("--password", default=os.environ.get("INCO_TEX_PASSWORD"),
                        help="пароль, по умолчанию из .env")
    parser.add_argument("--device-url", required=True,
                        help="URL страницы устройства в разделе «Мои устройства»")
    parser.add_argument("--price-list",
                        help="путь к JSON-файлу прайс-листа (для upload)")
    parser.add_argument("--out",
                        help="файл для сохранения списка товаров (для get)")
    parser.add_argument("--details", action="store_true",
                        help="дополнить товары полями из формы редактирования")
    parser.add_argument("--dup-mode", default=DUP_MODE_UPDATE,
                        choices=[DUP_MODE_CLEAR, DUP_MODE_SKIP, DUP_MODE_UPDATE],
                        help="стратегия обработки дублей кода товара")
    parser.add_argument("--base-ver", default="0.5",
                        help="версия базы (поле baseVer)")
    parser.add_argument("--verbose", action="store_true", help="подробный вывод")
    args = parser.parse_args(argv)

    if not args.login or not args.password:
        parser.error("требуются --login и --password (либо заполните файл .env)")
    if args.command == "upload" and not args.price_list:
        parser.error("для команды upload требуется --price-list")

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
        stream=sys.stdout,
    )

    client = IncotexLk(args.login, args.password)
    try:
        client.login()
        if args.command == "get":
            wares = client.get_wares(args.device_url, details=args.details)
            if args.details:
                result = {
                    "ware_fields": getattr(client, "ware_fields", {}),
                    "ware_selects": getattr(client, "ware_selects", {}),
                    "wares": wares,
                }
            else:
                result = wares
            if args.out:
                with open(args.out, "w", encoding="utf-8") as fh:
                    json.dump(result, fh, ensure_ascii=False, indent=2)
                LOG.info("Сохранено в %s", args.out)
            else:
                print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            price_list = parse_price_list(args.price_list)
            client.upload_price_list(args.device_url, price_list,
                                     dup_mode=args.dup_mode,
                                     base_ver=args.base_ver)
    except (requests.RequestException, LoginError, IncotexError,
            json.JSONDecodeError, OSError) as exc:
        LOG.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
