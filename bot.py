#!/usr/bin/env python3
"""Telegram news bot: market news, BNM / Ministry of Finance updates and ETF prices.

Two modes, both run by GitHub Actions:
  news    every 30 minutes: each new item is sent right away as its own post,
          with the source's photo, a Russian title and the text.
  prices  twice a day: prices of S&P 500 and ETFs, with alerts on big falls.

Only the Python standard library is used.

Environment:
  TELEGRAM_BOT_TOKEN  token from @BotFather
  TELEGRAM_CHAT_ID    your chat id (see `python3 bot.py --chat-id`)
  MYMEMORY_EMAIL      optional; raises the free translator's daily limit

Usage:
  python3 bot.py news|prices|both   send
  python3 bot.py news --dry-run     print instead of sending
  python3 bot.py --chat-id          print chat ids of people who wrote to the bot
"""
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Chisinau")
UA = "Mozilla/5.0 (compatible; news-digest/1.0)"
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
NEWS_MAX_AGE_HOURS = 6    # never send news older than this
MAX_POSTS_PER_RUN = 8     # protects against floods (e.g. after a pause)
TRANSLATE_TO = "ru"       # language for titles and text; "" keeps the original
TEXT_LIMIT = 700          # max characters of news text per post
CAPTION_LIMIT = 1024      # Telegram's limit for a photo caption
DROP_ALERT_PCT = -2.0     # flag a daily move at or below this
DRAWDOWN_ALERT_PCT = -10.0  # flag a fall from the 1-year high at or below this

