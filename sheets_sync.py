"""
Синхронизация БД → Google Sheets.
Лист 1: "Информация за день" (Вчера/Сегодня по периодам).
Лист 2: "Информация за период" (история по дням).
Лист 3: "Согласование" (рекомендации).
"""

from datetime import date, datetime, timedelta
from decimal import Decimal
import gspread
import pandas as pd

from config import GOOGLE_CREDENTIALS_FILE, SPREADSHEET_ID, STATUS_NAME_ON_SALE
from db import get_conn, get_engine

PERIODS = ["21–00", "00–06", "06–09", "09–12", "12–15", "15–18", "18–21"]
METRICS = ["Показы", "Заказы", "Конверсия"]
DAY_LABELS = ["Сегодня", "Вчера"]

PERIOD_START = date(2026, 11, 20)
PERIOD_END = date(2026, 12, 31)


def get_spreadsheet():
    client = gspread.service_account(filename=GOOGLE_CREDENTIALS_FILE)
    return client.open_by_key(SPREADSHEET_ID)

def _to_json_safe(v):
    """Приводит значение к типу, который gspread может сериализовать в JSON."""
    if v is None:
        return ""
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (int, float)):
        if pd.isna(v):
            return ""
        return v
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return str(v) if v != "" else ""

# ----------------------------------------------------------------------
# Данные из БД
# ----------------------------------------------------------------------
def load_products_on_sale(conn) -> pd.DataFrame:
    """Активные товары: sku, offer_id, name, stock, price."""
    sql = """
        SELECT p.sku, p.offer_id, p.name, p.price,
               COALESCE((SELECT sh.quantity FROM stocks_history sh
                WHERE sh.sku = p.sku
                ORDER BY sh.recorded_date DESC LIMIT 1), 0) AS stock
        FROM products_info p
        WHERE p.status_name = %s AND p.sku IS NOT NULL
        ORDER BY p.sku
    """
    with conn.cursor() as cur:
        cur.execute(sql, (STATUS_NAME_ON_SALE,))
        rows = cur.fetchall()
    return pd.DataFrame(rows, columns=["sku", "offer_id", "name", "price", "stock"])


def load_daily_metrics(engine, date_from: date, date_to: date) -> pd.DataFrame:
    """Дневные агрегаты из analytics_days."""
    sql = """
        SELECT sku, day, hits_view, ordered_units
        FROM analytics_days
        WHERE day BETWEEN %s AND %s
        ORDER BY sku, day
    """
    df = pd.read_sql(sql, engine, params=(date_from, date_to))
    for c in ["hits_view", "ordered_units"]:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def load_snapshots(engine, date_from: date, date_to: date) -> pd.DataFrame:
    """Снимки из analytics_snapshots (если таблица есть)."""
    try:
        sql = """
            SELECT sku, snapshot_at, day, hits_view, ordered_units
            FROM analytics_snapshots
            WHERE day BETWEEN %s AND %s
            ORDER BY sku, snapshot_at
        """
        return pd.read_sql(sql, engine, params=(date_from, date_to))
    except Exception:
        return pd.DataFrame()


def load_recommendations(conn) -> pd.DataFrame:
    """Последние рекомендации с verdict raise/lower."""
    sql = """
        SELECT DISTINCT ON (sku)
            sku, offer_id, name, current_price, delta_rub, new_price,
            verdict, g4_action, g5_action, verdict_reason
        FROM recommendations
        WHERE verdict IN ('raise', 'lower')
        ORDER BY sku, created_at DESC
    """
    with conn.cursor() as cur:
        cur.execute(sql)
        rows = cur.fetchall()
    return pd.DataFrame(rows, columns=[
        "sku", "offer_id", "name", "current_price", "delta_rub",
        "new_price", "verdict", "g4_action", "g5_action", "verdict_reason"])


