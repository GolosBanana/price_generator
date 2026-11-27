"""
Исследовательские гипотезы Г1–Г8 на данных analytics_days (+ stocks_history, price_history).
Никаких рекомендаций — только статистика: как часто сценарий срабатывает и что происходит.
Пишет Excel: Сводка + лист на каждую гипотезу, где есть данные.
"""

import json
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from config import (
    OUTPUT_DIR,
    MIN_VOLUME_FOR_JUDGMENT,
    ROLLING_WINDOW,
    SPIKE_THRESHOLD,
    DROP_THRESHOLD,
    CONV_DROP_THRESHOLD,
    STABLE_PCT,
)
from db import get_engine

EXCLUDE_LAST_DAYS = 1
MIN_DAYS_PER_SKU = 14


# ----------------------------------------------------------------------
# Загрузка
# ----------------------------------------------------------------------
def load_all(engine):
    with engine.connect() as conn:
        analytics = pd.read_sql("""
            SELECT sku, day, revenue, ordered_units, hits_view, hits_tocart,
                   session_view, conv_tocart, returns, cancellations,
                   delivered_units, position_category
            FROM analytics_days ORDER BY sku, day
        """, conn)
        stocks = pd.DataFrame()
        try:
            stocks = pd.read_sql("""
                SELECT sku, recorded_date AS day, quantity
                FROM stocks_history ORDER BY sku, recorded_date
            """, conn)
        except Exception:
            print("stocks_history: нет данных")
        prices = pd.DataFrame()
        try:
            prices = pd.read_sql("""
                SELECT sku, recorded_at::date AS day, price, source
                FROM price_history ORDER BY sku, recorded_at
            """, conn)
        except Exception:
            print("price_history: нет данных")
        products = pd.read_sql("""
            SELECT sku, offer_id, name, category_name, subcategory_name,
                   size_group, pack_qty FROM products_info WHERE sku IS NOT NULL
        """, conn)

    for df, cols in [
        (analytics, ["revenue", "ordered_units", "hits_view", "hits_tocart",
                     "session_view", "conv_tocart", "returns", "cancellations",
                     "delivered_units", "position_category"]),
        (stocks, ["quantity"]), (prices, ["price"]),
    ]:
        for c in cols:
            if c in df.columns:
                df[c] = pd.to_numeric(df[c], errors="coerce")

    analytics = analytics[analytics["day"] <=
                          datetime.now().date() - timedelta(days=EXCLUDE_LAST_DAYS)]
    print(f"Аналитика: {len(analytics)} строк, {analytics['sku'].nunique()} SKU, "
          f"{analytics['day'].min()}..{analytics['day'].max()}")
    if not stocks.empty:
        print(f"Остатки: {len(stocks)} строк, {stocks['day'].min()}..{stocks['day'].max()}")
    if not prices.empty:
        print(f"Цены: {len(prices)} строк, {prices['day'].min()}..{prices['day'].max()}")
    return analytics, stocks, prices, products


