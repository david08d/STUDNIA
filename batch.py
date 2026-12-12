import asyncio
import html
import inspect
import json
import logging
import queue
import random
import re
import threading
import time
from types import SimpleNamespace

import db
from telegram import InlineKeyboardButton, InlineKeyboardMarkup


MAX_CONCURRENT_JOBS = 2
GEMINI_REQUEST_INTERVAL = 2.0
MAX_429_RETRIES = 3
RETRY_DELAY_SECONDS = 2.0
B = None
_SHAFA_BATCH_SESSION_GUARD = threading.Lock()
_SHAFA_BATCH_SESSION = None


def init(bot_module):
    global B
    B = bot_module


def _bot():
    if B is None:
        import bot

        init(bot)
    return B


def parse_articles(text):
    lines = text.splitlines() if isinstance(text, str) else text
    return [str(line).strip() for line in lines if line and str(line).strip()]


def enqueue_articles(articles, db_path=db.DB_PATH):
    db.init_db(db_path)
    return [
        db.add_job("listing", article, status="queued", db_path=db_path)
        for article in parse_articles(articles)
    ]


def _stock_items(stock_loader=None):
    if stock_loader is None:
        import bot

        stock_loader = bot.load_stock
    items, _ = stock_loader()
    return items


def available_suppliers(stock_loader=None):
    names = {}
    for item in _stock_items(stock_loader):
        name = str(item.get("supplier") or "").strip()
        if name:
            names.setdefault(name.casefold(), name)
    return sorted(names.values(), key=str.casefold)


def enqueue_supplier(supplier, quantity, db_path=db.DB_PATH, stock_loader=None):
    if quantity not in (20, 50, 100):
        raise ValueError("Quantity must be 20, 50, or 100")

    supplier_key = str(supplier).strip().casefold()
    articles = []
    seen = set()
    for item in _stock_items(stock_loader):
        if str(item.get("supplier") or "").strip().casefold() != supplier_key:
            continue
        if int(item.get("qty") or 0) <= 0:
            continue
        article = str(item.get("article") or "").strip()
        key = re.sub(r"[\s\-_]", "", article).casefold()
        if article and key and key not in seen:
            seen.add(key)
            articles.append(article)
            if len(articles) == quantity:
                break
    return enqueue_articles(articles, db_path=db_path)


def _runtime():
    import ads
    import bot

    ads.init(bot)
    return ads, bot


async def _make_listing(article, runtime, bot_module, generator, request_lock, last_request,
                        photo_loader=None):
    candidates, _ = await asyncio.to_thread(runtime.find_candidates, article)
    article_key = bot_module.norm_article(article)
    group = next(
        (candidate for candidate in candidates
         if bot_module.norm_article(candidate["article"]) == article_key),
        None,
    )
    if group is None:
        raise ValueError("Товар не знайдено на складі або його немає в наявності: {}".format(article))

    product = runtime.build_product(group)
    photos = runtime.saved_photos(product["article"])
    photo_source = None
    market_data = market_error = None
    if photo_loader:
        photos, photo_source, market_data, market_error = await photo_loader(product, photos)
    box = None

    def paced_call():
        with request_lock:
            now = time.monotonic()
            if last_request[0] is not None:
                delay = GEMINI_REQUEST_INTERVAL - (now - last_request[0])
                if delay > 0:
                    time.sleep(delay)
            last_request[0] = time.monotonic()
        return generator(product, box, photos, reuse_saved=True)

    retries = 0
    while True:
        try:
            listing = await asyncio.to_thread(paced_call)
            return product, listing, photos, photo_source, market_data, market_error
        except Exception as error:
            if getattr(error, "code", None) != 429 or retries >= MAX_429_RETRIES:
                raise
            retries += 1
            await asyncio.sleep(RETRY_DELAY_SECONDS)


def _market_module():
    import market

    return market


def _download_web_photos(runtime, article, links):
    return _market_module().download_product_photos(
        links, runtime.folder_for(article), max_photos=8,
    )


