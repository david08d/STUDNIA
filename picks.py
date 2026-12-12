"""🎯 Підбір моделей під запит клієнта + збереження звітів + пакетне виставлення зі звіту.

Приклад запиту: «клієнту розмір 42, на зиму, водонепроникні, nike, до 3000».
Що робить код (без токенів): розбір запиту, фільтр складу за розміром / бюджетом / назвою, рейтинг, збереження звіту.
Що може запитати в Gemini: сезон, водонепроникність, стать моделі. Це кешується в sklad.db назавжди (за артикулом),
тому одна модель коштує один запит за все життя. Спершу беруться дані, які вже є в кеші оголошень (ads).
"""
import asyncio
import html
import logging
import re

import reports

PROMPT_VERSION = 1
BATCH = 8
MAX_NEW_ATTRS = 24            # стільки нових моделей за один запит до Gemini (3 виклики)
SEASON_WORDS = (("winter", r"зим"), ("summer", r"літ"), ("demi", r"демісезон|осін|весн"), ("all", r"всесезон"))
FEATURE_WORDS = (("waterproof", r"водонепрон|мембран|gore|гортекс|від дощу|вологост"), ("insulated", r"утепл|хутр|тепл"))
GENDER_WORDS = (("men", r"чолов"), ("women", r"жіноч|дівч"), ("kids", r"дитяч|дітям|хлопч"), ("unisex", r"унісекс"))
SEASON_UA = {"winter": "зима", "summer": "літо", "demi": "демісезон", "all": "всесезон"}
B = None                      # bot.py
BATCH_MODULE = None           # batch.py
_STOP = {"gore", "tex", "goretex", "для", "the"}


def init(bot_module, batch_module):
    global B, BATCH_MODULE
    B, BATCH_MODULE = bot_module, batch_module


# ---------------------------------------------------------------- розбір запиту (без ШІ)

def _num(s):
    return int(re.sub(r"\D", "", s))


def parse_request(text):
    low = " " + str(text).lower().replace("ё", "е") + " "
    req = {"sizes": [], "seasons": [], "features": [], "gender": "", "max_buy": 0, "keywords": []}
    for a, b in re.findall(r"(?<!\d)(3[4-9]|4\d|50)\s*[-–]\s*(3[4-9]|4\d|50)(?!\d)", low):
        a, b = int(a), int(b)
        if 0 < b - a <= 6:
            req["sizes"] += [str(x) for x in range(a, b + 1)]
        low = low.replace(f"{a}-{b}", " ").replace(f"{a}–{b}", " ")
    req["sizes"] += [f"{float(m.replace(',', '.')):g}" for m in re.findall(r"(?<![\d.,])((?:3[4-9]|4\d|50)(?:[.,]5)?)(?![\d])", low)
                     if not re.search(re.escape(m) + r"\s*(к|тис|грн|₴|\d)", low)]
    req["sizes"] = list(dict.fromkeys(req["sizes"]))
    m = re.search(r"до\s*(\d[\d\s]*)\s*(к|тис\w*)?", low)
    if m:
        value = _num(m.group(1))
        req["max_buy"] = value * 1000 if m.group(2) else value
    for key, rx in SEASON_WORDS:
        if re.search(rx, low):
            req["seasons"].append(key)
    for key, rx in FEATURE_WORDS:
        if re.search(rx, low):
            req["features"].append(key)
    for key, rx in GENDER_WORDS:
        if re.search(rx, low):
            req["gender"] = key
            break
    words = re.findall(r"[a-z][a-z0-9\-]{2,}", low)
    req["keywords"] = [w for w in dict.fromkeys(words) if w not in _STOP]
    return req


def describe_request(req):
    parts = []
    if req["sizes"]:
        parts.append("розмір " + ", ".join(req["sizes"]))
    if req["seasons"]:
        parts.append("сезон: " + ", ".join(SEASON_UA[s] for s in req["seasons"]))
    parts += [{"waterproof": "водонепроникні", "insulated": "утеплені"}[f] for f in req["features"]]
    if req["gender"]:
        parts.append({"men": "чоловічі", "women": "жіночі", "kids": "дитячі", "unisex": "унісекс"}[req["gender"]])
    if req["keywords"]:
        parts.append("у назві: " + ", ".join(req["keywords"]))
    if req["max_buy"]:
        parts.append(f"закуп до {req['max_buy']}₴")
    return "; ".join(parts) or "без умов"


