"""
Создание и разлиновка Google Sheets для задачи АвтоЦены.
Лист 1: "Информация за день" — 3 уровня (день / период / метрика).
Лист 2: "Информация за период" — 2 уровня (дата / метрика).
"""

from datetime import date, timedelta

import gspread
from config import GOOGLE_CREDENTIALS_FILE, SPREADSHEET_ID
from gspread.utils import rowcol_to_a1

# ----------------------------------------------------------------------
# Константы
# ----------------------------------------------------------------------
PERIODS = ["21–00", "00–06", "06–09", "09–12", "12–15", "15–18", "18–21"]
METRICS = ["Показы", "Заказы", "Конверсия"]
DAY_LABELS = ["Вчера", "Сегодня"]

PERIOD_START = date(2026, 11, 20)
PERIOD_END = date(2026, 12, 31)

GLOBAL_SETTINGS = [
    ["Параметр", "Значение"],
    ["Шаг цены по умолчанию", 1],
    ["Частота обновления (часы)", 3],
]
PER_SKU_HEADER = ["Артикул", "Шаг цены", "Частота обновления",
                  "Минимальная цена", "Максимальная цена"]


def get_spreadsheet():
    client = gspread.service_account(filename=GOOGLE_CREDENTIALS_FILE)
    return client.open_by_key(SPREADSHEET_ID)


def ensure_sheet(spreadsheet, title, rows=2000, cols=120):
    try:
        return spreadsheet.worksheet(title)
    except gspread.WorksheetNotFound:
        return spreadsheet.add_worksheet(title=title, rows=rows, cols=cols)


# ----------------------------------------------------------------------
# Лист 1: "Информация за день"
# ----------------------------------------------------------------------
def setup_day_sheet(ws):
    ws.clear()

    # ----- Строка 1: базовые + "Вчера" / "Сегодня" -----
    row1 = ["Артикул", "Наименование", "Остаток", "Цена", ""]
    day_block_cols = len(PERIODS) * len(METRICS)
    for i, label in enumerate(DAY_LABELS):
        row1.append(label)
        row1.extend([""] * (day_block_cols - 1))
        row1.append("")
    if row1 and row1[-1] == "":
        row1.pop()

    # ----- Строка 2: периоды -----
    row2 = ["", "", "", "", ""]
    for label in DAY_LABELS:
        for period in PERIODS:
            row2.append(period)
            row2.extend([""] * (len(METRICS) - 1))
        row2.append("")
    if row2 and row2[-1] == "":
        row2.pop()

    # ----- Строка 3: метрики -----
    row3 = ["", "", "", "", ""]
    for label in DAY_LABELS:
        for period in PERIODS:
            row3.extend(METRICS)
        row3.append("")
    if row3 and row3[-1] == "":
        row3.pop()

    ws.update(values=[row1], range_name="A1")
    ws.update(values=[row2], range_name="A2")
    ws.update(values=[row3], range_name="A3")

    # ----- Объединения (A1-нотация) -----
    from gspread.utils import rowcol_to_a1

    # Базовые колонки A–D по вертикали
    for col_letter in ["A", "B", "C", "D"]:
        ws.merge_cells(f"{col_letter}1:{col_letter}3")

    # "Вчера" / "Сегодня" в строке 1
    start_col = 6
    for _ in DAY_LABELS:
        end_col = start_col + day_block_cols - 1
        ws.merge_cells(f"{rowcol_to_a1(1, start_col)}:{rowcol_to_a1(1, end_col)}")
        start_col = end_col + 2

    # Периоды в строке 2
    start_col = 6
    for _ in DAY_LABELS:
        for _ in PERIODS:
            end_col = start_col + len(METRICS) - 1
            ws.merge_cells(f"{rowcol_to_a1(2, start_col)}:{rowcol_to_a1(2, end_col)}")
            start_col = end_col + 1
        start_col += 1

    # ----- Формат конверсии -----
    conv_cols = []
    col = 8
    for _ in DAY_LABELS:
        for _ in PERIODS:
            conv_cols.append(col)
            col += len(METRICS)
        col += 1
    for c in conv_cols:
        col_letter = rowcol_to_a1(1, c).rstrip("1")
        ws.format(f"{col_letter}4:{col_letter}2000",
                  {"numberFormat": {"type": "NUMBER", "pattern": "0.000"}})

    print(f"Лист 'Информация за день': {len(row1)} колонок, "
          f"3 уровня, {len(conv_cols)} колонок конверсии")


# ----------------------------------------------------------------------
# Лист 2: "Информация за период"
# ----------------------------------------------------------------------
def setup_period_sheet(ws):
    from gspread.utils import rowcol_to_a1

    ws.clear()

    row1 = ["Артикул"]
    row2 = [""]
    d = PERIOD_START
    while d <= PERIOD_END:
        row1.extend([d.strftime("%d.%m.%y"), ""])
        row2.extend(["Показы", "Заказы"])
        d += timedelta(days=1)

    ws.update(values=[row1], range_name="A1")
    ws.update(values=[row2], range_name="A2")
    ws.merge_cells("A1:A2")

    col_start = 2
    d = PERIOD_START
    while d <= PERIOD_END:
        rng = f"{rowcol_to_a1(1, col_start)}:{rowcol_to_a1(1, col_start + 1)}"
        ws.merge_cells(rng)
        col_start += 2
        d += timedelta(days=1)

    print(f"Лист 'Информация за период': {len(row1)} колонок, "
          f"{(PERIOD_END - PERIOD_START).days + 1} дней")


# ----------------------------------------------------------------------
# Лист 3: "Согласование"
# ----------------------------------------------------------------------
def setup_approval_sheet(ws):
    ws.clear()
    headers = ["Артикул", "Наименование", "Цена сейчас", "Изменение",
               "Новая цена", "Согласовано", "Загружено"]
    ws.update(values=[headers], range_name="A1")
    # Формат колонок цены — число с 2 знаками
    for col_letter in ["C", "D", "E"]:
        ws.format(f"{col_letter}2:{col_letter}2000",
                  {"numberFormat": {"type": "NUMBER", "pattern": "0.00"}})
    print(f"Лист 'Согласование': {len(headers)} колонок")


# ----------------------------------------------------------------------
# Лист 4: "Настройки"
# ----------------------------------------------------------------------
def setup_settings_sheet(ws):
    ws.clear()
    # Блок 1: строки 1–3
    ws.update(values=GLOBAL_SETTINGS, range_name="A1")
    # Блок 2: заголовок в строке 5
    ws.update(values=[PER_SKU_HEADER], range_name="A5")
    print(f"Лист 'Настройки': блок 1 (строки 1–{len(GLOBAL_SETTINGS)}), "
          f"блок 2 (с строки 5)")


# ----------------------------------------------------------------------
# main
# ----------------------------------------------------------------------
def main():
    spreadsheet = get_spreadsheet()

    ws1 = ensure_sheet(spreadsheet, "Информация за день", rows=2000, cols=60)
    setup_day_sheet(ws1)

    ws2 = ensure_sheet(spreadsheet, "Информация за период", rows=2000, cols=100)
    setup_period_sheet(ws2)

    ws3 = ensure_sheet(spreadsheet, "Согласование", rows=2000, cols=10)
    setup_approval_sheet(ws3)

    ws4 = ensure_sheet(spreadsheet, "Настройки", rows=2000, cols=10)
    setup_settings_sheet(ws4)

    print("\nГотово. Все листы созданы и размечены.")


if __name__ == "__main__":
    main()