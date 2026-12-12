# STUDNIA — правила для проєкту
Telegram-бот (python-telegram-bot 22.x) для складу, замовлень і оголошень. Дані в Google Sheets. AI: Gemini.
- Не ламай наявний функціонал. Працюй малими кроками, один крок = одна зміна.
- Ніколи не відкривай і не показуй config.py, .env, credentials*.json, токени, ключі.
- Не роби git commit, push, reset, checkout, clean. Це роблю я.
- Після змін запускай тільки: python -m pytest test_trend.py test_ads_cache.py test_db.py -q (без реальних запитів до Gemini).
- Не змінюй Google Sheets у тестах.
- Відповідай українською, просто, без довгих пояснень.