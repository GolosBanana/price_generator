import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

CLIENT_ID = os.getenv("OZON_CLIENT_ID")
API_KEY = os.getenv("OZON_API_KEY")
BASE_URL = os.getenv("OZON_BASE_URL", "https://api-seller.ozon.ru")

DATABASE_URL = os.getenv("DATABASE_URL")

DB_HOST = os.getenv("DB_HOST", "localhost")
DB_PORT = os.getenv("DB_PORT", "5432")
DB_NAME = os.getenv("DB_NAME", "postgres")
DB_USER = os.getenv("DB_USER", "postgres")
DB_PASSWORD = os.getenv("DB_PASSWORD")
DB_SSLMODE = os.getenv("DB_SSLMODE", "prefer")

if not DATABASE_URL and not DB_PASSWORD:
    raise RuntimeError("Задайте DATABASE_URL или DB_PASSWORD в .env")

# google-sheets
GOOGLE_CREDENTIALS_FILE = os.getenv("GOOGLE_CREDENTIALS_FILE", str(BASE_DIR / "credentials.json"))
SPREADSHEET_ID = os.getenv("SPREADSHEET_ID") # ID из URL таблицы

# Порог "мало данных": если заказов ИЛИ показов в среднем за 7 дней меньше — снижаем
MIN_VOLUME_FOR_JUDGMENT = int(os.getenv("MIN_VOLUME_FOR_JUDGMENT", "10"))

# Шаг изменения цены, руб
PRICE_STEP_RUB = float(os.getenv("PRICE_STEP_RUB", "2.0"))
PRICE_STEP_RUB_TRIAL = float(os.getenv("PRICE_STEP_RUB_TRIAL", "1.0"))

# Частота снижения при малых данных, дней
LOW_VOLUME_STEP_INTERVAL_DAYS = int(os.getenv("LOW_VOLUME_STEP_INTERVAL_DAYS", "1"))

# Границы цены
DEFAULT_MIN_PRICE_RUB = float(os.getenv("DEFAULT_MIN_PRICE_RUB", "29.0"))
DEFAULT_MIN_PRICE_MARGIN_PCT = float(os.getenv("DEFAULT_MIN_PRICE_MARGIN_PCT", "25.0"))
ABSOLUTE_MIN_PRICE_RUB = float(os.getenv("ABSOLUTE_MIN_PRICE_RUB", "0.01"))

# Включать ли товары "Готов к продаже" в отчёт
INCLUDE_READY_FOR_SALE = os.getenv("INCLUDE_READY_FOR_SALE", "false").lower() == "true"
REQUIRE_PRICE_APPROVAL = os.getenv("REQUIRE_PRICE_APPROVAL", "true").lower() == "true"

# Окна и пороги
LOOKBACK_DAYS = 7
MA_SHORT = 3
MA_LONG = 7
ROLLING_WINDOW = 7
SPIKE_THRESHOLD = 1.2        # рост показов >20% (Г4)
DROP_THRESHOLD = 0.7         # падение заказов >30% (Г5)
CONV_DROP_THRESHOLD = 0.5    # падение конверсии >50% (Г4)
STABLE_PCT = 0.10            # ±10% — стабильность (при объёме ≥ MIN_VOLUME_FOR_JUDGMENT)
STATUS_NAME_ON_SALE = "Продаётся"
STATUS_NAME_READY = "Готов к продаже"

if not CLIENT_ID or not API_KEY:
    raise RuntimeError(
        "Не заданы OZON_CLIENT_ID / OZON_API_KEY. "
        "Проверьте файл .env в корне проекта."
    )

HEADERS = {
    "Client-Id": CLIENT_ID,
    "Api-Key": API_KEY,
    "Content-Type": "application/json",
}

OUTPUT_DIR = BASE_DIR / "output"
OUTPUT_DIR.mkdir(exist_ok=True)

# Режим загрузки аналитики: "incremental" или "fixed"
ANALYTICS_MODE = os.getenv("ANALYTICS_MODE", "incremental").lower()
if ANALYTICS_MODE not in ("incremental", "fixed"):
    raise RuntimeError("ANALYTICS_MODE должен быть 'incremental' или 'fixed'")

# Период для режима "fixed" (ISO-даты)
ANALYTICS_PERIOD_FROM = os.getenv("ANALYTICS_PERIOD_FROM")
ANALYTICS_PERIOD_TO = os.getenv("ANALYTICS_PERIOD_TO")

if ANALYTICS_MODE == "fixed":
    if not ANALYTICS_PERIOD_FROM or not ANALYTICS_PERIOD_TO:
        raise RuntimeError(
            "При ANALYTICS_MODE=fixed нужно задать "
            "ANALYTICS_PERIOD_FROM и ANALYTICS_PERIOD_TO в .env"
        )