import time
from datetime import datetime, timedelta, date

import requests
import psycopg2.extras

from config import (
    BASE_URL, HEADERS,
    ANALYTICS_MODE, ANALYTICS_PERIOD_FROM, ANALYTICS_PERIOD_TO,
)
from db import get_conn

PAGE_LIMIT = 1000
SLEEP_BETWEEN_REQUESTS = 60

FILTER_METRIC = "hits_view"
FILTER_OPERATION = "GT"
FILTER_VALUE = "0"

METRICS_GROUP_1 = [
    "revenue", "ordered_units",
    "hits_view", "hits_tocart", "session_view", "conv_tocart",
    "hits_view_search", "hits_view_pdp",
    "hits_tocart_search", "hits_tocart_pdp",
]
METRICS_GROUP_2 = [
    "returns", "cancellations", "delivered_units", "position_category",
    FILTER_METRIC,
]



def resolve_period(conn) -> tuple[date, date]:
    """
    Возвращает (date_from, date_to) в зависимости от ANALYTICS_MODE.

    incremental: от (максимальный закрытый день + 1) до сегодня.
                 Если в БД ничего нет — от сегодня минус 10 дней.
    fixed:       ровно ANALYTICS_PERIOD_FROM..ANALYTICS_PERIOD_TO.
    """
    today = datetime.now().date()
    yesterday = today - timedelta(days=1)

    if ANALYTICS_MODE == "fixed":
        d_from = date.fromisoformat(ANALYTICS_PERIOD_FROM)
        d_to = date.fromisoformat(ANALYTICS_PERIOD_TO)
        if d_from > d_to:
            raise ValueError(f"ANALYTICS_PERIOD_FROM ({d_from}) > ANALYTICS_PERIOD_TO ({d_to})")
        print(f"Режим fixed: {d_from}..{d_to}")
        return d_from, d_to

    # incremental
    with conn.cursor() as cur:
        cur.execute("SELECT MAX(day) FROM analytics_days")
        max_day = cur.fetchone()[0]

    if max_day is None:
        d_from = yesterday - timedelta(days=3)
        print(f"Режим incremental: в analytics_days пусто, берём {d_from}..{today}")
    else:
        d_from = max_day + timedelta(days=1)
        print(f"Режим incremental: последняя дата в БД {max_day}, берём {d_from}..{today}")

    if d_from > today:
        print("Новых дней нет — данные уже актуальны.")
        return today, today  # пустой диапазон, ниже это отловится

    return d_from, today


def get_closed_days(conn, date_from: date, date_to: date) -> set[date]:
    """Дни, закрытые либо данными в analytics_days, либо успешной записью в журнале."""
    closed = set()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT day FROM analytics_days WHERE day BETWEEN %s AND %s",
            (date_from, date_to),
        )
        closed.update(row[0] for row in cur.fetchall())

        cur.execute(
            """
            SELECT date_from, date_to FROM analytics_load_log
            WHERE status IN ('ok', 'empty')
              AND date_from <= %s AND date_to >= %s
            """,
            (date_to, date_from),
        )
        for d_from, d_to in cur.fetchall():
            d = max(d_from, date_from)
            while d <= min(d_to, date_to):
                closed.add(d)
                d += timedelta(days=1)
    return closed


def get_missing_days(conn, date_from: date, date_to: date) -> list[date]:
    closed = get_closed_days(conn, date_from, date_to)
    all_days, d = [], date_from
    while d <= date_to:
        all_days.append(d)
        d += timedelta(days=1)
    missing = [d for d in all_days if d not in closed]
    print(f"Диапазон {date_from}..{date_to}: закрыто {len(closed)}, не хватает {len(missing)}")
    return missing


def fetch_pages(metrics, date_from_s, date_to_s):
    url = f"{BASE_URL}/v1/analytics/data"
    all_items, offset = [], 0
    while True:
        payload = {
            "date_from": date_from_s,
            "date_to": date_to_s,
            "dimension": ["sku", "day"],
            #"filters": [{"key": FILTER_METRIC, "operation": FILTER_OPERATION, "value": FILTER_VALUE}],
            "filters": [],
            "metrics": metrics,
            "limit": PAGE_LIMIT,
            "offset": offset,
            "sort": [{"key": FILTER_METRIC, "order": "ASC"}],
        }
        resp = requests.post(url, json=payload, headers=HEADERS, timeout=60)
        if resp.status_code == 429:
            print(f"429 на offset={offset}, ждём 60 сек...")
            time.sleep(60)
            continue
        resp.raise_for_status()
        items = resp.json().get("result", {}).get("data", [])
        if not items:
            break
        all_items.extend(items)
        print(f"  offset={offset}: +{len(items)}, всего {len(all_items)}")
        if len(items) < PAGE_LIMIT:
            break
        offset += PAGE_LIMIT
        time.sleep(SLEEP_BETWEEN_REQUESTS)
    return all_items