# ---------------------------------------------------------------- склад -> моделі

def _na(s):
    return re.sub(r"[\s\-_]", "", str(s)).lower()


def _nsz(x):
    s = str(x).strip().replace(",", ".").upper()
    try:
        return f"{float(s):g}"
    except ValueError:
        return s


def _money(s):
    m = re.search(r"\d+", str(s).replace(" ", ""))
    return int(m.group(0)) if m else 0


def group_stock(items):
    """{нормалізований артикул: модель} лише з наявного (qty > 0)."""
    groups = {}
    for it in items:
        if it.get("qty", 0) <= 0 or not it.get("article"):
            continue
        g = groups.setdefault(_na(it["article"]), {"article": it["article"], "model": it.get("model", ""),
                                                   "sizes": [], "buy_min": 0, "suppliers": []})
        if not g["model"]:
            g["model"] = it.get("model", "")
        sz = _nsz(it["size"]) if it.get("size") else ""
        if sz and sz not in g["sizes"]:
            g["sizes"].append(sz)
        buy = _money(it.get("buy", ""))
        if buy and (not g["buy_min"] or buy < g["buy_min"]):
            g["buy_min"] = buy
        sup = it.get("supplier")
        if sup and sup not in g["suppliers"]:
            g["suppliers"].append(sup)
    for g in groups.values():
        g["sizes"].sort(key=lambda s: (0, float(s)) if s.replace(".", "", 1).isdigit() else (1, s))
    return groups


# ---------------------------------------------------------------- характеристики моделей

def attrs_from_ads_cache(entry):
    """Перетворює збережену відповідь оголошення (ads ai_cache) на характеристики. entry: dict з полями ai."""
    if not isinstance(entry, dict):
        return None
    season_text = str(entry.get("season") or "").lower()
    seasons = [k for k, rx in SEASON_WORDS if re.search(rx, season_text)]
    membrane = str(entry.get("membrane") or "").lower()
    gender_text = str(entry.get("type_gender") or "").lower()
    gender = next((k for k, rx in GENDER_WORDS if re.search(rx, gender_text)), "")
    if not seasons and not membrane and not gender:
        return None
    return {"season": seasons, "waterproof": (None if not membrane else not membrane.startswith(("нем", "ні"))),
            "insulated": None, "gender": gender, "confidence": "medium", "source": "ads"}


def validate_attrs(raw):
    if not isinstance(raw, dict):
        return None
    seasons = [s for s in (raw.get("season") or []) if s in SEASON_UA]
    if not seasons:
        return None
    tri = lambda v: v if isinstance(v, bool) else None
    conf = raw.get("confidence") if raw.get("confidence") in ("low", "medium", "high") else "low"
    gender = raw.get("gender") if raw.get("gender") in ("men", "women", "kids", "unisex") else ""
    return {"season": seasons, "waterproof": tri(raw.get("waterproof")), "insulated": tri(raw.get("insulated")),
            "gender": gender, "confidence": conf, "source": "ai"}


def build_attrs_prompt(batch):
    lines = [f'{i + 1}. id="{g["article"]}", назва: {g["model"] or "невідома"}' for i, g in enumerate(batch)]
    return f"""Ти помічник продавця взуття в Україні. Для кожної моделі вкажи, коли її носять і для кого.

{chr(10).join(lines)}

Поверни JSON-масив, по одному об'єкту на модель, у тому ж порядку:
{{"id": "<id як у списку>", "season": ["winter"|"summer"|"demi"|"all", ...], "waterproof": true|false,
 "insulated": true|false, "gender": "men"|"women"|"kids"|"unisex", "confidence": "low"|"medium"|"high"}}
Не вигадуй: якщо не знаєш модель, став confidence "low". Відповідай тільки JSON."""


def ask_gemini(batch):
    """Один запит до Gemini на кілька моделей. Повертає {нормалізований артикул: характеристики}."""
    import ads
    data = ads.gemini_try(ads.model_chain("GEMINI_MODEL", "gemini-3.8-flash"),
                          [{"text": build_attrs_prompt(batch)}], json_mode=True)
    parsed = ads.parse_json(ads.reply_text(data))
    if isinstance(parsed, dict):
        parsed = parsed.get("models") or parsed.get("items") or []
    out = {}
    for raw in parsed if isinstance(parsed, list) else []:
        ok = validate_attrs(raw)
        if ok and isinstance(raw, dict) and raw.get("id") is not None:
            out[_na(raw["id"])] = ok
    return out


