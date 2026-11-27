"""
Обогащение products_info: количество в комплекте, размер товара, категория/подкатегория.
Читает products_info_raw.json, опционально запрашивает атрибуты через API,
обновляет products_info и таблицу categories.
"""

import json
import math
import re
from datetime import datetime
from pathlib import Path

import requests

from config import BASE_URL, HEADERS, OUTPUT_DIR
from db import get_conn

ATTR_QUANTITY_ID = 8513          # подтверждено на нескольких категориях
SIZE_ROUND_STEP = 5              # округление размера, см
DEFAULT_UNIT = "см"
ATTRS_CHUNK = 100                # сколько SKU за один запрос /v4/product/info/attributes


# ----------------------------------------------------------------------
# Банковское округление до шага
# ----------------------------------------------------------------------
def bank_round(x: float, step: float) -> float:
    """Банковское округление (round half to even) до шага step."""
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return None
    q = x / step
    return round(q) * step  # Python round — банковское


# ----------------------------------------------------------------------
# Парсинг размера из name
# ----------------------------------------------------------------------
# Ловит: 21х12х9, 21x12x9, 21×12×9, 21*12*9, 21 х 12 х 9
# с опциональными единицами (см, мм, м) после каждого числа или в конце
_SIZE_RE = re.compile(
    r"(?<![\d.])(\d+(?:[.,]\d+)?)\s*"
    r"(?:(см|мм|м|cm|mm|m)\b)?\s*"
    r"[xх×*]\s*"
    r"(\d+(?:[.,]\d+)?)\s*"
    r"(?:(см|мм|м|cm|mm|m)\b)?"
    r"(?:\s*[xх×*]\s*"
    r"(\d+(?:[.,]\d+)?)\s*"
    r"(?:(см|мм|м|cm|mm|m)\b)?)?",
    re.IGNORECASE,
)
_UNIT_MAP = {
    "см": 1.0, "cm": 1.0,
    "мм": 0.1, "mm": 0.1,
    "м": 100.0, "m": 100.0,
}


def _to_cm(value: str, unit: str | None) -> float | None:
    try:
        v = float(value.replace(",", "."))
    except ValueError:
        return None
    u = (unit or DEFAULT_UNIT).lower()
    factor = _UNIT_MAP.get(u)
    if factor is None:
        return None
    return v * factor


def parse_size(name: str) -> dict:
    """
    Возвращает dict с ключами: size_raw, size_l, size_w, size_h, size_group.
    Отсутствующие компоненты — None. size_group — строка с округлёнными
    компонентами или 'нет', если компонент отсутствует.
    """
    if not name:
        return {"size_raw": None, "size_l": None, "size_w": None,
                "size_h": None, "size_group": None}

    m = _SIZE_RE.search(name)
    if not m:
        return {"size_raw": None, "size_l": None, "size_w": None,
                "size_h": None, "size_group": None}

    a_val, a_unit, b_val, b_unit, c_val, c_unit = m.groups()
    l = _to_cm(a_val, a_unit)
    w = _to_cm(b_val, b_unit)
    h = _to_cm(c_val, c_unit) if c_val else None

    # Если единицы нет ни у одной компоненты — считаем, что это см (по умолчанию)
    # Если единица есть хотя бы у одной — приводим каждую к см
    raw = m.group(0).strip()

    # Округление до шага (банковское)
    def r(v):
        return bank_round(v, SIZE_ROUND_STEP) if v is not None else None

    l_r, w_r, h_r = r(l), r(w), r(h)

    def fmt(v):
        if v is None:
            return "нет"
        # Убираем .0 для целых
        return str(int(v)) if v == int(v) else f"{v:g}"

    group = f"{fmt(l_r)}-{fmt(w_r)}-{fmt(h_r)}"

    return {
        "size_raw": raw,
        "size_l": l_r,
        "size_w": w_r,
        "size_h": h_r,
        "size_group": group,
    }


# ----------------------------------------------------------------------
# Парсинг количества из name (fallback)
# ----------------------------------------------------------------------
_QTY_RE = re.compile(
    r"(\d+)\s*(?:шт\.?|штук[аи]?|pcs?|комплект[аи]?)\b",
    re.IGNORECASE,
)


def parse_qty_from_name(name: str) -> int | None:
    if not name:
        return None
    m = _QTY_RE.search(name)
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            return None
    return None


