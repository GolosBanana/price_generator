"""
Загрузка новых цен в Ozon через /v1/product/import/prices.
Читает последние рекомендации из БД (или CSV), формирует payload,
при REQUIRE_PRICE_APPROVAL=true — только показывает план, не применяет.
"""

import argparse
import csv
import os
import time
from datetime import datetime, timedelta

import requests

from config import (
    BASE_URL, HEADERS, OUTPUT_DIR,
    REQUIRE_PRICE_APPROVAL,
)
from db import get_conn

CHUNK_SIZE = 1000               # лимит метода
SLEEP_BETWEEN_CHUNKS = 2        # пауза между чанками, сек
PRICE_UPDATE_LIMIT_PER_HOUR = 10  # лимит Ozon на один товар


# ----------------------------------------------------------------------
# Чтение рекомендаций из БД
# ----------------------------------------------------------------------
def load_recommendations_to_apply(conn) -> list[dict]:
    """
    Берёт последние рекомендации (за последний запуск),
    где verdict IN ('raise', 'lower') и new_price IS NOT NULL.
    """
    with conn.cursor() as cur:
        cur.execute("""
            SELECT DISTINCT ON (sku)
                sku, offer_id, current_price, new_price, delta_rub, verdict
            FROM recommendations
            WHERE verdict IN ('raise', 'lower')
              AND new_price IS NOT NULL
              AND new_price > 0
              AND offer_id IS NOT NULL
            ORDER BY sku, created_at DESC
        """)
        rows = cur.fetchall()
    return [
        {"sku": r[0], "offer_id": r[1], "current_price": r[2],
         "new_price": r[3], "delta_rub": r[4], "verdict": r[5]}
        for r in rows
    ]


# ----------------------------------------------------------------------
# Проверка лимита: не меняли ли цену этого товара за последний час
# ----------------------------------------------------------------------
def recently_updated_skus(conn, hours: int = 1) -> set[int]:
    """SKU, у которых в price_history было изменение за последние N часов."""
    since = datetime.now() - timedelta(hours=hours)
    with conn.cursor() as cur:
        cur.execute("""
            SELECT DISTINCT sku FROM price_history
            WHERE source IN ('auto_update', 'manual_update')
              AND recorded_at >= %s
        """, (since,))
        return {row[0] for row in cur.fetchall()}


# ----------------------------------------------------------------------
# Формирование CSV для согласования
# ----------------------------------------------------------------------
def write_review_csv(rows: list[dict]) -> str:
    path = OUTPUT_DIR / f"price_changes_for_review_{datetime.now():%Y-%m-%d_%H%M}.csv"
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["offer_id", "price", "sku", "current_price", "delta_rub", "verdict"])
        for r in rows:
            w.writerow([r["offer_id"], r["new_price"], r["sku"],
                        r["current_price"], r["delta_rub"], r["verdict"]])
    print(f"CSV для согласования: {path} ({len(rows)} строк)")
    return str(path)


# ----------------------------------------------------------------------
# Загрузка цен
# ----------------------------------------------------------------------
def apply_prices(rows: list[dict]) -> dict:
    """Отправляет цены чанками. Возвращает статистику."""
    url = f"{BASE_URL}/v1/product/import/prices"
    stats = {"total": len(rows), "ok": 0, "errors": [], "chunks": 0}

    for i in range(0, len(rows), CHUNK_SIZE):
        chunk = rows[i:i + CHUNK_SIZE]
        payload = {
            "prices": [
                {
                    "offer_id": r["offer_id"],
                    "price": f"{r['new_price']:.2f}",
                    "old_price": "0",  # не трогаем old_price
                    "min_price": "0",  # не трогаем min_price
                }
                for r in chunk
            ]
        }
        resp = requests.post(url, json=payload, headers=HEADERS, timeout=60)
        stats["chunks"] += 1

        if resp.status_code == 429:
            print(f"429 на чанке {i // CHUNK_SIZE}, ждём 60 сек...")
            time.sleep(60)
            continue

        if resp.status_code != 200:
            print(f"Ошибка {resp.status_code} на чанке {i // CHUNK_SIZE}: {resp.text}")
            stats["errors"].append({"chunk": i // CHUNK_SIZE, "status": resp.status_code,
                                    "text": resp.text[:500]})
            continue

        data = resp.json()
        for item in data.get("result", []):
            if item.get("updated"):
                stats["ok"] += 1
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
# main
# ----------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="Загрузка новых цен в Ozon")
    parser.add_argument("--apply", action="store_true",
                        help="Применить цены (переопределяет REQUIRE_PRICE_APPROVAL)")
    args = parser.parse_args()

    apply = args.apply or not REQUIRE_PRICE_APPROVAL

    conn = get_conn()
    try:
        rows = load_recommendations_to_apply(conn)
        if not rows:
            print("Нет рекомендаций с verdict 'raise'/'lower' и новой ценой.")
            return

        print(f"Рекомендаций к применению: {len(rows)}")

        # Проверка лимита: не трогали ли цену за последний час
        recent = recently_updated_skus(conn, hours=1)
        if recent:
            before = len(rows)
            rows = [r for r in rows if r["sku"] not in recent]
            print(f"Пропущено из-за лимита (меняли <1 часа назад): {before - len(rows)}")

        if not rows:
            print("После фильтрации по лимиту применять нечего.")
            return

        # Показать план
        print("\n=== План изменений ===")
        for r in rows[:20]:
            print(f"  {r['offer_id']}: {r['current_price']} → {r['new_price']} "
                  f"({r['delta_rub']:+.2f} ₽, {r['verdict']})")
        if len(rows) > 20:
            print(f"  ... и ещё {len(rows) - 20}")

        review_path = write_review_csv(rows)

        if not apply:
            print(f"\nREQUIRE_PRICE_APPROVAL=true. Цены НЕ применены.")
            print(f"Проверьте CSV: {review_path}")
            print(f"Для применения запустите с --apply")
            return

        print(f"\nПрименяем {len(rows)} цен...")
        stats = apply_prices(rows)
        print(f"\nИтого: обновлено {stats['ok']} из {stats['total']}, "
              f"ошибок {len(stats['errors'])}")
        if stats["errors"]:
            for e in stats["errors"][:10]:
                print(f"  ошибка: {e}")

        # Записать успешные изменения в price_history
        if stats["ok"] > 0:
            with conn.cursor() as cur:
                for r in rows:
                    if r["offer_id"] in [e.get("offer_id") for e in stats["errors"]]:
                        continue  # пропускаем те, что с ошибкой
                    cur.execute("""
                        INSERT INTO price_history (sku, price, source)
                        VALUES (%s, %s, 'auto_update')
                    """, (r["sku"], r["new_price"]))
            conn.commit()
            print(f"price_history: записано {stats['ok']} изменений (source='auto_update')")
    finally:
        conn.close()


if __name__ == "__main__":
    main()