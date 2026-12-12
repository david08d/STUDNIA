import pytest
from browser_session import TabPool, is_closed_error


class TargetClosedError(Exception):
    pass


class FakePage:
    def __init__(self, url="about:blank", closed=False):
        self.url, self._closed = url, closed

    def is_closed(self):
        return self._closed


class FakeCtx:
    def __init__(self, pages=None, dead=False):
        self.pages, self.dead, self.closed = list(pages or []), dead, False

    def new_page(self):
        if self.dead:
            raise TargetClosedError("BrowserContext.new_page: Target page, context or browser has been closed")
        p = FakePage("https://shafa.ua")
        self.pages.append(p)
        return p

    def close(self):
        self.closed = True


def pool_with(ctxs, **kw):
    it = iter(ctxs)
    return TabPool(lambda: next(it), pause=0, **kw)


def test_error_detection():
    assert is_closed_error(TargetClosedError("x"))
    assert is_closed_error(RuntimeError("Target page, context or browser has been closed"))
    assert not is_closed_error(RuntimeError("timeout 4000ms"))


def test_reuses_blank_pages_first_and_skips_closed_ones():
    blank, dead = FakePage(), FakePage(closed=True)
    pool = pool_with([FakeCtx([dead, blank])])
    assert pool.new_page() is blank
    assert pool.new_page().url == "https://shafa.ua"


def test_relaunches_when_window_was_closed():
    first, second, msgs = FakeCtx(dead=True), FakeCtx(), []
    pool = pool_with([first, second], notify=msgs.append)
    page = pool.new_page()                      # це місце падало з TargetClosedError
    assert page.url == "https://shafa.ua" and first.closed and pool.relaunches == 1
    assert msgs == ["Вікно Shafa було закрито, відкриваю його знову."]


def test_gives_up_after_max_relaunch():
    pool = pool_with([FakeCtx(dead=True) for _ in range(6)], max_relaunch=2)
    with pytest.raises(TargetClosedError):
        pool.new_page()
    assert pool.relaunches == 2


def test_other_errors_are_not_swallowed():
    class Boom(FakeCtx):
        def new_page(self):
            raise RuntimeError("щось інше")
    pool = pool_with([Boom()])
    with pytest.raises(RuntimeError):
        pool.new_page()
    assert pool.relaunches == 0


def test_is_closed_reflects_state():
    ctx = FakeCtx([FakePage("https://x")])
    pool = pool_with([ctx])
    assert not pool.is_closed()
    ctx.pages.clear()
    assert pool.is_closed()
    ctx.pages = None                            # контекст зламався
    assert pool.is_closed()
