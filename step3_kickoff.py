"""
КикАп: автоматическое снижение цены для товаров, которые не продаются.
Без согласования — сразу загружает новые цены через /v1/product/import/prices.
Пишет в kickoff_log, price_history (source='kickoff'), обновляет products_info,
и перезаписывает лист 3 "Согласование" в Google Sheets.
"""

import math
import time
from datetime import datetime, timedelta, date

import gspread
import pandas as pd
import psycopg2.extras
import requests

from config import (
    BASE_URL, HEADERS, GOOGLE_CREDENTIALS_FILE, SPREADSHEET_ID,
    OUTPUT_DIR,
)
from db import get_conn, get_engine

# ----------------------------------------------------------------------
# Константы
# ----------------------------------------------------------------------
CHUNK_SIZE = 1000              # лимит метода import/prices
SLEEP_BETWEEN_CHUNKS = 2       # пауза между чанками
PURCHASE_MARGIN = 0.10         # предел: цена закупа × (1 - 0.10)
MIN_PRICE_FOR_AUTO_ACTIONS = True  # min_price_for_auto_actions_enabled
LAST_N_SNAPSHOTS = 4           # последние 4 снимка (отрезка)

def _to_json_safe(v):
    from decimal import Decimal
    from datetime import date, datetime
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    return v

# ----------------------------------------------------------------------
# Чтение листа "Информация о товаре"
# ----------------------------------------------------------------------
def load_purchase_prices() -> dict[str, float]:
    """Возвращает {артикул: цена закупа}."""
    client = gspread.service_account(filename=GOOGLE_CREDENTIALS_FILE)
    spreadsheet = client.open_by_key(SPREADSHEET_ID)
    ws = spreadsheet.worksheet("Информация о товаре")
    records = ws.get_all_records()
    df = pd.DataFrame(records)
    df.columns = [c.strip().lower() for c in df.columns]
    if "артикул" not in df.columns or "цена закупа" not in df.columns:
        raise ValueError(f"На листе 'Информация о товаре' нет колонок "
                         f"'артикул' или 'цена закупа'. Есть: {list(df.columns)}")
    df["цена закупа"] = pd.to_numeric(df["цена закупа"], errors="coerce")
    df = df.dropna(subset=["цена закупа"])
    return {str(r["артикул"]).strip(): float(r["цена закупа"])
            for _, r in df.iterrows()}


# ----------------------------------------------------------------------
# Чтение настроек (лист 4)
# ----------------------------------------------------------------------
def load_settings() -> tuple[dict, dict]:
    """
    Возвращает (global_settings, per_sku_settings).
    global_settings: {"step": float, "interval_hours": int}
    per_sku_settings: {offer_id: {"step": float, "interval_hours": int}}
    """
    client = gspread.service_account(filename=GOOGLE_CREDENTIALS_FILE)
    spreadsheet = client.open_by_key(SPREADSHEET_ID)
    ws = spreadsheet.worksheet("Настройки")
    all_values = ws.get_all_values()

    # Блок 1: до первой пустой строки
    global_settings = {}
    i = 1
    while i < len(all_values) and all_values[i][0].strip():
        key = all_values[i][0].strip().lower()
        val = all_values[i][1].strip() if len(all_values[i]) > 1 else ""
        if "шаг" in key:
            global_settings["step"] = float(val) if val else 1.0
        elif "частот" in key:
            global_settings["interval_hours"] = int(float(val)) if val else 3
        i += 1

    # Пропускаем пустые строки
    while i < len(all_values) and not all_values[i][0].strip():
        i += 1

    # Блок 2: заголовок + данные
    per_sku = {}
    if i < len(all_values):
        header = [c.strip().lower() for c in all_values[i]]
        i += 1
        while i < len(all_values) and all_values[i][0].strip():
            row = all_values[i]
            offer_id = row[0].strip()
            step = row[1] if len(row) > 1 and row[1].strip() else None
            interval = row[2] if len(row) > 2 and row[2].strip() else None
            per_sku[offer_id] = {
                "step": float(step) if step else None,
                "interval_hours": int(float(interval)) if interval else None,
            }
            i += 1

    # Дефолты
    global_settings.setdefault("step", 1.0)
    global_settings.setdefault("interval_hours", 3)
    print(f"Глобальные настройки: {global_settings}")
    print(f"Личных настроек: {len(per_sku)}")
    if per_sku:
        sample = list(per_sku.items())[:3]
        print(f"Пример личных: {sample}")
    return global_settings, per_sku


