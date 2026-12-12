import pytest
from unittest.mock import Mock
from types import SimpleNamespace

import ads
import bot
import stock_cache


def _cached_stock(monkeypatch):
    calls = []
    load = stock_cache.cached(
        lambda: calls.append(1) or (
            [{"row": 2, "article": "A-1", "size": "42", "qty": 2, "buy": "100"}],
            {"qty": 3, "sell": 4},
        )
    )
    monkeypatch.setattr(bot, "load_stock", load)
    load()
    return load, calls


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def test_second_call_within_ttl_uses_cache():
    clock, calls = Clock(), []
    load = stock_cache.cached(lambda: calls.append(1) or ([1, 2], {"a": 0}), ttl=60, clock=clock)
    assert load() == ([1, 2], {"a": 0}) and load() == ([1, 2], {"a": 0})
    assert len(calls) == 1 and load.stats() == {"hits": 1, "loads": 1}


def test_reloads_after_ttl_and_after_invalidate():
    clock, calls = Clock(), []
    load = stock_cache.cached(lambda: calls.append(1) or len(calls), ttl=60, clock=clock)
    assert load() == 1
    clock.t += 61
    assert load() == 2
    load.invalidate()
    assert load() == 3


def test_failed_load_does_not_poison_cache():
    clock, state = Clock(), {"fail": False}

    def loader():
        if state["fail"]:
            raise RuntimeError("429")
        return "ok"
    load = stock_cache.cached(loader, ttl=10, clock=clock)
    assert load() == "ok"
    clock.t += 11
    state["fail"] = True
    with pytest.raises(RuntimeError):
        load()
    state["fail"] = False
    assert load() == "ok"


def test_save_order_invalidates_stock_cache_after_quantity_update(monkeypatch):
    load, calls = _cached_stock(monkeypatch)
    orders = Mock()
    orders.get_all_values.return_value = [["№"]]
    stock = Mock()
    book = Mock()
    book.worksheet.side_effect = lambda name: (
        orders if name == bot.config.ORDERS_SHEET else stock
    )
    monkeypatch.setattr(bot, "get_book", lambda: book)

    bot.save_order({
        "date": "2026-01-01", "platform": "Shafa", "from": "buyer",
        "name": "Buyer", "phone": "123", "city": "Kyiv", "branch": "1",
        "model": "Model", "article": "A-1", "size_eu": "42", "size_cm": "27",
        "buy": 100, "price": 500, "commission": 50, "prepay": 0, "ttn": "",
    })

    stock.update_cell.assert_called_once()
    load()
    assert len(calls) == 2


def test_apply_import_invalidates_stock_cache_after_write(monkeypatch):
    load, calls = _cached_stock(monkeypatch)
    header = ["Модель", "Артикул", "Розмір", "Кількість", "Закуп", "Постачальник"]
    stock = Mock()
    stock.get_all_values.return_value = [header]
    stock.row_count = 100
    book = Mock()
    book.worksheet.return_value = stock
    monkeypatch.setattr(bot, "get_book", lambda: book)

    bot.apply_import(
        "Supplier",
        [{"model": "Model", "article": "A-2", "size": "42", "qty": 1, "buy": 100}],
    )

    book.values_update.assert_called_once()
    load()
    assert len(calls) == 2


def test_write_sell_price_invalidates_stock_cache_after_write(monkeypatch):
    load, calls = _cached_stock(monkeypatch)
    stock = Mock()
    stock.id = 1
    book = Mock()
    book.worksheet.return_value = stock
    monkeypatch.setattr(
        ads,
        "B",
        SimpleNamespace(
            get_book=lambda: book,
            load_stock=load,
            norm_article=lambda article: str(article).replace("-", "").lower(),
        ),
    )

    ads.write_sell_price("A-1", 500)

    stock.spreadsheet.batch_update.assert_called_once()
    load()
    assert len(calls) == 2