def _ads_cache_attrs(article):
    try:
        import ads
        entries = ads._cache_entries(ads._cache_path(article))
    except Exception:
        return None
    for entry in reversed(list(entries.values())):
        got = attrs_from_ads_cache(entry.get("ai") if isinstance(entry, dict) else None)
        if got:
            return got
    return None


def load_attrs(groups, ask=ask_gemini, ads_lookup=_ads_cache_attrs, path=reports.DB_PATH, max_new=MAX_NEW_ATTRS):
    """Характеристики для кожної моделі: з кешу БД, з кешу оголошень або (лише для нових) із Gemini.
    Повертає (attrs, error, asked): asked це кількість моделей, за які заплачено запитом."""
    attrs, todo, error, asked = {}, [], "", 0
    for key, g in groups.items():
        cached = reports.get_attrs(key, PROMPT_VERSION, path=path)
        if cached is None:
            cached = ads_lookup(g["article"])
            if cached:
                reports.put_attrs(key, PROMPT_VERSION, cached, path=path)
        if cached:
            attrs[key] = cached
        else:
            todo.append((key, g))
    todo = todo[:max_new]
    for i in range(0, len(todo), BATCH):
        chunk = todo[i:i + BATCH]
        try:
            got = ask([g for _, g in chunk])
        except Exception as e:                     # збій Gemini не ламає підбір: модель піде з позначкою «невідомо»
            error = str(e)[:200]
            break
        asked += len(chunk)
        for key, g in chunk:
            if key in got:
                attrs[key] = got[key]
                reports.put_attrs(key, PROMPT_VERSION, got[key], path=path)
    return attrs, error, asked


# ---------------------------------------------------------------- підбір

def evaluate(group, attr, req):
    """(підходить?, позначки «невідомо», причини відмови)."""
    if req["sizes"] and not [s for s in req["sizes"] if s in group["sizes"]]:
        return False, [], ["немає розміру"]
    if req["max_buy"] and group["buy_min"] and group["buy_min"] > req["max_buy"]:
        return False, [], ["дорожче бюджету"]
    hay = (group["model"] + " " + group["article"]).lower()
    if any(k not in hay for k in req["keywords"]):
        return False, [], ["не збігається назва"]
    unknown = []
    if req["seasons"]:
        if not attr:
            unknown.append("сезон")
        elif "all" not in attr["season"] and not set(req["seasons"]) & set(attr["season"]) \
                and not ("all" in req["seasons"]):
            return False, [], ["інший сезон"]
    if req["gender"]:
        g = (attr or {}).get("gender")
        if not g:
            unknown.append("стать")
        elif g != req["gender"] and g != "unisex":
            return False, [], ["інша стать"]
    for feat in req["features"]:
        v = (attr or {}).get(feat)
        if v is None:
            unknown.append({"waterproof": "водонепроникність", "insulated": "утеплення"}[feat])
        elif v is False:
            return False, [], ["не відповідає: " + feat]
    if attr and attr.get("confidence") == "low" and (req["seasons"] or req["features"]) and "оцінка ШІ" not in unknown:
        unknown.append("оцінка ШІ не впевнена")
    return True, unknown, []


def market_median(article, path=None):
    try:
        import db
        row = db.get_market_price(article, max_age_days=30)
        return float(row["median"]) if row and row.get("median") else None
    except Exception:
        return None


def build_report(items, req, attrs_loader=load_attrs, market=market_median):
    groups = group_stock(items)
    attrs, error, asked = ({}, "", 0)
    if req["seasons"] or req["features"] or req["gender"]:
        pre = {k: g for k, g in groups.items()                       # спершу дешеві фільтри, щоб не питати ШІ про зайве
               if evaluate(g, {"season": ["all"], "gender": "unisex", "waterproof": True, "insulated": True,
                               "confidence": "high"}, req)[0]}
        attrs, error, asked = attrs_loader(pre)
    rows = []
    for key, g in groups.items():
        ok, unknown, _ = evaluate(g, attrs.get(key), req)
        if not ok:
            continue
        sell = market(g["article"])
        margin = round(sell - g["buy_min"]) if sell and g["buy_min"] else None
        rows.append({"article": g["article"], "model": g["model"], "sizes": g["sizes"], "buy_min": g["buy_min"],
                     "matched_sizes": [s for s in req["sizes"] if s in g["sizes"]], "suppliers": g["suppliers"],
                     "sell": sell, "margin": margin,
                     "margin_pct": round(margin / g["buy_min"] * 100) if margin is not None else None,
                     "unknown": unknown})
    rows.sort(key=lambda r: (len(r["unknown"]), -(r["margin_pct"] if r["margin_pct"] is not None else -999),
                             -len(r["sizes"]), r["model"]))
    return {"rows": rows, "total": len(groups), "error": error, "asked": asked}