async def process_jobs(db_path=db.DB_PATH, max_concurrent=MAX_CONCURRENT_JOBS,
                       listing_generator=None, job_ids=None, progress_callback=None):
    db.init_db(db_path)
    wanted_ids = set(job_ids) if job_ids is not None else None
    jobs = [
        job for job in db.jobs_by_status("queued", db_path=db_path)
        if job["kind"] == "listing" and (wanted_ids is None or job["id"] in wanted_ids)
    ]
    if not jobs:
        return {"ready": 0, "incomplete": 0, "error": 0}

    runtime, bot_module = _runtime()
    generator = listing_generator or runtime.make_listing
    min_analogs = _market_module().MIN_PRICES
    request_lock = threading.Lock()
    last_request = [None]
    market_cache = {}
    market_locks = {}
    market_search_completed = set()
    market_links_requested = set()
    photo_locks = {}
    photo_sources = {}
    progress_lock = asyncio.Lock()
    queue = asyncio.Queue()
    results = {"ready": 0, "incomplete": 0, "error": 0}

    async def notify_progress():
        if progress_callback is None:
            return
        async with progress_lock:
            progress = dict(results)
            progress.update(
                completed=results["ready"] + results["incomplete"] + results["error"],
                total=len(jobs),
            )
            try:
                callback_result = progress_callback(progress)
                if inspect.isawaitable(callback_result):
                    await callback_result
            except Exception:
                logging.exception("Batch progress update failed")

    async def get_market(product, include_links=False):
        key = bot_module.norm_article(product["article"])
        lock = market_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if key not in market_cache:
                cached = db.get_market_price(
                    product["article"], max_age_days=7, db_path=db_path,
                )
                if cached is not None:
                    market_cache[key] = (
                        {
                            "median": cached["median"],
                            "min": cached["min_price"],
                            "max": cached["max_price"],
                            "count": cached["count"],
                            "cached": True,
                        },
                        None,
                    )
                else:
                    market_search_completed.add(key)
                    try:
                        market_data = await asyncio.to_thread(
                            runtime.get_market, product, False,
                        )
                        if market_data is not None:
                            source = "market_sheet" if market_data.get("cached") else "opensearch"
                            db.upsert_market_price(
                                product["article"],
                                market_data.get("median"),
                                market_data.get("min"),
                                market_data.get("max"),
                                int(market_data.get("count") or 0),
                                source,
                                db_path=db_path,
                                updated_at=market_data.get("when"),
                            )
                        market_cache[key] = (market_data, None)
                    except Exception as error:
                        logging.warning(
                            "Batch price search failed for %s: %s", product["article"], error,
                        )
                        market_cache[key] = (None, error)
            if include_links and key not in market_links_requested:
                market_links_requested.add(key)
                market_data, market_error = market_cache[key]
                if (market_data is not None and not market_data.get("links")
                        and key not in market_search_completed):
                    try:
                        links_data = await asyncio.to_thread(
                            runtime.get_market, product, False,
                        )
                        if links_data and links_data.get("links"):
                            market_data = dict(market_data, links=links_data["links"])
                            market_cache[key] = (market_data, market_error)
                    except Exception as error:
                        logging.warning(
                            "Batch photo source lookup failed for %s: %s",
                            product["article"], error,
                        )
            return market_cache[key]

    async def load_photos(product, photos):
        key = bot_module.norm_article(product["article"])
        lock = photo_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if photos:
                source = photo_sources.get(key)
                if source is None:
                    existing = db.listings_by_articles(
                        [product["article"]], db_path=db_path,
                    )
                    source = (
                        existing[0].get("photo_source")
                        if existing and existing[0].get("photo_source") else "own"
                    )
                photo_sources[key] = source
                return photos, source, None, None

            existing_photos = runtime.saved_photos(product["article"])
            if existing_photos:
                existing = db.listings_by_articles(
                    [product["article"]], db_path=db_path,
                )
                source = (
                    existing[0].get("photo_source")
                    if existing and existing[0].get("photo_source") else "own"
                )
                photo_sources[key] = source
                return existing_photos, source, None, None

            market_data, market_error = await get_market(product, include_links=True)
            web_photos = []
            if market_data and market_data.get("links"):
                try:
                    web_photos = await asyncio.to_thread(
                        _download_web_photos, runtime, product["article"], market_data["links"],
                    )
                except Exception:
                    logging.exception(
                        "Could not save product photos for %s", product["article"],
                    )
            source = "web" if web_photos else None
            photo_sources[key] = source
            return web_photos, source, market_data, market_error

    for job in jobs:
        queue.put_nowait(job)
    worker_count = max(1, min(int(max_concurrent), MAX_CONCURRENT_JOBS, len(jobs)))
    for _ in range(worker_count):
        queue.put_nowait(None)

    async def worker():
        while True:
            job = await queue.get()
            try:
                if job is None:
                    return
                db.set_job_status(job["id"], "running", db_path=db_path)
                try:
                    product, listing, photos, photo_source, market_data, market_error = await _make_listing(
                        job["article"], runtime, bot_module, generator,
                        request_lock, last_request, photo_loader=load_photos,
                    )
                    if market_data is None and market_error is None:
                        market_data, market_error = await get_market(product)
                    price = None
                    price_min = market_data.get("min") if market_data else None
                    price_max = market_data.get("max") if market_data else None
                    analogs_count = int((market_data or {}).get("count") or 0)
                    price_status = "мало даних"
                    if market_error:
                        price_status = "помилка"
                    elif market_data and analogs_count >= min_analogs and market_data.get("median"):
                        price_product = dict(product, box="without")
                        options = runtime.price_options(price_product, market_data)
                        if options:
                            price = options[0][1]
                            price_status = "suggested"
                    missing = _missing_listing_fields(product, listing, price, photos)
                    listing_status = "ready" if not missing else "incomplete"
                    db.upsert_listing(
                        job["article"], "shafa", listing_status,
                        listing["title"], price, db_path=db_path,
                        price_min=price_min, price_max=price_max,
                        analogs_count=analogs_count, price_status=price_status,
                        photos_count=len(photos), photo_source=photo_source,
                        missing=json.dumps(missing, ensure_ascii=False) if missing else None,
                    )
                    db.set_job_status(job["id"], "ready", db_path=db_path)
                    results[listing_status] += 1
                except Exception as error:
                    logging.exception("Batch listing failed for %s", job["article"])
                    db.set_job_status(job["id"], "error", str(error), db_path=db_path)
                    results["error"] += 1
                await notify_progress()
            finally:
                queue.task_done()

    await asyncio.gather(*(worker() for _ in range(worker_count)))
    return results