def flatten(items, metrics):
    rows = []
    for it in items:
        dims, mets = it.get("dimensions", []), it.get("metrics", [])
        row = {
            "sku": dims[0]["id"] if len(dims) > 0 else None,
            "day": dims[1]["id"] if len(dims) > 1 else None,
        }
        for name, val in zip(metrics, mets):
            row[name] = val
        rows.append(row)
    return rows


def insert_analytics(conn, rows):
    data = [(
        r["sku"], r["day"], r.get("revenue"), r.get("ordered_units"),
        r.get("hits_view"), r.get("hits_tocart"), r.get("session_view"),
        r.get("conv_tocart"), r.get("hits_view_search"), r.get("hits_view_pdp"),
        r.get("hits_tocart_search"), r.get("hits_tocart_pdp"), r.get("returns"),
        r.get("cancellations"), r.get("delivered_units"), r.get("position_category"),
    ) for r in rows]
    with conn.cursor() as cur:
        psycopg2.extras.execute_values(
            cur,
            """
            INSERT INTO analytics_days (
                sku, day, revenue, ordered_units, hits_view, hits_tocart,
                session_view, conv_tocart, hits_view_search, hits_view_pdp,
                hits_tocart_search, hits_tocart_pdp, returns, cancellations,
                delivered_units, position_category
            ) VALUES %s
            ON CONFLICT (sku, day) DO NOTHING
            """,
            data, page_size=500,
        )
    conn.commit()
    print(f"Вставлено строк: {len(data)}")


def log_load(conn, date_from, date_to, rows, status, error_text=None):
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO analytics_load_log (date_from, date_to, rows_loaded, status, error_text) "
            "VALUES (%s, %s, %s, %s, %s)",
            (date_from, date_to, rows, status, error_text),
        )
    conn.commit()

def save_snapshot(conn, rows: list[dict]):
    """
    Сохраняет снимок дневных агрегатов за сегодня.
    rows: список словарей из merged (sku, day, hits_view, ordered_units, revenue, ...).
    """
    today = datetime.now().date().isoformat()
    snapshot_at = datetime.now()  # с микросекундами
    data = []
    for r in rows:
        if str(r.get("day")) != today:
            continue
        data.append((
            snapshot_at,
            r["sku"],
            r["day"],
            r.get("hits_view"),
            r.get("ordered_units"),
            r.get("revenue"),
        ))
    if not data:
        print("Снимок: нет строк за сегодня")
        return
    with conn.cursor() as cur:
        psycopg2.extras.execute_values(
            cur,
            """
            INSERT INTO analytics_snapshots
                (snapshot_at, sku, day, hits_view, ordered_units, revenue)
            VALUES %s
            """,
            data,
            page_size=500,
        )
    conn.commit()
    print(f"Снимок: записано {len(data)} строк (snapshot_at={snapshot_at:%Y-%m-%d %H:%M:%S})")

def run():
    conn = get_conn()
    try:
        date_from, date_to = resolve_period(conn)
        if date_from > date_to:
            print("Период пуст, выходим.")
            return

        missing = get_missing_days(conn, date_from, date_to)
        if not missing:
            print("Все дни периода уже закрыты, выходим.")
            return

        query_from = missing[0].isoformat()
        query_to = missing[-1].isoformat()
        print(f"Запрашиваем у Ozon: {query_from}..{query_to}")

        try:
            print("=== Группа 1 ===")
            items1 = fetch_pages(METRICS_GROUP_1, query_from, query_to)
            rows1 = flatten(items1, METRICS_GROUP_1)
            time.sleep(SLEEP_BETWEEN_REQUESTS)

            print("=== Группа 2 ===")
            items2 = fetch_pages(METRICS_GROUP_2, query_from, query_to)
            rows2 = flatten(items2, METRICS_GROUP_2)
        except Exception as e:
            log_load(conn, query_from, query_to, 0, "error", str(e))
            raise

        by_key = {}
        for r in rows1:
            by_key[(r["sku"], r["day"])] = r
        for r in rows2:
            key = (r["sku"], r["day"])
            if key in by_key:
                by_key[key].update(r)
            else:
                by_key[key] = r
        merged = list(by_key.values())

        missing_str = {d.isoformat() for d in missing}
        merged = [r for r in merged if r["day"] in missing_str]
        print(f"К вставке после фильтра по пропущенным дням: {len(merged)}")

        insert_analytics(conn, merged)
        save_snapshot(conn, merged) 
        status = "ok" if merged else "empty"
        log_load(conn, query_from, query_to, len(merged), status)
    finally:
        conn.close()


if __name__ == "__main__":
    run()