# ----------------------------------------------------------------------
# Лист 1: "Информация за день"
# ----------------------------------------------------------------------
def _compute_period_metrics(snapshots: pd.DataFrame, day: date) -> dict:
    """
    Возвращает {period: {sku: {views, orders, conv}}} для указанного дня.
    Если снимков нет — возвращает пустой dict.
    """
    if snapshots.empty:
        return {}
    day_snaps = snapshots[snapshots["day"] == day].copy()
    if day_snaps.empty:
        return {}
    day_snaps["snapshot_at"] = pd.to_datetime(day_snaps["snapshot_at"])
    day_snaps = day_snaps.sort_values(["sku", "snapshot_at"])

    # Границы периодов (часы)
    bounds = [21, 0, 6, 9, 12, 15, 18, 21]
    result = {p: {} for p in PERIODS}

    for sku, g in day_snaps.groupby("sku"):
        g = g.sort_values("snapshot_at")
        # Для каждого периода берём разницу между ближайшими снимками
        for i, period in enumerate(PERIODS):
            start_h = bounds[i]
            end_h = bounds[i + 1] if i + 1 < len(bounds) else 24
            # Ищем снимок до начала и после конца периода
            # (упрощённо: берём последний снимок до конца периода и до начала)
            mask_end = g["snapshot_at"].dt.hour < end_h if end_h < 24 else pd.Series(True, index=g.index)
            mask_start = g["snapshot_at"].dt.hour < start_h if start_h > 0 else pd.Series(False, index=g.index)
            snaps_end = g[mask_end]
            snaps_start = g[mask_start]
            if snaps_end.empty:
                continue
            end_row = snaps_end.iloc[-1]
            start_views = snaps_start.iloc[-1]["hits_view"] if not snaps_start.empty else 0
            start_orders = snaps_start.iloc[-1]["ordered_units"] if not snaps_start.empty else 0
            views = end_row["hits_view"] - start_views
            orders = end_row["ordered_units"] - start_orders

            # Защита от NaN
            if pd.isna(views):
                views = 0
            if pd.isna(orders):
                orders = 0

            views = max(0, int(views))
            orders = max(0, int(orders))
            conv = orders / views if views > 0 else None
            result[period][sku] = {
                "views": views,
                "orders": orders,
                "conv": round(conv, 4) if conv is not None else None,
            }
    return result


def write_day_sheet(ws, products: pd.DataFrame,
                    today_metrics: dict, yesterday_metrics: dict):
    """
    Заполняет лист 1: базовые колонки + Вчера + Сегодня.
    today_metrics / yesterday_metrics: {period: {sku: {views, orders, conv}}}
    """
    # Заголовки (строки 1–3)
    row1 = ["Артикул", "Наименование", "Остаток", "Цена", ""]
    day_block = len(PERIODS) * len(METRICS)
    for _ in DAY_LABELS:
        row1.append("")  # заполнитель под объединение
        row1.extend([""] * (day_block - 1))
        row1.append("")
    if row1 and row1[-1] == "":
        row1.pop()

    row2 = ["", "", "", "", ""]
    for _ in DAY_LABELS:
        for p in PERIODS:
            row2.append(p)
            row2.extend([""] * (len(METRICS) - 1))
        row2.append("")
    if row2 and row2[-1] == "":
        row2.pop()

    row3 = ["", "", "", "", ""]
    for _ in DAY_LABELS:
        for _ in PERIODS:
            row3.extend(METRICS)
        row3.append("")
    if row3 and row3[-1] == "":
        row3.pop()

    # Данные
    data_rows = []
    for _, p in products.iterrows():
        sku = p["sku"]
        base = [p["offer_id"] or "", p["name"] or "",
                p["stock"] if pd.notna(p["stock"]) else "0",
                p["price"] if pd.notna(p["price"]) else ""]
        cells = base + [""]
        for day_metrics in [today_metrics, yesterday_metrics]::
            for period in PERIODS:
                m = day_metrics.get(period, {}).get(sku, {})
                cells.append(m.get("views", ""))
                cells.append(m.get("orders", ""))
                cells.append(m.get("conv", ""))
            cells.append("")
        if cells and cells[-1] == "":
            cells.pop()
        data_rows.append([_to_json_safe(c) for c in cells])

    # Записываем заголовки и данные одним вызовом (быстрее)
    ws.update(values=[row1, row2, row3] + data_rows, range_name="A1")
    print(f"Лист 1: записано {len(data_rows)} товаров")