# ----------------------------------------------------------------------
# Загрузка данных из БД
# ----------------------------------------------------------------------
def load_products(conn) -> pd.DataFrame:
    """Товары в продаже с текущей ценой."""
    sql = """
        SELECT sku, offer_id, name, price, min_price
        FROM products_info
        WHERE status_name = 'Продаётся' AND sku IS NOT NULL AND offer_id IS NOT NULL
        ORDER BY sku
    """
    with conn.cursor() as cur:
        cur.execute(sql)
        rows = cur.fetchall()
    return pd.DataFrame(rows, columns=["sku", "offer_id", "name", "price", "min_price"])


def load_daily_orders(engine, days: int = 3) -> pd.DataFrame:
    """Заказы за последние N дней из analytics_days."""
    date_from = datetime.now().date() - timedelta(days=days - 1)
    date_to = datetime.now().date()
    sql = """
        SELECT sku, day, ordered_units
        FROM analytics_days
        WHERE day BETWEEN %s AND %s
        ORDER BY sku, day
    """
    df = pd.read_sql(sql, engine, params=(date_from, date_to))
    if not df.empty:
        df["ordered_units"] = pd.to_numeric(df["ordered_units"], errors="coerce").fillna(0)
    return df


def load_snapshots(engine) -> pd.DataFrame:
    """Последние снимки из analytics_snapshots."""
    sql = """
        SELECT sku, snapshot_at, ordered_units
        FROM analytics_snapshots
        WHERE snapshot_at >= NOW() - INTERVAL '2 days'
        ORDER BY sku, snapshot_at
    """
    df = pd.read_sql(sql, engine)
    if not df.empty:
        df["snapshot_at"] = pd.to_datetime(df["snapshot_at"])
        df["ordered_units"] = pd.to_numeric(df["ordered_units"], errors="coerce").fillna(0)
    return df


def load_last_kickoff_change(conn) -> dict[int, float]:
    """
    Возвращает {sku: часы с последнего applied-изменения}.
    Считаем в SQL, чтобы не ловить naive/aware datetime в Python
    и не зависеть от часов раннера GitHub Actions.
    """
    with conn.cursor() as cur:
        cur.execute("""
            SELECT sku,
                   EXTRACT(EPOCH FROM (now() - MAX(created_at))) / 3600.0 AS hours_since
            FROM kickoff_log
            WHERE status = 'applied'
            GROUP BY sku
        """)
        return {row[0]: float(row[1])
                for row in cur.fetchall() if row[1] is not None}


# ----------------------------------------------------------------------
# Определение "товар в КикАпе"
# ----------------------------------------------------------------------
def is_kickoff_candidate(sku: int, daily_orders: pd.DataFrame,
                         snapshots: pd.DataFrame) -> tuple[bool, str]:
    """
    Возвращает (is_candidate, reason).
    Логика:
    - Если за 3 дня не все дни с заказами > 0 → КикАп.
    - Если все дни > 0, но последние 4 отрезка дают < 2 с заказами → КикАп.
    - Иначе → не КикАп.
    """
    today = datetime.now().date()
    days = [today - timedelta(days=i) for i in range(3)]  # [сегодня, вчера, позавчера]

    sku_daily = daily_orders[daily_orders["sku"] == sku]
    orders_by_day = {}
    for d in days:
        row = sku_daily[sku_daily["day"] == d]
        orders_by_day[d] = float(row["ordered_units"].iloc[0]) if not row.empty else 0.0

    # Если хотя бы один день с 0 (или день отсутствует) → КикАп
    if any(v == 0 for v in orders_by_day.values()):
        return True, f"нет заказов за 3 дня: {orders_by_day}"

    # Все дни > 0 — проверяем последние 4 отрезка
    sku_snaps = snapshots[snapshots["sku"] == sku].sort_values("snapshot_at")
    if sku_snaps.empty:
        return False, "нет снимков — считаем, что заказов не видно"

    # Берём последние 5 снимков (чтобы получить 4 прироста)
    last_snaps = sku_snaps.tail(LAST_N_SNAPSHOTS + 1)
    if len(last_snaps) < 2:
        return False, "мало снимков — считаем, что заказов не видно"

    # Считаем приросты между соседними снимками
    orders = last_snaps["ordered_units"].values
    deltas = [orders[i + 1] - orders[i] for i in range(len(orders) - 1)]
    segments_with_orders = sum(1 for d in deltas if d > 0)

    if segments_with_orders >= 2:
        return False, f"заказы видны: {segments_with_orders} из {len(deltas)} отрезков"
    return True, f"заказов мало: {segments_with_orders} из {len(deltas)} отрезков"


