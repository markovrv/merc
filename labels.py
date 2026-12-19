#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Генерация PDF с этикетками для термопринтера по JSON-шаблону.

Одна этикетка — одна страница PDF размером с саму этикетку: так PDF печатается
«потоком» на рулон без раскладки по листу. Шаблоны лежат в label_templates/*.json,
формат описан в README (раздел «Шаблоны этикеток»).

Координаты в шаблоне — миллиметры от левого верхнего угла этикетки, размер
шрифта — пункты. Если этикетка печатается не того размера, что задан в шаблоне,
все элементы пропорционально масштабируются.
"""
import io
import json
import os
import re
from datetime import date

from reportlab.graphics import renderPDF
from reportlab.graphics.barcode import createBarcodeDrawing
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATES_DIR = os.path.join(BASE_DIR, "label_templates")

MAX_TEMPLATE_BYTES = 256 * 1024
MAX_LABELS = 5000          # защита от случайного «100000 копий»
MAX_SIZE_MM = 300

ELEMENT_TYPES = ("text", "barcode", "line", "rect")
BARCODE_FORMATS = ("auto", "EAN13", "EAN8", "Code128")
DEFAULT_DPI = 203  # разрешение типового термопринтера этикеток

# Шрифт обязан содержать кириллицу — встроенные шрифты PDF её не умеют.
# В Docker-образе ставится fonts-dejavu-core, на Windows есть Arial.
FONT_CANDIDATES = (
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
     "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ("C:/Windows/Fonts/DejaVuSans.ttf", "C:/Windows/Fonts/DejaVuSans-Bold.ttf"),
    ("C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/arialbd.ttf"),
    ("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
     "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
)
FONT_REGULAR = "LabelSans"
FONT_BOLD = "LabelSans-Bold"
_fonts_ready = False


class LabelError(Exception):
    pass


def _register_fonts():
    global _fonts_ready
    if _fonts_ready:
        return
    pairs = list(FONT_CANDIDATES)
    if os.environ.get("LABEL_FONT_REGULAR"):
        pairs.insert(0, (os.environ["LABEL_FONT_REGULAR"],
                         os.environ.get("LABEL_FONT_BOLD") or os.environ["LABEL_FONT_REGULAR"]))
    for regular, bold in pairs:
        if os.path.isfile(regular):
            pdfmetrics.registerFont(TTFont(FONT_REGULAR, regular))
            pdfmetrics.registerFont(TTFont(FONT_BOLD, bold if os.path.isfile(bold) else regular))
            _fonts_ready = True
            return
    raise LabelError("Не найден TTF-шрифт с кириллицей для этикеток "
                     "(задайте LABEL_FONT_REGULAR в .env)")


# ---------- хранилище шаблонов ----------

def _template_path(tid):
    if not re.fullmatch(r"[a-z0-9_-]{1,64}", tid or ""):
        raise LabelError("Некорректный идентификатор шаблона")
    return os.path.join(TEMPLATES_DIR, tid + ".json")


_TRANSLIT = dict(zip(
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p",
     "r", "s", "t", "u", "f", "h", "ts", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya"]))


def template_id_from_filename(filename):
    stem = os.path.splitext(os.path.basename(filename or ""))[0].lower()
    # «price-58x40 (1).json» — браузер так называет повторно скачанный файл;
    # загруженный обратно, он должен заменить исходный шаблон.
    stem = re.sub(r"\s*\(\d+\)$", "", stem)
    stem = "".join(_TRANSLIT.get(ch, ch) for ch in stem)
    stem = re.sub(r"[^a-z0-9_-]+", "-", stem).strip("-")[:64]
    return stem or "template"


def _summary(tid, tpl):
    return {
        "id": tid,
        "name": tpl.get("name") or tid,
        "description": tpl.get("description", ""),
        "width": tpl["width"],
        "height": tpl["height"],
        "sizes": tpl.get("sizes") or [[tpl["width"], tpl["height"]]],
        "default": bool(tpl.get("default")),
    }


def list_templates():
    result = []
    if not os.path.isdir(TEMPLATES_DIR):
        return result
    for fn in sorted(os.listdir(TEMPLATES_DIR)):
        if not fn.endswith(".json"):
            continue
        tid = fn[:-5]
        try:
            result.append(_summary(tid, load_template(tid)))
        except (LabelError, OSError):
            continue  # битый файл не должен ломать весь список
    return result


def load_template(tid):
    path = _template_path(tid)
    if not os.path.isfile(path):
        raise LabelError(f"Шаблон «{tid}» не найден")
    with open(path, "r", encoding="utf-8") as f:
        try:
            tpl = json.load(f)
        except ValueError as e:
            raise LabelError(f"Шаблон «{tid}»: некорректный JSON ({e})")
    validate_template(tpl)
    return tpl


def template_file(tid):
    path = _template_path(tid)
    if not os.path.isfile(path):
        raise LabelError(f"Шаблон «{tid}» не найден")
    return path


def save_template(filename, raw: bytes):
    """Проверяет и сохраняет загруженный шаблон. Файл с тем же именем
    перезаписывается — так шаблон и правится: скачать, изменить, загрузить."""
    if len(raw) > MAX_TEMPLATE_BYTES:
        raise LabelError("Файл шаблона слишком большой")
    try:
        tpl = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as e:
        raise LabelError(f"Некорректный JSON: {e}")
    validate_template(tpl)
    # Пробный рендер ловит ошибки, которые не видны при проверке структуры.
    render_pdf(tpl, [{"copies": 1, "fields": {
        "name": "Пробный товар", "code": "1", "barcode": "4601234567893", "price_kop": 12345}}])
    tid = template_id_from_filename(filename)
    os.makedirs(TEMPLATES_DIR, exist_ok=True)
    with open(_template_path(tid), "w", encoding="utf-8") as f:
        json.dump(tpl, f, ensure_ascii=False, indent=2)
    return _summary(tid, tpl)


def delete_template(tid):
    os.remove(template_file(tid))


# ---------- проверка шаблона ----------

def _num(obj, key, where, required=True, positive=False):
    v = obj.get(key)
    if v is None and not required:
        return
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise LabelError(f"{where}: поле «{key}» должно быть числом")
    if positive and v <= 0:
        raise LabelError(f"{where}: поле «{key}» должно быть больше нуля")


def _check_size(w, h, where):
    for v in (w, h):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= MAX_SIZE_MM:
            raise LabelError(f"{where}: размер должен быть числом от 0 до {MAX_SIZE_MM} мм")


def validate_template(tpl):
    if not isinstance(tpl, dict):
        raise LabelError("Шаблон должен быть JSON-объектом")
    _check_size(tpl.get("width"), tpl.get("height"), "Шаблон")
    _num(tpl, "dpi", "Шаблон", required=False, positive=True)
    _num(tpl, "offsetX", "Шаблон", required=False)
    _num(tpl, "offsetY", "Шаблон", required=False)
    sizes = tpl.get("sizes")
    if sizes is not None:
        if not isinstance(sizes, list) or not all(isinstance(s, list) and len(s) == 2 for s in sizes):
            raise LabelError("Шаблон: «sizes» — список пар [ширина, высота]")
        for s in sizes:
            _check_size(s[0], s[1], "Шаблон, sizes")
    elements = tpl.get("elements")
    if not isinstance(elements, list) or not elements:
        raise LabelError("Шаблон: «elements» — непустой список элементов")
    for i, el in enumerate(elements, 1):
        where = f"Элемент №{i}"
        if not isinstance(el, dict) or el.get("type") not in ELEMENT_TYPES:
            raise LabelError(f"{where}: «type» должен быть одним из {', '.join(ELEMENT_TYPES)}")
        t = el["type"]
        if t == "line":
            for k in ("x1", "y1", "x2", "y2"):
                _num(el, k, where)
        else:
            for k in ("x", "y"):
                _num(el, k, where)
            for k in ("w", "h"):
                _num(el, k, where, positive=True)
        if t in ("text", "barcode") and not isinstance(el.get("value"), str):
            raise LabelError(f"{where}: «value» — строка, например \"{{name}}\"")
        if t == "text":
            _num(el, "size", where, positive=True)
            _num(el, "minSize", where, required=False, positive=True)
            _num(el, "maxLines", where, required=False, positive=True)
            if el.get("align", "left") not in ("left", "center", "right"):
                raise LabelError(f"{where}: «align» — left, center или right")
            if el.get("valign", "top") not in ("top", "middle", "bottom"):
                raise LabelError(f"{where}: «valign» — top, middle или bottom")
        if t == "barcode":
            if el.get("format", "auto") not in BARCODE_FORMATS:
                raise LabelError(f"{where}: «format» — один из {', '.join(BARCODE_FORMATS)}")
            _num(el, "textSize", where, required=False, positive=True)
            _num(el, "maxModule", where, required=False, positive=True)


# ---------- данные этикетки ----------

def _fmt_price(kop):
    try:
        kop = int(kop)
    except (TypeError, ValueError):
        return "", ""
    rub, cents = divmod(abs(kop), 100)
    sign = "-" if kop < 0 else ""
    rub_s = f"{rub:,}".replace(",", " ")
    return f"{sign}{rub_s},{cents:02d}", f"{sign}{rub_s}"


# Сокращения мер количества по кодам ФФД (поле measureUnit товара ККМ).
MEASURE_SHORT = {
    "0": "шт.", "10": "г", "11": "кг", "12": "т", "20": "см", "21": "дм", "22": "м",
    "30": "см²", "31": "дм²", "32": "м²", "40": "мл", "41": "л", "42": "м³",
    "50": "кВт·ч", "51": "Гкал", "70": "сут.", "71": "ч", "72": "мин", "73": "с",
    "80": "КБ", "81": "МБ", "82": "ГБ", "83": "ТБ",
}


def label_fields(fields):
    """Поля, доступные в шаблоне как {name}: всё, что прислал клиент,
    плюс вычисляемые price, price_rub, date и measure (сокращение по measure_code)."""
    f = {k: "" if v is None else str(v) for k, v in (fields or {}).items()
         if isinstance(v, (str, int, float)) or v is None}
    if "measure_code" in f:
        f["measure_full"] = f.get("measure", "")
        # «не указана» (-1) и «прочие» (255) не печатаем — элемент с when скроется.
        f["measure"] = MEASURE_SHORT.get(f["measure_code"], "")
    price, price_rub = _fmt_price(f.get("price_kop"))
    f.setdefault("price", price)
    f.setdefault("price_rub", price_rub)
    f.setdefault("date", date.today().strftime("%d.%m.%Y"))
    return f


def _subst(text, fields):
    return re.sub(r"\{(\w+)\}", lambda m: fields.get(m.group(1), ""), text).strip()


def _when_ok(el, fields):
    # "when": "barcode" — элемент рисуется, только если поле непустое.
    key = el.get("when")
    return not key or bool(fields.get(key))


# ---------- рендер ----------

def _wrap(text, font, size, width):
    words = text.split()
    lines, cur = [], ""
    for word in words:
        cand = f"{cur} {word}" if cur else word
        if pdfmetrics.stringWidth(cand, font, size) <= width:
            cur = cand
            continue
        if cur:
            lines.append(cur)
        # Слово длиннее строки — режем по символам.
        while pdfmetrics.stringWidth(word, font, size) > width and len(word) > 1:
            cut = len(word) - 1
            while cut > 1 and pdfmetrics.stringWidth(word[:cut], font, size) > width:
                cut -= 1
            lines.append(word[:cut])
            word = word[cut:]
        cur = word
    if cur:
        lines.append(cur)
    return lines


def _ellipsize(line, font, size, width):
    while line and pdfmetrics.stringWidth(line + "…", font, size) > width:
        line = line[:-1]
    return line.rstrip() + "…"


def _draw_text(c, el, text, box, scale):
    x, y, w, h = box
    font = FONT_BOLD if el.get("bold") else FONT_REGULAR
    size = el["size"] * scale
    min_size = min(el.get("minSize", 5) * scale, size)
    max_lines = el.get("maxLines")
    leading = 1.15
    # Уменьшаем шрифт, пока текст не влезет в рамку (но не меньше minSize).
    while True:
        lines = _wrap(text, font, size, w)
        fits = len(lines) * size * leading <= h + 0.01 and (not max_lines or len(lines) <= max_lines)
        if fits or size <= min_size:
            break
        size = max(min_size, size - 0.5)
    limit = max(1, int((h + 0.01) // (size * leading)))
    if max_lines:
        limit = min(limit, int(max_lines))
    if len(lines) > limit:
        lines = lines[:limit]
        lines[-1] = _ellipsize(lines[-1], font, size, w)

    block_h = len(lines) * size * leading
    valign = el.get("valign", "top")
    top = y + h  # в PDF ось Y направлена вверх
    if valign == "middle":
        top -= (h - block_h) / 2
    elif valign == "bottom":
        top -= h - block_h
    c.setFont(font, size)
    align = el.get("align", "left")
    for i, line in enumerate(lines):
        baseline = top - size * leading * i - size * 0.9
        if align == "center":
            c.drawCentredString(x + w / 2, baseline, line)
        elif align == "right":
            c.drawRightString(x + w, baseline, line)
        else:
            c.drawString(x, baseline, line)


def _ean_check(body):
    """Контрольная цифра EAN для 12 (EAN-13) или 7 (EAN-8) цифр."""
    weights = (1, 3) if len(body) == 12 else (3, 1)
    s = sum(int(d) * weights[i % 2] for i, d in enumerate(body))
    return str((10 - s % 10) % 10)


# Длина строки штрихкода -> формат EAN. 12 и 7 цифр — без контрольной, допишем её.
EAN_BY_LENGTH = {13: "EAN13", 12: "EAN13", 8: "EAN8", 7: "EAN8"}
MIN_BARCODE_LEN = 3  # 1-2 символа — код весового товара, ШК не печатается


def _barcode_spec(value, fmt):
    """(формат, полный код) или None, если штрихкод не печатается.
    Формат EAN выбирается по длине строки."""
    if len(value) < MIN_BARCODE_LEN:
        return None
    if fmt == "Code128":
        return fmt, value
    n = len(value)
    kind = EAN_BY_LENGTH.get(n) if value.isdigit() else None
    if fmt == "auto":
        if not kind:
            return None
    elif kind != fmt:
        raise LabelError(f"Штрихкод «{value}» не подходит для {fmt}")
    if n in (12, 7):
        value += _ean_check(value)
    elif _ean_check(value[:-1]) != value[-1]:
        # Нарисовать другой код, чем записан в кассе, хуже, чем не печатать вовсе.
        raise LabelError(f"Штрихкод «{value}»: неверная контрольная цифра {kind}")
    return kind, value


def _draw_barcode(c, el, value, box, scale, dpi):
    x, y, w, h = box
    spec = _barcode_spec(value, el.get("format", "auto"))
    if not spec:
        return
    fmt, value = spec
    show_text = el.get("text", True)
    text_size = el.get("textSize", 8) * scale
    text_h = text_size * 1.15 if show_text else 0
    bars_h = h - text_h
    if bars_h <= 0:
        raise LabelError("Штрихкод: высота рамки меньше высоты подписи")
    # Поля тишины — чистый край этикетки вокруг рамки, внутрь рамки их не кладём.
    d = createBarcodeDrawing(fmt, value=value, barWidth=1, barHeight=1,
                             humanReadable=False, quiet=False)
    # Термопринтер печатает целыми точками: модуль дробной ширины (скажем, 1,9 точки)
    # он округляет у разных полос по-разному, и сканер перестаёт читать код.
    # Поэтому ширина модуля — целое число точек (не меньше 2), а левый край
    # штрихкода стоит на сетке точек принтера.
    dot = 72.0 / dpi
    max_dots = int(el.get("maxModule", 0.5) * mm * scale / dot + 1e-6)
    dots = min(int(w / (d.width * dot) + 1e-6), max_dots)
    if dots < 2:
        raise LabelError(f"Штрихкод {value} не помещается в рамку шириной "
                         f"{w / mm:.1f} мм при {dpi} dpi — увеличьте этикетку или рамку")
    sx = dots * dot
    left = round((x + (w - d.width * sx) / 2) / dot) * dot
    c.saveState()
    c.translate(left, y + text_h)
    c.scale(sx, bars_h / d.height)
    renderPDF.draw(d, c, 0, 0)
    c.restoreState()
    if show_text:
        size = text_size
        while size > 4 and pdfmetrics.stringWidth(value, FONT_REGULAR, size) > w:
            size -= 0.5
        c.setFont(FONT_REGULAR, size)
        c.drawCentredString(x + w / 2, y + text_h - size * 0.9, value)


def _draw_label(c, tpl, fields, W, H):
    sx = W / tpl["width"]
    sy = H / tpl["height"]
    scale = min(sx, sy)

    def box(el):
        # мм от левого верхнего угла -> пункты от левого нижнего
        x, y, w, h = el["x"] * sx, el["y"] * sy, el["w"] * sx, el["h"] * sy
        return x * mm, (tpl["height"] * sy - y - h) * mm, w * mm, h * mm

    # Калибровка под конкретный принтер: сдвиг всего содержимого (мм, Y — вниз).
    # Округляем до целых точек, чтобы штрихкод остался на сетке точек принтера.
    dot = 72.0 / tpl.get("dpi", DEFAULT_DPI)
    c.translate(round(tpl.get("offsetX", 0) * mm / dot) * dot,
                -round(tpl.get("offsetY", 0) * mm / dot) * dot)

    for el in tpl["elements"]:
        if not _when_ok(el, fields):
            continue
        t = el["type"]
        c.setLineWidth(el.get("width", 0.3) * mm)
        if t == "text":
            text = _subst(el["value"], fields)
            if text:
                _draw_text(c, el, text, box(el), scale)
        elif t == "barcode":
            value = _subst(el["value"], fields).replace(" ", "")
            if value:
                _draw_barcode(c, el, value, box(el), scale, tpl.get("dpi", DEFAULT_DPI))
        elif t == "line":
            Hs = tpl["height"] * sy
            c.line(el["x1"] * sx * mm, (Hs - el["y1"] * sy) * mm,
                   el["x2"] * sx * mm, (Hs - el["y2"] * sy) * mm)
        elif t == "rect":
            x, y, w, h = box(el)
            c.rect(x, y, w, h, stroke=1 if el.get("stroke", True) else 0,
                   fill=1 if el.get("fill") else 0)


def render_pdf(tpl, items, width=None, height=None) -> bytes:
    """items: [{"copies": N, "fields": {name, code, barcode, price_kop, ...}}].
    Каждая копия — отдельная страница; копии одного товара идут подряд."""
    _register_fonts()
    try:
        W = float(width or tpl["width"])
        H = float(height or tpl["height"])
    except (TypeError, ValueError):
        raise LabelError("Размер этикетки должен быть числом")
    _check_size(W, H, "Размер этикетки")
    if not isinstance(items, list) or not all(isinstance(it, dict) for it in items):
        raise LabelError("Некорректный список товаров для печати")
    total = 0
    for it in items:
        try:
            copies = int(it.get("copies", 1))
        except (TypeError, ValueError):
            raise LabelError("Количество копий должно быть целым числом")
        if copies < 0:
            raise LabelError("Количество копий не может быть отрицательным")
        it["copies"] = copies
        total += copies
    if total == 0:
        raise LabelError("Нечего печатать: выберите товары и количество копий")
    if total > MAX_LABELS:
        raise LabelError(f"Слишком много этикеток за раз ({total}), максимум {MAX_LABELS}")

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(W * mm, H * mm))
    c.setTitle("Этикетки")
    for it in items:
        fields = label_fields(it.get("fields"))
        for _ in range(it["copies"]):
            _draw_label(c, tpl, fields, W, H)
            c.showPage()
    c.save()
    return buf.getvalue()
