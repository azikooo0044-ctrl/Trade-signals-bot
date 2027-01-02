name: Telegram Signal Bot (24/7)

on:
  schedule:
    # Запускается каждые 15 мин; внутри одного запуска делает 5 проверок каждые 2 мин -> затем пауза 5 мин
    - cron: '*/15 * * * *'
  workflow_dispatch: # Кнопка ручного тестового запуска во вкладке Actions

permissions:
  contents: write

concurrency:
  group: telegram-signal-bot
  cancel-in-progress: false

jobs:
  scan-and-send:
    runs-on: ubuntu-latest
    timeout-minutes: 20

    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Setup Python
        uses: actions/setup-python@v5
        with:
          python-version: '3.11'

      - name: Install requests
        run: pip install --quiet requests

      - name: Run Signal Bot (5 checks x 2 min, then 5 min pause)
        env:
          TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}
          TELEGRAM_CHANNEL_ID: ${{ secrets.TELEGRAM_CHANNEL_ID }}
          SYMBOLS: "XAUUSD,XAGUSD,EURUSD,GBPUSD,USDJPY,EURJPY,GBPJPY,AUDUSD,USDCAD,USDCHF,NZDUSD,BTCUSD,ETHUSD,SOLUSD,BNBUSD,XRPUSD,DOGEUSD,LTCUSD,ADAUSD"
          TIMEFRAMES: "M15,H1"
          MAX_CRYPTO_PER_DAY: "4"  # максимум 4 крипто-сигнала в день
          MAX_FOREX_PER_DAY: "6"   # максимум 6 форекс/металлы сигналов в день
          MIN_SCORE: "78"
          MIN_STRATS: "10"
          MAX_SIGNALS_PER_CHECK: "1"
          MIN_SCENARIO_PCT: "55"
          SCENARIO_PATHS: "500"
          REQUIRE_POSITIVE_EV: "true"
          TZ_OFFSET_HOURS: "5"
          CHECKS_PER_BATCH: "5"
          CHECK_INTERVAL_SEC: "120"
          PAUSE_AFTER_BATCH_SEC: "300"
          PROMO_ENABLED: "true"
          PROMO_HOURS: "12,19"
          PRICE_30D: "$29"
          PRICE_90D: "$123"
          PRICE_365D: "$249"
          CONTACT_HANDLE: "@TradingAnalystOfficialll"
        run: python3 telegram_signal_bot.py

      - name: Save bot state (daily counter & active ideas)
        run: |
          if [ -f bot_state.json ]; then
            git config user.name "signal-bot"
            git config user.email "signal-bot@users.noreply.github.com"
            git add bot_state.json
            git diff --cached --quiet || (git commit -m "chore: update telegram bot state" && git push)
          fi