# ----------------------------------------------------------------------
# Справочник категорий
# ----------------------------------------------------------------------
def fetch_category_tree() -> list[dict]:
    url = f"{BASE_URL}/v1/description-category/tree"
    resp = requests.post(url, json={"language": "RU"}, headers=HEADERS, timeout=60)
    resp.raise_for_status()
    return resp.json().get("result", [])


def flatten_tree(nodes: list[dict], current_category_id: int | None = None,
                 current_category_name: str | None = None) -> list[dict]:
    """
    Разворачивает дерево в плоский список (category_id, category_name, type_id, type_name).
    type_id/type_name берутся с любого уровня, где они есть.
    category_id/name наследуются от верхнего уровня, если у узла своего нет.
    """
    rows = []
    for node in nodes:
        cat_id = node.get("description_category_id") or current_category_id
        cat_name = node.get("category_name") or current_category_name
        type_id = node.get("type_id")
        type_name = node.get("type_name")

        # Если у узла есть type_id — это тип/подкатегория, сохраняем с текущей категорией
        if type_id is not None:
            rows.append({
                "category_id": cat_id,
                "category_name": cat_name,
                "type_id": type_id,
                "type_name": type_name,
            })
        # Если у узла есть свой category_id, но нет type_id — это категория/подкатегория,
        # сохраняем как категорию без типа (для справочника названий)
        elif cat_id is not None and node.get("description_category_id") is not None:
            rows.append({
                "category_id": cat_id,
                "category_name": cat_name,
                "type_id": None,
                "type_name": None,
            })

        # Рекурсивно обходим детей
        children = node.get("children") or []
        if children:
            rows.extend(flatten_tree(children, cat_id, cat_name))
    return rows


def save_categories(conn, rows: list[dict]):
    if not rows:
        print("categories: нет строк")
        return
    with conn.cursor() as cur:
        for r in rows:
            if r["type_id"] is None:
                # Категория верхнего уровня — конфликт по (category_id) WHERE type_id IS NULL
                cur.execute("""
                    INSERT INTO categories (category_id, category_name, type_id, type_name)
                    VALUES (%s, %s, NULL, NULL)
                    ON CONFLICT (category_id) WHERE type_id IS NULL
                    DO UPDATE SET category_name = EXCLUDED.category_name
                """, (r["category_id"], r["category_name"]))
            else:
                # Тип/подкатегория — конфликт по (category_id, type_id) WHERE type_id IS NOT NULL
                cur.execute("""
                    INSERT INTO categories (category_id, category_name, type_id, type_name)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (category_id, type_id) WHERE type_id IS NOT NULL
                    DO UPDATE SET
                        category_name = EXCLUDED.category_name,
                        type_name = EXCLUDED.type_name
                """, (r["category_id"], r["category_name"], r["type_id"], r["type_name"]))
    conn.commit()
    print(f"categories: записано {len(rows)} строк")


# ----------------------------------------------------------------------
# Запрос атрибутов (если в raw json нет attributes)
# ----------------------------------------------------------------------
def fetch_attributes_for_skus(skus: list[int]) -> dict[int, list[dict]]:
    """
    Возвращает {sku: attributes}. Чанками по ATTRS_CHUNK.
    """
    url = f"{BASE_URL}/v4/product/info/attributes"
    result = {}
    for i in range(0, len(skus), ATTRS_CHUNK):
        chunk = skus[i:i + ATTRS_CHUNK]
        payload = {"filter": {"sku": [str(s) for s in chunk]},
                   "limit": len(chunk)}
        resp = requests.post(url, json=payload, headers=HEADERS, timeout=60)
        if resp.status_code != 200:
            print(f"  /v4/product/info/attributes: {resp.status_code} "
                  f"на чанке {i // ATTRS_CHUNK}")
            continue
        for item in resp.json().get("result", []):
            sku = item.get("sku")
            if sku is not None:
                result[sku] = item.get("attributes") or []
    return result


def extract_qty_from_attrs(attrs: list[dict]) -> int | None:
    for a in attrs:
        if a.get("id") != ATTR_QUANTITY_ID:
            continue
        values = a.get("values") or []
        if not values:
            continue
        raw = values[0].get("value")
        if raw is None:
            continue
        try:
            return int(float(str(raw).replace(",", ".")))
        except ValueError:
            continue
    return None


