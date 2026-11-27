"""
Расчёт минимальной цены (точка безубыточности) и маржинальности
для товаров на основе данных из Google Sheets (лист "Информация о товаре").

Логика:
- Читает артикул, цену закупа, габариты с листа "Информация о товаре".
- Для каждого товара линейным поиском от цены закупа до 1000 руб
  находит минимальную цену, при которой маржа >= 0.
- Считает маржинальность при заданной цене (для step3).
- Обновляет products_info.break_even_price.
"""

import math
from datetime import datetime

import gspread
import pandas as pd
import psycopg2.extras

from config import (
    GOOGLE_CREDENTIALS_FILE,
    SPREADSHEET_ID,
    OUTPUT_DIR,
)
from db import get_conn

# ----------------------------------------------------------------------
# Константы (из строки 49 Excel; заполните точными значениями)
# ----------------------------------------------------------------------
CONST = {
    "K49_logistics_per_l": 6.0,      # наша логистика, ₽/л
    "L49_label": 0.10,                # этикетка, ₽
    "M49_pack": 3.00,                 # упак.мат, ₽
    "N49_assembly": 8.00,             # сборка, ₽
    "P49_crossdock_per_l": 10.0,      # ОЗОН КроссДок, ₽/л
    "Q49_acceptance": 0.0,            # ОЗОН Приемка, ₽
    "T48_max_lastmile": 25.0,         # макс. Посл.миля, ₽
    "T49_lastmile_pct": 0.013,        # ОЗОН Посл.миля, % от цены
    "U49_acquiring_pct": 0.017,       # ОЗОН Эквайринг, %
    "V48_tax_pct": 0.02,              # налог, %
    "V49_vat_pct": 0.22,              # НДС, %
    "W49_ads_pct": 0.01,              # реклама (ДРР), %
    "X49_reserve_pct": 0.05,          # резерв невыкупов, %
    "AC49_stoploss_pct": 0.05,        # надбавка Stop-Loss, %
    "AD49_target_pct": 0.05,          # надбавка целевой, %
    "AG49_coinvest_pct": 24.0,        # свой соинвест, %
    "fixed_markup": 0.005,            # фиксированная надбавка в AC
}

# Справочник комиссий: {тип_товара: (до_100, 100_300, 300_1500)}
COMMISSIONS = {
    "БАЗОВАЯ": (0.17, 0.23, 0.52),
    "Медицинские расходники": (0.17, 0.23, 0.51),
    "Контейнер для анализов": (0.17, 0.23, 0.51),
    "Конверт для денег": (0.17, 0.23, 0.51),
    "Салфетки бумажные": (0.17, 0.23, 0.51),
    "Пакет подарочный": (0.17, 0.23, 0.51),
    "Открытка": (0.17, 0.23, 0.51),
    "Шприц": (0.17, 0.23, 0.51),
    "пусто": (0.17, 0.23, 0.52),
    "Хлопушка на праздник": (0.17, 0.23, 0.52),
}

# Справочник логистики: [(от_л, до_л, до_300, 300_plus), ...]
LOGISTICS = [
    (0, 0.2, 21.81, 99.1),
    (0.201, 0.4, 23.9, 118.39),
    (0.401, 0.6, 25.26, 132.68),
    (0.601, 0.8, 26.55, 132.68),
    (0.801, 1.0, 28.87, 133.03),
    (1.001, 1.25, 31.45, 138.84),
    (1.251, 1.5, 34.42, 153.0),
    (1.501, 1.75, 36.97, 153.0),
    (1.751, 2.0, 39.65, 153.0),
    (2.001, 3.0, 46.26, 153.0),
    (3.001, 4.0, 55.29, 164.29),
    (4.001, 5.0, 65.48, 193.03),
    (5.001, 6.0, 77.03, 193.03),
    (6.001, 7.0, 106.71, 203.1),
    (7.001, 8.0, 119.29, 203.71),
    (8.001, 9.0, 132.61, 205.42),
    (9.001, 10.0, 138.23, 205.42),
    (10.001, 11.0, 154.45, 206.97),
]


