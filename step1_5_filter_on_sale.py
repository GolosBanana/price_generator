import json
from collections import Counter
from config import OUTPUT_DIR, STATUS_NAME_ON_SALE

#STATUS_NAME_ON_SALE = "Продаётся"


def is_on_sale(item: dict) -> bool:
    return (item.get("statuses") or {}).get("status_name") == STATUS_NAME_ON_SALE


if __name__ == "__main__":
    with open(OUTPUT_DIR / "products_info_raw.json", encoding="utf-8") as f:
        items = json.load(f)
    print(f"Всего товаров: {len(items)}")

    dist = Counter((it.get("statuses") or {}).get("status_name") for it in items)
    print("Распределение по status_name:")
    for name, cnt in dist.most_common():
        print(f"  {name!r}: {cnt}")

    on_sale = [it for it in items if is_on_sale(it)]
    print(f"Активных: {len(on_sale)}")

    with open(OUTPUT_DIR / "products_on_sale.json", "w", encoding="utf-8") as f:
        json.dump(on_sale, f, ensure_ascii=False, indent=2)

    skus = [it["sku"] for it in on_sale if it.get("sku") is not None]
    with open(OUTPUT_DIR / "skus_on_sale.json", "w", encoding="utf-8") as f:
        json.dump(skus, f, ensure_ascii=False, indent=2)
    print(f"SKU в продаже: {len(skus)}")