def esc(s):
    return html.escape(str(s), quote=False)


def format_report(report_id, req_text, req, res, top=12):
    lines = [f"🎯 <b>Підбір №{report_id}</b>: {esc(req_text)}", f"<i>Умови: {esc(describe_request(req))}</i>", ""]
    for n, r in enumerate(res["rows"][:top], 1):
        sizes = ", ".join(r["matched_sizes"] or r["sizes"][:6])
        buy = f" · закуп від {r['buy_min']}₴" if r["buy_min"] else ""
        m = f" · маржа ~{r['margin']}₴ ({r['margin_pct']}%)" if r["margin"] is not None else ""
        warn = f"\n   ⚠️ не перевірено: {esc(', '.join(r['unknown']))}" if r["unknown"] else ""
        lines.append(f"{n}. <b>{esc(r['model'] or r['article'])}</b> · {esc(r['article'])}\n   розміри: {esc(sizes)}{buy}{m}{warn}")
    if not res["rows"]:
        lines.append("Нічого не підійшло. Спробуй послабити умови (сезон, бюджет, розмір).")
    lines.append(f"\nЗнайдено {len(res['rows'])} із {res['total']} моделей у наявності.")
    if res["asked"]:
        lines.append(f"Нових моделей оцінено ШІ: {res['asked']} (результат збережено, повторно не платимо).")
    if res["error"]:
        lines.append("⚠️ ШІ тимчасово недоступний: " + esc(res["error"]) + ". Моделі без відповіді позначені.")
    lines.append("Сезон, водонепроникність і стать від ШІ це оцінка з пам'яті моделі, а не факт.")
    return "\n".join(lines)


def format_saved(rep, top=15):
    """Звіт іншого виду (наприклад, «Вигідні моделі» за постачальником): назва, артикул, бал."""
    lines = [f"📄 <b>Звіт №{rep['id']}</b>: {esc(rep['title'])} · {esc(rep['created_at'][:10])}", ""]
    for n, r in enumerate(rep["rows"][:top], 1):
        score = f" · {r['score']}/100" if r.get("score") is not None else ""
        lines.append(f"{n}. <b>{esc(r.get('model') or r['article'])}</b> · {esc(r['article'])}{score}")
    if len(rep["rows"]) > top:
        lines.append(f"… і ще {len(rep['rows']) - top}")
    return "\n".join(lines)


# ---------------------------------------------------------------- публікація зі звіту

def articles_to_publish(report_id, listings_lookup=None, limit=None, path=reports.DB_PATH):
    """Артикули зі звіту, яких ще немає в черзі чи на Shafa (захист від дублів). Повертає (до_публікації, пропущено)."""
    rep = reports.get_report(report_id, path=path)
    if rep is None:
        return [], []
    arts = [r["article"] for r in rep["rows"]]
    if listings_lookup is None:
        import db
        listings_lookup = lambda a: db.listings_by_articles(a)
    busy = {_na(x["article"]) for x in listings_lookup(arts) if x.get("status") in ("ready", "filled", "published")}
    todo = [a for a in arts if _na(a) not in busy]
    skipped = [a for a in arts if _na(a) in busy]
    return (todo[:limit] if limit else todo), skipped


# ---------------------------------------------------------------- Telegram

def _kb(rows):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in row] for row in rows])


def _report_keyboard(report_id, n):
    rows = []
    if n:
        rows.append([(f"📦 Виставити на Shafa ({n})", f"pk:pub:{report_id}")])
    rows.append([("📚 Збережені звіти", "pk:list:0")])
    rows.append([("❌ Закрити", "cancel")])
    return _kb(rows)


