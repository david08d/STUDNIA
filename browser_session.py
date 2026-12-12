"""Керування вкладками Shafa у пакетному режимі.

Проблема: якщо власник закрив вікно браузера (останню вкладку), Playwright закриває весь контекст,
і наступний `context.new_page()` падає з TargetClosedError («Target page, context or browser has been closed»).
TabPool перевіряє це й сам відкриває вікно заново, а не обриває всю чергу.
"""
import logging
import time

MAX_RELAUNCH = 3


def is_closed_error(error):
    """Чи помилка означає, що вікно, вкладку або браузер закрили."""
    text = (type(error).__name__ + " " + str(error)).lower()
    return "targetclosed" in text or "has been closed" in text or "browser closed" in text or "context closed" in text


class TabPool:
    """launch: функція без аргументів, що відкриває persistent-контекст. notify(text): повідомлення користувачу."""

    def __init__(self, launch, notify=None, max_relaunch=MAX_RELAUNCH, pause=1.0):
        self._launch = launch
        self._notify = notify or (lambda text: None)
        self.max_relaunch = max_relaunch
        self._pause = pause
        self.relaunches = 0
        self.ctx = launch()
        self.blank = self._blank_pages()

    def _blank_pages(self):
        try:
            return [p for p in self.ctx.pages if p.url == "about:blank"]
        except Exception:
            return []

    def is_closed(self):
        """Усі вкладки закриті (або контекст уже закрито)."""
        try:
            return not self.ctx.pages
        except Exception:
            return True

    def _relaunch(self):
        try:
            self.ctx.close()
        except Exception:
            pass
        time.sleep(self._pause)       # даємо Chrome відпустити папку профілю
        self.ctx = self._launch()
        self.blank = self._blank_pages()
        self.relaunches += 1
        self._notify("Вікно Shafa було закрито, відкриваю його знову.")

    def new_page(self):
        """Нова вкладка. Якщо вікно закрите, відкриває браузер заново (до max_relaunch разів на виклик)."""
        for attempt in range(self.max_relaunch + 1):
            try:
                while self.blank:
                    page = self.blank.pop(0)
                    if not page.is_closed():
                        return page
                return self.ctx.new_page()
            except Exception as error:
                if not is_closed_error(error) or attempt >= self.max_relaunch:
                    raise
                logging.warning("Контекст Shafa закрито (%s), відкриваю заново", str(error)[:80])
                self._relaunch()
        raise RuntimeError("не вдалося відкрити вкладку Shafa")
