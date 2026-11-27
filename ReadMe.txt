Для запуска на новой пк требуется выполнить следующие шаги
1) открыть в терминале данныу папку 
2) ввести следующие команды
    python3 -m venv .venv
    # Linux / macOS
    source .venv/bin/activate

    # Windows 
    .venv\Scripts\Activate.ps1

    pip install --upgrade pip
    pip install -r requirements.txt
3) В случае если нужно использовать другие CLIENT_ID или API_KEY отредактировать их в .env 
Если файл не создан то создать такой без указания расширения и заполрнить в формате:
OZON_CLIENT_ID=123456
OZON_API_KEY=xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
OZON_BASE_URL=https://api-seller.ozon.ru
подставив свои данные

Настройка режима выгрузки:
В файле .env есть параметры
ANALYTICS_MODE - режим выгрузки. Значения:
    incremental - весь последний период от последней записи в бд до нынешней даты
    fixed - выгрузка за конкретный период
ANALYTICS_PERIOD_FROM - "дата от" для режима fixed
ANALYTICS_PERIOD_TO - "дата до" для режима fixed

Режимы запуска main.py 
    обычный - делает синхронизацию по периоду ориентируясь на данные в бд
    --full - перезапрос аналитики за весь период игнорируя существующие записи в бд
    --skip-analytics - только обновляет статусы продуктов не делая выгрзуку аналитики