# ----------------------------------------------------------------------
# Обновление products_info
# ----------------------------------------------------------------------
def update_products(conn, rows: list[dict]):
    if not rows:
        print("products_info: нет строк для обновления")
        return
    with conn.cursor() as cur:
        for r in rows:
            cur.execute("""
                UPDATE products_info SET
                    pack_qty = %s,
                    size_l = %s, size_w = %s, size_h = %s,
                    size_unit = %s, size_raw = %s, size_group = %s,
                    category_name = %s, subcategory_name = %s
                WHERE sku = %s
            """, (
                r["pack_qty"],
                r["size_l"], r["size_w"], r["size_h"],
                r["size_unit"], r["size_raw"], r["size_group"],
                r["category_name"], r["subcategory_name"],
                r["sku"],
            ))
    conn.commit()
    print(f"products_info: обновлено {len(rows)} строк")


# ----------------------------------------------------------------------
# main
# ----------------------------------------------------------------------
def main():
    # 1. Читаем raw json
    raw_path = OUTPUT_DIR / "products_info_raw.json"
    with open(raw_path, encoding="utf-8") as f:
        items = json.load(f)
    print(f"Товаров в выгрузке: {len(items)}")

    # 2. Справочник категорий
    print("\n=== Справочник категорий ===")
    try:
        tree = fetch_category_tree()
        cat_rows = flatten_tree(tree)
        conn = get_conn()
        try:
            save_categories(conn, cat_rows)
        finally:
            conn.close()
    except Exception as e:
        print(f"  ошибка загрузки дерева категорий: {e}")
        cat_rows = []

    # Индекс: (category_id, type_id) -> (category_name, type_name)
    cat_index = {}
    for r in cat_rows:
        if r["type_id"] is not None:
            cat_index[(r["category_id"], r["type_id"])] = (
                r["category_name"], r["type_name"])
        # Если type_id нет — запомним хотя бы название категории
        cat_index.setdefault((r["category_id"], None),
                             (r["category_name"], None))

    # 3. Проверяем, есть ли attributes в raw json
    has_attrs = any(it.get("attributes") for it in items)
    attrs_by_sku = {}
    if not has_attrs:
        print("\n=== Запрос атрибутов через API ===")
        skus = [it["sku"] for it in items if it.get("sku")]
        attrs_by_sku = fetch_attributes_for_skus(skus)
        print(f"  получено атрибутов для {len(attrs_by_sku)} SKU")

    # 4. Обогащаем каждый товар
    print("\n=== Обогащение ===")
    out_rows = []
    stats = {"qty_attr": 0, "qty_name": 0, "qty_default": 0,
             "size_found": 0, "size_not_found": 0}
    for it in items:
        sku = it.get("sku")
        if sku is None:
            continue
        name = it.get("name") or ""

        # Количество: сначала атрибуты, потом name, потом 1
        attrs = it.get("attributes") or attrs_by_sku.get(sku, [])
        qty = extract_qty_from_attrs(attrs)
        if qty is not None:
            stats["qty_attr"] += 1
        else:
            qty = parse_qty_from_name(name)
            if qty is not None:
                stats["qty_name"] += 1
            else:
                qty = 1
                stats["qty_default"] += 1

        # Размер из name
        size = parse_size(name)
        if size["size_group"] is not None:
            stats["size_found"] += 1
        else:
            stats["size_not_found"] += 1

        # Категория / подкатегория
        cat_id = it.get("description_category_id")
        type_id = it.get("type_id")
        cat_name, type_name = cat_index.get((cat_id, type_id),
                                            cat_index.get((cat_id, None),
                                                          (None, None)))

        out_rows.append({
            "sku": sku,
            "pack_qty": qty,
            "size_l": size["size_l"],
            "size_w": size["size_w"],
            "size_h": size["size_h"],
            "size_unit": "см",
            "size_raw": size["size_raw"],
            "size_group": size["size_group"],
            "category_name": cat_name,
            "subcategory_name": type_name,
        })

    print(f"  количество: из атрибутов {stats['qty_attr']}, "
          f"из имени {stats['qty_name']}, по умолчанию {stats['qty_default']}")
    print(f"  размер: найдено {stats['size_found']}, "
          f"не найдено {stats['size_not_found']}")

    # 5. Обновляем products_info
    conn = get_conn()
    try:
        update_products(conn, out_rows)
    finally:
        conn.close()


if __name__ == "__main__":
    main()