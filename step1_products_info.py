import json
import time
from datetime import datetime, date

import requests
import pandas as pd
import psycopg2.extras

from config import BASE_URL, HEADERS, OUTPUT_DIR, STATUS_NAME_ON_SALE
from db import get_conn

CHUNK_SIZE = 1000
SLEEP_BETWEEN_CHUNKS = 2
#STATUS_NAME_ON_SALE = "Продается"

def to_num(v):
    """Пустая строка / None / нечисло -> None; иначе float."""
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None

def fetch_products_info(product_ids: list[str]) -> list[dict]:
    url = f"{BASE_URL}/v3/product/info/list"
    all_items = []
    for i in range(0, len(product_ids), CHUNK_SIZE):
        chunk = product_ids[i:i + CHUNK_SIZE]
        payload = {"product_id": chunk}
        resp = requests.post(url, json=payload, headers=HEADERS, timeout=60)
        if resp.status_code == 429:
            print(f"429 на чанке {i // CHUNK_SIZE}, ждём 60 сек...")
            time.sleep(60)
            resp = requests.post(url, json=payload, headers=HEADERS, timeout=60)
        resp.raise_for_status()
        items = resp.json().get("items", [])
        all_items.extend(items)
        print(f"Чанк {i // CHUNK_SIZE + 1}: получено {len(items)}")
        if i + CHUNK_SIZE < len(product_ids):
            time.sleep(SLEEP_BETWEEN_CHUNKS)
    return all_items


def upsert_products(conn, items: list[dict]):
    rows = []
    for it in items:
        statuses = it.get("statuses") or {}
        rows.append((
            it.get("id"),
            it.get("sku"),
            it.get("offer_id"),
            it.get("name"),
            to_num(it.get("price")),
            to_num(it.get("old_price")),
            to_num(it.get("min_price")),
            it.get("currency_code"),
            it.get("vat"),
            it.get("description_category_id"),
            it.get("type_id"),
            it.get("is_archived"),
            it.get("is_autoarchived"),
            it.get("is_discounted"),
            it.get("is_kgt"),
            it.get("is_super"),
            to_num(it.get("volume_weight")),
            it.get("created_at"),
            it.get("updated_at"),
            statuses.get("status"),
            statuses.get("status_name"),
            statuses.get("status_description"),
            statuses.get("moderate_status"),
            statuses.get("validation_status"),
            json.dumps(it, ensure_ascii=False),
        ))

    with conn.cursor() as cur:
        psycopg2.extras.execute_values(
            cur,
            """
            INSERT INTO products_info (
                id, sku, offer_id, name, price, old_price, min_price,
                currency_code, vat, description_category_id, type_id,
                is_archived, is_autoarchived, is_discounted, is_kgt, is_super,
                volume_weight, created_at, updated_at,
                status, status_name, status_description,
                moderate_status, validation_status, raw_json
            ) VALUES %s
            ON CONFLICT (id) DO UPDATE SET
                sku = EXCLUDED.sku, offer_id = EXCLUDED.offer_id,
                name = EXCLUDED.name, price = EXCLUDED.price,
                old_price = EXCLUDED.old_price, min_price = EXCLUDED.min_price,
                currency_code = EXCLUDED.currency_code, vat = EXCLUDED.vat,
                description_category_id = EXCLUDED.description_category_id,
                type_id = EXCLUDED.type_id,
                is_archived = EXCLUDED.is_archived,
                is_autoarchived = EXCLUDED.is_autoarchived,
                is_discounted = EXCLUDED.is_discounted,
                is_kgt = EXCLUDED.is_kgt, is_super = EXCLUDED.is_super,
                volume_weight = EXCLUDED.volume_weight,
                created_at = EXCLUDED.created_at, updated_at = EXCLUDED.updated_at,
                status = EXCLUDED.status, status_name = EXCLUDED.status_name,
                status_description = EXCLUDED.status_description,
                moderate_status = EXCLUDED.moderate_status,
                validation_status = EXCLUDED.validation_status,
                raw_json = EXCLUDED.raw_json
            """,
            rows,
            page_size=500,
        )
    conn.commit()
    print(f"Upsert: {len(rows)} товаров")


def delete_missing(conn, current_ids: set[int]):
    if not current_ids:
        print("Список id пуст — удаление пропущено, чтобы не стереть таблицу.")
        return
    with conn.cursor() as cur:
        cur.execute("DELETE FROM products_info WHERE id NOT IN %s", (tuple(current_ids),))
        deleted = cur.rowcount
    conn.commit()
    print(f"Удалено отсутствующих в выгрузке: {deleted}")

def log_prices(conn, items: list[dict], source: str = "products_info"):
    """
    Пишет в price_history по одному товару со статусом «Продается».
    Не пишет, если за сегодня уже есть запись с такой же ценой.
    Если цена за день менялась и вернулась к прежней — пишет снова,
    потому что "последняя запись за сегодня" будет с другим значением
    или её не будет вовсе.
    """
    today = date.today()
    rows = []
    for it in items:
        statuses = it.get("statuses") or {}
        if statuses.get("status_name") != STATUS_NAME_ON_SALE:
            continue
        sku = it.get("sku")
        price = to_num(it.get("price"))
        if sku is None or price is None:
            continue
        rows.append((sku, price, source, today))

    if not rows:
        print("price_history: нет строк для записи")
        return

    inserted = 0
    with conn.cursor() as cur:
        for sku, price, src, d in rows:
            # Последняя запись за сегодня по этому SKU
            cur.execute(
                """
                SELECT price FROM price_history
                WHERE sku = %s AND recorded_at::date = %s
                ORDER BY recorded_at DESC
                LIMIT 1
                """,
                (sku, d),
            )
            last = cur.fetchone()
            if last is not None and float(last[0]) == float(price):
                continue  # цена не изменилась — не дублируем
            cur.execute(
                """
                INSERT INTO price_history (sku, price, source)
                VALUES (%s, %s, %s)
                """,
                (sku, price, src),
            )
            inserted += 1
    conn.commit()
    print(f"price_history: записано {inserted} из {len(rows)} "
          f"(остальные — дубли цены за сегодня)")

if __name__ == "__main__":
    products_df = pd.read_csv(OUTPUT_DIR / "ozon_products.csv")
    product_ids = products_df["product_id"].astype(str).tolist()
    print(f"Товаров в списке: {len(product_ids)}")

    items = fetch_products_info(product_ids)
    with open(OUTPUT_DIR / "products_info_raw.json", "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)
    print(f"Сырой JSON сохранён: {len(items)} товаров")

    current_ids = {it["id"] for it in items if it.get("id")}
    conn = get_conn()
    try:
        upsert_products(conn, items)
        delete_missing(conn, current_ids)
        log_prices(conn, items, source="products_info")
    finally:
        conn.close()