# ----------------------------------------------------------------------
# Лист 2: "Информация за период"
# ----------------------------------------------------------------------
def write_period_sheet(ws, products: pd.DataFrame, daily: pd.DataFrame):
    if daily.empty:
        print("Лист 2: нет данных за период")
        return

    row1 = ["Артикул"]
    row2 = [""]
    d = PERIOD_START
    dates = []
    while d <= PERIOD_END:
        dates.append(d)
        row1.extend([d.strftime("%d.%m.%y"), ""])
        row2.extend(["Показы", "Заказы"])
        d += timedelta(days=1)

    pivot = daily.pivot_table(
        index="sku", columns="day",
        values=["hits_view", "ordered_units"], aggfunc="sum"
    )

    def _to_int_or_blank(v):
        if v is None or v == "" or pd.isna(v):
            return ""
        try:
            return int(v)
        except (ValueError, TypeError):
            return ""

    data_rows = []
    for _, p in products.iterrows():
        sku = p["sku"]
        cells = [p["offer_id"] or ""]
        for dt in dates:
            try:
                views = pivot.loc[sku, ("hits_view", dt)]
                orders = pivot.loc[sku, ("ordered_units", dt)]
            except (KeyError, IndexError):
                views, orders = "", ""
            cells.append(_to_int_or_blank(views))
            cells.append(_to_int_or_blank(orders))
        data_rows.append([_to_json_safe(c) for c in cells])

    ws.update(values=[row1, row2] + data_rows, range_name="A1")
    print(f"Лист 2: записано {len(data_rows)} товаров × {len(dates)} дней")


# ----------------------------------------------------------------------
# Лист 3: "Согласование"
# ----------------------------------------------------------------------
def write_approval_sheet(ws, recs: pd.DataFrame):
    """Заполняет лист 3: рекомендации для согласования."""
    headers = ["Артикул", "Наименование", "Цена сейчас", "Изменение",
               "Новая цена", "Согласовано", "Загружено"]
    data_rows = []
    for _, r in recs.iterrows():
        data_rows.append([_to_json_safe(c) for c in [
            r["offer_id"] or "",
            r["name"] or "",
            r["current_price"] if pd.notna(r["current_price"]) else "",
            r["delta_rub"] if pd.notna(r["delta_rub"]) else "",
            r["new_price"] if pd.notna(r["new_price"]) else "",
            "",   # Согласовано — пусто, заполняется вручную
            "",   # Загружено — пусто, заполняется step5
        ]])
    ws.update(values=[headers] + data_rows, range_name="A1")
    print(f"Лист 3: записано {len(data_rows)} рекомендаций")

def load_allowed_offer_ids() -> set[str]:
    """Читает артикулы с листа 'Информация о товаре'."""
    client = gspread.service_account(filename=GOOGLE_CREDENTIALS_FILE)
    spreadsheet = client.open_by_key(SPREADSHEET_ID)
    ws = spreadsheet.worksheet("Информация о товаре")
    records = ws.get_all_records()
    df = pd.DataFrame(records)
    df.columns = [c.strip().lower() for c in df.columns]
    if "артикул" not in df.columns:
        raise ValueError(f"На листе 'Информация о товаре' нет колонки 'артикул'. "
                         f"Есть: {list(df.columns)}")
    return {str(v).strip() for v in df["артикул"] if str(v).strip()}

# ----------------------------------------------------------------------
# main
# ----------------------------------------------------------------------
def main():
    spreadsheet = get_spreadsheet()
    ws1 = spreadsheet.worksheet("Информация за день")
    ws2 = spreadsheet.worksheet("Информация за период")
    ws3 = spreadsheet.worksheet("Согласование")

    conn = get_conn()
    engine = get_engine()
    try:
        products = load_products_on_sale(conn)
        print(f"Активных товаров: {len(products)}")
        allowed = load_allowed_offer_ids()
        print(f"Артикулов на листе 'Информация о товаре': {len(allowed)}")
        products = products[products["offer_id"].isin(allowed)].reset_index(drop=True)
        print(f"Товаров после фильтрации: {len(products)}")

        # Лист 2: история за весь период
        daily = load_daily_metrics(engine, PERIOD_START, PERIOD_END)
        write_period_sheet(ws2, products, daily)

        # Лист 1: сегодня и вчера
        today = date.today()
        yesterday = today - timedelta(days=1)
        snapshots = load_snapshots(engine, yesterday - timedelta(days=1), today)
        if not snapshots.empty:
            today_metrics = _compute_period_metrics(snapshots, today)
            yesterday_metrics = _compute_period_metrics(snapshots, yesterday)
        else:
            # Fallback: дневные агрегаты в первый блок, остальные пустые
            today_metrics = {}
            yesterday_metrics = {}
            print("Лист 1: снимков нет — блоки периодов пустые")
        write_day_sheet(ws1, products, today_metrics, yesterday_metrics)

        # Лист 3: рекомендации
        recs = load_recommendations(conn)
        recs = recs[recs["offer_id"].isin(allowed)].reset_index(drop=True)
        write_approval_sheet(ws3, recs)
    finally:
        conn.close()
        engine.dispose()

    print("\nГотово.")


if __name__ == "__main__":
    main()