def _choice_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("20", callback_data="bt:q:20"),
         InlineKeyboardButton("50", callback_data="bt:q:50"),
         InlineKeyboardButton("100", callback_data="bt:q:100")],
        [InlineKeyboardButton("📄 Надіслати список артикулів", callback_data="bt:list")],
        [B.CANCEL_BTN],
    ])


def _supplier_keyboard(suppliers):
    rows = [
        [InlineKeyboardButton(name, callback_data="bt:s:{}".format(index))]
        for index, name in enumerate(suppliers[:40])
    ]
    rows.append([B.CANCEL_BTN])
    return InlineKeyboardMarkup(rows)


def _progress_text(completed, total, errors):
    return "готово {} з {}, помилок {}".format(completed, total, errors)


def _ready_listing_line(item):
    line = "{} · 📷 {}".format(item["article"], item["photos_count"])
    if item.get("photo_source") == "web" and item["photos_count"]:
        line += " (з мережі)"
    if item["price"] is not None:
        line += " · {}₴".format(_format_price(item["price"]))
        if item["price_min"] is not None and item["price_max"] is not None:
            line += " · ринок {}–{}₴ ({} аналогів)".format(
                _format_price(item["price_min"]), _format_price(item["price_max"]),
                item["analogs_count"],
            )
    elif item["price_status"] == "мало даних":
        line += " · мало даних ({} аналогів)".format(item["analogs_count"])
    return "{}: {}".format(line, item["title"] or "—")


def _format_price(value):
    if isinstance(value, (int, float)) and float(value).is_integer():
        return str(int(value))
    return str(value)


def _missing_listing_fields(product, listing, price, photos):
    ai = listing.get("ai") or {}
    brand = listing.get("brand") or ai.get("brand")
    checks = (
        ("назва", listing.get("title")),
        ("опис", listing.get("description")),
        ("бренд", brand),
        ("розмір(и)", product.get("sizes")),
        ("ціна", price),
        ("фото", photos),
    )
    missing = []
    for label, value in checks:
        if label == "ціна":
            try:
                present = float(value) > 0
            except (TypeError, ValueError):
                present = False
        elif isinstance(value, (list, tuple, set)):
            present = any(str(item or "").strip() for item in value)
        else:
            present = bool(str(value or "").strip())
        if not present:
            missing.append(label)
    return missing


def _missing_from_record(item):
    try:
        missing = json.loads(item.get("missing") or "[]")
    except (TypeError, ValueError):
        return []
    return missing if isinstance(missing, list) else []


def _batch_result_text(listings):
    ready = [item for item in listings if item["status"] == "ready"]
    incomplete = [item for item in listings if item["status"] == "incomplete"]
    lines = ["✅ готові {}".format(len(ready)), "⚠ неповні {}".format(len(incomplete))]
    for item in incomplete:
        missing = ", ".join(_missing_from_record(item)) or "невідомі поля"
        lines.append("{}: {}".format(item["article"], missing))
    return lines


def _batch_result_chunks(listings, prefix=None, show_ready=False):
    ready = [item for item in listings if item["status"] == "ready"]
    lines = _batch_result_text(listings)
    if show_ready and ready:
        lines += ["", "Готові оголошення:"]
        lines.extend(_ready_listing_line(item) for item in ready)
    if prefix:
        lines.insert(0, prefix)

    chunks = [lines[0]]
    for line in lines[1:]:
        if len(chunks[-1]) + len(line) + 1 > 3800:
            chunks.append("Неповні оголошення (продовження):")
        chunks[-1] += "\n" + line
    return chunks


