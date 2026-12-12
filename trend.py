"""📈 Вигідні моделі: бот сам оцінює, які моделі зі складу зараз найходовіші.

Що рахує код (точно): сезон за поточним місяцем і те, скільки ходових розмірів є на складі.
Що оцінює Gemini (з пам'яті моделі, тому це припущення): тренд моделі, силу бренду, у які місяці
модель найкраще продається, які розміри в Україні ходові. Оцінки кешуються на місяць."""
import asyncio
import html
import json
import logging
import os
import tempfile
import threading
from datetime import date

import ads

B = None                      # модуль bot.py, його підставляє init()
PROMPT_VERSION = 1            # піднімай, коли міняєш prompt: старі оцінки перестануть підходити
BATCH = 8                     # стільки моделей в одному запиті
MAX_NEW_PER_RUN = 24          # стільки нових моделей оцінюємо за одне натискання (3 запити)
MAX_OUTPUT_TOKENS = 8192      # окремий ліміт відповіді для цієї функції: «роздуми» Gemini теж рахуються
TOP = 10
MIN_SIZES = 3                 # беремо лише моделі, де в наявності більше 2 розмірів
NO_SUPPLIER = "(без постачальника)"
LOW_CONFIDENCE_FACTOR = 0.8   # бал моделі, у якій ШІ не впевнений, зменшується на 20 %
WEIGHTS = {"trend": 0.35, "season": 0.25, "sizes": 0.25, "brand": 0.15}
MONTHS = ["січні", "лютому", "березні", "квітні", "травні", "червні", "липні", "серпні", "вересні",
          "жовтні", "листопаді", "грудні"]
MAX_CACHE = 1500

_lock = threading.Lock()


def init(bot_module):
    global B
    B = bot_module


# ---------------------------------------------------------------- допоміжне

def _nsz(x):
    """Розмір до єдиного вигляду: «42,0» і 42 це те саме, «m» і «M» теж."""
    s = str(x).strip().replace(",", ".").upper()
    try:
        return f"{float(s):g}"
    except ValueError:
        return s


def _norm(s):
    return " ".join(str(s).lower().split())


def _cache_path():
    return os.path.join(os.path.dirname(ads.folder_for("x")), "trend_cache.json")


