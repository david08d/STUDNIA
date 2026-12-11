import asyncio
import logging
import re
import threading
import time

import db


MAX_CONCURRENT_JOBS = 2
GEMINI_REQUEST_INTERVAL = 2.0
MAX_429_RETRIES = 3
RETRY_DELAY_SECONDS = 2.0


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
                       listing_generator=None):
    jobs = [
        job for job in db.jobs_by_status("queued", db_path=db_path)
        if job["kind"] == "listing"
    ]
    if not jobs:
        return {"ready": 0, "error": 0}

    runtime, bot_module = _runtime()
    generator = listing_generator or runtime.make_listing
    request_lock = threading.Lock()
    last_request = [None]
    queue = asyncio.Queue()
    results = {"ready": 0, "error": 0}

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
            finally:
                queue.task_done()

    await asyncio.gather(*(worker() for _ in range(worker_count)))
    return results