# ----------------------------------------------------------------------
# Сравнение с учётом малых чисел
# ----------------------------------------------------------------------
def compare(current: float, baseline: float) -> str:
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
# Метрики на SKU (для Г4, Г5, Г8)
# ----------------------------------------------------------------------
def compute_metrics(analytics: pd.DataFrame) -> pd.DataFrame:
    if analytics.empty:
        return analytics
    df = analytics.copy().sort_values(["sku", "day"])
    grouped = df.groupby("sku", group_keys=False)
    df["orders_ma3"] = grouped["ordered_units"].transform(
        lambda s: s.rolling(3, min_periods=1).mean())
    df["orders_ma7"] = grouped["ordered_units"].transform(
        lambda s: s.rolling(7, min_periods=1).mean())
    df["views_ma3"] = grouped["hits_view"].transform(
        lambda s: s.rolling(3, min_periods=1).mean())
    df["views_ma7"] = grouped["hits_view"].transform(
        lambda s: s.rolling(7, min_periods=1).mean())
    views = df["hits_view"].replace(0, float("nan"))
    df["conv_order"] = (df["ordered_units"] / views).astype("float64")
    df["conv_ma3"] = grouped["conv_order"].transform(
        lambda s: s.rolling(3, min_periods=1).mean())
    df["conv_ma7"] = grouped["conv_order"].transform(
        lambda s: s.rolling(7, min_periods=1).mean())
    df["orders_prev7"] = grouped["ordered_units"].transform(
        lambda s: s.shift(1).rolling(ROLLING_WINDOW).mean())
    df["views_prev7"] = grouped["hits_view"].transform(
        lambda s: s.shift(1).rolling(ROLLING_WINDOW).mean())

    def stable_series(s):
        def cmp(cur, base):
            if pd.isna(base) or base <= 0:
                return False
            diff = cur - base
            if base < MIN_VOLUME_FOR_JUDGMENT:
                return abs(diff) <= 1
            return abs(diff / base) <= STABLE_PCT
        prev = s.shift(1).rolling(ROLLING_WINDOW).mean()
        return pd.Series([cmp(c, b) for c, b in zip(s, prev)],
                         index=s.index, dtype=bool)

    df["orders_stable"] = grouped["ordered_units"].transform(stable_series)
    df["views_stable"] = grouped["hits_view"].transform(stable_series)
    df["stable_3d"] = (
        grouped["orders_stable"].transform(
            lambda s: s.astype(int).rolling(3, min_periods=3).sum() == 3)
        & grouped["views_stable"].transform(
            lambda s: s.astype(int).rolling(3, min_periods=3).sum() == 3)
    )
    return df


# ----------------------------------------------------------------------
# Г1: лаг показов → заказов
# ----------------------------------------------------------------------
def _lag_corr(g, x_col, y_col, lag, min_days=MIN_DAYS_PER_SKU):
    if len(g) < min_days + lag:
        return None
    x = g[x_col].shift(lag); y = g[y_col]
    mask = x.notna() & y.notna()
    if mask.sum() < min_days:
        return None
    xv, yv = x[mask], y[mask]
    if xv.std() == 0 or yv.std() == 0:
        return None
    c = xv.corr(yv)
    return c if pd.notna(c) else None


def hypothesis_1(analytics):
    rows = []
    for sku, g in analytics.groupby("sku"):
        g = g.sort_values("day")
        rec = {"sku": sku}
        for lag in [0, 1, 2]:
            rec[f"corr_lag{lag}"] = _lag_corr(g, "hits_view", "ordered_units", lag)
        if rec["corr_lag0"] is not None:
            rec["supported"] = (rec["corr_lag1"] is not None
                                and rec["corr_lag1"] > rec["corr_lag0"] + 0.05)
            rows.append(rec)
    df = pd.DataFrame(rows)
    summary = {}
    if not df.empty:
        for lag in [0, 1, 2]:
            s = df[f"corr_lag{lag}"].dropna()
            summary[f"lag{lag}_median"] = round(float(s.median()), 3) if len(s) else None
        summary["n_sku"] = int(df["supported"].notna().sum())
        summary["supported_count"] = int(df["supported"].sum())
        summary["supported_share"] = round(float(df["supported"].mean()), 3)
    print(f"\n=== Г1: показы опережают заказы? ===")
    print(f"  медиана lag0={summary.get('lag0_median')}, "
          f"lag1={summary.get('lag1_median')}, lag2={summary.get('lag2_median')}")
    print(f"  подтверждено: {summary.get('supported_count', 0)} "
          f"({summary.get('supported_share', 0):.1%})")
    return df, summary


# ----------------------------------------------------------------------
# Г2: корзина vs показы
# ----------------------------------------------------------------------
def hypothesis_2(analytics):
    rows = []
    for sku, g in analytics.groupby("sku"):
        g = g.sort_values("day")
        c_view = _lag_corr(g, "hits_view", "ordered_units", 1)
        c_cart = _lag_corr(g, "hits_tocart", "ordered_units", 1)
        if c_view is None or c_cart is None:
            continue
        rows.append({"sku": sku, "corr_view": c_view, "corr_cart": c_cart,
                     "diff": c_cart - c_view, "supported": c_cart > c_view + 0.05})
    df = pd.DataFrame(rows)
    summary = {}
    if not df.empty:
        summary["n_sku"] = int(len(df))
        summary["median_view"] = round(float(df["corr_view"].median()), 3)
        summary["median_cart"] = round(float(df["corr_cart"].median()), 3)
        summary["supported_share"] = round(float(df["supported"].mean()), 3)
    print(f"\n=== Г2: корзина сильнее показов? ===")
    print(f"  медиана view={summary.get('median_view')}, "
          f"cart={summary.get('median_cart')}, "
          f"подтверждено {summary.get('supported_share', 0):.1%}")
    return df, summary