def _result_keyboard(listings):
    rows = []
    if any(item["price"] is not None and item["price_status"] == "suggested" for item in listings):
        rows.append([InlineKeyboardButton("✅ Застосувати ціни", callback_data="bt:apply")])
    if any(item["status"] == "ready" for item in listings):
        rows.append([InlineKeyboardButton(
            "🚀 Заповнити всі готові", callback_data="bt:fill",
        )])
    return InlineKeyboardMarkup(rows) if rows else None


def _shafa_actions():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🚀 Заповнити всі готові", callback_data="bt:fill"),
    ]])


def _jobs_for_ids(job_ids, db_path=db.DB_PATH):
    wanted = set(job_ids)
    return [
        job
        for status in ("queued", "running", "ready", "error")
        for job in db.jobs_by_status(status, db_path=db_path)
        if job["id"] in wanted
    ]


async def _edit_progress(context, chat_id, message_id, text, reply_markup=None):
    await context.bot.edit_message_text(
        chat_id=chat_id,
        message_id=message_id,
        text=text,
        reply_markup=reply_markup,
    )


async def _start_jobs(context, chat_id, job_ids, message_id=None):
    B = _bot()
    if not job_ids:
        await B.say(context, chat_id, "Не знайшов артикулів для пакетної обробки.", kind="flash")
        return

    job_ids = list(job_ids)
    context.user_data["batch_active_job_ids"] = job_ids
    context.user_data["batch_job_ids"] = list(
        dict.fromkeys(context.user_data.get("batch_job_ids", []) + job_ids)
    )
    text = _progress_text(0, len(job_ids), 0)
    if message_id is None:
        await B.clear(context, "sticky")
        message = await B.say(context, chat_id, text, kind="sticky")
        message_id = message.message_id
    else:
        await _edit_progress(context, chat_id, message_id, text)
    B.spawn(_run_batch(context, chat_id, job_ids, message_id))


async def _run_batch(context, chat_id, job_ids, message_id):
    B = _bot()
    total = len(job_ids)

    async def update_progress(progress):
        await _edit_progress(
            context, chat_id, message_id,
            _progress_text(progress["completed"], total, progress["error"]),
        )

    try:
        await process_jobs(job_ids=job_ids, progress_callback=update_progress)
    except Exception:
        logging.exception("Batch processor stopped unexpectedly")

    active_jobs = _jobs_for_ids(job_ids)
    completed = sum(job["status"] in ("ready", "error") for job in active_jobs)
    errors = sum(job["status"] == "error" for job in active_jobs)
    all_jobs = _jobs_for_ids(context.user_data.get("batch_job_ids", []))
    ready_articles = [job["article"] for job in all_jobs if job["status"] == "ready"]
    listings = db.listings_by_articles(ready_articles)
    ready = any(item["status"] == "ready" for item in listings)
    rows = []
    if errors:
        rows.append([InlineKeyboardButton("🔁 Повторити помилки", callback_data="bt:retry")])
    if listings:
        rows.append([InlineKeyboardButton("Показати готові", callback_data="bt:ready")])
        if any(item["price"] is not None and item["price_status"] == "suggested" for item in listings):
            rows.append([InlineKeyboardButton("✅ Застосувати ціни", callback_data="bt:apply")])
        if ready:
            rows.append([InlineKeyboardButton(
                "🚀 Заповнити всі готові", callback_data="bt:fill",
            )])
    keyboard = InlineKeyboardMarkup(rows) if rows else None
    try:
        chunks = _batch_result_chunks(
            listings, _progress_text(completed, total, errors),
        )
        await _edit_progress(context, chat_id, message_id, chunks[0], reply_markup=keyboard)
        for chunk in chunks[1:]:
            await B.say(context, chat_id, chunk, kind="sticky")
    except Exception:
        logging.exception("Could not display final batch status")


async def start(update, context):
    B = _bot()
    chat_id = update.effective_chat.id
    context.user_data.pop("mode", None)
    context.user_data.pop("batch_suppliers", None)
    context.user_data.pop("batch_quantity", None)
    context.user_data.pop("batch_active_job_ids", None)
    context.user_data.pop("batch_job_ids", None)
    await B.say(
        context, chat_id,
        "📦 Пакет оголошень\nНадішли список артикулів (по одному в рядку) "
        "або обери кількість товарів від постачальника:",
        kind="sticky", reply_markup=_choice_keyboard(),
    )


