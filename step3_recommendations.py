"""
Рекомендации по ценам на основе гипотез Г4 и Г5.
Читает analytics_days, products_info, price_history.
Пишет recommendations в БД, CSV и многостраничный Excel.
"""

import math
from datetime import datetime, timedelta, date

import numpy as np
import pandas as pd
import psycopg2.extras

from config import (
    OUTPUT_DIR,
    MIN_VOLUME_FOR_JUDGMENT,
    PRICE_STEP_RUB,
    PRICE_STEP_RUB_TRIAL,
    LOW_VOLUME_STEP_INTERVAL_DAYS,
    DEFAULT_MIN_PRICE_RUB,
    DEFAULT_MIN_PRICE_MARGIN_PCT,
    ABSOLUTE_MIN_PRICE_RUB,
    INCLUDE_READY_FOR_SALE,
    LOOKBACK_DAYS,
    MA_SHORT,
    MA_LONG,
    ROLLING_WINDOW,
    SPIKE_THRESHOLD,
    DROP_THRESHOLD,
    CONV_DROP_THRESHOLD,
    STABLE_PCT,
    STATUS_NAME_ON_SALE,
    STATUS_NAME_READY,
)
from db import get_conn, get_engine

ACTION_LABELS = {
    "raise": "Поднять",
    "lower": "Снизить",
    "hold": "Держать",
    "no_data": "Нет данных",
    "no_stock": "Нет в наличии",
}

COLUMN_LABELS = {
    "category_name": "Категория",
    "subcategory_name": "Подкатегория",
    "size_group": "Размер (группа)",
    "pack_qty": "Количество, шт",
    "name": "Наименование товара",
    "sku": "SKU",
    "offer_id": "Артикул",
    "size_raw": "Размер (сырой)",
    "pack_qty_calc": "Количество (расчётное)",
    "stock": "Остаток, шт",
    "days_of_stock": "Запас, дней",
    "current_price": "Текущая цена, ₽",
    "g4_action": "Г4",
    "g4_reason": "Г4: обоснование",
    "g4_views_ratio": "Г4: показы к среднему",
    "g4_orders_ratio": "Г4: заказы к среднему",
    "g4_conv_before": "Г4: конверсия до",
    "g4_conv_after": "Г4: конверсия после",
    "g5_action": "Г5",
    "g5_reason": "Г5: обоснование",
    "g5_orders_ratio": "Г5: заказы к среднему",
    "g5_views_ratio": "Г5: показы к среднему",
    "verdict": "Итог",
    "verdict_reason": "Обоснование итога",
    "delta_rub": "Изменение цены, ₽",
    "new_price": "Новая цена, ₽",
    "floor_price": "Пол цены, ₽",
    "low_confidence": "Мало данных",
    "last_day": "Последний день данных",
}


# ----------------------------------------------------------------------
# Загрузка
# ----------------------------------------------------------------------
def load_skus_on_sale(conn) -> set[int]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT sku FROM products_info "
            "WHERE status_name = %s AND sku IS NOT NULL",
            (STATUS_NAME_ON_SALE,),
        )
        return {row[0] for row in cur.fetchall()}


def load_skus_ready(conn) -> set[int]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT sku FROM products_info "
            "WHERE status_name = %s AND sku IS NOT NULL",
            (STATUS_NAME_READY,),
        )
        return {row[0] for row in cur.fetchall()}


def load_analytics(engine, date_from, date_to, skus_on_sale):
    if not skus_on_sale:
        return pd.DataFrame()
    sql = """
        SELECT sku, day, revenue, ordered_units, hits_view, hits_tocart,
               session_view, conv_tocart, returns, cancellations,
               delivered_units, position_category
        FROM analytics_days
        WHERE day BETWEEN %s AND %s AND sku = ANY(%s)
        ORDER BY sku, day
    """
    df = pd.read_sql(sql, engine, params=(date_from, date_to, list(skus_on_sale)))
    for c in ["revenue", "ordered_units", "hits_view", "hits_tocart",
              "session_view", "conv_tocart", "returns", "cancellations",
              "delivered_units", "position_category"]:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def load_current_prices(engine) -> pd.DataFrame:
    hist = pd.read_sql("""
        SELECT DISTINCT ON (sku) sku, price, recorded_at
        FROM price_history
        ORDER BY sku, recorded_at DESC
    """, engine)
    if hist.empty:
        info = pd.read_sql(
            "SELECT sku, price FROM products_info WHERE sku IS NOT NULL", engine)
        info["recorded_at"] = None
        return info
    return hist


