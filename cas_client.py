#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Клиент для сервера весов CAS (см. cas/server) — статус и CRUD товаров (PLU).
Авторизация JWT (POST /api/auth/login), токен передаётся в заголовке x-access-token.
"""
import requests


class CasError(Exception):
    pass


class CasClient:
    def __init__(self, base_url, login, password):
        self.base_url = (base_url or "").rstrip("/")
        self.login = login
        self.password = password
        self.token = None

    def _login(self):
        if not self.base_url:
            raise CasError("CAS_BASE_URL не задан в .env")
        try:
            r = requests.post(
                f"{self.base_url}/api/auth/login",
                json={"username": self.login, "password": self.password},
                timeout=10,
            )
        except requests.RequestException as e:
            raise CasError(f"Сервер весов недоступен: {e}")
        if r.status_code != 200:
            raise CasError(f"Не удалось войти на сервер весов ({r.status_code})")
        self.token = r.json().get("accessToken")
        if not self.token:
            raise CasError("Сервер весов не вернул токен")

    def _request(self, method, path, retry=True, **kwargs):
        if not self.token:
            self._login()
        headers = kwargs.pop("headers", {})
        headers["x-access-token"] = self.token
        try:
            r = requests.request(method, f"{self.base_url}{path}", headers=headers, timeout=10, **kwargs)
        except requests.RequestException as e:
            raise CasError(f"Сервер весов недоступен: {e}")
        if r.status_code == 401 and retry:
            self.token = None
            return self._request(method, path, retry=False, **kwargs)
        if r.status_code >= 400:
            raise CasError(f"Ошибка сервера весов ({r.status_code}): {r.text[:300]}")
        return r.json() if r.text else None

    # ---------- статус ----------
    def get_status(self, client_id):
        clients = self._request("GET", "/api/clients") or []
        client = next((c for c in clients if c.get("client_id") == client_id), None)
        if not client:
            raise CasError(f"Весы с client_id «{client_id}» не найдены на сервере")

        settings = self._request("GET", f"/api/settings/factory?client_id={client_id}") or {}
        dw = 10 ** settings.get("dec_point_weight", 2)
        dp = 10 ** settings.get("dec_point_price", 2)
        ds = 10 ** settings.get("dec_point_sum", 2)

        st = client.get("last_status") or {}
        return {
            "client_id": client_id,
            "online": client.get("status") == "online",
            "last_seen": client.get("last_seen"),
            "last_status_time": client.get("last_status_time"),
            "weight": st.get("weight", 0) / dw,
            "price": st.get("price", 0) / dp,
            "sum": st.get("sum", 0) / ds,
            "stable_weight": bool(st.get("stable_weight")),
            "overload": bool(st.get("overload")),
            "tare_mode": bool(st.get("tare_mode")),
            "zero_weight": bool(st.get("zero_weight")),
            "plu_number": st.get("plu_number", 0),
        }

    # ---------- команды весам ----------
    def send_command(self, client_id, action, data=None):
        body = {"client": client_id, "action": action}
        if data is not None:
            body["data"] = data
        return self._request("POST", "/api/commands/send", json=body)

    # Поля товара, которые реально уходят в ячейку весов — как в официальном
    # Android-клиенте (ProductEditActivity.sendToScale / model.Product).
    PRODUCT_FIELDS = (
        "number", "name1", "name2", "price", "code", "group_code", "tare",
        "message_number", "expiry_type", "expiry_value", "logo_type", "cert_code",
    )

    def _product_payload(self, plu):
        payload = {k: plu.get(k) for k in self.PRODUCT_FIELDS}
        # Эталонный клиент шлёт цену как целое число — подстраховываемся так же,
        # даже если в БД (float) хранится дробное значение.
        if payload.get("price") is not None:
            payload["price"] = int(round(payload["price"]))
        return payload

    def push_ware(self, client_id, plu):
        """Записывает товар в память весов (команда upload_plu)."""
        self.send_command(client_id, "upload_plu", [self._product_payload(plu)])

    def download_ware(self, client_id, number):
        """Запрашивает у весов текущее содержимое ячейки (команда download_plu) —
        как кнопка «Загрузить с весов» в Android-клиенте. Ответ асинхронный: весы
        сами пришлют данные через plu_upload, когда выйдут на связь."""
        self.send_command(client_id, "download_plu", [number])

    def get_commands(self, client_id):
        return self._request("GET", f"/api/commands/all?client={client_id}") or []

    def delete_command(self, command_id):
        self._request("DELETE", f"/api/commands/{command_id}")
        return True

    # ---------- товары (PLU) ----------
    def get_wares(self):
        return self._request("GET", "/api/plu") or []

    def create_ware(self, client_id, data):
        ware = self._request("POST", "/api/plu", json=data)
        self.push_ware(client_id, ware)
        return ware

    def update_ware(self, client_id, plu_id, data):
        ware = self._request("PUT", f"/api/plu/{plu_id}", json=data)
        self.push_ware(client_id, ware)
        return ware

    def delete_ware(self, plu_id):
        # Команды очистки ячейки на весах не существует (нет в протоколе Android-клиента) —
        # удаляется только запись в БД сервера CAS.
        self._request("DELETE", f"/api/plu/{plu_id}")
        return True