# ----------------------------------------------------------------------
# Г3: тренд конверсии
# ----------------------------------------------------------------------
def hypothesis_3(analytics):
    rows = []
    for sku, g in analytics.groupby("sku"):
        g = g.sort_values("day")
        views = g["hits_view"].replace(0, np.nan)
        conv = (g["ordered_units"] / views).dropna()
        if len(conv) < MIN_DAYS_PER_SKU:
            continue
        x = np.arange(len(conv))
        slope = float(np.polyfit(x, conv.values, 1)[0])
        rows.append({"sku": sku, "slope": slope,
                     "trend": "рост" if slope > 1e-6 else ("падение" if slope < -1e-6 else "нет")})
    df = pd.DataFrame(rows)
    summary = {}
    if not df.empty:
        summary["n_sku"] = int(len(df))
        summary["share_positive"] = round(float((df["slope"] > 0).mean()), 3)
        summary["share_negative"] = round(float((df["slope"] < 0).mean()), 3)
    print(f"\n=== Г3: тренд конверсии ===")
    print(f"  рост {summary.get('share_positive', 0):.1%}, "
          f"падение {summary.get('share_negative', 0):.1%}")
    return df, summary


# ----------------------------------------------------------------------
# Г4: показы выросли, заказов нет (исследовательская — частота сценария)
# ----------------------------------------------------------------------
def hypothesis_4(metrics):
    rows = []
    for sku, g in metrics.groupby("sku"):
        g = g.sort_values("day").reset_index(drop=True)
        if len(g) < 10:
            continue
        last = g.iloc[-1]

        # Мало данных — отдельная категория
        if (pd.isna(last["orders_ma7"]) or last["orders_ma7"] < MIN_VOLUME_FOR_JUDGMENT
                or pd.isna(last["views_ma7"]) or last["views_ma7"] < MIN_VOLUME_FOR_JUDGMENT):
            rows.append({"sku": sku, "day": last["day"], "scenario": "мало данных",
                         "views_ratio": None, "orders_ratio": None,
                         "conv_before": None, "conv_after": None, "stable_3d": False})
            continue

        views_ratio = (last["hits_view"] / last["views_prev7"]
                       if last["views_prev7"] and last["views_prev7"] > 0 else None)
        orders_ratio = (last["ordered_units"] / last["orders_prev7"]
                        if last["orders_prev7"] and last["orders_prev7"] > 0 else None)
        prev7 = g.iloc[max(0, len(g) - 1 - ROLLING_WINDOW):len(g) - 1]
        conv_before = (prev7["ordered_units"].sum() / max(1, prev7["hits_view"].sum())
                       if not prev7.empty else None)
        conv_after = last["conv_order"] if pd.notna(last["conv_order"]) else 0.0
        rel_change = ((conv_after - conv_before) / conv_before
                      if conv_before and conv_before > 0 else None)

        if (views_ratio is not None and views_ratio > SPIKE_THRESHOLD
                and orders_ratio is not None and orders_ratio <= 1.0
                and rel_change is not None and rel_change < -CONV_DROP_THRESHOLD):
            scenario = "показы растут, заказов нет"
        elif bool(last["stable_3d"]):
            scenario = "стабильность 3 дня"
        else:
            scenario = "нет"
        rows.append({"sku": sku, "day": last["day"], "scenario": scenario,
                     "views_ratio": views_ratio, "orders_ratio": orders_ratio,
                     "conv_before": conv_before, "conv_after": conv_after,
                     "stable_3d": bool(last["stable_3d"])})
    df = pd.DataFrame(rows)
    summary = {}
    if not df.empty:
        summary["n_sku"] = int(df["sku"].nunique())
        summary["scenarios"] = df["scenario"].value_counts().to_dict()
    print(f"\n=== Г4: сценарии ===")
    print(f"  {summary.get('scenarios')}")
    return df, summary