# ----------------------------------------------------------------------
# Загрузка цен
# ----------------------------------------------------------------------
def apply_prices(rows: list[dict]) -> dict:
    """Отправляет цены в Ozon чанками. Возвращает статистику."""
    url = f"{BASE_URL}/v1/product/import/prices"
    stats = {"total": len(rows), "ok": 0, "errors": [], "applied_ids": set()}

    for i in range(0, len(rows), CHUNK_SIZE):
        chunk = rows[i:i + CHUNK_SIZE]
        payload = {"prices": [
            {
                "offer_id": r["offer_id"],
                "price": f"{r['new_price']:.2f}",
                "min_price": f"{r['min_price']:.2f}",
                "min_price_for_auto_actions_enabled": MIN_PRICE_FOR_AUTO_ACTIONS,
            }
            for r in chunk
        ]}
        resp = requests.post(url, json=payload, headers=HEADERS, timeout=60)
        if resp.status_code == 429:
            print(f"429 на чанке {i // CHUNK_SIZE}, ждём 60 сек...")
            time.sleep(60)
            continue
        if resp.status_code != 200:
            print(f"Ошибка {resp.status_code}: {resp.text[:300]}")
            stats["errors"].append({"chunk": i // CHUNK_SIZE,
                                    "status": resp.status_code,
                                    "text": resp.text[:500]})
            continue
        data = resp.json()
        for item in data.get("result", []):
            if item.get("updated"):
                stats["ok"] += 1
                stats["applied_ids"].add(item.get("offer_id"))
            else:
                stats["errors"].append({
                    "offer_id": item.get("offer_id"),
                    "errors": item.get("errors"),
                })
        print(f"Чанк {i // CHUNK_SIZE + 1}: отправлено {len(chunk)}, "
              f"обновлено {stats['ok']}")
        if i + CHUNK_SIZE < len(rows):
            time.sleep(SLEEP_BETWEEN_CHUNKS)
    return stats


