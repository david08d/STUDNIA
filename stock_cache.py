"""Короткий кеш складу, щоб пакетна обробка не читала Google-таблицю на кожен артикул.

Чому це потрібно: `bot.load_stock()` щоразу читає весь лист. Пакет із сотень оголошень викликає її кілька разів
на кожен артикул (пошук товару, підготовка даних, запис ціни), а Google Sheets дозволяє приблизно 60 читань
на хвилину на користувача (перевір у документації Google). Над лімітом приходить помилка 429, і завдання падають.

Підключення в bot.py (одна зміна):
    import stock_cache
    load_stock = stock_cache.cached(load_stock)          # одразу після визначення load_stock
і після будь-якого запису в склад (save_order, apply_import, ads.write_sell_price) викликати
    load_stock.invalidate()
"""
import threading
import time

DEFAULT_TTL = 60.0


def cached(loader, ttl=DEFAULT_TTL, clock=time.monotonic):
    """Обгортає loader() із кешем на ttl секунд. Повертає функцію з методами invalidate() і stats()."""
    lock = threading.Lock()
    state = {"value": None, "at": None, "hits": 0, "loads": 0}

    def wrapper():
        with lock:
            now = clock()
            if state["at"] is not None and now - state["at"] < ttl:
                state["hits"] += 1
                return state["value"]
            value = loader()                 # якщо loader впаде, старий кеш не псується
            state.update(value=value, at=now, loads=state["loads"] + 1)
            return value

    def invalidate():
        with lock:
            state["at"] = None

    wrapper.invalidate = invalidate
    wrapper.stats = lambda: {"hits": state["hits"], "loads": state["loads"]}
    wrapper.__wrapped__ = loader
    return wrapper