async def on_text(update, context, text):
    B = _bot()
    articles = parse_articles(text)
    if not articles:
        await B.say(context, update.effective_chat.id, "Надішли артикул у кожному рядку.", kind="flash")
        return
    B.track(context, update.message)
    await B.clear(context, "tmp", "sticky")
    context.user_data.pop("mode", None)
    job_ids = await asyncio.to_thread(enqueue_articles, articles)
    await _start_jobs(context, update.effective_chat.id, job_ids)


async def on_button(update, context, parts):
    B = _bot()
    query = update.callback_query
    chat_id = query.message.chat_id
    await B.safe_answer(query)
    operation = parts[1] if len(parts) > 1 else ""

    if operation == "list":
        context.user_data["mode"] = "batch_articles"
        await query.edit_message_text("Надішли список артикулів, по одному в рядку:")
        return

    if operation == "q":
        try:
            quantity = int(parts[2])
            if quantity not in (20, 50, 100):
                raise ValueError
            suppliers = await asyncio.to_thread(available_suppliers)
        except (IndexError, ValueError):
            await query.edit_message_text("Список кількості застарів. Натисни «📦 Пакет оголошень» ще раз.")
            return
        except Exception as error:
            logging.exception("Batch supplier lookup failed")
            await query.edit_message_text("Не зміг прочитати постачальників: {}".format(str(error)[:250]))
            return
        if not suppliers:
            await query.edit_message_text("Не знайшов постачальників у складі.")
            return
        context.user_data["batch_quantity"] = quantity
        context.user_data["batch_suppliers"] = suppliers[:40]
        await query.edit_message_text(
            "Обери постачальника для {} оголошень:".format(quantity),
            reply_markup=_supplier_keyboard(suppliers),
        )
        return

    if operation == "s":
        suppliers = context.user_data.get("batch_suppliers") or []
        try:
            supplier = suppliers[int(parts[2])]
            quantity = context.user_data["batch_quantity"]
        except (IndexError, KeyError, ValueError):
            await query.edit_message_text("Список застарів. Натисни «📦 Пакет оголошень» ще раз.")
            return
        try:
            job_ids = await asyncio.to_thread(enqueue_supplier, supplier, quantity)
        except Exception as error:
            logging.exception("Batch enqueue for supplier failed")
            await query.edit_message_text("Не зміг поставити оголошення в чергу: {}".format(str(error)[:250]))
            return
        await _start_jobs(context, chat_id, job_ids, query.message.message_id)
        return

    if operation == "retry":
        active_ids = context.user_data.get("batch_active_job_ids", [])
        failed = [
            job["article"] for job in _jobs_for_ids(active_ids, db_path=db.DB_PATH)
            if job["status"] == "error"
        ]
        if not failed:
            await query.edit_message_text("Помилок для повтору немає.")
            return
        job_ids = await asyncio.to_thread(enqueue_articles, failed)
        await _start_jobs(context, chat_id, job_ids, query.message.message_id)
        return

    if operation == "ready":
        all_jobs = _jobs_for_ids(
            context.user_data.get("batch_job_ids", []), db_path=db.DB_PATH,
        )
        articles = [job["article"] for job in all_jobs if job["status"] == "ready"]
        listings = db.listings_by_articles(articles, db_path=db.DB_PATH)
        chunks = _batch_result_chunks(listings, show_ready=True)
        await query.edit_message_text(chunks[0], reply_markup=_result_keyboard(listings))
        for chunk in chunks[1:]:
            await B.say(context, chat_id, chunk, kind="sticky")
        return

    if operation == "apply":
        all_jobs = _jobs_for_ids(
            context.user_data.get("batch_job_ids", []), db_path=db.DB_PATH,
        )
        articles = [job["article"] for job in all_jobs if job["status"] == "ready"]
        listings = db.listings_by_articles(articles, db_path=db.DB_PATH)
        pending = [
            item for item in listings
            if item["price"] is not None and item["price_status"] == "suggested"
        ]
        if not pending:
            await query.edit_message_text("Немає запропонованих цін для запису.")
            return
        runtime, _ = _runtime()
        applied, failures = [], []
        for item in pending:
            try:
                await asyncio.to_thread(
                    runtime.write_sell_price, item["article"], item["price"],
                )
                db.set_listing_price_status(
                    item["article"], item["platform"], "applied", db_path=db.DB_PATH,
                )
                applied.append(item["article"])
            except Exception as error:
                logging.exception("Could not apply price for %s", item["article"])
                failures.append("{}: {}".format(item["article"], str(error)[:160]))
        message = "✅ Застосовано цін: {}".format(len(applied))
        if failures:
            message += "\nНе вдалося:\n" + "\n".join(failures)
        remaining = db.listings_by_articles(articles, db_path=db.DB_PATH)
        await query.edit_message_text(
            message,
            reply_markup=_result_keyboard(remaining),
        )
        return

    if operation in ("fill", "more"):
        await _fill_ready_on_shafa(context, query, chat_id)
        return

    if operation == "next":
        await _next_on_shafa(context, query, chat_id)
        return

    if operation == "published":
        article = context.user_data.get("shafa_current_article")
        if not article:
            await query.edit_message_text("Немає оголошення, яке можна позначити опублікованим.")
            return
        updated = db.set_listing_status(
            article, "shafa", "published", expected_status="filled", db_path=db.DB_PATH,
        )
        if not updated:
            await query.edit_message_text("Це оголошення вже оброблено або його більше немає.")
            return
        await query.edit_message_text(
            "✅ Позначено опублікованим: {}".format(article),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🚀 Заповнити всі готові", callback_data="bt:fill"),
            ]]),
        )


