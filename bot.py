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
NEWS_MAX_AGE_HOURS = 3    # never send news older than this
MAX_POSTS_PER_RUN = 12    # protects against floods (e.g. after a pause)
TRANSLATE_TO = "ru"       # language for titles and text; "" keeps the original
TEXT_LIMIT = 700          # max characters of news text per post
CAPTION_LIMIT = 1024      # Telegram's limit for a photo caption
DROP_ALERT_PCT = -2.0     # flag a daily move at or below this
DRAWDOWN_ALERT_PCT = -10.0  # flag a fall from the 1-year high at or below this

# Only USA, Moldova and crypto. Claude also skips news about other countries.
MARKET_FEEDS = [
    ("CNBC", "https://www.cnbc.com/id/20910258/device/rss/rss.html"),   # Economy / markets
    ("CNBC", "https://www.cnbc.com/id/10000664/device/rss/rss.html"),   # Finance
    ("CNBC", "https://www.cnbc.com/id/100003114/device/rss/rss.html"),  # Top news
    ("MarketWatch", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
    ("Investing.com", "https://www.investing.com/rss/news_25.rss"),    # Stock market
    ("Investing.com", "https://www.investing.com/rss/news_14.rss"),    # Economy
]
# US market headlines worth keeping: rates, inflation, indexes, ETFs, big companies.
MARKET_KEEP = re.compile(
    r"(\bfed\b|fomc|powell|interest rate|rate (cut|hike)|"
    r"\byields?\b|treasur|\bbonds?\b|inflation|\bcpi\b|\bpce\b|jobs report|payrolls?|"
    r"unemployment|\bgdp\b|recession|s&p|nasdaq|\bdow\b|stock market|\bstocks?\b|\betfs?\b|"
    r"earnings|revenue|profit|guidance|wall street|\boil\b|\bgold\b|tariff|trade (war|deal)|"
    r"trump|white house|congress|\bdollar\b|bitcoin|crypto|ipo|merger|acquisition|takeover|"
    r"layoffs?|bankrupt|downgrade|upgrade|nvidia|apple|microsoft|tesla|amazon|alphabet|google|meta)", re.I)

CRYPTO_FEEDS = [
    ("Cointelegraph", "https://cointelegraph.com/rss"),
    ("Decrypt", "https://decrypt.co/feed"),
    ("The Block", "https://www.theblock.co/rss.xml"),
    ("Bitcoin Magazine", "https://bitcoinmagazine.com/.rss/full/"),
    ("CryptoSlate", "https://cryptoslate.com/feed/"),
    ("ForkLog", "https://forklog.com/feed"),
]
CRYPTO_KEEP = re.compile(
    r"(bitcoin|\bbtc\b|ether|\beth\b|solana|\bsol\b|\bxrp\b|ripple|stablecoin|tether|usdt|usdc|"
    r"\betfs?\b|\bsec\b|cftc|binance|coinbase|kraken|blackrock|strategy|saylor|regulat|law|bill|"
    r"hack|exploit|price|rally|crash|surge|plunge|record|whale|inflow|outflow|treasury|reserve|"
    r"биткоин|эфир|стейблкоин|биржа|ETF|SEC|регулир|взлом|курс|рост|паден)", re.I)

# Moldova: economy and money news, including bank deposit offers.
MD_NEWS_FEEDS = [
    ("Bani.md", "https://bani.md/rss"),
    ("NewsMaker", "https://newsmaker.md/rss/"),
    ("Point.md", "https://point.md/ru/rss/novosti"),
    ("IPN", "https://www.ipn.md/ru/rss"),
]
MD_NEWS_KEEP = re.compile(
    r"(depozit|dobând|banc[aăi]|credit|leu|lei|curs|infla[țt]i|BNM|salari|pensi|tarif|pre[țt]|"
    r"economi|buget|impozit|tax[aă]|investi|bursa|obliga[țt]iun|VMS|"
    r"депозит|вклад|банк|кредит|ставк|лей|леев|курс|инфляц|НБМ|Нацбанк|зарплат|пенси|тариф|цен[аы]|"
    r"экономик|бюджет|налог|инвест|облигац|гособлигац|ипотек|maib|Moldindconbank|Victoriabank|"
    r"OTP|Eximbank|FinComBank|Energbank|ProCredit|Comerțbank|EuroCreditBank)", re.I)

# Bank deposits and savings offers in the USA (CD and high-yield savings rates).
US_DEPOSIT_FEEDS = [
    ("NerdWallet", "https://www.nerdwallet.com/blog/feed/"),
    ("CNBC", "https://www.cnbc.com/id/21324812/device/rss/rss.html"),  # Personal finance
]
US_DEPOSIT_KEEP = re.compile(
    r"(\bCDs?\b|certificate of deposit|savings|high-yield|\bAPY\b|money market|deposit|"
    r"bank bonus|interest rate|treasur|I bonds?)", re.I)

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
AI_PROMPT = """Ты разбираешь финансовые новости простым русским языком.

Напиши ответ строго в таком виде, без вступлений, всего не больше 90 слов:
💡 Простыми словами: 1–2 коротких предложения, что произошло, без терминов (если термин нужен — поясни его в скобках).
🎯 На что влияет: какие рынки, отрасли, компании, валюты, сырьё или страны это может задеть.
➕ Хорошее: 1 предложение, какие хорошие последствия это может повлечь и для кого.
➖ Плохое: 1 предложение, какие плохие последствия или риски это может повлечь и для кого.
Не советуй покупать, продавать или вкладывать во что-либо и не предсказывай конкретные цены.

Если новость не про деньги, ставки, рынки или экономику, ответь одним словом: SKIP."""

# Short MarketTwits-style posts ("flashes"), written by Claude from each news item.
# FLASH = False brings back the old long posts with a photo. The model can be
# changed with the repository variable FLASH_MODEL.
FLASH = True
FLASH_MODEL = os.environ.get("FLASH_MODEL") or "claude-haiku-5-5"
RECENT_KEEP = 40          # recent flashes shown to Claude, so one story is posted once
FLASH_PROMPT = """Ты редактор финансового Telegram-канала в стиле ленты биржевого терминала.
Из новости сделай короткий пост-молнию на русском языке.

Ответь только JSON-объектом, без пояснений и без ```:
{"skip": false, "score": 4, "mark": "⚠️", "flags": "🇺🇸", "tags": ["#фрс", "#дкп", "#сша"], "text": "…",
 "important": false, "affects": "", "good": "", "bad": "", "ticker": "^GSPC", "caveat": ""}

Канал публикует мало постов: только самые важные новости, в основном про акции.
- score: важность для инвестора в акции от 1 до 5.
  5 — двигает весь рынок США или крупную компанию: решение ФРС, инфляция и рынок труда США,
      отчёт или прогноз крупной компании, обвал или взлёт индекса, крупная сделка, громкий иск.
  4 — заметная новость про конкретную публичную компанию США или про биткоин/эфир с цифрами;
      предложения банков по вкладам; решение НБМ по ставке.
  3 и ниже — всё остальное (обзоры, мнения, мелкие компании, альткоины, политика, общие новости).
  Будь строгим: в среднем только 1–2 новости из 10 заслуживают 4–5.

Охват канала: только США, Молдова и криптовалюты.
- skip = true, если новость в основном про другие страны (Европа, Китай, Россия, Украина и т. д.) и не
  касается напрямую рынков США, Молдовы или крипты. Пошлины США против Китая — это новость про США.
- skip = true, если новость не влияет на рынки, экономику, компании, банки, валюты, сырьё или крипту;
  если это реклама без конкретного предложения, мнение без новых фактов, лайфстайл, спорт, политика
  без экономических последствий, происшествия; или если та же новость уже есть в списке
  «Уже отправлено» (даже из другого источника). При skip = true остальные поля можно не заполнять.
- Предложения банков США и Молдовы по вкладам и накопительным счетам (новый депозит, акция, ставка,
  например «вклад на 6 месяцев под 10%») — важная тема, не пропускай их. В text укажи банк, срок,
  ставку, валюту и главные условия, если они есть в новости. mark для них: 🏦, теги: #депозиты и страна.
- Внутри строк JSON для кавычек используй «ёлочки», не прямые двойные кавычки.

Поля:
- mark: значок важности или пустая строка. ❗️ срочное и очень важное (решение ФРС или НБМ по ставке,
  резкое заявление президента, обвал или взлёт рынка); ⚠️ важное или тревожное; 💥 позитив, сильный рост;
  ❌ негатив, падение, отказ; ✴️ любая новость про крипту; 🏦 вклады. Можно сочетать: ⚠️✴️, 💥✴️.
- flags: 🇺🇸, 🇲🇩 или пусто (для крипты без страны).
- tags: 2–4 хэштега строчными. Тема: #экономика #дкп #инфляция #нефть #золото #валюта #крипто
  #отчетность #торговля #ipo #сделка #банки #депозиты. Страна: #сша #молдова. Для компании или монеты
  добавь тикер латиницей заглавными: #AAPL #NVDA #BTC #ETH.
- text: суть в 1–2 коротких предложениях, не больше 280 знаков, сухо, без воды и без оценок. Цифры,
  проценты и имена сохраняй точно. Если в новости громкое заявление официального лица, напиши его
  ЗАГЛАВНЫМИ БУКВАМИ и в конце «— Фамилия». Не добавляй фактов, которых нет в новости. Источник не пиши.
- important = true для новостей, которые заметно влияют на рынки, отрасль, крупные компании, ставки,
  валюты, сырьё или крипту (обычно с ❗️ ⚠️ 💥 ❌). Для мелких новостей false.
- Только если important = true, иначе "" (разбор, каждое поле 1 короткое предложение, простыми словами):
  affects: на что это может повлиять — рынки, отрасли, компании, валюты, сырьё;
  good: какие хорошие последствия это может повлечь и для кого;
  bad: какие плохие последствия или риски это может повлечь и для кого.

- ticker: тикер Yahoo Finance главного актива новости: акция США (AAPL, NVDA), ETF (SPY, QQQ),
  "^GSPC" для новостей про весь рынок США (ФРС, инфляция, экономика), "BTC-USD" или "ETH-USD" для крипты.
  Пустая строка для вкладов и новостей Молдовы без публичных акций.
- caveat: 1 короткое предложение, только если данные ненадёжны: дата неизвестна или новость старше
  3 часов; это слухи или анонимный источник; новость противоречит посту из списка «Уже отправлено»
  (скажи, какому). Иначе ""."""

MIN_SCORE = 4  # only news with at least this importance is posted (1–5)

SIGNAL_PROMPT = """Ты аналитик. По новости и рыночным данным дай общий сигнал по активу на ближайшие
1–3 месяца. Это не персональная рекомендация: портфель читателя неизвестен, но отказываться из-за этого
не нужно — оцени сам актив.

Ответь только JSON-объектом, без пояснений и без ```:
{"signal": "yes", "why": "…", "risk": "…"}

- signal: одно из
  "yes" — факторы скорее в пользу покупки на 1–3 месяца;
  "no" — факторы скорее против покупки;
  "risk" — покупка сейчас рискованна (сильная волатильность, неопределённость, резкое движение уже прошло);
  "nodata" — нет надёжных данных: в новости только заголовок без фактов, рыночных данных нет, они
  устарели, или новость и данные противоречат друг другу.
- why: 1–2 предложения: какие факторы из новости И из рыночных данных (цена, динамика за месяц и
  3 месяца, расстояние от максимума) определили сигнал. Называй конкретные цифры из данных.
- risk: 1 предложение: главный риск для этого сигнала.
- Не делай вывод только по заголовку. Не выдумывай данные, которых нет ниже. Не обещай доходность и
  не называй целевые цены; предположения пиши со словами «может», «вероятно».
- Внутри строк JSON используй кавычки «ёлочки»."""
SIGNAL_LABELS = {"yes": "✅ Скорее да", "no": "❌ Скорее нет",
                 "risk": "⚠️ Риск высокий", "nodata": "ℹ️ Недостаточно данных"}
ASSET_NAMES = {"^GSPC": "S&P 500", "BTC-USD": "BTC", "ETH-USD": "ETH"}

# Premarket: biggest moves of US stocks before the open, sent once a weekday at
# PREMARKET_AT New York time (the regular session opens at 9:30).
PREMARKET = True
PREMARKET_AT = 9
PREMARKET_MIN_CAP = 300e6  # ignore tiny companies
NY = ZoneInfo("America/New_York")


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
                try:  # Investing.com: "2026-12-09 11:00:24", UTC
                    date = datetime.strptime(raw.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                except ValueError:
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


def ask_claude(model, system, text, max_tokens=4000, effort=None):
    """One request to Claude; returns the reply text, or None if it is off or failed."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    try:
        import anthropic
    except ImportError:
        print("[warn] claude: the anthropic package is not installed", file=sys.stderr)
        return None
    extra = {}
    if effort:
        extra["output_config"] = {"effort": effort}
    if model in FALLBACK_MODELS:
        extra.update(betas=["server-side-fallback-2026-07-01"], fallbacks="default")
    try:
        client = anthropic.Anthropic(max_retries=3)
        resp = client.beta.messages.create(
            model=model, max_tokens=max_tokens, system=system,
            messages=[{"role": "user", "content": text}], **extra)
    except anthropic.AuthenticationError:
        print("[warn] claude: ANTHROPIC_API_KEY is invalid", file=sys.stderr)
        return None
    except anthropic.PermissionDeniedError as e:
        print(f"[warn] claude: no access ({e.message})", file=sys.stderr)
        return None
    except anthropic.BadRequestError as e:
        print(f"[warn] claude: bad request ({e.message})", file=sys.stderr)
        return None
    except anthropic.RateLimitError:
        print("[warn] claude: rate limited", file=sys.stderr)
        return None
    except anthropic.APIStatusError as e:
        print(f"[warn] claude: HTTP {e.status_code} {e.message}", file=sys.stderr)
        return None
    except anthropic.APIConnectionError as e:
        print(f"[warn] claude: connection error {e}", file=sys.stderr)
        return None
    if resp.stop_reason == "refusal":
        print("[warn] claude: model declined", file=sys.stderr)
        return None
    return "".join(b.text for b in resp.content if b.type == "text").strip()


def explain(it):
    """Plain-language explanation for the long post format; "" if off, skipped or failed."""
    if not EXPLAIN:
        return ""
    news = (f"Заголовок: {it['title']}\nТекст: {it['text']}\n"
            f"Оригинальный заголовок: {it.get('orig_title', '')}\nИсточник: {it['source']}")
    out = ask_claude(AI_MODEL, AI_PROMPT, news, effort="low") or ""
    return "" if out.upper().startswith("SKIP") else out


def ask_json(model, system, text):
    """Ask Claude for a JSON object; one retry if the reply is not valid JSON. None on failure."""
    for attempt in range(2):
        out = ask_claude(model, system, text, max_tokens=2000)
        if out is None:
            return None
        m = re.search(r"\{.*\}", out, re.S)
        try:
            d = json.loads(m.group(0)) if m else None
        except ValueError:
            d = None
        if isinstance(d, dict):
            return d
        print(f"[warn] claude: not JSON: {out[:400]!r}", file=sys.stderr)
        text += ("\n\nПрошлый ответ не был корректным JSON. Верни только JSON-объект; внутри строк "
                 "используй кавычки «ёлочки», а не прямые двойные кавычки.")
    return None


def flash(it, recent):
    """Ask Claude for a short post. Returns a dict, {"skip": True}, or None on failure."""
    when = it["date"].astimezone(TZ).strftime("%d.%m.%Y %H:%M") if it["date"] else "неизвестно"
    news = (f"Сейчас: {datetime.now(TZ):%d.%m.%Y %H:%M} (Кишинёв). Опубликовано: {when}.\n"
            f"Источник: {it['source']}\nЗаголовок: {it['title']}\nТекст: {shorten(it['text'], 1500)}\n\n"
            "Уже отправлено:\n" + ("\n".join(f"- {r}" for r in recent[-RECENT_KEEP:]) or "(пусто)"))
    d = ask_json(FLASH_MODEL, FLASH_PROMPT, news)
    if d is None:
        return None
    try:
        score = int(d.get("score") or 0)
    except (TypeError, ValueError):
        score = 0
    if d.get("skip") or score < MIN_SCORE:
        return {"skip": True}
    if not str(d.get("text") or "").strip():
        return None
    return d


def market_data(symbol):
    """Recent price facts for a Yahoo symbol as text lines, or None."""
    try:
        url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
               + urllib.parse.quote(symbol) + "?range=1y&interval=1d")
        r = json.loads(fetch(url))["chart"]["result"][0]
        meta = r["meta"]
        bars = [(t, c) for t, c in zip(r["timestamp"], r["indicators"]["quote"][0]["close"]) if c is not None]
    except Exception as e:
        print(f"[warn] market data {symbol}: {e}", file=sys.stderr)
        return None
    if len(bars) < 70:
        return None
    price = meta.get("regularMarketPrice") or bars[-1][1]
    at = datetime.fromtimestamp(meta.get("regularMarketTime") or bars[-1][0], timezone.utc).astimezone(TZ)
    closes = [c for _, c in bars]

    def ago(days):  # change since the last close at least `days` days ago
        edge = bars[-1][0] - days * 86400
        past = [c for t, c in bars if t <= edge]
        return (price / (past[-1] if past else closes[0]) - 1) * 100

    def ch(n):
        return ((price / closes[-2] - 1) * 100 if n == 1 else ago({21: 30, 63: 91}[n]))

    high, low = max(closes + [price]), min(closes + [price])
    cur = meta.get("currency") or ""
    return {
        "at": at,
        "text": (f"{meta.get('longName') or meta.get('shortName') or symbol} ({symbol}), данные на "
                 f"{at:%d.%m.%Y %H:%M} по Кишинёву: цена {price:,.2f} {cur}; за последний торговый день {ch(1):+.1f}%, "
                 f"за месяц {ch(21):+.1f}%, за 3 месяца {ch(63):+.1f}%; от максимума за год "
                 f"{(price / high - 1) * 100:+.1f}%, от минимума за год {(price / low - 1) * 100:+.1f}%."),
    }


def signal(it, d):
    """1–3 month signal for the post's main asset; dict with label, why, risk, sources, or None."""
    symbol = str(d.get("ticker") or "").strip().upper()
    if not symbol or len(symbol) > 12:
        return None
    md = market_data(symbol)
    when = it["date"].astimezone(TZ).strftime("%d.%m.%Y %H:%M") if it["date"] else "дата неизвестна"
    news = (f"Сейчас: {datetime.now(TZ):%d.%m.%Y %H:%M} (Кишинёв).\nАктив: {symbol}\n\n"
            f"Новость ({it['source']}, {when}):\nЗаголовок: {it['title']}\nТекст: {shorten(it['text'], 1500)}\n"
            f"Пересказ: {d.get('text')}\n\nРыночные данные (Yahoo Finance):\n"
            + (md["text"] if md else "нет данных"))
    r = ask_json(FLASH_MODEL, SIGNAL_PROMPT, news)
    if not r:
        return None
    key = str(r.get("signal") or "").strip().lower()
    if key not in SIGNAL_LABELS:
        key = "nodata"
    sources = [f"{it['source']}, {when}"]
    if md:
        sources.append(f"Yahoo Finance, {md['at']:%d.%m %H:%M}")
    return {"label": SIGNAL_LABELS[key], "why": str(r.get("why") or "").strip(),
            "risk": str(r.get("risk") or "").strip(), "sources": sources,
            "asset": ASSET_NAMES.get(symbol, symbol)}


def flash_html(it, d):
    tags = " ".join(t if t.startswith("#") else "#" + t
                    for t in (str(x).strip().replace(" ", "_") for x in d.get("tags") or []) if t)
    flags = "".join(str(d.get("flags") or "").split())
    head = f"{d.get('mark') or ''}{flags}{tags}".strip()
    src = f"— <a href=\"{html.escape(it['link'], quote=True)}\">{html.escape(it['source'])}</a>"
    out = (html.escape(head) + "\n" if head else "") + html.escape(str(d["text"]).strip()) + "\n" + src
    rows = [(label, str(d.get(k) or "").strip()) for label, k in
            (("🎯 На что влияет", "affects"), ("➕ Хорошее", "good"), ("➖ Плохое", "bad"))]
    rows = [(label, v) for label, v in rows if v]
    if d.get("important") and rows:
        out += "\n\n🔍 <b>Разбор</b>\n" + "\n".join(f"{label}: {html.escape(v)}" for label, v in rows)
    sg = d.get("signal")
    if sg:
        out += (f"\n\n🤔 <b>Стоит ли покупать {html.escape(sg['asset'])} (1–3 мес.)? {sg['label']}</b>")
        if sg["why"]:
            out += f"\nПричина: {html.escape(sg['why'])}"
        if sg["risk"]:
            out += f"\nГлавный риск: {html.escape(sg['risk'])}"
        out += f"\n<i>Источники: {html.escape('; '.join(sg['sources']))}</i>"
    caveat = str(d.get("caveat") or "").strip()
    if caveat:
        out += f"\n\n⚠️ <i>{html.escape(caveat)}</i>"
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

FEEDS_VERSION = 3  # bump when sources change: news already out is then not sent again


def all_items():
    items = (collect(MD_FEEDS, MD_KEEP, MD_DROP) + collect(MD_NEWS_FEEDS, MD_NEWS_KEEP)
             + collect(MARKET_FEEDS, MARKET_KEEP) + collect(US_DEPOSIT_FEEDS, US_DEPOSIT_KEEP)
             + collect(CRYPTO_FEEDS, CRYPTO_KEEP))
    out, links = [], set()
    for it in items:
        if it["link"] not in links:
            links.add(it["link"])
            out.append(it)
    return out


def new_items(state):
    seen = set(state.get("seen", []))
    cutoff = datetime.now(timezone.utc) - timedelta(hours=NEWS_MAX_AGE_HOURS)
    items = [i for i in all_items() if i["link"] not in seen and (i["date"] is None or i["date"] >= cutoff)]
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


def premarket_text():
    """Biggest premarket moves of US stocks, or None if the market is not in premarket."""
    quotes = {}
    for scr in ("day_gainers", "day_losers", "most_actives", "small_cap_gainers"):
        try:
            res = json.loads(fetch("https://query1.finance.yahoo.com/v1/finance/screener/predefined/"
                                   f"saved?scrIds={scr}&count=100"))
            for q in res["finance"]["result"][0]["quotes"]:
                quotes[q["symbol"]] = q
        except Exception as e:
            print(f"[warn] premarket {scr}: {e}", file=sys.stderr)
    pre = [q for q in quotes.values()
           if q.get("marketState") == "PRE" and q.get("preMarketChangePercent") is not None
           and (q.get("marketCap") or 0) >= PREMARKET_MIN_CAP and not re.search(r"[.\-]", q["symbol"])]
    if len(pre) < 4:
        return None
    pre.sort(key=lambda q: q["preMarketChangePercent"], reverse=True)
    up = [q for q in pre[:6] if q["preMarketChangePercent"] > 0]
    down = [q for q in reversed(pre[-6:]) if q["preMarketChangePercent"] < 0]

    def line(q, arrow):
        name = html.escape((q.get("shortName") or "")[:28].strip())
        return f"{arrow}🇺🇸#{html.escape(q['symbol'])} = {q['preMarketChangePercent']:+.0f}% · {name}"

    parts = [f"<b>Премаркет США · {datetime.now(NY):%d.%m}</b>"]
    try:
        _, fut, _ = quote("ES=F")
        parts.append(f"Фьючерс на S&P 500: {fut:+.1f}%")
    except Exception as e:
        print(f"[warn] premarket futures: {e}", file=sys.stderr)
    if up:
        parts.append("\n".join(line(q, "⬆️") for q in up))
    if down:
        parts.append("\n".join(line(q, "⬇️") for q in down))
    ny = datetime.now(NY)
    opens = ny.replace(hour=9, minute=30).astimezone(TZ)
    parts.append(f"<i>Основная сессия откроется в 9:30 по Нью-Йорку ({opens:%H:%M} по Кишинёву).</i>")
    return "\n\n".join(parts)


def premarket_slot(now=None):
    """Today's premarket date (New York) once PREMARKET_AT has passed, within 2 hours; else None."""
    now = (now or datetime.now(timezone.utc)).astimezone(NY)
    if now.weekday() >= 5 or not (PREMARKET_AT <= now.hour < PREMARKET_AT + 2) or now.hour * 60 + now.minute >= 9 * 60 + 30:
        return None
    return f"{now:%Y-%m-%d}"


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

    if mode == "preview":
        dry = True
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

    if mode == "premarket":
        text = premarket_text() or "Сейчас не премаркет: данных нет."
        if dry:
            print(text)
        else:
            tg("sendMessage", token, chat_id=chat_id, text=text, parse_mode="HTML")

    if mode == "preview":  # show the newest news as posts in the log, send nothing
        state = load_state()
        state["seen"], state["recent"] = [], []
        global MAX_POSTS_PER_RUN, NEWS_MAX_AGE_HOURS
        MAX_POSTS_PER_RUN, NEWS_MAX_AGE_HOURS = 40, 12
        run_news(state, token, chat_id, dry=True)

    if mode == "loop":
        run_loop(token, chat_id)


def run_news(state, token, chat_id, dry=False):
    """Send every new item once; returns how many were sent (or printed)."""
    if not dry and state.get("feeds_version") != FEEDS_VERSION:
        # New sources: take what they already have as sent, so the chat is not flooded.
        seen = state.setdefault("seen", [])
        seen.extend(i["link"] for i in all_items() if i["link"] not in set(seen))
        state["feeds_version"] = FEEDS_VERSION
        print("new sources: current news marked as sent", file=sys.stderr)
        return 0
    items = new_items(state)
    use_flash = FLASH and os.environ.get("ANTHROPIC_API_KEY")
    if not use_flash:
        items = prepare(items)
    recent = state.setdefault("recent", [])
    sent = 0
    for it in items:
        d = None
        if use_flash:
            if not it["text"]:
                page_details(it)
            d = flash(it, recent)
            if d and d.get("skip"):
                print(f"skip: {it['source']}: {it['title'][:90]}", file=sys.stderr)
                if not dry:
                    state.setdefault("seen", []).append(it["link"])
                continue
            if d is None:  # Claude failed: fall back to the long post
                it = prepare([it])[0]
            else:
                d["signal"] = signal(it, d)
        if dry:
            print((flash_html(it, d) if d else post_html(it, 4000)) + "\n" + "-" * 40)
        else:
            try:
                if d:
                    tg("sendMessage", token, chat_id=chat_id, text=flash_html(it, d),
                       parse_mode="HTML", disable_web_page_preview="true")
                else:
                    send_post(it, token, chat_id)
            except Exception as e:
                print(f"[warn] send {it['link']}: {e}", file=sys.stderr)
                continue
            state.setdefault("seen", []).append(it["link"])
            time.sleep(1.5)
        if d:
            recent.append(str(d["text"])[:200])
            del recent[:-RECENT_KEEP]
        sent += 1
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
        pm = premarket_slot() if PREMARKET else None
        if pm and state.get("premarket_slot") != pm:
            try:
                text = premarket_text()
                if text:
                    tg("sendMessage", token, chat_id=chat_id, text=text, parse_mode="HTML")
                    print(f"premarket sent for {pm}", file=sys.stderr)
            except Exception as e:
                print(f"[warn] premarket: {e}", file=sys.stderr)
            state["premarket_slot"] = pm
            changed = True
        before = (len(state.get("seen", [])), state.get("feeds_version"))
        try:
            sent = run_news(state, token, chat_id)
        except Exception as e:
            print(f"[warn] news check failed: {e}", file=sys.stderr)
            sent = 0
        if sent:
            print(f"{datetime.now(TZ):%H:%M} news: {sent} item(s)", file=sys.stderr)
        if (len(state.get("seen", [])), state.get("feeds_version")) != before:
            changed = True  # skipped news or new sources: remember them too
        if sent or changed:
            save_state(state)
            push_state()
        if time.time() + LOOP_INTERVAL > stop:
            break
        time.sleep(LOOP_INTERVAL)


if __name__ == "__main__":
    main()
