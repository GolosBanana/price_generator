import json
from datetime import date

from config import OUTPUT_DIR, STATUS_NAME_ON_SALE
from db import get_conn

#STATUS_NAME_ON_SALE = "Продаётся"


def extract_stocks(item: dict) -> tuple[int, int, list] | None:
    """
    Возвращает (суммарный остаток, число складов с остатком, детализацию).
    stocks в ответе info/list имеет вид:
      {"has_stock": true, "stocks": [{"present": 50, "reserved": 5, "sku": ..., "source": ...}]}
    """
    stocks_obj = item.get("stocks") or {}
    stocks_list = stocks_obj.get("stocks") or []
    if not stocks_list:
        # Товар может быть без записи stocks — это остаток 0
        return 0, 0, []
    total = 0
    warehouses = 0
    details = []
    for s in stocks_list:
        present = s.get("present") or 0
        reserved = s.get("reserved") or 0
        available = present - reserved
        if available < 0:
            available = 0
        total += available
        if available > 0:
            warehouses += 1
        details.append({
            "source": s.get("source"),
            "present": present,
            "reserved": reserved,
            "available": available,
        })
    return total, warehouses, details


def load_on_sale_items() -> list[dict]:
    with open(OUTPUT_DIR / "products_info_raw.json", encoding="utf-8") as f:
        items = json.load(f)
    return [
        it for it in items
        if (it.get("statuses") or {}).get("status_name") == STATUS_NAME_ON_SALE
        and it.get("sku") is not None
    ]


def get_skus_with_stock_today(conn, today: date) -> set[int]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT sku FROM stocks_history WHERE recorded_date = %s",
            (today,),
        )
        return {row[0] for row in cur.fetchall()}


def insert_stocks(conn, rows: list[tuple]):
    if not rows:
        print("stocks_history: нет строк для записи")
        return
    with conn.cursor() as cur:
        for sku, qty, wh_count, details in rows:
            cur.execute(
                """
                INSERT INTO stocks_history
                    (sku, quantity, warehouse_count, raw_stocks, recorded_date)
                VALUES (%s, %s, %s, %s::jsonb, CURRENT_DATE)
                ON CONFLICT (sku, recorded_date) DO NOTHING
                """,
                (sku, qty, wh_count, json.dumps(details, ensure_ascii=False)),
            )
    conn.commit()
    print(f"stocks_history: записано {len(rows)} строк")


def main():
    items = load_on_sale_items()
    print(f"Товаров со статусом {STATUS_NAME_ON_SALE!r}: {len(items)}")

    conn = get_conn()
    try:
        today = date.today()
        already = get_skus_with_stock_today(conn, today)
        print(f"Уже есть остатки за {today}: {len(already)} SKU")

        rows = []
        skipped = 0
        for it in items:
            sku = it["sku"]
            if sku in already:
                skipped += 1
                continue
            extracted = extract_stocks(it)
            if extracted is None:
                continue
            qty, wh_count, details = extracted
            rows.append((sku, qty, wh_count, details))

        print(f"К записи: {len(rows)}, пропущено (уже есть за сегодня): {skipped}")
        insert_stocks(conn, rows)
    finally:
        conn.close()


if __name__ == "__main__":
    main()