# ----------------------------------------------------------------------
# Чтение данных с листа "Информация о товаре"
# ----------------------------------------------------------------------
def load_products_from_sheet() -> pd.DataFrame:
    """
    Читает лист "Информация о товаре".
    Ожидаемые колонки: артикул, цена закупа, высота, ширина, длина.
    """
    client = gspread.service_account(filename=GOOGLE_CREDENTIALS_FILE)
    spreadsheet = client.open_by_key(SPREADSHEET_ID)
    ws = spreadsheet.worksheet("Информация о товаре")
    records = ws.get_all_records()
    df = pd.DataFrame(records)
    # Нормализуем имена колонок (регистр, пробелы)
    df.columns = [c.strip().lower() for c in df.columns]
    # Ожидаемые имена: "артикул", "цена закупа", "высота", "ширина", "длина"
    for col in ["артикул", "цена закупа", "высота", "ширина", "длина"]:
        if col not in df.columns:
            raise ValueError(f"На листе 'Информация о товаре' нет колонки '{col}'. "
                             f"Есть: {list(df.columns)}")
    for col in ["цена закупа", "высота", "ширина", "длина"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


# ----------------------------------------------------------------------
# Справочные функции
# ----------------------------------------------------------------------
def get_commission(product_type: str, price: float) -> float:
    """Комиссия Ozon по типу товара и цене."""
    if product_type in COMMISSIONS:
        c100, c300, c1500 = COMMISSIONS[product_type]
    else:
        c100, c300, c1500 = COMMISSIONS["пусто"]
    if price <= 100:
        return c100
    if price <= 300:
        return c300
    return c1500


def get_logistics(volume_l: float, price: float) -> float:
    """Логистика Ozon по объёму и цене."""
    for lo, hi, do300, plus300 in LOGISTICS:
        if lo <= volume_l <= hi:
            return plus300 if price > 299 else do300
    # Если объём больше последнего диапазона — берём последний
    lo, hi, do300, plus300 = LOGISTICS[-1]
    return plus300 if price > 299 else do300


# ----------------------------------------------------------------------
# Расчёт маржинальности при заданной цене
# ----------------------------------------------------------------------
def compute_margin_at_price(product: dict, price: float) -> float:
    """
    Маржинальность (доля, 0.1 = 10%) при заданной цене.
    Воспроизводит колонку AB Excel.
    """
    purchase = product["цена закупа"]
    width = product["ширина"]
    height = product["высота"]
    depth = product["длина"]
    product_type = product.get("тип товара", "пусто")

    # Объём расчётный (л) = ширина * высота * длина / 1000
    volume_calc = (width * height * depth) / 1000 if all(
        pd.notna(x) for x in [width, height, depth]) else 0
    volume_ozon = max(0.15, volume_calc)

    # Наша логистика, этикетка, упак, сборка
    K = CONST["K49_logistics_per_l"] * volume_ozon
    L = CONST["L49_label"]
    M = CONST["M49_pack"]
    N = CONST["N49_assembly"]
    O = purchase + K + L + M + N  # себес на складе

    # Ozon
    P = volume_ozon * CONST["P49_crossdock_per_l"]
    Q = CONST["Q49_acceptance"] + (0 if volume_ozon <= 1
                                   else math.ceil(volume_ozon - 1) * 1)
    R = price * get_commission(product_type, price)
    S = get_logistics(volume_ozon, price)
    T = min(price * CONST["T49_lastmile_pct"], CONST["T48_max_lastmile"])
    U = price * CONST["U49_acquiring_pct"]

    # Налоги (V) — как в Excel
    base_for_tax = P + Q + R + S + T + U
    V1 = max(0, (price - purchase) * (CONST["V49_vat_pct"] / (1 + CONST["V49_vat_pct"]))
             - base_for_tax * (20 / 120))
    V2 = max(0, (price - purchase) / (1 + CONST["V49_vat_pct"])
             - base_for_tax * (100 / 120) - K - L - M - N) * CONST["V48_tax_pct"]
    V = V1 + V2

    # Реклама, резерв невыкупов
    W = price * CONST["W49_ads_pct"]
    X = ((S * 2) + T + (15 * 0.54)) * CONST["X49_reserve_pct"]

    # Гр. прибыль и маржа
    gross_profit = price - O - P - Q - R - S - T - U - V - W - X
    margin = gross_profit / price if price > 0 else 0
    return margin


# ----------------------------------------------------------------------
# Поиск минимальной цены (точка безубыточности)
# ----------------------------------------------------------------------
def compute_break_even_price(product: dict,
                             min_price: float = 1.0,
                             max_price: float = 1000.0) -> float:
    """
    Минимальная цена >= цены закупа, при которой маржа >= 0.
    Линейный поиск с шагом 1 руб.
    """
    start = max(int(math.floor(product["цена закупа"])), int(min_price))
    for price in range(start, int(max_price) + 1):
        if compute_margin_at_price(product, price) >= 0:
            return float(price)
    return float(max_price)


def find_price_for_margin(product: dict, target_margin: float,
                          min_price: float = 1.0,
                          max_price: float = 1000.0) -> float:
    """
    Минимальная цена >= min_price, при которой маржа >= target_margin.
    Для правила «446 при 299».
    """
    start = max(int(math.floor(min_price)), 1)
    for price in range(start, int(max_price) + 1):
        if compute_margin_at_price(product, price) >= target_margin:
            return float(price)
    return float(max_price)


# ----------------------------------------------------------------------
# Обновление products_info
# ----------------------------------------------------------------------
def update_break_even(conn, rows: list[tuple]):
    """rows: [(offer_id, break_even_price), ...]"""
    if not rows:
        print("Нет строк для обновления.")
        return
    with conn.cursor() as cur:
        for offer_id, be_price in rows:
            cur.execute("""
                UPDATE products_info
                SET break_even_price = %s
                WHERE offer_id = %s
            """, (be_price, offer_id))
    conn.commit()
    print(f"products_info: обновлено break_even_price для {len(rows)} товаров")


# ----------------------------------------------------------------------
# main
# ----------------------------------------------------------------------
def main():
    print("=== Чтение листа 'Информация о товаре' ===")
    df = load_products_from_sheet()
    print(f"Товаров на листе: {len(df)}")

    # Приводим к списку словарей
    products = []
    for _, r in df.iterrows():
        products.append({
            "артикул": str(r["артикул"]).strip(),
            "цена закупа": float(r["цена закупа"]),
            "высота": float(r["высота"]),
            "ширина": float(r["ширина"]),
            "длина": float(r["длина"]),
            "тип товара": "пусто",  # тип товара нужно будет добавить на лист
        })

    print("\n=== Расчёт минимальной цены (линейный поиск) ===")
    results = []
    for p in products:
        be_price = compute_break_even_price(p, min_price=p["цена закупа"], max_price=1000)
        margin_at_be = compute_margin_at_price(p, be_price)
        results.append({
            "артикул": p["артикул"],
            "цена закупа": p["цена закупа"],
            "break_even_price": be_price,
            "margin_at_be": round(margin_at_be, 4),
        })
    res_df = pd.DataFrame(results)
    print(res_df.head(20).to_string(index=False))

    # Сохраняем в CSV для проверки
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    csv_path = OUTPUT_DIR / f"break_even_{stamp}.csv"
    res_df.to_csv(csv_path, index=False, encoding="utf-8-sig")
    print(f"\nCSV: {csv_path}")

    # Обновляем products_info
    conn = get_conn()
    try:
        rows = [(r["артикул"], r["break_even_price"]) for r in results]
        update_break_even(conn, rows)
    finally:
        conn.close()


if __name__ == "__main__":
    main()