def _shafa_module():
    import shafa

    return shafa


def _package_ready_listings(context, db_path=db.DB_PATH):
    jobs = _jobs_for_ids(context.user_data.get("batch_job_ids", []), db_path=db_path)
    articles = list(dict.fromkeys(
        job["article"] for job in jobs if job["status"] == "ready" and job["article"]
    ))
    return [
        item for item in db.listings_by_articles(articles, db_path=db_path)
        if item["status"] == "ready"
    ]


def _shafa_data_for_listing(record, runtime, bot_module):
    candidates, _ = runtime.find_candidates(record["article"])
    article_key = bot_module.norm_article(record["article"])
    group = next(
        (candidate for candidate in candidates
         if bot_module.norm_article(candidate["article"]) == article_key),
        None,
    )
    if group is None:
        raise ValueError("Товар не знайдено на складі: {}".format(record["article"]))
    product = runtime.build_product(group)
    photos = runtime.saved_photos(product["article"])
    listing = runtime.make_listing(product, None, photos, reuse_saved=True)
    if record["title"]:
        listing["title"] = record["title"]
    data = runtime.shafa_data({
        "product": product, "listing": listing, "photos": photos, "price": record["price"],
    })
    data["price"] = record["price"]
    return data


def _required_shafa_fields(page):
    return page.evaluate(
        """() => {
          const visible = el => {
            const r = el.getBoundingClientRect(), s = getComputedStyle(el);
            return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
          };
          const label = el => {
            const linked = el.labels && el.labels[0];
            return (linked && linked.innerText || el.getAttribute('aria-label') ||
              el.getAttribute('placeholder') || el.getAttribute('name') || 'невідоме поле')
              .trim().replace(/\\s+/g, ' ');
          };
          const missing = [];
          document.querySelectorAll('input, textarea, select, [role=combobox]').forEach(el => {
            if (!visible(el) || ['hidden', 'submit', 'button'].includes(el.type)) return;
            const required = el.required || el.getAttribute('aria-required') === 'true';
            const invalid = el.getAttribute('aria-invalid') === 'true' || el.matches(':invalid');
            if (!required && !invalid) return;
            let empty = el.type === 'checkbox' ? !el.checked : (el.value || '').trim() === '';
            if (el.type === 'radio' && el.name) {
              const group = [...document.querySelectorAll('input[type=radio]')]
                .filter(item => item.name === el.name);
              empty = !group.some(item => item.checked);
            }
            if (empty || invalid) missing.push(label(el));
          });
          return [...new Set(missing)];
        }"""
    )


def _fill_shafa_page(record, page, runtime, bot_module, shafa, status_callback):
    data = _shafa_data_for_listing(record, runtime, bot_module)
    shafa._open_add_form(page, status_callback)
    if not shafa._wait_for_form(page, status_callback):
        raise RuntimeError("форма Shafa не відкрилася")
    report = []
    shafa.fill_form(page, data, report)
    try:
        required_missing = _required_shafa_fields(page)
    except Exception:
        logging.exception("Could not inspect required Shafa fields")
        required_missing = ["не вдалося перевірити автоматично"]
    updated = db.set_listing_status(
        record["article"], "shafa", "filled",
        expected_status="ready", db_path=db.DB_PATH,
    )
    if not updated:
        raise RuntimeError("статус оголошення вже змінився")
    return report, required_missing


def _schedule_thread_coro(loop, coroutine):
    try:
        return asyncio.run_coroutine_threadsafe(coroutine, loop)
    except RuntimeError:
        coroutine.close()
        return None