# ----------------------------------------------------------------------
# Запись в БД
# ----------------------------------------------------------------------
def log_kickoff(conn, rows: list[dict]):
    """Пишет в kickoff_log и price_history, обновляет products_info."""
    if not rows:
        return
    with conn.cursor() as cur:
        for r in rows:
            cur.execute("""
                INSERT INTO kickoff_log
                    (sku, offer_id, old_price, new_price, min_price,
                     step_rub, reason, status, api_response)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (
                r["sku"], r["offer_id"], r["old_price"], r["new_price"],
                r["min_price"], r["step_rub"], r["reason"], r["status"],
                psycopg2.extras.Json(r.get("api_response")),
            ))
            if r["status"] == "applied":
                cur.execute("""
                    INSERT INTO price_history (sku, price, source)
                    VALUES (%s, %s, 'kickoff')
                """, (r["sku"], r["new_price"]))
                cur.execute("""
                    UPDATE products_info
                    SET price = %s, min_price = %s
                    WHERE sku = %s
                """, (r["new_price"], r["min_price"], r["sku"]))
    conn.commit()
    print(f"kickoff_log: записано {len(rows)} строк")


# ----------------------------------------------------------------------
# Запись в Google Sheets (лист 3 "Согласование")
# ----------------------------------------------------------------------
def write_to_sheet(rows: list[dict]):
    client = gspread.service_account(filename=GOOGLE_CREDENTIALS_FILE)
    spreadsheet = client.open_by_key(SPREADSHEET_ID)
    ws = spreadsheet.worksheet("Согласование")
    ws.clear()
    headers = ["Артикул", "Наименование", "Цена сейчас", "Изменение",
               "Новая цена", "Загружено"]
    data = [headers]
    for r in rows:
        data.append([
            r["offer_id"],
            r.get("name") or "",
            r["old_price"],
            round(r["new_price"] - r["old_price"], 2),
            r["new_price"],
            "да" if r["status"] == "applied" else f"нет ({r['status']})",
        ])
    data = [[_to_json_safe(cell) for cell in row] for row in data]    
    ws.update(values=data, range_name="A1")
    print(f"Лист 3: записано {len(rows)} строк")


# ----------------------------------------------------------------------
# main
# ----------------------------------------------------------------------
def main():
    print("=== КикАп ===")
    purchase_prices = load_purchase_prices()
    print(f"Цен закупа на листе: {len(purchase_prices)}")

    global_settings, per_sku_settings = load_settings()
    print(f"Глобальные настройки: {global_settings}")

    conn = get_conn()
    engine = get_engine()
    try:
        products = load_products(conn)
        print(f"Товаров в продаже: {len(products)}")

        daily_orders = load_daily_orders(engine, days=3)
        snapshots = load_snapshots(engine)
        last_changes = load_last_kickoff_change(conn)  # {sku: часы}

        results = []

        for _, p in products.iterrows():
            sku = p["sku"]
            offer_id = p["offer_id"]

            # Только товары с ценой закупа
            if offer_id not in purchase_prices:
                continue
            purchase = purchase_prices[offer_id]

            # Определяем, в КикАпе ли
            is_candidate, reason = is_kickoff_candidate(sku, daily_orders, snapshots)
            if not is_candidate:
                continue

            # Проверка частоты
            sku_cfg = per_sku_settings.get(offer_id, {})
            step = sku_cfg["step"] if sku_cfg.get("step") is not None else global_settings["step"]
            interval = sku_cfg["interval_hours"] if sku_cfg.get("interval_hours") is not None else global_settings["interval_hours"]
            last_change_hours = last_changes.get(sku)  # уже часы (float)
            if last_change_hours is not None and last_change_hours < interval:
                results.append({
                    "sku": sku, "offer_id": offer_id,
                    "name": p["name"], "old_price": p["price"],
                    "new_price": p["price"], "min_price": p["min_price"],
                    "step_rub": 0,
                    "reason": f"рано: {last_change_hours:.1f}ч < {interval}ч",
                    "status": "too_early", "api_response": None,
                })
                continue

            # Расчёт новой цены
            old_price = float(p["price"]) if pd.notna(p["price"]) else None
            if old_price is None:
                continue
            new_price = round(old_price - step, 2)
            min_price = round(purchase * (1 - PURCHASE_MARGIN), 2)

            if new_price < min_price:
                results.append({
                    "sku": sku, "offer_id": offer_id,
                    "name": p["name"], "old_price": old_price,
                    "new_price": min_price, "min_price": min_price,
                    "step_rub": step,
                    "reason": f"предел: {new_price:.2f} < {min_price:.2f}",
                    "status": "limit_reached", "api_response": None,
                })
                continue

            results.append({
                "sku": sku, "offer_id": offer_id,
                "name": p["name"], "old_price": old_price,
                "new_price": new_price, "min_price": min_price,
                "step_rub": step, "reason": reason,
                "status": "pending", "api_response": None,
            })

        # Товары к загрузке (status='pending')
        to_apply = [r for r in results if r["status"] == "pending"]
        print(f"\nК загрузке: {len(to_apply)} товаров")
        if to_apply:
            stats = apply_prices(to_apply)
            print(f"Итого: обновлено {stats['ok']} из {stats['total']}, "
                  f"ошибок {len(stats['errors'])}")

            # applied — только те, что Ozon явно подтвердил (updated=True).
            # Если чанк упал целиком (403/500) — все его позиции идут в error.
            applied_ids = stats.get("applied_ids", set())
            failed_chunks = {e.get("chunk") for e in stats["errors"]
                             if e.get("chunk") is not None}
            failed_by_chunk = set()
            for ci in failed_chunks:
                failed_by_chunk.update(
                    r["offer_id"]
                    for r in to_apply[ci * CHUNK_SIZE:(ci + 1) * CHUNK_SIZE]
                )
            for r in to_apply:
                if r["offer_id"] in applied_ids:
                    r["status"] = "applied"
                else:
                    r["status"] = "error"

        # Логируем всё (включая too_early, limit_reached, error)
        log_kickoff(conn, results)

        # Записываем в Google Sheets
        write_to_sheet(results)
    finally:
        conn.close()
        engine.dispose()

    print("\nГотово.")


if __name__ == "__main__":
    main()