# ----------------------------------------------------------------------
# Г5: падение заказов — цена или видимость (исследовательская — частота)
# ----------------------------------------------------------------------
def hypothesis_5(metrics):
    rows = []
    for sku, g in metrics.groupby("sku"):
        g = g.sort_values("day").reset_index(drop=True)
        if len(g) < 10:
            continue
        last = g.iloc[-1]
        if (pd.isna(last["orders_ma7"]) or last["orders_ma7"] < MIN_VOLUME_FOR_JUDGMENT
                or pd.isna(last["views_ma7"]) or last["views_ma7"] < MIN_VOLUME_FOR_JUDGMENT):
            rows.append({"sku": sku, "day": last["day"], "scenario": "мало данных",
                         "orders_ratio": None, "views_ratio": None, "stable_3d": False})
            continue
        orders_ratio = (last["orders_ma3"] / last["orders_ma7"]
                        if last["orders_ma7"] > 0 else None)
        views_ratio = (last["views_ma3"] / last["views_ma7"]
                       if last["views_ma7"] > 0 else None)
        orders_cmp = compare(last["orders_ma3"], last["orders_ma7"])
        if orders_cmp == "down":
            if views_ratio is not None and views_ratio < 0.70:
                scenario = "падение заказов + падение показов"
            elif views_ratio is not None and views_ratio >= 0.90:
                scenario = "падение заказов, показы стабильны"
            else:
                scenario = "падение заказов, показы умеренно"
        elif bool(last["stable_3d"]):
            scenario = "стабильность 3 дня"
        else:
            scenario = "нет"
        rows.append({"sku": sku, "day": last["day"], "scenario": scenario,
                     "orders_ratio": orders_ratio, "views_ratio": views_ratio,
                     "stable_3d": bool(last["stable_3d"])})
    df = pd.DataFrame(rows)
    summary = {}
    if not df.empty:
        summary["n_sku"] = int(df["sku"].nunique())
        summary["scenarios"] = df["scenario"].value_counts().to_dict()
    print(f"\n=== Г5: сценарии ===")
    print(f"  {summary.get('scenarios')}")
    return df, summary


# ----------------------------------------------------------------------
# Г6: остатки
# ----------------------------------------------------------------------
def hypothesis_6(metrics, stocks):
    if stocks.empty:
        print("\n=== Г6: нет данных ===")
        return pd.DataFrame(), {"skipped": True}
    period_days = metrics["day"].nunique()
    stock_days = stocks["day"].nunique()
    coverage = stock_days / period_days if period_days else 0
    if coverage < 0.5:
        print(f"\n=== Г6: покрытие {coverage:.0%} < 50% — пропущена ===")
        return pd.DataFrame(), {"skipped": True, "coverage": round(coverage, 3)}
    merged = metrics.merge(stocks.rename(columns={"quantity": "stock"}),
                           on=["sku", "day"], how="left")
    merged["stock"] = merged["stock"].fillna(0)
    rows = []
    for sku, g in merged.groupby("sku"):
        g = g.sort_values("day").reset_index(drop=True)
        if len(g) < ROLLING_WINDOW + 3:
            continue
        g["orders_prev"] = g["ordered_units"].shift(1).rolling(ROLLING_WINDOW).mean()
        drop = g["ordered_units"] < DROP_THRESHOLD * g["orders_prev"]
        for i in g[drop].index:
            prev = g.loc[i, "orders_prev"]
            if pd.isna(prev) or prev == 0:
                continue
            rows.append({"sku": sku, "day": g.loc[i, "day"],
                         "orders_ratio": g.loc[i, "ordered_units"] / prev,
                         "stock": g.loc[i, "stock"],
                         "cause_oos": g.loc[i, "stock"] == 0})
    df = pd.DataFrame(rows)
    summary = {"n_cases": len(df), "n_sku": int(df["sku"].nunique()) if not df.empty else 0}
    if not df.empty:
        summary["share_oos"] = round(float(df["cause_oos"].mean()), 3)
    print(f"\n=== Г6: {summary.get('n_cases', 0)} падений, "
          f"OOS {summary.get('share_oos', 0):.1%} ===")
    return df, summary


