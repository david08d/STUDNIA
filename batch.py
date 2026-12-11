import asyncio
import inspect
import logging
import re
import threading
import time

import db
from telegram import InlineKeyboardButton, InlineKeyboardMarkup


MAX_CONCURRENT_JOBS = 2
GEMINI_REQUEST_INTERVAL = 2.0
MAX_429_RETRIES = 3
RETRY_DELAY_SECONDS = 2.0
B = None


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


async def _make_listing(article, runtime, bot_module, generator, request_lock, last_request):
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
    box = runtime.ai_cache_last_box(product["article"])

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
            return await asyncio.to_thread(paced_call)
        except Exception as error:
            if getattr(error, "code", None) != 429 or retries >= MAX_429_RETRIES:
                raise
            retries += 1
            await asyncio.sleep(RETRY_DELAY_SECONDS)


async def process_jobs(db_path=db.DB_PATH, max_concurrent=MAX_CONCURRENT_JOBS,
                       listing_generator=None, job_ids=None, progress_callback=None):
    wanted_ids = set(job_ids) if job_ids is not None else None
    jobs = [
        job for job in db.jobs_by_status("queued", db_path=db_path)
        if job["kind"] == "listing" and (wanted_ids is None or job["id"] in wanted_ids)
    ]
    if not jobs:
        return {"ready": 0, "error": 0}

    runtime, bot_module = _runtime()
    generator = listing_generator or runtime.make_listing
    request_lock = threading.Lock()
    last_request = [None]
    progress_lock = asyncio.Lock()
    queue = asyncio.Queue()
    results = {"ready": 0, "error": 0}

    async def notify_progress():
        if progress_callback is None:
            return
        async with progress_lock:
            progress = dict(results)
            progress.update(completed=results["ready"] + results["error"], total=len(jobs))
            try:
                callback_result = progress_callback(progress)
                if inspect.isawaitable(callback_result):
                    await callback_result
            except Exception:
                logging.exception("Batch progress update failed")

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
                    listing = await _make_listing(
                        job["article"], runtime, bot_module, generator,
                        request_lock, last_request,
                    )
                    db.upsert_listing(
                        job["article"], "shafa", "ready",
                        listing["title"], listing.get("price"), db_path=db_path,
                    )
                    db.set_job_status(job["id"], "ready", db_path=db_path)
                    results["ready"] += 1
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
    ready = any(job["status"] == "ready" for job in all_jobs)
    rows = []
    if errors:
        rows.append([InlineKeyboardButton("🔁 Повторити помилки", callback_data="bt:retry")])
    if ready:
        rows.append([InlineKeyboardButton("Показати готові", callback_data="bt:ready")])
    keyboard = InlineKeyboardMarkup(rows) if rows else None
    try:
        await _edit_progress(
            context, chat_id, message_id,
            _progress_text(completed, total, errors), reply_markup=keyboard,
        )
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
            job["article"] for job in _jobs_for_ids(active_ids)
            if job["status"] == "error"
        ]
        if not failed:
            await query.edit_message_text("Помилок для повтору немає.")
            return
        job_ids = await asyncio.to_thread(enqueue_articles, failed)
        await _start_jobs(context, chat_id, job_ids, query.message.message_id)
        return

    if operation == "ready":
        all_jobs = _jobs_for_ids(context.user_data.get("batch_job_ids", []))
        articles = [job["article"] for job in all_jobs if job["status"] == "ready"]
        listings = db.listings_by_articles(articles)
        lines = ["Готові оголошення:"]
        lines.extend("{}: {}".format(item["article"], item["title"] or "—") for item in listings)
        await query.edit_message_text("\n".join(lines)[:4000])
