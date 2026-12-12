# Підключення нових модулів (гілка db-batch)

Нові файли лежать поруч із bot.py: browser_session.py, stock_cache.py, reports.py, picks.py і тести test_*.py.
Існуючі файли міняються лише в місцях нижче. Після кожної правки запускай `python -m pytest -q`.

## 1. Помилка TargetClosedError (batch.py)

```python
# угорі файлу
from browser_session import TabPool
```
У `_shafa_batch_worker` замінити:
```python
browser_context = shafa._launch(playwright, False)
blank_pages = [page for page in browser_context.pages if page.url == "about:blank"]
```
на:
```python
tabs = TabPool(lambda: shafa._launch(playwright, False), notify=say)
```
Замінити `if not browser_context.pages or time.time() - idle_since >= shafa.HOLD_SECONDS:` на
`if tabs.is_closed() or time.time() - idle_since >= shafa.HOLD_SECONDS:`

Замінити `page = blank_pages.pop(0) if blank_pages else browser_context.new_page()` на `page = tabs.new_page()`.

## 2. Кеш складу (bot.py, ads.py): щоб 400 оголошень не впиралися в ліміт Google Sheets

bot.py, угорі: `import stock_cache`, одразу після функції `load_stock`:
```python
load_stock = stock_cache.cached(load_stock)
```
Після запису в склад додати `load_stock.invalidate()`: у `save_order` (після update_cell), в кінці `apply_import`.
ads.py, у `write_sell_price` після `ws.spreadsheet.batch_update(...)`:
```python
getattr(B.load_stock, "invalidate", lambda: None)()
```

## 3. Підбір моделей (bot.py)

```python
import picks                                        # угорі
BTN_PICKS = "🎯 Підбір"                              # поруч з іншими BTN_*
# додати BTN_PICKS у MENU_BUTTONS і в MENU (наприклад: [BTN_TREND, BTN_BATCH], [BTN_PICKS])
# у on_text, у блоці кнопок меню, поруч із BTN_BATCH:
            elif text == BTN_PICKS:
                await picks.start(update, context)
# у on_text, перед перевіркою batch_articles:
        if context.user_data.get("mode") == "picks_query":
            await picks.on_text(update, context, text)
            return
# у on_button, поруч з action == "bt":
    if action == "pk":
        await picks.on_button(update, context, parts)
        return
# у main(), після batch.init(...):
    picks.init(sys.modules[__name__], batch)
```

## 4. Збереження звітів «Вигідні моделі» (trend.py)

У `_job` одразу після `res = await asyncio.to_thread(rank, items, None, name)`:
```python
        import reports
        await asyncio.to_thread(reports.save_report, "trend", f"Вигідні моделі: {name}", name,
                                [{"article": r["group"]["article"], "model": r["group"]["model"], "score": r["score"]}
                                 for r in res["rows"]])
```
У `_kb_report` додати рядок кнопок: `rows.append([InlineKeyboardButton("📚 Збережені звіти", callback_data="pk:list:0")])`.

## 5. Налаштування (.env.example)

У `.env.example` додано `AD_MAX_CALLS_PER_DAY=600` (за замовчуванням 150, тому 400 оголошень зупиняться на 150-му запиті до Gemini).