MARKET_FEEDS = [
    ("CNBC", "https://www.cnbc.com/id/20910258/device/rss/rss.html"),   # Economy / markets
    ("CNBC", "https://www.cnbc.com/id/10000664/device/rss/rss.html"),   # Finance
    ("MarketWatch", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
]
# Market headlines worth keeping: rates, inflation, indexes, ETFs, big macro.
MARKET_KEEP = re.compile(
    r"(\bfed\b|fomc|powell|\becb\b|lagarde|central bank|interest rate|rate (cut|hike)|"
    r"\byields?\b|treasur|\bbonds?\b|inflation|\bcpi\b|\bpce\b|jobs report|payrolls?|"
    r"unemployment|\bgdp\b|recession|s&p|nasdaq|\bdow\b|stock market|\bstocks\b|\betfs?\b|"
    r"earnings|wall street|\boil\b|\bgold\b|tariff)", re.I)

MD_FEEDS = [
    ("BNM", "https://www.bnm.md/ro/rss.xml"),
    ("Минфин", "https://mf.gov.md/ro/rss.xml"),
]
MD_KEEP = re.compile(
    r"(politic[ăa] monetar|rata de baz|infla[țt]i|VMS|valori mobiliare|licita[țt]i|"
    r"depozit|curs(ul)? oficial|comunicat)", re.I)
MD_DROP = re.compile(r"(Ratele dobânzilor de referință|Activele oficiale de rezervă)", re.I)
MD_SITES = {"BNM": "https://www.bnm.md", "Минфин": "https://mf.gov.md"}

TICKERS = [
    ("S&P 500", "^GSPC", ""),
    ("VWCE · весь мир", "VWCE.DE", "€"),
    ("CSPX · S&P 500 ETF", "CSPX.L", "$"),
]

MEDIA_NS = "{http://search.yahoo.com/mrss/}"

# "loop" mode: check the sources every LOOP_INTERVAL seconds for LOOP_SECONDS
# (a GitHub job can run up to 6 hours; the workflow then starts the next one).
# Prices are sent at PRICE_HOURS, Chisinau time.
LOOP_INTERVAL = 120
LOOP_SECONDS = int(os.environ.get("LOOP_SECONDS", 5 * 3600 + 30 * 60))
PRICE_HOURS = (7, 19)

# Plain-language explanation under each post, written by Claude (needs the
# ANTHROPIC_API_KEY secret). Set EXPLAIN = False to turn it off. The model can be
# changed without editing code: repository variable AI_MODEL, e.g. claude-haiku-5-5.
EXPLAIN = True
AI_MODEL = os.environ.get("AI_MODEL") or "claude-opus-5-5"
# Models that support server-side refusal fallbacks.
FALLBACK_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1")
AI_PROMPT = """Ты объясняешь финансовые новости начинающему инвестору из Молдовы простым русским языком.
Его ситуация: зарплата в долларах, живёт в леях; откладывает каждый месяц; часть держит
в депозитах и гособлигациях Молдовы (VMS) в леях, часть регулярно покупает широкие
индексные ETF (весь мир — VWCE, и S&P 500 — CSPX) через Trading 212; горизонт около 10 лет.

Напиши ответ строго в таком виде, без вступлений, всего не больше 90 слов:
💡 Простыми словами: 1–2 коротких предложения, что произошло, без терминов (если термин нужен — поясни его в скобках).
📊 Что это значит: 1–2 предложения, как это может повлиять на ставки депозитов и VMS в леях, на ETF или на курс лея. Если почти никак — так и скажи.
✅ Что делать: 1 предложение. Обычно план не меняется. Можно советовать только общие действия:
не паниковать, продолжать регулярные покупки, проверить ставки депозитов при следующем вложении,
прочитать подробности. Никогда не советуй покупать или продавать конкретные бумаги, не предсказывай
цены и не советуй угадывать момент для входа.

Если новость не про деньги, ставки, рынки или экономику, ответь одним словом: SKIP."""


# ---------- fetching and parsing ----------

def fetch(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def clean(s):
    """HTML fragment -> plain one-line text."""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", s)).split())


def shorten(s, limit=TEXT_LIMIT):
    if len(s) <= limit:
        return s
    cut = s[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return cut[:end + 1] if end > limit // 2 else cut.rsplit(" ", 1)[0] + "…"


def read_feed(name, url):
    """Items as dicts: source, title, link, date, text, image."""
    try:
        root = ET.fromstring(fetch(url))
    except Exception as e:  # one broken feed must not stop the run
        print(f"[warn] {name}: {e}", file=sys.stderr)
        return []
    out = []
    for it in root.iter("item"):
        title = " ".join((it.findtext("title") or "").split())
        link = (it.findtext("link") or "").strip()
        if not title or not link:
            continue
        date = None
        raw = it.findtext("pubDate")
        if raw:
            try:
                date = parsedate_to_datetime(raw)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                pass
        image = ""
        for tag in (MEDIA_NS + "content", MEDIA_NS + "thumbnail", "enclosure"):
            el = it.find(tag)
            if el is not None and el.get("url") and "image" in (el.get("type") or el.get("medium") or "image"):
                image = el.get("url")
                break
        out.append({"source": name, "title": title, "link": link, "date": date,
                    "text": clean(it.findtext("description") or ""), "image": image})
    return out


def collect(feeds, keep, drop=None):
    items, seen_titles = [], set()
    for name, url in feeds:
        for it in read_feed(name, url):
            key = it["title"].lower()
            if key in seen_titles or not keep.search(it["title"]):
                continue
            if drop and drop.search(it["title"]):
                continue
            seen_titles.add(key)
            items.append(it)
    return items


def page_details(it):
    """Fill text and photo from the article page when the feed has none."""
    if "/bdi/" in it["link"] or (it["text"] and it["image"]):
        return
    try:
        page = fetch(it["link"]).decode("utf-8", "replace")
    except Exception as e:
        print(f"[warn] page {it['link']}: {e}", file=sys.stderr)
        return
    if not it["image"]:
        m = (re.search(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', page)
             or re.search(r'<meta[^>]+content="([^"]+)"[^>]+property="og:image"', page))
        if m:
            it["image"] = html.unescape(m.group(1))
    body = re.search(r"field-+name-+body", page)  # BNM / Minfin (Drupal)
    if body:
        part = page[body.start():body.start() + 40000]
        if not it["text"]:
            paras = [clean(p) for p in re.findall(r"<p[^>]*>(.*?)</p>", part, re.S)]
            it["text"] = " ".join(p for p in paras if len(p) > 40)
        if not it["image"]:
            for src in re.findall(r'<img[^>]+src="([^"]+)"', part):
                if re.search(r"(themes|logo|icon|\.svg)", src, re.I):
                    continue
                it["image"] = urllib.parse.urljoin(MD_SITES.get(it["source"], it["link"]), src)
                break
    elif not it["text"] and it["source"] in MD_SITES and re.search(r"\.pdf\"", page):
        it["text"] = "Цифры — в PDF-документе по ссылке «подробнее»."


# ---------- translation ----------

def google_batch(lines):
    """Translate several one-line strings in one request (newline-separated)."""
    data = urllib.parse.urlencode({"q": "\n".join(lines)}).encode()
    url = ("https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&dt=t"
           f"&tl={TRANSLATE_TO}")
    for wait in (0, 3, 8):
        time.sleep(wait)
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as r:
                res = json.loads(r.read())
            out = "".join(seg[0] for seg in res[0] if seg and seg[0]).split("\n")
            if len(out) == len(lines):
                return [o.strip() or s for o, s in zip(out, lines)]
            print(f"[warn] translate: got {len(out)} lines for {len(lines)}", file=sys.stderr)
            return None
        except urllib.error.HTTPError as e:
            if e.code != 429:
                print(f"[warn] translate: {e}", file=sys.stderr)
                return None
        except Exception as e:
            print(f"[warn] translate: {e}", file=sys.stderr)
            return None
    print("[warn] translate: Google rate limited, using MyMemory", file=sys.stderr)
    return None


def mymemory(text):
    """Fallback translator, one string at a time (500 chars max per request)."""
    src = "ro" if re.search(r"[ăâîșşțţ]", text, re.I) else "en"
    parts, cur = [], ""
    for sent in re.split(r"(?<=[.!?])\s+", text):
        if cur and len(cur) + len(sent) > 480:
            parts.append(cur)
            cur = sent
        else:
            cur = f"{cur} {sent}".strip()
    if cur:
        parts.append(cur)
    email = os.environ.get("MYMEMORY_EMAIL", "")
    out = []
    for p in parts:
        try:
            url = (f"https://api.mymemory.translated.net/get?langpair={src}|{TRANSLATE_TO}"
                   + (f"&de={urllib.parse.quote(email)}" if email else "")
                   + "&q=" + urllib.parse.quote(p[:500]))
            res = json.loads(fetch(url))
            t = (res.get("responseData") or {}).get("translatedText") or ""
            out.append(html.unescape(t) if t and res.get("responseStatus") == 200 else p)
        except Exception as e:
            print(f"[warn] mymemory: {e}", file=sys.stderr)
            out.append(p)
    return " ".join(out)


def translate_all(texts):
    if not TRANSLATE_TO or not texts:
        return texts
    res = google_batch(texts) if sum(len(t) for t in texts) < 4500 else None
    return res if res else [mymemory(t) for t in texts]


# ---------- telegram ----------

def tg(method, token, **params):
    """Call the Bot API, retrying network hiccups; Telegram's own errors raise at once."""
    data = urllib.parse.urlencode(params).encode()
    for attempt in range(4):
        try:
            req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=data)
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 3:  # flood control
                time.sleep(5)
                continue
            raise
        except (urllib.error.URLError, OSError):
            if attempt == 3:
                raise
            time.sleep(2 + 3 * attempt)


def post_html(it, limit):
    when = it["date"].astimezone(TZ).strftime("%d.%m %H:%M") if it["date"] else ""
    flag = "📌 " if it["source"] in MD_SITES else ""
    head = f"{flag}<b>{html.escape(it['title'])}</b>"
    foot = (f"<i>{html.escape(it['source'])}{', ' + when if when else ''}</i> · "
            f"<a href=\"{html.escape(it['link'], quote=True)}\">подробнее</a>")
    room = limit - len(head) - len(foot) - 4
    text = html.escape(shorten(it["text"], max(room, 0))) if it["text"] and room > 80 else ""
    return head + (f"\n\n{text}" if text else "") + f"\n\n{foot}"


def explain(it):
    """Ask Claude for a plain-language explanation; "" if off, skipped or failed."""
    if not EXPLAIN or not os.environ.get("ANTHROPIC_API_KEY"):
        return ""
    try:
        import anthropic
    except ImportError:
        print("[warn] explain: the anthropic package is not installed", file=sys.stderr)
        return ""
    news = (f"Заголовок: {it['title']}\nТекст: {it['text']}\n"
            f"Оригинальный заголовок: {it.get('orig_title', '')}\nИсточник: {it['source']}")
    extra = {}
    if AI_MODEL in FALLBACK_MODELS:
        extra = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
    try:
        client = anthropic.Anthropic(max_retries=3)
        resp = client.beta.messages.create(
            model=AI_MODEL,
            max_tokens=4000,
            output_config={"effort": "low"},
            system=AI_PROMPT,
            messages=[{"role": "user", "content": news}],
            **extra,
        )
    except anthropic.AuthenticationError:
        print("[warn] explain: ANTHROPIC_API_KEY is invalid", file=sys.stderr)
        return ""
    except anthropic.PermissionDeniedError as e:
        print(f"[warn] explain: no access ({e.message})", file=sys.stderr)
        return ""
    except anthropic.BadRequestError as e:
        print(f"[warn] explain: bad request ({e.message})", file=sys.stderr)
        return ""
    except anthropic.RateLimitError:
        print("[warn] explain: rate limited", file=sys.stderr)
        return ""
    except anthropic.APIStatusError as e:
        print(f"[warn] explain: HTTP {e.status_code} {e.message}", file=sys.stderr)
        return ""
    except anthropic.APIConnectionError as e:
        print(f"[warn] explain: connection error {e}", file=sys.stderr)
        return ""
    if resp.stop_reason == "refusal":
        print("[warn] explain: model declined", file=sys.stderr)
        return ""
    out = "".join(b.text for b in resp.content if b.type == "text").strip()
    if not out or out.upper().startswith("SKIP"):
        return ""
    return out


def send_post(it, token, chat_id):
    msg = None
    if it["image"]:
        try:
            msg = tg("sendPhoto", token, chat_id=chat_id, photo=it["image"],
                     caption=post_html(it, CAPTION_LIMIT), parse_mode="HTML")
        except Exception as e:  # bad image URL: fall back to text
            print(f"[warn] photo {it['image']}: {e}", file=sys.stderr)
    if msg is None:
        msg = tg("sendMessage", token, chat_id=chat_id, text=post_html(it, 4000),
                 parse_mode="HTML", disable_web_page_preview="true")
    note = explain(it)
    if note:
        reply_to = ((msg or {}).get("result") or {}).get("message_id")
        params = {"chat_id": chat_id, "text": note, "disable_web_page_preview": "true"}
        if reply_to:
            params["reply_to_message_id"] = reply_to
        try:
            tg("sendMessage", token, **params)
        except Exception as e:
            print(f"[warn] explanation: {e}", file=sys.stderr)


# ---------- modes ----------

def new_items(state):
    seen = set(state.get("seen", []))
    cutoff = datetime.now(timezone.utc) - timedelta(hours=NEWS_MAX_AGE_HOURS)
    items = collect(MD_FEEDS, MD_KEEP, MD_DROP) + collect(MARKET_FEEDS, MARKET_KEEP)
    items = [i for i in items if i["link"] not in seen and (i["date"] is None or i["date"] >= cutoff)]
    items.sort(key=lambda i: i["date"] or datetime.now(timezone.utc))
    return items[-MAX_POSTS_PER_RUN:]  # oldest first, newest last


def prepare(items):
    for it in items:
        page_details(it)
        it["text"] = shorten(it["text"])
        it["orig_title"] = it["title"]
    idx = [(i, k) for i, it in enumerate(items) for k in ("title", "text") if it[k]]
    done = translate_all([items[i][k] for i, k in idx])
    for (i, k), t in zip(idx, done):
        items[i][k] = t
    return items


def quote(symbol):
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(symbol) + "?range=1y&interval=1d")
    d = json.loads(fetch(url))["chart"]["result"][0]
    closes = [c for c in d["indicators"]["quote"][0]["close"] if c is not None]
    price = d["meta"].get("regularMarketPrice") or closes[-1]
    # The last daily bar is usually the latest session (its close ~= price);
    # if the price has moved past it, that bar is the previous session.
    if abs(closes[-1] - price) / price < 1e-4:
        prev = closes[-2] if len(closes) >= 2 else price
    else:
        prev = closes[-1]
    high = max(closes + [price])
    return price, (price / prev - 1) * 100, (price / high - 1) * 100


def prices_text():
    now = datetime.now(TZ)
    part = "Утренние" if now.hour < 14 else "Вечерние"
    lines, alerts = [], []
    for label, sym, cur in TICKERS:
        try:
            price, day, dd = quote(sym)
        except Exception as e:
            print(f"[warn] {sym}: {e}", file=sys.stderr)
            lines.append(f"{html.escape(label)}: нет данных")
            continue
        arrow = "▲" if day >= 0 else "▼"
        price_s = f"{price:,.2f}".replace(",", " ")
        lines.append(f"{html.escape(label)}: <b>{cur}{price_s}</b> {arrow} {day:+.1f}% · "
                     f"от максимума за год {dd:+.1f}%")
        if day <= DROP_ALERT_PCT:
            alerts.append(f"⚠️ {html.escape(label)} упал за день на {day:.1f}%")
        if dd <= DRAWDOWN_ALERT_PCT:
            alerts.append(f"⚠️ {html.escape(label)} ниже годового максимума на {abs(dd):.1f}%")
    text = f"📈 <b>{part} цены · {now.strftime('%d.%m.%Y')}</b>\n\n" + "\n".join(lines)
    if alerts:
        text += "\n\n" + "\n".join(alerts) + "\nПлан не меняется: регулярные покупки продолжаются."
    return text


# ---------- state ----------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {"seen": []}


def save_state(state):
    state["seen"] = state.get("seen", [])[-1500:]
    state["last_run"] = int(time.time())
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=0)


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = set(a for a in sys.argv[1:] if a.startswith("--"))
    mode = args[0] if args else "both"
    dry = "--dry-run" in flags
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")

    if "--chat-id" in flags:
        if not token:
            sys.exit("Set TELEGRAM_BOT_TOKEN first.")
        for u in tg("getUpdates", token).get("result", []):
            chat = (u.get("message") or {}).get("chat") or {}
            if chat:
                print(chat.get("id"), chat.get("first_name") or chat.get("title") or "")
        return

    if not dry and (not token or not chat_id):
        sys.exit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.")

    if mode in ("prices", "both"):
        text = prices_text()
        if dry:
            print(text, "\n" + "-" * 40)
        else:
            try:
                tg("sendMessage", token, chat_id=chat_id, text=text, parse_mode="HTML")
            except Exception as e:  # don't let prices block the news
                print(f"[warn] prices: {e}", file=sys.stderr)

    if mode == "test":  # send the newest item even if it was sent before
        items = collect(MARKET_FEEDS, MARKET_KEEP)
        items.sort(key=lambda i: i["date"] or datetime.now(timezone.utc))
        for it in prepare(items[-1:]):
            if dry:
                print(f"[photo: {it['image'] or '-'}]\n{post_html(it, CAPTION_LIMIT)}")
            else:
                send_post(it, token, chat_id)

    if mode in ("news", "both"):
        state = load_state()
        sent = run_news(state, token, chat_id, dry)
        if not dry:
            save_state(state)
        print(f"news: {sent} item(s)", file=sys.stderr)

    if mode == "loop":
        run_loop(token, chat_id)


def run_news(state, token, chat_id, dry=False):
    """Send every new item once; returns how many were sent (or printed)."""
    items = prepare(new_items(state))
    sent = 0
    for it in items:
        if dry:
            print(f"[photo: {it['image'] or '-'}]\n{post_html(it, CAPTION_LIMIT if it['image'] else 4000)}\n" + "-" * 40)
            sent += 1
            continue
        try:
            send_post(it, token, chat_id)
        except Exception as e:
            print(f"[warn] send {it['link']}: {e}", file=sys.stderr)
            continue
        state.setdefault("seen", []).append(it["link"])
        sent += 1
        time.sleep(1.5)
    return sent


def prices_slot(now=None):
    """The latest price time (PRICE_HOURS, Chisinau) that has passed, if it was
    less than 3 hours ago, as a string like 2026-12-05-07; otherwise None."""
    now = now or datetime.now(TZ)
    for days in (0, 1):
        day = (now - timedelta(days=days)).date()
        for hour in sorted(PRICE_HOURS, reverse=True):
            at = datetime(day.year, day.month, day.day, hour, tzinfo=TZ)
            if at <= now:
                return f"{day}-{hour:02d}" if now - at < timedelta(hours=3) else None
    return None


def push_state():
    """Commit state.json and push it, so the next run knows what was sent."""
    import subprocess
    def git(*a):
        return subprocess.run(["git", *a], capture_output=True, text=True)
    git("add", STATE_FILE)
    if git("diff", "--cached", "--quiet").returncode == 0:
        return
    git("commit", "-q", "-m", "Update digest state")
    for _ in range(3):
        git("pull", "--rebase", "-q")
        if git("push", "-q").returncode == 0:
            return
        time.sleep(5)
    print("[warn] could not push state.json", file=sys.stderr)


def run_loop(token, chat_id):
    """Check the sources every LOOP_INTERVAL seconds for LOOP_SECONDS, send
    prices at PRICE_HOURS, and save state after every change."""
    stop = time.time() + LOOP_SECONDS
    while True:
        state = load_state()
        changed = False
        slot = prices_slot()
        if slot and state.get("prices_slot") != slot:
            try:
                tg("sendMessage", token, chat_id=chat_id, text=prices_text(), parse_mode="HTML")
                print(f"prices sent for {slot}", file=sys.stderr)
            except Exception as e:
                print(f"[warn] prices: {e}", file=sys.stderr)
            state["prices_slot"] = slot  # don't retry every 2 minutes
            changed = True
        try:
            sent = run_news(state, token, chat_id)
        except Exception as e:
            print(f"[warn] news check failed: {e}", file=sys.stderr)
            sent = 0
        if sent:
            print(f"{datetime.now(TZ):%H:%M} news: {sent} item(s)", file=sys.stderr)
        if sent or changed:
            save_state(state)
            push_state()
        if time.time() + LOOP_INTERVAL > stop:
            break
        time.sleep(LOOP_INTERVAL)


if __name__ == "__main__":
    main()