async def start(update, context):
    chat_id = update.effective_chat.id
    context.user_data["mode"] = "picks_query"
    await B.say(context, chat_id,
                "🎯 <b>Підбір моделей під запит</b>\nНапиши, що шукає клієнт. Наприклад:\n"
                "<code>розмір 42, на зиму, водонепроникні, nike, до 3000</code>\n"
                "Розумію: розмір (або 42-44), сезон, водонепроникні/утеплені, стать, назву бренду чи моделі латиницею, "
                "бюджет закупу («до 3000» або «до 3к»).",
                parse_mode="HTML", kind="sticky",
                reply_markup=_kb([[("📚 Збережені звіти", "pk:list:0")], [("❌ Скасувати", "cancel")]]))


async def on_text(update, context, text):
    chat_id = update.effective_chat.id
    B.track(context, update.message)
    context.user_data.pop("mode", None)
    if context.user_data.get("picks_busy"):
        await B.say(context, chat_id, "Підбір уже йде, зачекай.", kind="flash", seconds=5)
        return
    context.user_data["picks_busy"] = True
    await B.say(context, chat_id, "⏳ Підбираю…", kind="flash", seconds=6)
    B.spawn(_job(context, chat_id, text))


async def _job(context, chat_id, text):
    try:
        req = parse_request(text)
        if not any((req["sizes"], req["seasons"], req["features"], req["gender"], req["keywords"], req["max_buy"])):
            await B.say(context, chat_id, "Не знайшов жодної умови. Вкажи хоча б розмір, сезон або бренд.",
                        kind="flash", seconds=10)
            return
        items, _ = await asyncio.to_thread(B.load_stock)
        res = await asyncio.to_thread(build_report, items, req)
        rid = await asyncio.to_thread(reports.save_report, "pick", text[:80], text, res["rows"], {"request": req})
        todo, _ = await asyncio.to_thread(articles_to_publish, rid)
        await B.clear(context, "sticky")
        await B.say(context, chat_id, format_report(rid, text, req, res), kind="sticky", parse_mode="HTML",
                    reply_markup=_report_keyboard(rid, len(todo)))
    except Exception as e:
        logging.exception("picks error")
        await B.say(context, chat_id, f"Помилка підбору: {str(e)[:300]}", kind="flash", seconds=20)
    finally:
        context.user_data["picks_busy"] = False


async def on_button(update, context, parts):
    q = update.callback_query
    chat_id = q.message.chat_id
    await B.safe_answer(q)
    op, arg = (parts[1] if len(parts) > 1 else ""), (parts[2] if len(parts) > 2 else "")
    if op == "list":
        rows = await asyncio.to_thread(reports.list_reports, 10)
        if not rows:
            await B.say(context, chat_id, "Збережених звітів ще немає.", kind="flash", seconds=6)
            return
        kb = [[(f"№{r['id']} · {r['created_at'][:10]} · {r['title'][:28]} ({r['n']})", f"pk:open:{r['id']}")] for r in rows]
        kb.append([("❌ Закрити", "cancel")])
        await B.say(context, chat_id, "📚 Збережені звіти:", kind="sticky", reply_markup=_kb(kb))
        return
    try:
        rid = int(arg)
    except ValueError:
        return
    if op == "open":
        rep = await asyncio.to_thread(reports.get_report, rid)
        if rep is None:
            await B.say(context, chat_id, "Звіту вже немає.", kind="flash", seconds=6)
            return
        todo, skipped = await asyncio.to_thread(articles_to_publish, rid)
        if rep["kind"] == "pick":
            req = rep["params"].get("request") or parse_request(rep["request"])
            res = {"rows": rep["rows"], "total": len(rep["rows"]), "error": "", "asked": 0}
            text = format_report(rid, rep["request"] or rep["title"], req, res)
        else:
            text = format_saved(rep)
        if skipped:
            text += f"\nВже в черзі або на Shafa: {len(skipped)}"
        await B.say(context, chat_id, text, kind="sticky", parse_mode="HTML", reply_markup=_report_keyboard(rid, len(todo)))
    elif op == "pub":
        todo, skipped = await asyncio.to_thread(articles_to_publish, rid)
        if not todo:
            await B.say(context, chat_id, "Усе зі звіту вже в черзі або опубліковано.", kind="flash", seconds=8)
            return
        job_ids = await asyncio.to_thread(BATCH_MODULE.enqueue_articles, todo)
        await BATCH_MODULE._start_jobs(context, chat_id, job_ids)
