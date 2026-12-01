import argparse
import time
from datetime import datetime, timedelta

import step1_products_list
import step1_products_info
import step1_5_filter_on_sale
import step2_analytics
from config import OUTPUT_DIR, GOOGLE_CREDENTIALS_FILE, SPREADSHEET_ID
from db import get_conn


# ----------------------------------------------------------------------
# Проверки
# ----------------------------------------------------------------------
def load_interval_hours() -> int:
    """Читает частоту обновления (часы) из листа 'Настройки', блок 1."""
    try:
        import gspread
        import pandas as pd
        client = gspread.service_account(filename=GOOGLE_CREDENTIALS_FILE)
        spreadsheet = client.open_by_key(SPREADSHEET_ID)
        ws = spreadsheet.worksheet("Настройки")
        all_values = ws.get_all_values()
        # Блок 1: до первой пустой строки
        i = 1
        while i < len(all_values) and all_values[i][0].strip():
            key = all_values[i][0].strip().lower()
            val = all_values[i][1].strip() if len(all_values[i]) > 1 else ""
            if "частот" in key:
                return int(float(val)) if val else 3
            i += 1
    except Exception as e:
        print(f"Не удалось прочитать частоту из настроек: {e}")
    return 3  # дефолт


def should_run_snapshot(conn, interval_hours: int) -> bool:
    """Прошло ли interval_hours с последнего снимка в analytics_snapshots."""
    with conn.cursor() as cur:
        cur.execute("SELECT MAX(snapshot_at) FROM analytics_snapshots")
        last = cur.fetchone()[0]
    if last is None:
        print("Снимков ещё нет — делаем первый")
        return True
    elapsed = (datetime.now(last.tzinfo) - last).total_seconds() / 3600
    print(f"С последнего снимка прошло {elapsed:.1f} ч (интервал: {interval_hours} ч)")
    return elapsed >= interval_hours


# ----------------------------------------------------------------------
# Шаги
# ----------------------------------------------------------------------
def run_products_list():
    print("\n=== Шаг 1.1: список товаров ===")
    products = step1_products_list.fetch_all_products()
    import pandas as pd
    df = pd.DataFrame([{
        "product_id": p.get("product_id"),
        "offer_id": p.get("offer_id"),
        "sku": p.get("sku"),
        "archived": p.get("archived"),
        "is_visible": p.get("is_visible"),
    } for p in products])
    out = OUTPUT_DIR / "ozon_products.csv"
    df.to_csv(out, index=False, encoding="utf-8-sig")
    print(f"Сохранено {len(df)} записей в {out}")


def run_products_info():
    print("\n=== Шаг 1.2: информация о товарах ===")
    import json
    import pandas as pd

    products_df = pd.read_csv(OUTPUT_DIR / "ozon_products.csv")
    product_ids = products_df["product_id"].astype(str).tolist()
    items = step1_products_info.fetch_products_info(product_ids)
    with open(OUTPUT_DIR / "products_info_raw.json", "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)

    current_ids = {it["id"] for it in items if it.get("id")}
    conn = get_conn()
    try:
        step1_products_info.upsert_products(conn, items)
        step1_products_info.delete_missing(conn, current_ids)
        step1_products_info.log_prices(conn, items, source="products_info")
    finally:
        conn.close()


def run_filter_on_sale():
    print("\n=== Шаг 1.5: фильтр товаров в продаже ===")
    import json
    from collections import Counter
    with open(OUTPUT_DIR / "products_info_raw.json", encoding="utf-8") as f:
        items = json.load(f)
    on_sale = [it for it in items if step1_5_filter_on_sale.is_on_sale(it)]
    dist = Counter((it.get("statuses") or {}).get("status_name") for it in items)
    for name, cnt in dist.most_common():
        print(f"  {name!r}: {cnt}")
    with open(OUTPUT_DIR / "products_on_sale.json", "w", encoding="utf-8") as f:
        json.dump(on_sale, f, ensure_ascii=False, indent=2)
    skus = [it["sku"] for it in on_sale if it.get("sku") is not None]
    with open(OUTPUT_DIR / "skus_on_sale.json", "w", encoding="utf-8") as f:
        json.dump(skus, f, ensure_ascii=False, indent=2)
    print(f"Активных SKU: {len(skus)}")


def run_enrich_products():
    print("\n=== Шаг 1.7: обогащение (размер, количество, категории) ===")
    import step1_7_enrich_products
    step1_7_enrich_products.main()


def run_stocks_history():
    print("\n=== Шаг 1.6: история остатков ===")
    import step1_6_stocks_history
    step1_6_stocks_history.main()


def run_analytics(full: bool):
    print(f"\n=== Шаг 2: аналитика ({'полная перезагрузка' if full else 'инкрементально'}) ===")
    if not full:
        step2_analytics.run()
        return

    date_to = datetime.now().date()
    date_from = date_to - timedelta(days=step2_analytics.DAYS_BACK)
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM analytics_load_log WHERE date_from >= %s OR date_to <= %s",
                (date_from, date_to),
            )
        conn.commit()
        print(f"Журнал за {date_from}..{date_to} очищен")
    finally:
        conn.close()

    original = step2_analytics.get_missing_days
    step2_analytics.get_missing_days = lambda conn, f, t: [
        f + timedelta(days=i) for i in range((t - f).days + 1)
    ]
    try:
        step2_analytics.run()
    finally:
        step2_analytics.get_missing_days = original


def run_kickoff():
    print("\n=== Шаг 3: КикАп ===")
    import step3_kickoff
    step3_kickoff.main()

def run_sheets_sync():
    print("\n=== Шаг 4: синхронизация Google Sheets ===")
    import sheets_sync
    sheets_sync.main()

# ----------------------------------------------------------------------
# main
# ----------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="Ozon analytics pipeline")
    parser.add_argument("--full", action="store_true",
                        help="перезапросить аналитику за весь период")
    parser.add_argument("--skip-analytics", action="store_true",
                        help="не запускать шаг 2 и КикАп")
    parser.add_argument("--force-snapshot", action="store_true",
                        help="игнорировать проверку частоты, делать снимок всегда")
    args = parser.parse_args()

    start = time.time()

    # Шаги, которые выполняются всегда
    run_products_list()
    run_products_info()
    run_filter_on_sale()
    #run_enrich_products()
    run_stocks_history()

    # Аналитика и КикАп — только если прошло достаточно времени
    if not args.skip_analytics:
        interval = load_interval_hours()
        conn = get_conn()
        try:
            need_snapshot = args.force_snapshot or should_run_snapshot(conn, interval)
        finally:
            conn.close()

        if need_snapshot:
            run_analytics(full=args.full)
            run_kickoff()
            run_sheets_sync()
        else:
            print(f"\nПропускаем аналитику и КикАп: прошло меньше {interval} ч")

    print(f"\nГотово за {time.time() - start:.1f} сек")


if __name__ == "__main__":
    main()