# ----------------------------------------------------------------------
# Г7: цена → заказы
# ----------------------------------------------------------------------
def hypothesis_7(metrics, prices):
    if prices.empty:
        print("\n=== Г7: нет данных ===")
        return pd.DataFrame(), {"skipped": True}
    p = prices.sort_values("day").groupby(["sku", "day"], as_index=False).last()
    merged = metrics.merge(p, on=["sku", "day"], how="left").sort_values(["sku", "day"])
    merged["price_prev"] = merged.groupby("sku")["price"].shift(1)
    merged["price_change_pct"] = (merged["price"] / merged["price_prev"] - 1) * 100
    changes = merged[merged["price_change_pct"].abs() >= 0.5]
    if len(changes) < 5:
        print(f"\n=== Г7: изменений {len(changes)} < 5 — пропущена ===")
        return pd.DataFrame(), {"skipped": True, "n_changes": len(changes)}
    rows = []
    for _, r in changes.iterrows():
        sku, day = r["sku"], r["day"]
        before = merged[(merged["sku"] == sku) & (merged["day"] < day)].tail(3)
        after = merged[(merged["sku"] == sku) & (merged["day"] >= day)].head(3)
        if before.empty or after.empty or before["ordered_units"].mean() == 0:
            continue
        rows.append({"sku": sku, "day": day,
                     "price_change_pct": r["price_change_pct"],
                     "orders_before": float(before["ordered_units"].mean()),
                     "orders_after": float(after["ordered_units"].mean()),
                     "orders_change_pct": (
                         (after["ordered_units"].mean() - before["ordered_units"].mean())
                         / before["ordered_units"].mean() * 100),
                     "direction": "подняли" if r["price_change_pct"] > 0 else "снизили"})
    df = pd.DataFrame(rows)
    summary = {"n_cases": len(df), "n_sku": int(df["sku"].nunique()) if not df.empty else 0}
    if not df.empty:
        for d in ["подняли", "снизили"]:
            sub = df[df["direction"] == d]
            if not sub.empty:
                summary[f"{d}_median"] = round(float(sub["orders_change_pct"].median()), 1)
                summary[f"{d}_n"] = len(sub)
    print(f"\n=== Г7: {summary.get('n_cases', 0)} изменений ===")
    print(f"  {summary}")
    return df, summary


# ----------------------------------------------------------------------
# Г8: что происходит после 3 дней стабильности
# ----------------------------------------------------------------------
def hypothesis_8(metrics):
    rows = []
    for sku, g in metrics.groupby("sku"):
        g = g.sort_values("day").reset_index(drop=True)
        if len(g) < 10:
            continue
        for i in range(len(g) - 3):
            if not bool(g.loc[i, "stable_3d"]):
                continue
            before = g.loc[i, "orders_ma7"]
            if pd.isna(before) or before < MIN_VOLUME_FOR_JUDGMENT:
                continue
            future = g.loc[i + 1:i + 3, "ordered_units"]
            if future.empty or future.isna().all():
                continue
            after_mean = future.mean()
            rows.append({"sku": sku, "day": g.loc[i, "day"],
                         "orders_before": float(before),
                         "orders_after_3d": float(after_mean),
                         "change_pct": (after_mean - before) / before * 100,
                         "direction": ("выросли" if after_mean > before
                                       else ("упали" if after_mean < before else "не изменились"))})
    df = pd.DataFrame(rows)
    summary = {"n_cases": len(df), "n_sku": int(df["sku"].nunique()) if not df.empty else 0}
    if not df.empty:
        summary["direction_counts"] = df["direction"].value_counts().to_dict()
        summary["median_change_pct"] = round(float(df["change_pct"].median()), 1)
    print(f"\n=== Г8: {summary.get('n_cases', 0)} случаев 3-дневной стабильности ===")
    print(f"  направления: {summary.get('direction_counts')}")
    print(f"  медиана изменения заказов: {summary.get('median_change_pct')}%")
    return df, summary


