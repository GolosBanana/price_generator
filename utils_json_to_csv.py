import json
import csv
import sys
from pathlib import Path

from config import OUTPUT_DIR


# Поля, которые выносим на верхний уровень как отдельные столбцы.
# Всё остальное (вложенные объекты и массивы) пойдёт в столбец raw_json.
SCALAR_FIELDS = [
    "id", "sku", "offer_id", "name",
    "price", "old_price", "min_price", "currency_code", "vat",
    "description_category_id", "type_id",
    "is_archived", "is_autoarchived", "is_discounted", "is_kgt", "is_super",
    "volume_weight",
    "created_at", "updated_at",
]


def flatten_item(item: dict) -> dict:
    """Достаёт скалярные поля + сохраняет полный объект в raw_json."""
    row = {}
    for field in SCALAR_FIELDS:
        row[field] = item.get(field)

    # Статусы — самые важные для фильтрации, выносим отдельно
    statuses = item.get("statuses") or {}
    row["status"] = statuses.get("status")
    row["status_name"] = statuses.get("status_name")
    row["status_description"] = statuses.get("status_description")
    row["moderate_status"] = statuses.get("moderate_status")
    row["validation_status"] = statuses.get("validation_status")

    # Полный исходный объект — на случай, если понадобятся вложенные поля
    row["raw_json"] = json.dumps(item, ensure_ascii=False)
    return row


def json_to_csv(json_path: Path, csv_path: Path):
    with open(json_path, encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, list):
        raise ValueError(f"{json_path}: ожидался список объектов, получен {type(data).__name__}")

    if not data:
        print(f"{json_path}: пустой список, пропускаем")
        return

    rows = [flatten_item(it) for it in data]
    fieldnames = list(rows[0].keys())

    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    print(f"{json_path.name} -> {csv_path.name} ({len(rows)} строк)")


if __name__ == "__main__":
    # Если переданы аргументы — конвертируем указанные файлы,
    # иначе обрабатываем стандартный набор из output/
    if len(sys.argv) > 1:
        targets = [Path(p) for p in sys.argv[1:]]
    else:
        targets = [
            OUTPUT_DIR / "products_info_raw.json",
            OUTPUT_DIR / "products_on_sale.json",
        ]

    for json_path in targets:
        if not json_path.exists():
            print(f"Файл не найден: {json_path}, пропускаем")
            continue
        csv_path = json_path.with_suffix(".csv")
        json_to_csv(json_path, csv_path)