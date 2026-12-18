name: Telegram Dedup Bot

on:
  schedule:
    # ۸:۳۰ صبح تا ۱۱:۳۰ شب ایران (۰۵:۰۰ تا ۱۹:۵۹ UTC): هر ۲۰ دقیقه
    - cron: "*/20 5-19 * * *"
    # ۱۱:۳۰ شب تا ۸:۳۰ صبح ایران (۲۰:۰۰ تا ۰۴:۰۰ UTC): هر ۲ ساعت
    - cron: "0 20,22,0,2,4 * * *"
  workflow_dispatch:

permissions:
  contents: write

concurrency:
  group: telegram-dedup-bot
  cancel-in-progress: false

jobs:
  fetch-and-forward:
    runs-on: ubuntu-latest
    timeout-minutes: 5

    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.11"
          cache: "pip"

      - name: Install dependencies
        run: pip install -r requirements.txt

      - name: Run bot
        env:
          TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}
          TELEGRAM_TARGET_CHAT_ID: ${{ secrets.TELEGRAM_TARGET_CHAT_ID }}
          GEMINI_API_KEY: ${{ secrets.GEMINI_API_KEY }}
          SIMILARITY_THRESHOLD: "0.78"
          DEDUP_WINDOW_HOURS: "72"
          INITIAL_POSTS_PER_CHANNEL: "2"
        run: python bot.py

      - name: Save updated state
        run: |
          if [ -f state.json ]; then
            git config user.name "github-actions[bot]"
            git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
            git add state.json
            if ! git diff --cached --quiet; then
              git commit -m "chore: update state.json [skip ci]"
              git push
            fi
          fi