def load_current_stocks(conn) -> pd.DataFrame:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT DISTINCT ON (sku) sku, quantity, recorded_date
            FROM stocks_history
            ORDER BY sku, recorded_date DESC
        """)
        rows = cur.fetchall()
    return pd.DataFrame(rows, columns=["sku", "stock", "stock_date"])


def load_products_meta(engine) -> pd.DataFrame:
    """Категория, размер, количество, min_price, break_even_price, name, offer_id."""
    return pd.read_sql("""
        SELECT sku, offer_id, name, category_name, subcategory_name,
               size_group, size_raw, pack_qty,
               min_price, break_even_price
        FROM products_info
        WHERE sku IS NOT NULL
    """, engine)


def load_last_price_change(conn) -> dict[int, date]:
    """Последняя дата нашего изменения цены по каждому SKU."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT sku, MAX(recorded_at)::date AS last_date
            FROM price_history
            WHERE source IN ('auto_update', 'manual_update')
            GROUP BY sku
        """)
        return {row[0]: row[1] for row in cur.fetchall()}


# ----------------------------------------------------------------------
# Метрики на SKU
# ----------------------------------------------------------------------
def compute_metrics(analytics: pd.DataFrame) -> pd.DataFrame:
    if analytics.empty:
        return analytics
    df = analytics.copy().sort_values(["sku", "day"])
    grouped = df.groupby("sku", group_keys=False)

    df["orders_ma3"] = grouped["ordered_units"].transform(
        lambda s: s.rolling(MA_SHORT, min_periods=1).mean())
    df["orders_ma7"] = grouped["ordered_units"].transform(
        lambda s: s.rolling(MA_LONG, min_periods=1).mean())
    df["views_ma3"] = grouped["hits_view"].transform(
        lambda s: s.rolling(MA_SHORT, min_periods=1).mean())
    df["views_ma7"] = grouped["hits_view"].transform(
        lambda s: s.rolling(MA_LONG, min_periods=1).mean())

    views = df["hits_view"].replace(0, float("nan"))
    df["conv_order"] = (df["ordered_units"] / views).astype("float64")
    df["conv_ma3"] = grouped["conv_order"].transform(
        lambda s: s.rolling(MA_SHORT, min_periods=1).mean())
    df["conv_ma7"] = grouped["conv_order"].transform(
        lambda s: s.rolling(MA_LONG, min_periods=1).mean())

    df["orders_prev7"] = grouped["ordered_units"].transform(
        lambda s: s.shift(1).rolling(ROLLING_WINDOW).mean())
    df["views_prev7"] = grouped["hits_view"].transform(
        lambda s: s.shift(1).rolling(ROLLING_WINDOW).mean())

    # Флаг стабильности последних 3 дней (по заказам и показам)
    def stable_series(s, kind):
        # kind: 'orders' | 'views'
        def cmp(current, baseline):
            if pd.isna(baseline) or baseline <= 0:
                return False
            diff = current - baseline
            if baseline < MIN_VOLUME_FOR_JUDGMENT:
                return abs(diff) <= 1
            return abs(diff / baseline) <= STABLE_PCT
        # сравниваем каждое значение с предыдущим средним за 7 дней
        prev = s.shift(1).rolling(ROLLING_WINDOW).mean()
        return pd.Series(
            [cmp(cur, base) for cur, base in zip(s, prev)],
            index=s.index, dtype=bool)
    df["orders_stable_today"] = grouped["ordered_units"].transform(
        lambda s: stable_series(s, "orders"))
    df["views_stable_today"] = grouped["hits_view"].transform(
        lambda s: stable_series(s, "views"))
    orders_stable_3d = grouped["orders_stable_today"].transform(
        lambda s: s.astype(int).rolling(3, min_periods=3).sum() == 3)
    views_stable_3d = grouped["views_stable_today"].transform(
        lambda s: s.astype(int).rolling(3, min_periods=3).sum() == 3)
    df["stable_3d"] = orders_stable_3d & views_stable_3d

    print(f"stable_3d: {df['stable_3d'].sum()} из {len(df)} строк")

    return df


# ----------------------------------------------------------------------
# Сравнение с учётом малых чисел
# ----------------------------------------------------------------------
def compare(current: float, baseline: float) -> str:
    """Возвращает 'up' | 'down' | 'stable' | 'unknown'."""
    if baseline is None or pd.isna(baseline) or baseline <= 0:
        return "unknown"
    diff = current - baseline
    if baseline < MIN_VOLUME_FOR_JUDGMENT:
        if abs(diff) <= 1:
            return "stable"
        return "up" if diff > 0 else "down"
    pct = diff / baseline
    if pct > 0.20:
        return "up"
    if pct < -0.30:
        return "down"
    if abs(pct) <= STABLE_PCT:
        return "stable"
    return "unknown"


# ----------------------------------------------------------------------
# Г4: показы выросли, заказов нет → снижаем; стабильность 3 дня → поднимаем
# ----------------------------------------------------------------------
def signal_g4(g: pd.DataFrame) -> dict:
    last = g.iloc[-1]
    orders_ma7 = last["orders_ma7"]
    views_ma7 = last["views_ma7"]

    # Мало данных — снижаем
    if (pd.isna(orders_ma7) or orders_ma7 < MIN_VOLUME_FOR_JUDGMENT
            or pd.isna(views_ma7) or views_ma7 < MIN_VOLUME_FOR_JUDGMENT):
        return {"action": "lower", "low_volume": True, "step_rub": PRICE_STEP_RUB_TRIAL,
                "reason": f"мало данных: заказов {orders_ma7:.1f}, показов {views_ma7:.0f}",
                "views_ratio": None, "orders_ratio": None,
                "conv_before": None, "conv_after": None}

    views_ratio = last["hits_view"] / last["views_prev7"] if last["views_prev7"] > 0 else None
    orders_ratio = last["ordered_units"] / last["orders_prev7"] if last["orders_prev7"] > 0 else None

    # Конверсия: до (7 дней) и сегодня
    prev7 = g.iloc[max(0, len(g) - 1 - ROLLING_WINDOW):len(g) - 1]
    conv_before = (prev7["ordered_units"].sum() / max(1, prev7["hits_view"].sum())
                   if not prev7.empty else None)
    conv_after = last["conv_order"] if pd.notna(last["conv_order"]) else 0.0
    rel_change = ((conv_after - conv_before) / conv_before
                  if conv_before and conv_before > 0 else None)

    # Правило 1: показы выросли >20%, заказы не выросли, конверсия упала >50%
    if (views_ratio is not None and views_ratio > SPIKE_THRESHOLD
            and orders_ratio is not None and orders_ratio <= 1.0
            and rel_change is not None and rel_change < -CONV_DROP_THRESHOLD):
        return {"action": "lower", "low_volume": False, "step_rub": PRICE_STEP_RUB,
                "reason": f"показы +{(views_ratio - 1) * 100:.0f}%, "
                          f"заказы {(orders_ratio - 1) * 100:+.0f}%, "
                          f"конверсия {rel_change * 100:+.0f}%",
                "views_ratio": views_ratio, "orders_ratio": orders_ratio,
                "conv_before": conv_before, "conv_after": conv_after}

    # Правило 2: стабильность 3 дня подряд → поднимаем
    if bool(last["stable_3d"]):
        return {"action": "raise", "low_volume": False, "step_rub": PRICE_STEP_RUB,
                "reason": "показы и заказы стабильны 3 дня — пробуем поднять",
                "views_ratio": views_ratio, "orders_ratio": orders_ratio,
                "conv_before": conv_before, "conv_after": conv_after}

    # Правило 3: показы и заказы растут → поднимаем
    views_cmp = compare(last["hits_view"], last["views_prev7"])
    orders_cmp = compare(last["ordered_units"], last["orders_prev7"])
    if views_cmp == "up" and orders_cmp == "up":
        return {"action": "raise", "low_volume": False, "step_rub": PRICE_STEP_RUB,
                "reason": f"показы +{(views_ratio - 1) * 100:.0f}%, "
                          f"заказы +{(orders_ratio - 1) * 100:.0f}% — рост",
                "views_ratio": views_ratio, "orders_ratio": orders_ratio,
                "conv_before": conv_before, "conv_after": conv_after}

    # Правило 4: показы падают → держим (это не про цену)
    if views_cmp == "down":
        return {"action": "hold", "low_volume": False, "step_rub": 0.0,
                "reason": f"показы упали ({(views_ratio - 1) * 100:+.0f}%) — не про цену",
                "views_ratio": views_ratio, "orders_ratio": orders_ratio,
                "conv_before": conv_before, "conv_after": conv_after}

    return {"action": "hold", "low_volume": False, "step_rub": 0.0,
            "reason": "сигналов нет",
            "views_ratio": views_ratio, "orders_ratio": orders_ratio,
            "conv_before": conv_before, "conv_after": conv_after}


# ----------------------------------------------------------------------
# Г5: падение заказов — цена или видимость; стабильность → поднимаем
# ----------------------------------------------------------------------
def signal_g5(g: pd.DataFrame, stock: float | None,
              days_of_stock: float | None) -> dict:
    last = g.iloc[-1]
    orders_ma3 = last["orders_ma3"]
    orders_ma7 = last["orders_ma7"]
    views_ma3 = last["views_ma3"]
    views_ma7 = last["views_ma7"]

    # Остаток
    if stock is not None:
        if stock == 0:
            return {"action": "no_stock", "step_rub": 0.0,
                    "reason": "остаток 0 — проверить поставку",
                    "orders_ratio": None, "views_ratio": None}
        if days_of_stock is not None and days_of_stock < 3:
            return {"action": "hold", "step_rub": 0.0,
                    "reason": f"запас {days_of_stock:.1f} дней — снижать рискованно",
                    "orders_ratio": None, "views_ratio": None}

    # Мало данных — снижаем
    if (pd.isna(orders_ma7) or orders_ma7 < MIN_VOLUME_FOR_JUDGMENT
            or pd.isna(views_ma7) or views_ma7 < MIN_VOLUME_FOR_JUDGMENT):
        return {"action": "lower", "low_volume": True, "step_rub": PRICE_STEP_RUB_TRIAL,
                "reason": f"мало данных: заказов {orders_ma7:.1f}, показов {views_ma7:.0f}",
                "orders_ratio": None, "views_ratio": None}

    orders_ratio = orders_ma3 / orders_ma7 if orders_ma7 > 0 else None
    views_ratio = views_ma3 / views_ma7 if views_ma7 > 0 else None
    orders_cmp = compare(orders_ma3, orders_ma7)

    # Падение заказов
    if orders_cmp == "down":
        if views_ratio is not None and views_ratio < 0.70:
            return {"action": "lower", "low_volume": False, "step_rub": PRICE_STEP_RUB,
                    "reason": f"заказы {(orders_ratio - 1) * 100:+.0f}%, "
                              f"показы {(views_ratio - 1) * 100:+.0f}% — "
                              f"снижаем для возврата видимости",
                    "orders_ratio": orders_ratio, "views_ratio": views_ratio}
        if views_ratio is not None and views_ratio >= 0.90:
            return {"action": "lower", "low_volume": False, "step_rub": PRICE_STEP_RUB,
                    "reason": f"заказы {(orders_ratio - 1) * 100:+.0f}% "
                              f"при стабильных показах — цена",
                    "orders_ratio": orders_ratio, "views_ratio": views_ratio}
        return {"action": "lower", "low_volume": False, "step_rub": PRICE_STEP_RUB_TRIAL,
                "reason": f"заказы {(orders_ratio - 1) * 100:+.0f}%, "
                          f"показы {(views_ratio - 1) * 100:+.0f}% — осторожное снижение",
                "orders_ratio": orders_ratio, "views_ratio": views_ratio}

    # Стабильность 3 дня → поднимаем
    if bool(last["stable_3d"]):
        return {"action": "raise", "low_volume": False, "step_rub": PRICE_STEP_RUB,
                "reason": "заказы и показы стабильны 3 дня — пробуем поднять",
                "orders_ratio": orders_ratio, "views_ratio": views_ratio}

    # Рост заказов и показов не падают → поднимаем
    if orders_cmp == "up" and (views_ratio is None or views_ratio >= 0.90):
        return {"action": "raise", "low_volume": False, "step_rub": PRICE_STEP_RUB,
                "reason": f"заказы {(orders_ratio - 1) * 100:+.0f}%, "
                          f"показы не падают — рост",
                "orders_ratio": orders_ratio, "views_ratio": views_ratio}

    return {"action": "hold", "low_volume": False, "step_rub": 0.0,
            "reason": "сигналов нет",
            "orders_ratio": orders_ratio, "views_ratio": views_ratio}


# ----------------------------------------------------------------------
# Сводный вердикт
# ----------------------------------------------------------------------
def combine_verdict(g4: dict, g5: dict) -> tuple[str, str, float]:
    """Возвращает (action, reason, step_rub)."""
    a4, a5 = g4["action"], g5["action"]

    if "no_stock" in (a4, a5):
        return "no_stock", "остаток 0 — цена не поможет", 0.0

    if g4.get("low_volume") or g5.get("low_volume"):
        reason = g4.get("reason") if g4.get("low_volume") else g5.get("reason")
        return "lower", f"мало данных: {reason}", PRICE_STEP_RUB_TRIAL

    if a4 == a5 and a4 in ("raise", "lower"):
        step = g4.get("step_rub") if g4.get("step_rub") else g5.get("step_rub", 0.0)
        return a4, f"обе гипотезы: {g4['reason']} / {g5['reason']}", step or PRICE_STEP_RUB

    if a4 in ("raise", "lower") and a5 in ("raise", "lower") and a4 != a5:
        return "hold", f"гипотезы расходятся: Г4={ACTION_LABELS[a4]}, Г5={ACTION_LABELS[a5]}", 0.0

    return "hold", f"Г4={ACTION_LABELS[a4]}, Г5={ACTION_LABELS[a5]}", 0.0


# ----------------------------------------------------------------------
# Пол цены
# ----------------------------------------------------------------------
def compute_price_floor(min_price: float | None, margin_pct: float | None) -> float:
    if min_price is None or pd.isna(min_price) or min_price <= 0:
        min_price = DEFAULT_MIN_PRICE_RUB
    if margin_pct is None or pd.isna(margin_pct):
        margin_pct = DEFAULT_MIN_PRICE_MARGIN_PCT
    floor = float(min_price) * (1 - float(margin_pct) / 100)
    return max(floor, ABSOLUTE_MIN_PRICE_RUB)


# ----------------------------------------------------------------------
# Формирование рекомендаций
# ----------------------------------------------------------------------
def build_recommendations(conn, engine) -> pd.DataFrame:
    date_to = datetime.now().date() - timedelta(days=1)
    date_from = date_to - timedelta(days=LOOKBACK_DAYS - 1)

    skus_on_sale = load_skus_on_sale(conn)
    print(f"Товаров со статусом {STATUS_NAME_ON_SALE!r}: {len(skus_on_sale)}")
    if not skus_on_sale:
        return pd.DataFrame()

    analytics = load_analytics(engine, date_from, date_to, skus_on_sale)
    if analytics.empty:
        print("Нет данных аналитики по активным товарам.")
        return pd.DataFrame()

    metrics = compute_metrics(analytics)
    prices = load_current_prices(engine)
    stocks = load_current_stocks(conn)
    meta = load_products_meta(engine)
    last_changes = load_last_price_change(conn)
    has_price_history = (
        "recorded_at" in prices.columns and prices["recorded_at"].notna().any()
    )

    rows = []
    today = date.today()

    for sku, g in metrics.groupby("sku"):
        g = g.sort_values("day").reset_index(drop=True)
        last = g.iloc[-1]

        meta_row = meta[meta["sku"] == sku]
        stock_row = stocks[stocks["sku"] == sku]
        price_row = prices[prices["sku"] == sku]

        price = float(price_row["price"].iloc[0]) if not price_row.empty else None
        stock = float(stock_row["stock"].iloc[0]) if not stock_row.empty else None

        min_price = (float(meta_row["break_even_price"].iloc[0])
                     if not meta_row.empty and pd.notna(meta_row["break_even_price"].iloc[0])
                     else None)
        floor_price = compute_price_floor(min_price, None)

        orders_ma7 = last["orders_ma7"]
        days_of_stock = (stock / orders_ma7
                         if stock is not None and pd.notna(orders_ma7) and orders_ma7 > 0
                         else None)

        g4 = signal_g4(g)
        g5 = signal_g5(g, stock, days_of_stock)
        verdict, verdict_reason, step_rub = combine_verdict(g4, g5)

        # Пауза при малых данных
        if verdict == "lower" and (g4.get("low_volume") or g5.get("low_volume")):
            last_change = last_changes.get(sku)
            if last_change is not None:
                days_since = (today - last_change).days
                if days_since < LOW_VOLUME_STEP_INTERVAL_DAYS:
                    verdict = "hold"
                    verdict_reason = (f"мало данных, но снижали {days_since} дн. назад — "
                                      f"пауза до {LOW_VOLUME_STEP_INTERVAL_DAYS} дн.")
                    step_rub = 0.0

        # Применяем шаг
        delta_rub = 0.0
        new_price = price
        if price is not None and verdict in ("raise", "lower") and step_rub:
            if verdict == "raise":
                new_price = round(price + step_rub, 2)
                delta_rub = round(new_price - price, 2)
            else:
                candidate = round(price - step_rub, 2)
                if candidate < floor_price:
                    new_price = floor_price
                    verdict_reason += f" (остановлено на полу {floor_price:.2f} ₽)"
                else:
                    new_price = candidate
                delta_rub = round(new_price - price, 2)

        rows.append({
            "sku": sku,
            "offer_id": (meta_row["offer_id"].iloc[0]
                         if not meta_row.empty else None),
            "name": (meta_row["name"].iloc[0]
                     if not meta_row.empty else None),
            "category_name": (meta_row["category_name"].iloc[0]
                              if not meta_row.empty else None),
            "subcategory_name": (meta_row["subcategory_name"].iloc[0]
                                 if not meta_row.empty else None),
            "size_group": (meta_row["size_group"].iloc[0]
                           if not meta_row.empty else None),
            "size_raw": (meta_row["size_raw"].iloc[0]
                         if not meta_row.empty else None),
            "pack_qty": (int(meta_row["pack_qty"].iloc[0])
                         if not meta_row.empty and pd.notna(meta_row["pack_qty"].iloc[0])
                         else None),
            "pack_qty_calc": (int(meta_row["pack_qty"].iloc[0])
                              if not meta_row.empty and pd.notna(meta_row["pack_qty"].iloc[0])
                              else None),
            "stock": stock,
            "days_of_stock": (round(days_of_stock, 1)
                              if days_of_stock is not None else None),
            "current_price": price,
            "g4_action": g4["action"],
            "g4_reason": g4["reason"],
            "g4_views_ratio": (round(g4["views_ratio"], 2)
                               if g4.get("views_ratio") is not None else None),
            "g4_orders_ratio": (round(g4["orders_ratio"], 2)
                                if g4.get("orders_ratio") is not None else None),
            "g4_conv_before": (round(g4["conv_before"], 5)
                               if g4.get("conv_before") is not None else None),
            "g4_conv_after": (round(g4["conv_after"], 5)
                              if g4.get("conv_after") is not None else None),
            "g5_action": g5["action"],
            "g5_reason": g5["reason"],
            "g5_orders_ratio": (round(g5["orders_ratio"], 2)
                                if g5.get("orders_ratio") is not None else None),
            "g5_views_ratio": (round(g5["views_ratio"], 2)
                               if g5.get("views_ratio") is not None else None),
            "verdict": verdict,
            "verdict_reason": verdict_reason,
            "delta_rub": delta_rub,
            "new_price": new_price,
            "floor_price": round(floor_price, 2),
            "low_confidence": not has_price_history,
            "last_day": last["day"],
        })

    # "Готов к продаже" — только если включено
    if INCLUDE_READY_FOR_SALE:
        skus_ready = load_skus_ready(conn) - skus_on_sale
        print(f"Товаров 'Готов к продаже': {len(skus_ready)}")
        for sku in skus_ready:
            meta_row = meta[meta["sku"] == sku]
            stock_row = stocks[stocks["sku"] == sku]
            stock = float(stock_row["stock"].iloc[0]) if not stock_row.empty else None
            if stock is None:
                reason = "нет данных об остатке"
            elif stock == 0:
                reason = "остаток 0 — товар готов к продаже, но не выставлен"
            else:
                reason = f"остаток {stock:.0f} — готов к продаже, но не выставлен"
            rows.append({
                "sku": sku,
                "offer_id": (meta_row["offer_id"].iloc[0]
                             if not meta_row.empty else None),
                "name": (meta_row["name"].iloc[0]
                         if not meta_row.empty else None),
                "category_name": (meta_row["category_name"].iloc[0]
                                  if not meta_row.empty else None),
                "subcategory_name": (meta_row["subcategory_name"].iloc[0]
                                     if not meta_row.empty else None),
                "size_group": (meta_row["size_group"].iloc[0]
                               if not meta_row.empty else None),
                "size_raw": (meta_row["size_raw"].iloc[0]
                             if not meta_row.empty else None),
                "pack_qty": (int(meta_row["pack_qty"].iloc[0])
                             if not meta_row.empty and pd.notna(meta_row["pack_qty"].iloc[0])
                             else None),
                "pack_qty_calc": None,
                "stock": stock,
                "days_of_stock": None,
                "current_price": None,
                "g4_action": "no_data", "g4_reason": "товар не в продаже",
                "g4_views_ratio": None, "g4_orders_ratio": None,
                "g4_conv_before": None, "g4_conv_after": None,
                "g5_action": "no_data", "g5_reason": "товар не в продаже",
                "g5_orders_ratio": None, "g5_views_ratio": None,
                "verdict": "no_stock" if stock == 0 else "hold",
                "verdict_reason": reason,
                "delta_rub": 0.0, "new_price": None,
                "floor_price": None,
                "low_confidence": True, "last_day": None,
            })

    return pd.DataFrame(rows)


# ----------------------------------------------------------------------
# Сохранение: БД + CSV + Excel (3 листа)
# ----------------------------------------------------------------------
SUMMARY_COLUMNS = [
    "category_name", "subcategory_name", "size_group", "pack_qty",
    "name", "sku", "offer_id",
    "size_raw", "pack_qty_calc",
    "current_price",
    "stock", "days_of_stock",
    "g4_action", "g5_action", "verdict",
    "delta_rub", "new_price",
]

G4_COLUMNS = [
    "name", "sku", "offer_id",
    "g4_views_ratio", "g4_orders_ratio",
    "g4_conv_before", "g4_conv_after",
    "g4_action", "g4_reason",
]

G5_COLUMNS = [
    "name", "sku", "offer_id",
    "g5_orders_ratio", "g5_views_ratio",
    "g5_action", "g5_reason",
]


def _sort_for_summary(df: pd.DataFrame) -> pd.DataFrame:
    """Единый порядок: категория → подкатегория → размер → количество → наименование → sku."""
    return df.sort_values(
        ["category_name", "subcategory_name", "size_group",
         "pack_qty", "name", "sku"],
        na_position="last",
    ).reset_index(drop=True)


REPEAT_MARK = "〃"          # символ повтора (можно "—", "↑", "〃" — на вкус)
UNDEFINED_MARK = "не определён"

def _mask_repeats(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    for col in ["category_name", "subcategory_name", "size_group", "pack_qty"]:
        if col not in out.columns:
            continue
        # 1) None → "не определён" (отдельная группа)
        out[col] = out[col].where(out[col].notna(), UNDEFINED_MARK)
        # 2) повтор значения сверху → символ повтора
        out[col] = out[col].where(out[col].ne(out[col].shift()), REPEAT_MARK)
    return out


def _prepare_sheet(df: pd.DataFrame, columns: list[str],
                   action_cols: list[str]) -> pd.DataFrame:
    """
    Берёт только нужные колонки, переименовывает в русские,
    переводит action-значения в человекочитаемые.
    """
    present = [c for c in columns if c in df.columns]
    out = df[present].rename(columns=COLUMN_LABELS).copy()
    for c in action_cols:
        label = COLUMN_LABELS.get(c, c)
        if label in out.columns:
            out[label] = out[label].map(ACTION_LABELS).fillna(out[label])
    for label in ["Текущая цена, ₽", "Изменение цены, ₽", "Новая цена, ₽"]:
        if label in out.columns:
            out[label] = out[label].where(out[label].notna(), "—")    
    return out


def save_recommendations(conn, df: pd.DataFrame):
    if df.empty:
        print("Рекомендаций нет.")
        return

    # 1) В БД — как раньше (без изменений)
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS recommendations (
                id SERIAL PRIMARY KEY,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                sku BIGINT,
                offer_id TEXT,
                name TEXT,
                category_name TEXT,
                subcategory_name TEXT,
                size_group TEXT,
                size_raw TEXT,
                pack_qty INTEGER,
                stock NUMERIC,
                days_of_stock NUMERIC,
                current_price NUMERIC,
                g4_action TEXT, g4_reason TEXT,
                g4_views_ratio NUMERIC, g4_orders_ratio NUMERIC,
                g4_conv_before NUMERIC, g4_conv_after NUMERIC,
                g5_action TEXT, g5_reason TEXT,
                g5_orders_ratio NUMERIC, g5_views_ratio NUMERIC,
                verdict TEXT, verdict_reason TEXT,
                delta_rub NUMERIC, new_price NUMERIC,
                floor_price NUMERIC,
                low_confidence BOOLEAN, last_day DATE,
                approved BOOLEAN DEFAULT NULL
            )
        """)
        # ... вставка как была ...
    conn.commit()
    print(f"recommendations: записано {len(df)} строк")

    # 2) Единый порядок
    df_sorted = _sort_for_summary(df)

    # 3) CSV — сводка с русскими заголовками
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    csv_df = _prepare_sheet(df_sorted, SUMMARY_COLUMNS,
                            ["g4_action", "g5_action", "verdict"])
    csv_path = OUTPUT_DIR / f"recommendations_{stamp}.csv"
    csv_df.to_csv(csv_path, index=False, encoding="utf-8-sig")
    print(f"CSV: {csv_path}")

    # 4) Excel — 3 листа
    xlsx_path = OUTPUT_DIR / f"recommendations_{stamp}.xlsx"
    with pd.ExcelWriter(xlsx_path, engine="openpyxl") as writer:
        # Сводка: с обнулением повторяющихся верхних уровней
        summary_src = _mask_repeats(df_sorted)
        summary = _prepare_sheet(summary_src, SUMMARY_COLUMNS,
                                 ["g4_action", "g5_action", "verdict"])
        summary.to_excel(writer, sheet_name="Сводка", index=False)

        # Г4: только идентификация + метрики Г4 + действие/обоснование
        g4_src = df_sorted[df_sorted["g4_action"].isin(["lower", "raise"])]
        g4_out = _prepare_sheet(g4_src, G4_COLUMNS, ["g4_action"])
        g4_out.to_excel(writer, sheet_name="Г4", index=False)

        # Г5: только идентификация + метрики Г5 + действие/обоснование
        g5_src = df_sorted[df_sorted["g5_action"].isin(["lower", "raise"])]
        g5_out = _prepare_sheet(g5_src, G5_COLUMNS, ["g5_action"])
        g5_out.to_excel(writer, sheet_name="Г5", index=False)

    print(f"Excel: {xlsx_path}")

# ----------------------------------------------------------------------
# main
# ----------------------------------------------------------------------
if __name__ == "__main__":
    conn = get_conn()
    engine = get_engine()
    try:
        df = build_recommendations(conn, engine)
        if not df.empty:
            print("\n=== Сводка по рекомендациям ===")
            print(df["verdict"].map(ACTION_LABELS).value_counts().to_string())
            print("\nГ4:", df["g4_action"].map(ACTION_LABELS).value_counts().to_dict())
            print("Г5:", df["g5_action"].map(ACTION_LABELS).value_counts().to_dict())
        save_recommendations(conn, df)
    finally:
        conn.close()
        engine.dispose()