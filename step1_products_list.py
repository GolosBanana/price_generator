import requests
import pandas as pd
from config import BASE_URL, HEADERS, OUTPUT_DIR


def fetch_all_products():
    url = f"{BASE_URL}/v3/product/list"
    all_items = []
    last_id = ""
    limit = 1000

    while True:
        payload = {
            "filter": {"visibility": "ALL"},
            "last_id": last_id,
            "limit": limit,
        }
        resp = requests.post(url, json=payload, headers=HEADERS, timeout=30)
        resp.raise_for_status()
        data = resp.json()

        items = data.get("result", {}).get("items", [])
        if not items:
            break

        all_items.extend(items)
        last_id = data["result"].get("last_id", "")
        total = data["result"].get("total", 0)
        print(f"Получено {len(all_items)} / {total}")

        if not last_id or len(all_items) >= total:
            break

    return all_items


if __name__ == "__main__":
    products = fetch_all_products()
    df = pd.DataFrame([{
        "product_id": p.get("product_id"),
        "offer_id": p.get("offer_id"),
        "sku": p.get("sku"),
        "archived": p.get("archived"),
        "is_visible": p.get("is_visible"),
    } for p in products])

    out_path = OUTPUT_DIR / "ozon_products.csv"
    df.to_csv(out_path, index=False, encoding="utf-8-sig")
    print(f"Сохранено {len(df)} записей в {out_path}")