# ----------------------------------------------------------------------
# Excel
# ----------------------------------------------------------------------
RENAME = {
    "sku": "SKU", "day": "Дата", "offer_id": "Артикул", "name": "Наименование",
    "category_name": "Категория", "subcategory_name": "Подкатегория",
    "size_group": "Размер (группа)", "pack_qty": "Количество, шт",
    "scenario": "Сценарий", "views_ratio": "Показы к среднему",
    "orders_ratio": "Заказы к среднему",
    "conv_before": "Конверсия до", "conv_after": "Конверсия после",
    "orders_before": "Заказы до", "orders_after": "Заказы после",
    "orders_after_3d": "Заказы через 3 дня",
    "change_pct": "Изменение, %", "direction": "Направление",
    "price_change_pct": "Изменение цены, %",
    "orders_change_pct": "Изменение заказов, %",
    "stock": "Остаток, шт", "cause_oos": "Остаток = 0",
    "stable_3d": "Стабильность 3 дня",
    "corr_lag0": "Корреляция lag0", "corr_lag1": "Корреляция lag1",
    "corr_lag2": "Корреляция lag2", "supported": "Подтверждена",
    "corr_view": "corr(hits_view→orders)", "corr_cart": "corr(hits_tocart→orders)",
    "diff": "Разница (cart−view)", "slope": "Наклон тренда",
    "trend": "Тренд",
}


def _ru(df: pd.DataFrame) -> pd.DataFrame:
    out = df.rename(columns=RENAME).copy()
    if "Дата" in out.columns:
        out["Дата"] = pd.to_datetime(out["Дата"]).dt.strftime("%Y-%m-%d")
    return out


def save_excel(results: dict, metrics: pd.DataFrame, products: pd.DataFrame):
    path = OUTPUT_DIR / f"hypotheses_{datetime.now():%Y-%m-%d_%H%M}.xlsx"
    summary_rows = []
    for name, (_, s) in results.items():
        for k, v in s.items():
            summary_rows.append({"Гипотеза": name, "Показатель": k,
                                 "Значение": json.dumps(v, ensure_ascii=False)
                                 if isinstance(v, (dict, list)) else v})

    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        pd.DataFrame(summary_rows).to_excel(writer, sheet_name="Сводка", index=False)

        # Лист на каждую гипотезу, где есть данные
        for key, (df, _) in results.items():
            if df.empty:
                continue
            df2 = df.merge(
                products[["sku", "offer_id", "name", "category_name",
                          "subcategory_name", "size_group", "pack_qty"]],
                on="sku", how="left")
            sheet = key[:31]
            _ru(df2).to_excel(writer, sheet_name=sheet, index=False)

        # Лист «Данные» — последний день по каждому SKU
        if not metrics.empty:
            last = metrics.sort_values("day").groupby("sku", as_index=False).last()
            last = last.merge(
                products[["sku", "offer_id", "name", "category_name",
                          "subcategory_name", "size_group", "pack_qty"]],
                on="sku", how="left")
            _ru(last).to_excel(writer, sheet_name="Данные", index=False)

    print(f"\nExcel: {path}")


# ----------------------------------------------------------------------
# main
# ----------------------------------------------------------------------
if __name__ == "__main__":
    engine = get_engine()
    try:
        analytics, stocks, prices, products = load_all(engine)
        if analytics.empty:
            print("Нет данных — выходим.")
            raise SystemExit(0)
        metrics = compute_metrics(analytics)
        results = {
            "Г1": hypothesis_1(analytics),
            "Г2": hypothesis_2(analytics),
            "Г3": hypothesis_3(analytics),
            "Г4": hypothesis_4(metrics),
            "Г5": hypothesis_5(metrics),
            "Г6": hypothesis_6(metrics, stocks),
            "Г7": hypothesis_7(metrics, prices),
            "Г8": hypothesis_8(metrics),
        }
        save_excel(results, metrics, products)
    finally:
        engine.dispose()