def _shafa_batch_worker(session):
    shafa = session["shafa"]
    context = session["context"]
    chat_id = session["chat_id"]
    loop = session["loop"]
    work_queue = session["queue"]
    B = _bot()
    runtime = bot_module = None

    def say(text, parse_mode=None):
        _schedule_thread_coro(
            loop,
            B.say(context, chat_id, text, kind="sticky", parse_mode=parse_mode),
        )

    def update_message(text, markup=None):
        _schedule_thread_coro(
            loop,
            _edit_progress(
                context, chat_id, session["message_id"], text, reply_markup=markup,
            ),
        )

    try:
        from playwright.sync_api import sync_playwright

        runtime, bot_module = _runtime()
        with sync_playwright() as playwright:
            browser_context = shafa._launch(playwright, False)
            blank_pages = [page for page in browser_context.pages if page.url == "about:blank"]
            idle_since = time.time()
            opened_tab = False
            while True:
                try:
                    records = work_queue.get(timeout=1)
                except queue.Empty:
                    if not browser_context.pages or time.time() - idle_since >= shafa.HOLD_SECONDS:
                        break
                    continue
                if records is None:
                    work_queue.task_done()
                    break

                filled_count = 0
                failed_count = 0
                for record in records:
                    article = record["article"]
                    try:
                        if opened_tab:
                            time.sleep(random.uniform(5, 10))
                        page = blank_pages.pop(0) if blank_pages else browser_context.new_page()
                        opened_tab = True
                        status = lambda text, article=article: say(
                            "{}: {}".format(article, text)
                        )
                        report, required_missing = _fill_shafa_page(
                            record, page, runtime, bot_module, shafa, status,
                        )
                        filled_count += 1
                        report_text = "<b>{}</b>\n{}".format(
                            html.escape(article),
                            shafa.report_text({"error": "", "report": report}),
                        )
                        if required_missing:
                            report_text += "\n\n⚠️ Обов'язкові поля вручну: {}".format(
                                html.escape(", ".join(required_missing)),
                            )
                        say(report_text, parse_mode="HTML")
                    except Exception as error:
                        logging.exception("Could not fill Shafa form for %s", article)
                        failed_count += 1
                        say("❌ {}: {}".format(
                            article, str(error)[:200],
                        ))
                    finally:
                        with _SHAFA_BATCH_SESSION_GUARD:
                            session["pending"].discard(article)
                    idle_since = time.time()

                work_queue.task_done()
                remaining = _package_ready_listings(
                    SimpleNamespace(user_data={
                        "batch_job_ids": session["job_ids"],
                    }),
                    db_path=db.DB_PATH,
                )
                keyboard = InlineKeyboardMarkup([[
                    InlineKeyboardButton("Ще 5", callback_data="bt:more"),
                ]]) if remaining else None
                update_message(
                    "✅ Заповнено: {} з {}.\nПомилок: {}.\nЩе готові: {}".format(
                        filled_count, len(records), failed_count, len(remaining),
                    ),
                    keyboard,
                )
    except Exception as error:
        logging.exception("Shafa batch browser session failed")
        say("Не вдалося продовжити заповнення Shafa: {}".format(str(error)[:200]))
    finally:
        try:
            shafa._lock.release()
        except RuntimeError:
            pass
        global _SHAFA_BATCH_SESSION
        with _SHAFA_BATCH_SESSION_GUARD:
            if _SHAFA_BATCH_SESSION is session:
                _SHAFA_BATCH_SESSION = None


def _start_shafa_batch(records, context, chat_id, message_id, job_ids, shafa, loop):
    global _SHAFA_BATCH_SESSION
    with _SHAFA_BATCH_SESSION_GUARD:
        if _SHAFA_BATCH_SESSION and _SHAFA_BATCH_SESSION["thread"].is_alive():
            session = _SHAFA_BATCH_SESSION
            queued = []
            for record in records:
                article = record["article"]
                if article in session["pending"]:
                    continue
                session["pending"].add(article)
                queued.append(record)
            if queued:
                session["queue"].put(queued)
            session["job_ids"] = list(dict.fromkeys(session["job_ids"] + list(job_ids)))
            session["message_id"] = message_id
            return True

        if not shafa._lock.acquire(blocking=False):
            return False
        work_queue = queue.Queue()
        work_queue.put(records)
        session = {
            "shafa": shafa,
            "context": context,
            "chat_id": chat_id,
            "message_id": message_id,
            "loop": loop,
            "queue": work_queue,
            "pending": {record["article"] for record in records},
            "job_ids": list(job_ids),
        }
        thread = threading.Thread(target=_shafa_batch_worker, args=(session,), daemon=True)
        session["thread"] = thread
        _SHAFA_BATCH_SESSION = session
        try:
            thread.start()
        except Exception:
            _SHAFA_BATCH_SESSION = None
            shafa._lock.release()
            raise
        return True


