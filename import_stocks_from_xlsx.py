"""
Импорт остатков из Excel-выгрузки оборотной ведомости в stocks_history.
Читает все .xlsx из input/, разворачивает даты-колонки в строки (sku, day, quantity),
пишет только по SKU, которые есть в products_info.
"""

import re
from datetime import datetime, date
from pathlib import Path

import pandas as pd

from config import BASE_DIR
from db import get_conn

INPUT_DIR = BASE_DIR / "input"
INPUT_DIR.mkdir(exist_ok=True)


# ----------------------------------------------------------------------
# Парсинг дат из заголовков
# ----------------------------------------------------------------------
def parse_date_header(value) -> date | None:
    """
    Понимает '27.10.2026', '08.11.26', '2026-10-27', datetime/date из pandas.
    Возвращает date или None, если заголовок не дата.
    """
    if isinstance(value, (datetime, pd.Timestamp)):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip()
    if not s:
        return None
    # 27.10.2026 или 08.11.26
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{2,4})", s)
    if m:
        d, mo, y = m.groups()
        y = int(y)
        if y < 100:
            y += 2000
        try:
            return date(y, int(mo), int(d))
        except ValueError:
            return None
    # 2026-10-27
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None


# ----------------------------------------------------------------------
# Чтение одного файла
# ----------------------------------------------------------------------
def read_warehouse_file(path: Path) -> pd.DataFrame:
    """
    Возвращает DataFrame с колонками: sku, day, quantity.
    Ищет колонку SKU (регистронезависимо) и все колонки-даты.
    """
    df = pd.read_excel(path, dtype={"SKU": "Int64"})

    # Нормализуем имена колонок для поиска SKU
    cols_lower = {c: str(c).strip().lower() for c in df.columns}

    sku_col = None
    for c, lc in cols_lower.items():
        if lc in ("sku", "sku ", "артикул ozon", "ozon sku"):
            sku_col = c
            break
    if sku_col is None:
        # Fallback: ищем колонку, где все значения — числа, и их много
        for c in df.columns:
            if pd.api.types.is_numeric_dtype(df[c]) and df[c].notna().sum() > 10:
                sku_col = c
                break
    if sku_col is None:
        raise ValueError(f"{path.name}: не найдена колонка SKU")

    # Колонки-даты
    date_cols = {}
    for c in df.columns:
        d = parse_date_header(c)
        if d is not None:
            date_cols[c] = d
    if not date_cols:
        raise ValueError(f"{path.name}: не найдено ни одной колонки-даты")

    print(f"{path.name}: SKU-колонка = {sku_col!r}, "
          f"дат = {len(date_cols)} "
          f"({min(date_cols.values())}..{max(date_cols.values())})")

    # Melt
    melted = df[[sku_col] + list(date_cols.keys())].melt(
        id_vars=[sku_col], var_name="date_col", value_name="quantity"
    )
    melted["day"] = melted["date_col"].map(date_cols)
    melted = melted.rename(columns={sku_col: "sku"})

    # Очистка
    melted["sku"] = pd.to_numeric(melted["sku"], errors="coerce").astype("Int64")
    melted["quantity"] = pd.to_numeric(melted["quantity"], errors="coerce")
    melted = melted.dropna(subset=["sku", "day"])
    melted["quantity"] = melted["quantity"].fillna(0).astype(int)

    # Дубли (если в файле дважды один SKU) — оставляем первое значение
    melted = melted.sort_values(["sku", "day"]).drop_duplicates(
        subset=["sku", "day"], keep="first")

    return melted[["sku", "day", "quantity"]]


# ----------------------------------------------------------------------
# Запись в БД
# ----------------------------------------------------------------------
def load_known_skus(conn) -> set[int]:
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT sku FROM products_info WHERE sku IS NOT NULL")
        return {row[0] for row in cur.fetchall()}


def insert_rows(conn, rows: list[tuple]):
    """
    rows: [(sku, day, quantity), ...]
    ON CONFLICT (sku, recorded_date) DO NOTHING — правило "первое значение за день".
    """
    if not rows:
        print("Нет строк для вставки.")
        return 0
    inserted = 0
    with conn.cursor() as cur:
        for sku, day, qty in rows:
            cur.execute("""
                INSERT INTO stocks_history
                    (sku, quantity, warehouse_count, raw_stocks, recorded_date)
                VALUES (%s, %s, 0, NULL, %s)
                ON CONFLICT (sku, recorded_date) DO NOTHING
            """, (int(sku), int(qty), day))
            inserted += cur.rowcount
    conn.commit()
    return inserted


# ----------------------------------------------------------------------
# main
# ----------------------------------------------------------------------
def main():
    files = sorted(INPUT_DIR.glob("*.xlsx"))
    if not files:
        print(f"В {INPUT_DIR} нет .xlsx файлов.")
        return

    conn = get_conn()
    try:
        known_skus = load_known_skus(conn)
        print(f"SKU в products_info: {len(known_skus)}")

        for path in files:
            print(f"\n=== {path.name} ===")
            try:
                df = read_warehouse_file(path)
            except Exception as e:
                print(f"  ошибка чтения: {e}")
                continue

            total = len(df)
            unknown = df[~df["sku"].isin(known_skus)]
            df_known = df[df["sku"].isin(known_skus)].copy()
            print(f"  всего строк: {total}, "
                  f"известных SKU: {len(df_known)}, "
                  f"неизвестных (пропущено): {len(unknown)}")
            if not unknown.empty:
                sample = unknown["sku"].dropna().unique()[:10]
                print(f"  примеры неизвестных SKU: {list(sample)}")

            rows = list(df_known.itertuples(index=False, name=None))
            inserted = insert_rows(conn, rows)
            print(f"  вставлено новых: {inserted} "
                  f"(уже были за эти дни: {len(rows) - inserted})")
    finally:
        conn.close()


if __name__ == "__main__":
    main()