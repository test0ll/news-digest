#!/usr/bin/env python3
"""Telegram digest: market news, BNM / Ministry of Finance updates and ETF prices.

Runs on a schedule (GitHub Actions) and sends one message per run.
Only the Python standard library is used.

Environment:
  TELEGRAM_BOT_TOKEN  token from @BotFather
  TELEGRAM_CHAT_ID    your chat id (see `python3 bot.py --chat-id`)

Usage:
  python3 bot.py            build the digest and send it
  python3 bot.py --dry-run  print the digest instead of sending it
  python3 bot.py --chat-id  print chat ids of people who wrote to the bot
"""
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Chisinau")
UA = "Mozilla/5.0 (compatible; news-digest/1.0)"
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
FIRST_RUN_HOURS = 24      # on the very first run, only show items this fresh
MAX_PER_SECTION = 6
TRANSLATE_TO = "ru"       # language for titles and text; "" keeps the original
TEXT_LIMIT = 600          # max characters of news text per item
DROP_ALERT_PCT = -2.0     # flag a daily move at or below this
DRAWDOWN_ALERT_PCT = -10.0  # flag a fall from the 1-year high at or below this

# Market news (English).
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

# Moldova (Romanian).
MD_FEEDS = [
    ("BNM", "https://www.bnm.md/ro/rss.xml"),
    ("Минфин", "https://mf.gov.md/ro/rss.xml"),
]
MD_KEEP = re.compile(
    r"(politic[ăa] monetar|rata de baz|infla[țt]i|VMS|valori mobiliare|licita[țt]i|"
    r"depozit|curs(ul)? oficial|comunicat)", re.I)
MD_DROP = re.compile(r"(Ratele dobânzilor de referință|Activele oficiale de rezervă)", re.I)

# Prices from Yahoo Finance's public chart endpoint.
TICKERS = [
    ("S&P 500", "^GSPC", ""),
    ("VWCE · весь мир", "VWCE.DE", "€"),
    ("CSPX · S&P 500 ETF", "CSPX.L", "$"),
]