async def _fill_ready_on_shafa(context, query, chat_id):
    listings = _package_ready_listings(context, db_path=db.DB_PATH)
    if not listings:
        await query.edit_message_text("Немає повністю готових оголошень.")
        return

    shafa = _shafa_module()
    if not shafa.playwright_ok():
        await query.edit_message_text(
            "Не встановлено Playwright. Встанови його, щоб відкрити Shafa.",
        )
        return
    records = listings[:5]
    job_ids = context.user_data.get("batch_job_ids", [])
    session = _SHAFA_BATCH_SESSION
    if session and session["thread"].is_alive():
        records = [
            item for item in listings if item["article"] not in session["pending"]
        ][:5]
        if not records:
            await query.edit_message_text("Оголошення вже готуються у вкладках Shafa.")
            return

    loop = asyncio.get_running_loop()
    started = _start_shafa_batch(
        records, context, chat_id, query.message.message_id, job_ids, shafa, loop,
    )
    if not started:
        await query.edit_message_text("Вікно Shafa вже відкрите. Закрий його й спробуй ще раз.")
        return
    await query.edit_message_text(
        "Відкриваю вкладки Shafa для {} оголошень. Публікуй вручну.".format(len(records)),
        reply_markup=None,
    )


async def _next_on_shafa(context, query, chat_id):
    B = _bot()
    db.init_db(db.DB_PATH)
    record = db.oldest_listing(db_path=db.DB_PATH)
    if record is None:
        await query.edit_message_text("Усі оголошення з пакета вже оброблені")
        return

    try:
        shafa = _shafa_module()
        if not shafa.playwright_ok():
            await query.edit_message_text(
                "Не встановлено Playwright. Встанови його, щоб відкрити Shafa у браузері.",
                reply_markup=_shafa_actions(),
            )
            return

        runtime, bot_module = _runtime()
        candidates, _ = await asyncio.to_thread(runtime.find_candidates, record["article"])
        article_key = bot_module.norm_article(record["article"])
        group = next(
            (candidate for candidate in candidates
             if bot_module.norm_article(candidate["article"]) == article_key),
            None,
        )
        if group is None:
            raise ValueError("Товар не знайдено на складі: {}".format(record["article"]))
        product = runtime.build_product(group)
        photos = runtime.saved_photos(product["article"])
        box = None
        listing = await asyncio.to_thread(
            runtime.make_listing, product, box, photos, reuse_saved=True,
        )
        if record["title"]:
            listing["title"] = record["title"]
        ad = {"product": product, "listing": listing, "photos": photos, "price": record["price"]}
        data = runtime.shafa_data(ad)
        data["price"] = record["price"]
        if not photos:
            await B.say(
                context, chat_id, "⚠️ Немає фото, додай у вікні вручну.",
                kind="flash", seconds=20,
            )
        if record["price"] is None:
            await B.say(
                context, chat_id, "⚠ ціни немає",
                kind="flash", seconds=20,
            )

        loop = asyncio.get_running_loop()

        def send(text):
            asyncio.run_coroutine_threadsafe(
                B.say(context, chat_id, text, kind="flash", seconds=25, parse_mode="HTML"), loop,
            )

        def final(report):
            asyncio.run_coroutine_threadsafe(
                B.say(context, chat_id, shafa.report_text(report), kind="sticky", parse_mode="HTML"), loop,
            )

        await B.say(
            context, chat_id,
            "🌐 Відкриваю оголошення у видимому вікні Shafa. Перевір форму й опублікуй вручну.",
            kind="flash", seconds=15,
        )
        if shafa.start(data, send, final) is None:
            await query.edit_message_text(
                "Вікно Shafa вже відкрите або не запустилося. Закрий його й спробуй ще раз.",
                reply_markup=_shafa_actions(),
            )
            return
        updated = db.set_listing_status(
            record["article"], "shafa", "filled",
            expected_status="ready", db_path=db.DB_PATH,
        )
        if not updated:
            await query.edit_message_text(
                "Вікно Shafa відкрилося, але оголошення вже було оброблене.",
            )
            return
        context.user_data["shafa_current_article"] = record["article"]
        await query.edit_message_text(
            "Відкрито у Shafa: {}".format(record["article"]),
            reply_markup=_shafa_actions(),
        )
    except Exception as error:
        logging.exception("Could not open batch listing in Shafa")
        await query.edit_message_text("Не вдалося відкрити Shafa: {}".format(str(error)[:250]))