def _cache_load():
    try:
        with open(_cache_path(), encoding="utf-8") as f:
            data = json.load(f)
        entries = data.get("entries")
        return entries if isinstance(entries, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def _cache_save(entries):
    """Атомарно; збій запису не ламає роботу."""
    path, tmp = _cache_path(), None
    try:
        while len(entries) > MAX_CACHE:
            entries.pop(next(iter(entries)))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix="trend.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "entries": entries}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
        tmp = None
    except (OSError, TypeError, ValueError):
        logging.warning("не вдалося зберегти кеш оцінок моделей", exc_info=True)
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def cache_key(group, month_id):
    return f"{PROMPT_VERSION}|{month_id}|{B.norm_article(group['article'])}|{_norm(group['model'])}"


# ---------------------------------------------------------------- склад -> моделі

def _supplier(it):
    return it.get("supplier") or NO_SUPPLIER


def group_stock(items, supplier=None, min_sizes=1):
    """Моделі, які є в наявності (кількість більше 0), з розмірами й найнижчим закупом.
    supplier: рахуємо лише рядки цього постачальника. min_sizes: пропускаємо моделі з меншою кількістю розмірів."""
    groups = {}
    for it in items:
        if it["qty"] <= 0 or not it["article"]:
            continue
        if supplier is not None and _supplier(it) != supplier:
            continue
        g = groups.setdefault(B.norm_article(it["article"]),
                              {"article": it["article"], "model": it["model"], "sizes": [], "buy_min": 0})
        if not g["model"]:
            g["model"] = it["model"]
        sz = _nsz(it["size"]) if it["size"] else ""
        if sz and sz not in g["sizes"]:
            g["sizes"].append(sz)
        buy = B.money(it["buy"]) if it["buy"] else 0
        if buy and (not g["buy_min"] or buy < g["buy_min"]):
            g["buy_min"] = buy
    for g in groups.values():
        g["sizes"].sort(key=lambda s: (0, float(s)) if s.replace(".", "", 1).isdigit() else (1, s))
    return {k: g for k, g in groups.items() if len(g["sizes"]) >= min_sizes}


def list_suppliers(items):
    """[(постачальник, скільки його моделей мають понад 2 розміри)], найбільші спершу."""
    names = {_supplier(it) for it in items if it["qty"] > 0 and it["article"]}
    out = [(n, len(group_stock(items, n, MIN_SIZES))) for n in names]
    return sorted([x for x in out if x[1]], key=lambda x: (-x[1], x[0]))


# ---------------------------------------------------------------- Gemini

def build_prompt(batch, today):
    lines = [f'{i + 1}. id="{g["article"]}", назва: {g["model"] or "невідома"}, '
             f'розміри на складі (EU): {", ".join(g["sizes"]) or "невідомо"}' for i, g in enumerate(batch)]
    return f"""Ти помічник продавця взуття й одягу в Україні (маркетплейс Shafa, продаж по Україні).
Сьогодні {today.strftime('%d.%m.%Y')}. Оціни кожну модель зі списку для продажу в Україні зараз.

{chr(10).join(lines)}

Поверни JSON-масив, по одному об'єкту на кожну модель, у тому ж порядку:
{{"id": "<id як у списку>",
 "gender": "men" | "women" | "kids" | "unisex",
 "trend": ціле 1-5 (1 майже не купують, 3 середній попит, 5 дуже гарячий попит зараз),
 "brand": ціле 1-5 (наскільки бренд упізнаваний і популярний в Україні),
 "brand_country": "бренд і країна, коротко, наприклад «Nike, США»",
 "best_months": [номери місяців 1-12, у яких цей товар продається найкраще; порожній масив, якщо попит однаковий весь рік],
 "popular_sizes": [найходовіші розміри цього товару в Україні, у тій самій системі, що й розміри зі складу (EU для взуття, літери для одягу)],
 "confidence": "low" | "medium" | "high" (наскільки ти впевнений, що знаєш цю модель),
 "reason": "до 10 слів українською, чому така оцінка"}}

Правила: не вигадуй. Якщо не знаєш модель, став confidence "low" і trend 3. Відповідай тільки JSON."""


def validate(raw):
    """Перевіряє одну оцінку від Gemini. Повертає чисту оцінку або None."""
    if not isinstance(raw, dict):
        return None
    try:
        trend, brand = int(raw["trend"]), int(raw["brand"])
        months = [int(m) for m in (raw.get("best_months") or [])]
        sizes = [_nsz(s) for s in (raw.get("popular_sizes") or [])]
    except (KeyError, TypeError, ValueError):
        return None
    if not (1 <= trend <= 5 and 1 <= brand <= 5) or any(not 1 <= m <= 12 for m in months) or not sizes:
        return None
    if raw.get("confidence") not in ("low", "medium", "high"):
        return None
    return {"trend": trend, "brand": brand, "best_months": sorted(set(months)), "popular_sizes": sizes[:15],
            "gender": str(raw.get("gender") or "")[:10], "confidence": raw["confidence"],
            "brand_country": str(raw.get("brand_country") or "")[:60], "reason": str(raw.get("reason") or "")[:160]}


def ask_batch(batch, today):
    """Один запит до Gemini на кілька моделей. Повертає {id: оцінка} лише для валідних відповідей."""
    prompt = build_prompt(batch, today)
    data = ads.gemini_try(ads.model_chain("GEMINI_MODEL", "gemini-3.8-flash"), [{"text": prompt}], json_mode=True,
                          max_tokens=int(ads.cfg("TREND_MAX_OUTPUT_TOKENS", MAX_OUTPUT_TOKENS)))
    cands = data.get("candidates") or []
    if cands and cands[0].get("finishReason") not in (None, "STOP"):
        raise ads.AdError("Gemini обрізав відповідь. Спробуй ще раз; якщо повторюється, напиши мені.")
    parsed = ads.parse_json(ads.reply_text(data))
    if isinstance(parsed, dict):
        parsed = parsed.get("models") or parsed.get("items") or []
    out = {}
    if isinstance(parsed, list):
        for raw in parsed:
            ok = validate(raw)
            if ok and isinstance(raw, dict) and raw.get("id") is not None:
                out[B.norm_article(str(raw["id"]))] = ok
    return out


# ---------------------------------------------------------------- оцінка й рейтинг

def season_score(best_months, month):
    if not best_months:
        return 0.6, "круглий рік"
    if month in best_months:
        return 1.0, "зараз сезон"
    if any(((month + k - 1) % 12) + 1 in best_months for k in (1, 2)):
        return 0.7, "сезон скоро"
    if ((month - 2) % 12) + 1 in best_months:
        return 0.4, "сезон закінчується"
    return 0.2, "не сезон"


def size_coverage(stock_sizes, popular):
    pop = list(dict.fromkeys(popular))
    have = [s for s in pop if s in set(stock_sizes)]
    return have, len(pop), (len(have) / len(pop) if pop else 0.5)


def score(entry, group, month):
    s_season, s_label = season_score(entry["best_months"], month)
    have, total, frac = size_coverage(group["sizes"], entry["popular_sizes"])
    parts = {"trend": (entry["trend"] - 1) / 4, "season": s_season, "sizes": min(1.0, frac * 1.25),
             "brand": (entry["brand"] - 1) / 4}
    raw = sum(WEIGHTS[k] * v for k, v in parts.items())
    if entry["confidence"] == "low":          # Gemini не знає модель: його «тренд» мало чого вартий
        raw *= LOW_CONFIDENCE_FACTOR
    total_score = round(100 * raw)
    return {"score": total_score, "season_label": s_label, "have": have, "pop_total": total}


def rank(items, today=None, supplier=None):
    """Рейтинг моделей (одного постачальника, якщо задано), де в наявності понад 2 розміри.
    У Gemini оцінюється не більше MAX_NEW_PER_RUN нових моделей за раз."""
    today = today or date.today()
    month_id = today.strftime("%Y-%m")
    groups = group_stock(items, supplier, MIN_SIZES)
    with _lock:
        cache = _cache_load()
    todo = [g for g in groups.values() if cache_key(g, month_id) not in cache]
    todo.sort(key=lambda g: (-len(g["sizes"]), g["model"]))     # спершу моделі з найширшим розмірним рядом
    todo = todo[:MAX_NEW_PER_RUN]
    error = ""
    for i in range(0, len(todo), BATCH):
        batch = todo[i:i + BATCH]
        try:
            got = ask_batch(batch, today)
        except ads.AdError as e:
            error = str(e)
            break
        with _lock:
            cache = _cache_load()
            for g in batch:
                entry = got.get(B.norm_article(g["article"]))
                if entry:
                    cache[cache_key(g, month_id)] = entry
            _cache_save(cache)
    with _lock:
        cache = _cache_load()
    rows = []
    for k, g in groups.items():
        entry = cache.get(cache_key(g, month_id))
        if entry:
            rows.append({"group": g, "entry": entry, **score(entry, g, today.month)})
    rows.sort(key=lambda r: (-r["score"], r["group"]["model"]))
    return {"rows": rows, "assessed": len(rows), "total": len(groups), "error": error, "month": today.month,
            "supplier": supplier}


def esc(s):
    return html.escape(str(s), quote=False)


def format_report(res):
    who = f" · {esc(res['supplier'])}" if res.get("supplier") else ""
    if not res["total"]:
        return f"📈 Немає моделей, де в наявності більше 2 розмірів{who}. Оцінювати нічого."
    lines = [f"📈 <b>Вигідні моделі</b>{who} (оцінка на {MONTHS[res['month'] - 1]})",
             "<i>Сезон і розміри перевіряє бот. Тренд, бренд і ходові розміри це оцінка Gemini з пам'яті моделі, "
             "а не факт. Перевіряй перед закупівлею.</i>", ""]
    for n, r in enumerate(res["rows"][:TOP], 1):
        g, e = r["group"], r["entry"]
        sizes = f"розмірів у наявності {len(g['sizes'])} · ходових {len(r['have'])} з {r['pop_total']}" + (f" ({', '.join(r['have'])})" if r["have"] else "")
        buy = f" · закуп від {g['buy_min']}₴" if g["buy_min"] else ""
        warn = " ⚠️ ШІ не впевнений у цій моделі" if e["confidence"] == "low" else ""
        brand = f"{esc(e['brand_country'])}. " if e["brand_country"] else ""
        lines += [f"{n}. <b>{esc(g['model'] or g['article'])}</b> · {esc(g['article'])}: <b>{r['score']}</b>/100",
                  f"   тренд {e['trend']}/5 · бренд {e['brand']}/5 · {r['season_label']} · {sizes}",
                  f"   <i>{brand}{esc(e['reason'])}</i>{buy}{warn}", ""]
    if not res["rows"]:
        lines.append("Не вдалося оцінити жодної моделі.")
    lines.append(f"Оцінено {res['assessed']} із {res['total']} моделей (лише ті, де понад 2 розміри). "
                 "Рейтинг тільки серед оцінених.")
    if res["error"]:
        lines.append("⚠️ " + esc(res["error"]))
    return "\n".join(lines)


# ---------------------------------------------------------------- Telegram

def _kb_suppliers(suppliers):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    rows = [[InlineKeyboardButton(f"{name} ({n})", callback_data=f"tr:s:{i}")] for i, (name, n) in enumerate(suppliers[:40])]
    rows.append([B.CANCEL_BTN])
    return InlineKeyboardMarkup(rows)


def _kb_report(idx, left):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    rows = []
    if left:
        rows.append([InlineKeyboardButton(f"➕ Оцінити ще {min(left, MAX_NEW_PER_RUN)}", callback_data=f"tr:s:{idx}")])
    rows.append([InlineKeyboardButton("📋 Інший постачальник", callback_data="tr:p:0")])
    rows.append([InlineKeyboardButton("📚 Збережені звіти", callback_data="pk:list:0")])
    rows.append([B.CANCEL_BTN])
    return InlineKeyboardMarkup(rows)


async def _show_picker(context, chat_id):
    items, _cols = await asyncio.to_thread(B.load_stock)
    suppliers = list_suppliers(items)
    if not suppliers:
        await B.say(context, chat_id, "📈 Немає моделей, де в наявності більше 2 розмірів.", kind="flash", seconds=10)
        return
    context.user_data["trend_suppliers"] = [name for name, _n in suppliers[:40]]
    await B.say(context, chat_id,
                "📈 <b>Вигідні моделі</b>\nОбери постачальника. У дужках: скільки його моделей мають "
                "у наявності більше 2 розмірів (лише їх і оцінюю).",
                kind="sticky", parse_mode="HTML", reply_markup=_kb_suppliers(suppliers))


async def _job(context, chat_id, idx, name):
    try:
        items, _cols = await asyncio.to_thread(B.load_stock)
        res = await asyncio.to_thread(rank, items, None, name)
        import reports
        await asyncio.to_thread(
            reports.save_report, "trend", f"Вигідні моделі: {name}", name,
            [{"article": r["group"]["article"], "model": r["group"]["model"], "score": r["score"]}
             for r in res["rows"]],
        )
        left = res["total"] - res["assessed"]
        await B.clear(context, "sticky")
        await B.say(context, chat_id, format_report(res), kind="sticky", parse_mode="HTML",
                    reply_markup=_kb_report(idx, 0 if res["error"] else left), **ads.NOPREVIEW)
    except Exception as e:
        logging.exception("trend error")
        await B.say(context, chat_id, f"Помилка: {str(e)[:300]}", kind="flash", seconds=20)
    finally:
        context.user_data["trend_busy"] = False


async def start(update, context):
    chat_id = update.effective_chat.id
    try:
        await _show_picker(context, chat_id)
    except Exception as e:
        logging.exception("trend picker error")
        await B.say(context, chat_id, f"Не зміг прочитати склад: {str(e)[:300]}", kind="flash", seconds=20)


async def on_button(update, context, parts):
    q = update.callback_query
    chat_id = q.message.chat_id
    await B.safe_answer(q)
    op = parts[1] if len(parts) > 1 else ""
    if op == "p":                                   # інший постачальник
        await B.clear(context, "sticky")
        await start(update, context)
        return
    if op != "s":
        return
    names = context.user_data.get("trend_suppliers") or []
    try:
        idx = int(parts[2])
        name = names[idx]
    except (IndexError, ValueError):
        await B.say(context, chat_id, "Список застарів. Натисни «📈 Вигідні моделі» ще раз.", kind="flash", seconds=8)
        return
    if context.user_data.get("trend_busy"):
        await B.say(context, chat_id, "Оцінка вже йде, зачекай.", kind="flash", seconds=5)
        return
    context.user_data["trend_busy"] = True
    await B.say(context, chat_id, f"⏳ Оцінюю моделі: {name} (до хвилини)…", kind="flash", seconds=8)
    B.spawn(_job(context, chat_id, idx, name))