def fetch(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def read_feed(name, url):
    """Return items as dicts: source, title, link, date (aware datetime or None)."""
    try:
        root = ET.fromstring(fetch(url))
    except Exception as e:  # one broken feed must not stop the digest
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
        out.append({"source": name, "title": title, "link": link, "date": date,
                    "text": clean(it.findtext("description") or "")})
    return out


def clean(s):
    """HTML fragment -> plain one-line text."""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", s)).split())


def shorten(s, limit=TEXT_LIMIT):
    if len(s) <= limit:
        return s
    cut = s[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return cut[:end + 1] if end > limit // 2 else cut.rsplit(" ", 1)[0] + "…"


def article_text(url):
    """First paragraphs of a BNM / Minfin press release (Drupal body field)."""
    try:
        page = fetch(url).decode("utf-8", "replace")
    except Exception as e:
        print(f"[warn] text {url}: {e}", file=sys.stderr)
        return ""
    m = re.search(r"field-+name-+body", page)
    if not m:
        # Auction results and reports are attached as PDF without page text.
        return "Цифры — в PDF-документе по ссылке «подробнее»." if re.search(r"\.pdf\"", page) else ""
    paras = [clean(p) for p in re.findall(r"<p[^>]*>(.*?)</p>", page[m.start():m.start() + 40000], re.S)]
    return " ".join(p for p in paras if len(p) > 40)


def google_batch(lines):
    """Translate several one-line strings in one request (newline-separated)."""
    data = urllib.parse.urlencode({"q": "\n".join(lines)}).encode()
    url = ("https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&dt=t"
           f"&tl={TRANSLATE_TO}")
    for wait in (0, 3, 8, 20):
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
    print("[warn] translate: rate limited", file=sys.stderr)
    return None


def mymemory(text):
    """Fallback translator, one short string at a time."""
    try:
        src = "ro" if re.search(r"[ăâîșşțţ]", text, re.I) else "en"
        url = ("https://api.mymemory.translated.net/get?langpair=" + src + "|" + TRANSLATE_TO
               + "&q=" + urllib.parse.quote(text[:480]))
        res = json.loads(fetch(url))
        t = (res.get("responseData") or {}).get("translatedText") or ""
        return t if t and res.get("responseStatus") == 200 else text
    except Exception as e:
        print(f"[warn] mymemory: {e}", file=sys.stderr)
        return text


def translate_all(texts):
    """Translate a list of one-line strings, batching to keep requests few."""
    if not TRANSLATE_TO:
        return texts
    out, batch, size = [], [], 0
    def flush():
        nonlocal batch, size
        if batch:
            res = google_batch(batch)
            out.extend(res if res else [mymemory(t) for t in batch])
        batch, size = [], 0
    for t in texts:
        if size + len(t) > 4000:
            flush()
        batch.append(t)
        size += len(t) + 1
    flush()
    return out


def enrich(items):
    """Fill in missing text for Moldovan items, then translate titles and texts."""
    for it in items:
        if not it["text"] and it["source"] in ("BNM", "Минфин") and "/bdi/" not in it["link"]:
            it["text"] = article_text(it["link"])
        it["text"] = shorten(it["text"])
    idx = [(i, k) for i, it in enumerate(items) for k in ("title", "text") if it[k]]
    done = translate_all([items[i][k] for i, k in idx])
    for (i, k), t in zip(idx, done):
        items[i][k] = t
    return items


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
    items.sort(key=lambda i: i["date"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return items


def fresh(items, state):
    """Drop items already sent; on the first run, keep only recent ones."""
    seen = set(state.get("seen", []))
    first = not seen
    cutoff = datetime.now(timezone.utc) - timedelta(hours=FIRST_RUN_HOURS)
    out = []
    for it in items:
        if it["link"] in seen:
            continue
        if first and it["date"] and it["date"] < cutoff:
            continue
        out.append(it)
    return out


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


def fmt_num(x):
    return f"{x:,.2f}".replace(",", " ")


def prices_section():
    lines, alerts = [], []
    for label, sym, cur in TICKERS:
        try:
            price, day, dd = quote(sym)
        except Exception as e:
            print(f"[warn] {sym}: {e}", file=sys.stderr)
            lines.append(f"{html.escape(label)}: нет данных")
            continue
        arrow = "▲" if day >= 0 else "▼"
        lines.append(f"{html.escape(label)}: <b>{cur}{fmt_num(price)}</b> {arrow} {day:+.1f}% · от максимума за год {dd:+.1f}%")
        if day <= DROP_ALERT_PCT:
            alerts.append(f"⚠️ {html.escape(label)} упал за день на {day:.1f}%")
        if dd <= DRAWDOWN_ALERT_PCT:
            alerts.append(f"⚠️ {html.escape(label)} ниже годового максимума на {abs(dd):.1f}%")
    return lines, alerts


def news_blocks(items):
    """One paragraph per item: bold title, the text, then source and time."""
    out = []
    for it in items:
        when = it["date"].astimezone(TZ).strftime("%d.%m %H:%M") if it["date"] else ""
        meta = html.escape(it["source"]) + (", " + when if when else "")
        link = f"<a href=\"{html.escape(it['link'], quote=True)}\">подробнее</a>"
        body = f"\n{html.escape(it['text'])}" if it["text"] else ""
        out.append(f"<b>{html.escape(it['title'])}</b>{body}\n<i>{meta}</i> · {link}")
    return out


def build(state):
    now = datetime.now(TZ)
    part = "Утренний" if now.hour < 14 else "Вечерний"
    md = enrich(fresh(collect(MD_FEEDS, MD_KEEP, MD_DROP), state)[:MAX_PER_SECTION])
    mk = enrich(fresh(collect(MARKET_FEEDS, MARKET_KEEP), state)[:MAX_PER_SECTION])
    price_lines, alerts = prices_section()

    blocks = [f"<b>{part} дайджест · {now.strftime('%d.%m.%Y')}</b>"]
    if alerts:
        blocks.append("\n".join(alerts) + "\nПлан не меняется: регулярные покупки продолжаются.")
    blocks.append("<b>Цены</b>\n" + "\n".join(price_lines))
    if md:
        blocks.append("📌 <b>Молдова: BNM и Минфин</b>")
        blocks.extend(news_blocks(md))
    blocks.append("🌍 <b>Рынки</b>" + ("" if mk else "\nНовых важных новостей нет."))
    blocks.extend(news_blocks(mk))

    sent = [i["link"] for i in md + mk]
    return "\n\n".join(blocks), sent


def chunks(text, limit=4000):
    """Split on paragraph boundaries to stay under Telegram's 4096-char limit."""
    out, cur = [], ""
    for para in text.split("\n\n"):
        if cur and len(cur) + len(para) + 2 > limit:
            out.append(cur)
            cur = para
        else:
            cur = f"{cur}\n\n{para}" if cur else para
    if cur:
        out.append(cur)
    return out


def tg(method, token, **params):
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=data)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {"seen": []}


def save_state(state, sent):
    seen = state.get("seen", []) + [s for s in sent if s not in state.get("seen", [])]
    state["seen"] = seen[-800:]
    state["last_run"] = int(time.time())
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=0)


def main():
    args = set(sys.argv[1:])
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")

    if "--chat-id" in args:
        if not token:
            sys.exit("Set TELEGRAM_BOT_TOKEN first.")
        for u in tg("getUpdates", token).get("result", []):
            chat = (u.get("message") or {}).get("chat") or {}
            if chat:
                print(chat.get("id"), chat.get("first_name") or chat.get("title") or "")
        return

    state = load_state()
    text, sent = build(state)

    if "--dry-run" in args:
        print(text)
        return

    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        sys.exit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.")
    for part in chunks(text):
        tg("sendMessage", token, chat_id=chat_id, text=part,
           parse_mode="HTML", disable_web_page_preview="true")
    save_state(state, sent)


if __name__ == "__main__":
    main()
