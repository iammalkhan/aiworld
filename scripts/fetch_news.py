#!/usr/bin/env python3
"""AIworld news fetcher.

Reads RSS/Atom feeds from scripts/feeds.json, keeps only AI stories, makes a
70-80 word summary, picks a small image, and writes data/news.json.

Needs no paid service and no extra packages (standard library only).
Optional: set GEMINI_API_KEY (a free-tier key) to get Hindi headline + summary.

Environment variables (all optional):
  FEEDS_FILE      path to the feeds list           (default scripts/feeds.json)
  OUT_FILE        where to write the result        (default data/news.json)
  MAX_ITEMS       how many stories to keep         (default 60)
  MAX_NEW_PER_RUN how many new stories to process  (default 25)
  FETCH_PAGES     1 = open article pages for og:image / more text (default 1)
  GEMINI_API_KEY  enables Hindi summaries
  GEMINI_MODEL    model name for Gemini            (default gemini-3.1-flash-lite)
"""
import hashlib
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
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FEEDS_FILE = os.environ.get("FEEDS_FILE", os.path.join(ROOT, "scripts", "feeds.json"))
OUT_FILE = os.environ.get("OUT_FILE", os.path.join(ROOT, "data", "news.json"))
MAX_ITEMS = int(os.environ.get("MAX_ITEMS", "60"))
MAX_NEW = int(os.environ.get("MAX_NEW_PER_RUN", "25"))
FETCH_PAGES = os.environ.get("FETCH_PAGES", "1") == "1"
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL") or "gemini-3.1-flash-lite"
UA = "Mozilla/5.0 (compatible; AIworldBot/1.0; +https://github.com)"

NS = {
    "media": "http://search.yahoo.com/mrss/",
    "content": "http://purl.org/rss/1.0/modules/content/",
    "atom": "http://www.w3.org/2005/Atom",
    "dc": "http://purl.org/dc/elements/1.1/",
}

AI_WORDS = re.compile(
    r"\b(artificial intelligence|machine learning|deep learning|neural network|large language model|"
    r"llms?|gpt[- ]?\d*|chatgpt|openai|anthropic|claude|gemini|deepmind|copilot|chatbots?|"
    r"generative|agentic|ai agents?|llama|mistral|nvidia|hugging ?face|sora|midjourney|diffusion)\b",
    re.I,
)
AI_TOKEN = re.compile(r"\bA\.?I\.?\b")  # case sensitive "AI"

CATEGORY_RULES = [  # first match wins
    ("भारत", re.compile(r"\b(india|indian|delhi|mumbai|bengaluru|bangalore|hyderabad|isro|meity|reliance|tata|infosys)\b", re.I)),
    ("सेफ्टी", re.compile(r"\b(safety|alignment|risk|regulat\w*|ban|law|lawsuit|privacy|deepfake|misuse|oversight|guardrails?|copyright|policy)\b", re.I)),
    ("रिसर्च", re.compile(r"\b(research|researchers?|study|paper|arxiv|scientists?|benchmark|experiment)\b", re.I)),
    ("मॉडल्स", re.compile(r"\b(model|gpt[- ]?\d*|gemini|claude|llama|mistral|deepseek|qwen|release[sd]?|launch(?:es|ed)?)\b", re.I)),
    ("कंपनियां", re.compile(r"\b(funding|raises?|raised|valuation|acquire[sd]?|acquisition|startup|ipo|revenue|investors?|billion|million|partnership)\b", re.I)),
]


def log(*a):
    print(*a, file=sys.stderr)


def http_get(url, timeout=20, limit=2_000_000):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(limit)


def strip_tags(s):
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s or "")
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def local(tag):
    return tag.rsplit("}", 1)[-1]


def child_text(node, name):
    for c in node:
        if local(c.tag) == name and (c.text or "").strip():
            return c.text.strip()
    return ""


def parse_date(s):
    if not s:
        return None
    try:
        d = parsedate_to_datetime(s)
    except Exception:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc)


def find_image(node, raw_html):
    for c in node.iter():
        t = local(c.tag)
        if t in ("content", "thumbnail") and c.tag.startswith("{" + NS["media"] + "}"):
            url = c.get("url")
            typ = (c.get("type") or "") + (c.get("medium") or "")
            if url and (t == "thumbnail" or "image" in typ or re.search(r"\.(jpe?g|png|webp)(\?|$)", url, re.I)):
                return url
        if t == "enclosure":
            if (c.get("type") or "").startswith("image") and c.get("url"):
                return c.get("url")
    m = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', raw_html or "", re.I)
    if m and m.group(1).startswith("http"):
        return m.group(1)
    return None


def parse_feed(data, source):
    root = ET.fromstring(data)
    out = []
    if local(root.tag) == "feed":  # Atom
        entries = [e for e in root if local(e.tag) == "entry"]
        for e in entries:
            link = ""
            for l in e:
                if local(l.tag) == "link" and (l.get("rel") in (None, "alternate")):
                    link = l.get("href") or link
            raw = child_text(e, "content") or child_text(e, "summary")
            out.append({
                "title": strip_tags(child_text(e, "title")),
                "link": link,
                "raw": raw,
                "published": parse_date(child_text(e, "published") or child_text(e, "updated")),
                "image": find_image(e, raw),
                "source": source,
            })
    else:  # RSS
        channel = next((c for c in root if local(c.tag) == "channel"), root)
        for it in channel:
            if local(it.tag) != "item":
                continue
            raw_full = ""
            raw_desc = ""
            for c in it:
                if local(c.tag) == "encoded":
                    raw_full = c.text or ""
                elif local(c.tag) == "description":
                    raw_desc = c.text or ""
            raw = raw_full or raw_desc
            out.append({
                "title": strip_tags(child_text(it, "title")),
                "link": child_text(it, "link") or child_text(it, "guid"),
                "raw": raw,
                "desc": strip_tags(raw_desc),
                "published": parse_date(child_text(it, "pubDate") or child_text(it, "date")),
                "image": find_image(it, raw),
                "source": source,
            })
    return out


def is_ai(title, text):
    blob = f"{title} {text[:600]}"
    return bool(AI_WORDS.search(blob) or AI_TOKEN.search(blob))


def categorize(title, text):
    blob = f"{title} {text[:500]}"
    for name, rx in CATEGORY_RULES:
        if rx.search(blob):
            return name
    return "सब"


def page_extras(url):
    """Open the article page once: og:image and paragraph text."""
    try:
        page = http_get(url, timeout=12, limit=1_500_000).decode("utf-8", "ignore")
    except Exception as e:
        log("  page fetch failed:", url, e)
        return None, ""
    img = None
    m = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', page, re.I) or \
        re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', page, re.I)
    if m:
        img = html.unescape(m.group(1))
    paras = [strip_tags(p) for p in re.findall(r"(?is)<p[^>]*>(.*?)</p>", page)]
    paras = [p for p in paras if len(p.split()) >= 12]
    return img, " ".join(paras[:8])


def lead_summary(text, lo=60, hi=80):
    """Take sentences from the start until we have about 60-80 words."""
    sents = re.split(r"(?<=[.!?])\s+", text.strip())
    out, n = [], 0
    for s in sents:
        w = len(s.split())
        if n and n + w > hi:
            break
        out.append(s)
        n += w
        if n >= lo:
            break
    summ = " ".join(out)
    words = summ.split()
    if len(words) > hi:  # one very long sentence
        summ = " ".join(words[:hi]).rstrip(",;:") + "..."
    return summ


GEMINI_FAILS = 0


def gemini_hindi(title, summary_en):
    global GEMINI_FAILS
    if GEMINI_FAILS >= 3:
        return "", ""
    """Optional: Hindi title + 70-80 word summary using a free-tier Gemini key."""
    prompt = (
        "Rewrite this AI news item in everyday spoken Hindi (Devanagari) for a news app. "
        "Use common English words people actually say (AI, डेटा, मॉडल, कंपनी) instead of heavy Hindi vocabulary. "
        "Use only facts present in the text; do not add numbers or claims. "
        "Summary must be 70-80 words. End sentences with a full stop (.) not the danda. "
        'Reply with JSON only: {"title": "...", "summary": "..."}\n\n'
        f"TITLE: {title}\nTEXT: {summary_en}"
    )
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.3},
    }).encode()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_KEY}"
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            resp = json.load(r)
        txt = resp["candidates"][0]["content"]["parts"][0]["text"]
        data = json.loads(txt)
        return data.get("title", "").strip(), data.get("summary", "").strip()
    except Exception as e:
        GEMINI_FAILS += 1
        log("  gemini failed:", e)
        return "", ""


def free_hindi(text):
    """No-key fallback: free Google Translate web endpoint (unofficial, may be rate limited)."""
    text = (text or "").strip()
    if not text:
        return ""
    parts = re.split(r"(?<=[.!?])\s+", text)
    out = []
    for part in parts:
        if not part:
            continue
        url = ("https://translate.googleapis.com/translate_a/single?client=gtx&sl=en&tl=hi&dt=t&q="
               + urllib.parse.quote(part))
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.load(r)
            out.append("".join(seg[0] for seg in data[0] if seg and seg[0]))
        except Exception as e:
            log("  translate failed:", e)
            return ""
        time.sleep(0.4)
    return " ".join(out).replace("।", ".").strip()


def main():
    feeds = json.load(open(FEEDS_FILE, encoding="utf-8"))
    old = {}
    if os.path.exists(OUT_FILE):
        try:
            for it in json.load(open(OUT_FILE, encoding="utf-8")).get("items", []):
                old[it["id"]] = it
        except Exception:
            pass

    fresh = []
    for f in feeds:
        try:
            log("feed:", f["name"])
            data = http_get(f["url"])
            entries = parse_feed(data, f["name"])
            log("  entries:", len(entries))
        except Exception as e:
            log("  FAILED:", f["name"], e)
            continue
        for e in entries:
            if not e["link"] or not e["title"]:
                continue
            text = strip_tags(e["raw"]) or e.get("desc", "")
            if not f.get("ai_only") and not is_ai(e["title"], text):
                continue
            e["_text"] = text
            fresh.append(e)

    cutoff = datetime.now(timezone.utc) - timedelta(days=10)
    items = dict(old)
    new_count = 0
    fresh.sort(key=lambda x: x["published"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    for e in fresh:
        iid = hashlib.sha1(e["link"].encode()).hexdigest()[:12]
        if iid in items:
            continue
        if e["published"] and e["published"] < cutoff:
            continue
        if new_count >= MAX_NEW:
            break
        text, image = e["_text"], e["image"]
        if FETCH_PAGES and (len(text.split()) < 55 or not image):
            og, body = page_extras(e["link"])
            image = image or og
            if len(text.split()) < 55 and body:
                text = (text + " " + body).strip()
        summary_en = lead_summary(text) if text else e["title"]
        item = {
            "id": iid,
            "title": e["title"],
            "summary_hi": "",
            "title_en": e["title"],
            "summary_en": summary_en,
            "category": categorize(e["title"], text),
            "source": e["source"],
            "url": e["link"],
            "image": image,
            "published": (e["published"] or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "likes": 0,
        }
        if GEMINI_KEY:
            t_hi, s_hi = gemini_hindi(e["title"], summary_en)
            if t_hi and s_hi:
                item["title"], item["summary_hi"] = t_hi, s_hi
                item["hi_src"] = "gemini"
            time.sleep(4)  # stay under free-tier rate limits
        if GEMINI_KEY and not item["summary_hi"]:
            continue  # no good Hindi yet: skip, it will be picked up again on the next run
        if not item["summary_hi"]:
            t_hi = free_hindi(e["title"]); s_hi = free_hindi(summary_en)
            if t_hi and s_hi:
                item["title"], item["summary_hi"] = t_hi, s_hi
        items[iid] = item
        new_count += 1
        log("  +", e["title"][:70])

    # back-fill Hindi for older items that still lack it (a few per run)
    fixed = 0
    limit = 15 if GEMINI_KEY else 20
    for it in items.values():
        if fixed >= limit:
            break
        if not it.get("summary_en"):
            continue
        src_en = it.get("title_en") or it["title"]
        if GEMINI_KEY and it.get("hi_src") != "gemini":
            t_hi, s_hi = gemini_hindi(src_en, it["summary_en"])
            time.sleep(4)
            if t_hi and s_hi:
                it["title"], it["summary_hi"], it["hi_src"] = t_hi, s_hi, "gemini"
                fixed += 1
                continue
        if not it.get("summary_hi"):
            s_hi = free_hindi(it["summary_en"]); t_hi = free_hindi(src_en)
            if s_hi and t_hi:
                it["summary_hi"], it["title"] = s_hi, t_hi
                fixed += 1
    log(f"hindi back-filled: {fixed}")

    merged = sorted(items.values(), key=lambda x: x["published"], reverse=True)[:MAX_ITEMS]
    out = {"updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "sample": False, "items": merged}
    os.makedirs(os.path.dirname(OUT_FILE), exist_ok=True)
    with open(OUT_FILE, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)
    log(f"done: {new_count} new, {len(merged)} total")


if __name__ == "__main__":
    main()
#!/usr/bin/env python3
"""AIworld news fetcher.

Reads RSS/Atom feeds from scripts/feeds.json, keeps only AI stories, makes a
70-80 word summary, picks a small image, and writes data/news.json.

Needs no paid service and no extra packages (standard library only).
Optional: set GEMINI_API_KEY (a free-tier key) to get Hindi headline + summary.

Environment variables (all optional):
  FEEDS_FILE      path to the feeds list           (default scripts/feeds.json)
  OUT_FILE        where to write the result        (default data/news.json)
  MAX_ITEMS       how many stories to keep         (default 60)
  MAX_NEW_PER_RUN how many new stories to process  (default 25)
  FETCH_PAGES     1 = open article pages for og:image / more text (default 1)
  GEMINI_API_KEY  enables Hindi summaries
  GEMINI_MODEL    model name for Gemini            (default gemini-3.1-flash-lite)
"""
import hashlib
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
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FEEDS_FILE = os.environ.get("FEEDS_FILE", os.path.join(ROOT, "scripts", "feeds.json"))
OUT_FILE = os.environ.get("OUT_FILE", os.path.join(ROOT, "data", "news.json"))
MAX_ITEMS = int(os.environ.get("MAX_ITEMS", "60"))
MAX_NEW = int(os.environ.get("MAX_NEW_PER_RUN", "25"))
FETCH_PAGES = os.environ.get("FETCH_PAGES", "1") == "1"
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL") or "gemini-3.1-flash-lite"
UA = "Mozilla/5.0 (compatible; AIworldBot/1.0; +https://github.com)"

NS = {
    "media": "http://search.yahoo.com/mrss/",
    "content": "http://purl.org/rss/1.0/modules/content/",
    "atom": "http://www.w3.org/2005/Atom",
    "dc": "http://purl.org/dc/elements/1.1/",
}

AI_WORDS = re.compile(
    r"\b(artificial intelligence|machine learning|deep learning|neural network|large language model|"
    r"llms?|gpt[- ]?\d*|chatgpt|openai|anthropic|claude|gemini|deepmind|copilot|chatbots?|"
    r"generative|agentic|ai agents?|llama|mistral|nvidia|hugging ?face|sora|midjourney|diffusion)\b",
    re.I,
)
AI_TOKEN = re.compile(r"\bA\.?I\.?\b")  # case sensitive "AI"

CATEGORY_RULES = [  # first match wins
    ("भारत", re.compile(r"\b(india|indian|delhi|mumbai|bengaluru|bangalore|hyderabad|isro|meity|reliance|tata|infosys)\b", re.I)),
    ("सेफ्टी", re.compile(r"\b(safety|alignment|risk|regulat\w*|ban|law|lawsuit|privacy|deepfake|misuse|oversight|guardrails?|copyright|policy)\b", re.I)),
    ("रिसर्च", re.compile(r"\b(research|researchers?|study|paper|arxiv|scientists?|benchmark|experiment)\b", re.I)),
    ("मॉडल्स", re.compile(r"\b(model|gpt[- ]?\d*|gemini|claude|llama|mistral|deepseek|qwen|release[sd]?|launch(?:es|ed)?)\b", re.I)),
    ("कंपनियां", re.compile(r"\b(funding|raises?|raised|valuation|acquire[sd]?|acquisition|startup|ipo|revenue|investors?|billion|million|partnership)\b", re.I)),
]


def log(*a):
    print(*a, file=sys.stderr)


def http_get(url, timeout=20, limit=2_000_000):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(limit)


def strip_tags(s):
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s or "")
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def local(tag):
    return tag.rsplit("}", 1)[-1]


def child_text(node, name):
    for c in node:
        if local(c.tag) == name and (c.text or "").strip():
            return c.text.strip()
    return ""


def parse_date(s):
    if not s:
        return None
    try:
        d = parsedate_to_datetime(s)
    except Exception:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc)


def find_image(node, raw_html):
    for c in node.iter():
        t = local(c.tag)
        if t in ("content", "thumbnail") and c.tag.startswith("{" + NS["media"] + "}"):
            url = c.get("url")
            typ = (c.get("type") or "") + (c.get("medium") or "")
            if url and (t == "thumbnail" or "image" in typ or re.search(r"\.(jpe?g|png|webp)(\?|$)", url, re.I)):
                return url
        if t == "enclosure":
            if (c.get("type") or "").startswith("image") and c.get("url"):
                return c.get("url")
    m = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', raw_html or "", re.I)
    if m and m.group(1).startswith("http"):
        return m.group(1)
    return None


def parse_feed(data, source):
    root = ET.fromstring(data)
    out = []
    if local(root.tag) == "feed":  # Atom
        entries = [e for e in root if local(e.tag) == "entry"]
        for e in entries:
            link = ""
            for l in e:
                if local(l.tag) == "link" and (l.get("rel") in (None, "alternate")):
                    link = l.get("href") or link
            raw = child_text(e, "content") or child_text(e, "summary")
            out.append({
                "title": strip_tags(child_text(e, "title")),
                "link": link,
                "raw": raw,
                "published": parse_date(child_text(e, "published") or child_text(e, "updated")),
                "image": find_image(e, raw),
                "source": source,
            })
    else:  # RSS
        channel = next((c for c in root if local(c.tag) == "channel"), root)
        for it in channel:
            if local(it.tag) != "item":
                continue
            raw_full = ""
            raw_desc = ""
            for c in it:
                if local(c.tag) == "encoded":
                    raw_full = c.text or ""
                elif local(c.tag) == "description":
                    raw_desc = c.text or ""
            raw = raw_full or raw_desc
            out.append({
                "title": strip_tags(child_text(it, "title")),
                "link": child_text(it, "link") or child_text(it, "guid"),
                "raw": raw,
                "desc": strip_tags(raw_desc),
                "published": parse_date(child_text(it, "pubDate") or child_text(it, "date")),
                "image": find_image(it, raw),
                "source": source,
            })
    return out


def is_ai(title, text):
    blob = f"{title} {text[:600]}"
    return bool(AI_WORDS.search(blob) or AI_TOKEN.search(blob))


def categorize(title, text):
    blob = f"{title} {text[:500]}"
    for name, rx in CATEGORY_RULES:
        if rx.search(blob):
            return name
    return "सब"


def page_extras(url):
    """Open the article page once: og:image and paragraph text."""
    try:
        page = http_get(url, timeout=12, limit=1_500_000).decode("utf-8", "ignore")
    except Exception as e:
        log("  page fetch failed:", url, e)
        return None, ""
    img = None
    m = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', page, re.I) or \
        re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', page, re.I)
    if m:
        img = html.unescape(m.group(1))
    paras = [strip_tags(p) for p in re.findall(r"(?is)<p[^>]*>(.*?)</p>", page)]
    paras = [p for p in paras if len(p.split()) >= 12]
    return img, " ".join(paras[:8])


def lead_summary(text, lo=60, hi=80):
    """Take sentences from the start until we have about 60-80 words."""
    sents = re.split(r"(?<=[.!?])\s+", text.strip())
    out, n = [], 0
    for s in sents:
        w = len(s.split())
        if n and n + w > hi:
            break
        out.append(s)
        n += w
        if n >= lo:
            break
    summ = " ".join(out)
    words = summ.split()
    if len(words) > hi:  # one very long sentence
        summ = " ".join(words[:hi]).rstrip(",;:") + "..."
    return summ


GEMINI_FAILS = 0


def gemini_hindi(title, summary_en):
    global GEMINI_FAILS
    if GEMINI_FAILS >= 3:
        return "", ""
    """Optional: Hindi title + 70-80 word summary using a free-tier Gemini key."""
    prompt = (
        "Rewrite this AI news item in everyday spoken Hindi (Devanagari) for a news app. "
        "Use common English words people actually say (AI, डेटा, मॉडल, कंपनी) instead of heavy Hindi vocabulary. "
        "Use only facts present in the text; do not add numbers or claims. "
        "Summary must be 70-80 words. End sentences with a full stop (.) not the danda. "
        'Reply with JSON only: {"title": "...", "summary": "..."}\n\n'
        f"TITLE: {title}\nTEXT: {summary_en}"
    )
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.3},
    }).encode()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_KEY}"
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            resp = json.load(r)
        txt = resp["candidates"][0]["content"]["parts"][0]["text"]
        data = json.loads(txt)
        return data.get("title", "").strip(), data.get("summary", "").strip()
    except Exception as e:
        GEMINI_FAILS += 1
        log("  gemini failed:", e)
        return "", ""


def free_hindi(text):
    """No-key fallback: free Google Translate web endpoint (unofficial, may be rate limited)."""
    text = (text or "").strip()
    if not text:
        return ""
    parts = re.split(r"(?<=[.!?])\s+", text)
    out = []
    for part in parts:
        if not part:
            continue
        url = ("https://translate.googleapis.com/translate_a/single?client=gtx&sl=en&tl=hi&dt=t&q="
               + urllib.parse.quote(part))
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.load(r)
            out.append("".join(seg[0] for seg in data[0] if seg and seg[0]))
        except Exception as e:
            log("  translate failed:", e)
            return ""
        time.sleep(0.4)
    return " ".join(out).replace("।", ".").strip()


def main():
    feeds = json.load(open(FEEDS_FILE, encoding="utf-8"))
    old = {}
    if os.path.exists(OUT_FILE):
        try:
            for it in json.load(open(OUT_FILE, encoding="utf-8")).get("items", []):
                old[it["id"]] = it
        except Exception:
            pass

    fresh = []
    for f in feeds:
        try:
            log("feed:", f["name"])
            data = http_get(f["url"])
            entries = parse_feed(data, f["name"])
            log("  entries:", len(entries))
        except Exception as e:
            log("  FAILED:", f["name"], e)
            continue
        for e in entries:
            if not e["link"] or not e["title"]:
                continue
            text = strip_tags(e["raw"]) or e.get("desc", "")
            if not f.get("ai_only") and not is_ai(e["title"], text):
                continue
            e["_text"] = text
            fresh.append(e)

    cutoff = datetime.now(timezone.utc) - timedelta(days=10)
    items = dict(old)
    new_count = 0
    fresh.sort(key=lambda x: x["published"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    for e in fresh:
        iid = hashlib.sha1(e["link"].encode()).hexdigest()[:12]
        if iid in items:
            continue
        if e["published"] and e["published"] < cutoff:
            continue
        if new_count >= MAX_NEW:
            break
        text, image = e["_text"], e["image"]
        if FETCH_PAGES and (len(text.split()) < 55 or not image):
            og, body = page_extras(e["link"])
            image = image or og
            if len(text.split()) < 55 and body:
                text = (text + " " + body).strip()
        summary_en = lead_summary(text) if text else e["title"]
        item = {
            "id": iid,
            "title": e["title"],
            "summary_hi": "",
            "title_en": e["title"],
            "summary_en": summary_en,
            "category": categorize(e["title"], text),
            "source": e["source"],
            "url": e["link"],
            "image": image,
            "published": (e["published"] or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "likes": 0,
        }
        if GEMINI_KEY:
            t_hi, s_hi = gemini_hindi(e["title"], summary_en)
            if t_hi and s_hi:
                item["title"], item["summary_hi"] = t_hi, s_hi
                item["hi_src"] = "gemini"
            time.sleep(4)  # stay under free-tier rate limits
        if GEMINI_KEY and not item["summary_hi"]:
            continue  # no good Hindi yet: skip, it will be picked up again on the next run
        if not item["summary_hi"]:
            t_hi = free_hindi(e["title"]); s_hi = free_hindi(summary_en)
            if t_hi and s_hi:
                item["title"], item["summary_hi"] = t_hi, s_hi
        items[iid] = item
        new_count += 1
        log("  +", e["title"][:70])

    # back-fill Hindi for older items that still lack it (a few per run)
    fixed = 0
    limit = 15 if GEMINI_KEY else 20
    for it in items.values():
        if fixed >= limit:
            break
        if not it.get("summary_en"):
            continue
        src_en = it.get("title_en") or it["title"]
        if GEMINI_KEY and it.get("hi_src") != "gemini":
            t_hi, s_hi = gemini_hindi(src_en, it["summary_en"])
            time.sleep(4)
            if t_hi and s_hi:
                it["title"], it["summary_hi"], it["hi_src"] = t_hi, s_hi, "gemini"
                fixed += 1
                continue
        if not it.get("summary_hi"):
            s_hi = free_hindi(it["summary_en"]); t_hi = free_hindi(src_en)
            if s_hi and t_hi:
                it["summary_hi"], it["title"] = s_hi, t_hi
                fixed += 1
    log(f"hindi back-filled: {fixed}")

    merged = sorted(items.values(), key=lambda x: x["published"], reverse=True)[:MAX_ITEMS]
    out = {"updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "sample": False, "items": merged}
    os.makedirs(os.path.dirname(OUT_FILE), exist_ok=True)
    with open(OUT_FILE, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)
    log(f"done: {new_count} new, {len(merged)} total")


if __name__ == "__main__":
    main()
#!/usr/bin/env python3
"""AIworld news fetcher.

Reads RSS/Atom feeds from scripts/feeds.json, keeps only AI stories, makes a
70-80 word summary, picks a small image, and writes data/news.json.

Needs no paid service and no extra packages (standard library only).
Optional: set GEMINI_API_KEY (a free-tier key) to get Hindi headline + summary.

Environment variables (all optional):
  FEEDS_FILE      path to the feeds list           (default scripts/feeds.json)
  OUT_FILE        where to write the result        (default data/news.json)
  MAX_ITEMS       how many stories to keep         (default 60)
  MAX_NEW_PER_RUN how many new stories to process  (default 25)
  FETCH_PAGES     1 = open article pages for og:image / more text (default 1)
  GEMINI_API_KEY  enables Hindi summaries
  GEMINI_MODEL    model name for Gemini            (default gemini-3.1-flash-lite)
"""
import hashlib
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
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FEEDS_FILE = os.environ.get("FEEDS_FILE", os.path.join(ROOT, "scripts", "feeds.json"))
OUT_FILE = os.environ.get("OUT_FILE", os.path.join(ROOT, "data", "news.json"))
MAX_ITEMS = int(os.environ.get("MAX_ITEMS", "60"))
MAX_NEW = int(os.environ.get("MAX_NEW_PER_RUN", "25"))
FETCH_PAGES = os.environ.get("FETCH_PAGES", "1") == "1"
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL") or "gemini-3.1-flash-lite"
UA = "Mozilla/5.0 (compatible; AIworldBot/1.0; +https://github.com)"

NS = {
    "media": "http://search.yahoo.com/mrss/",
    "content": "http://purl.org/rss/1.0/modules/content/",
    "atom": "http://www.w3.org/2005/Atom",
    "dc": "http://purl.org/dc/elements/1.1/",
}

AI_WORDS = re.compile(
    r"\b(artificial intelligence|machine learning|deep learning|neural network|large language model|"
    r"llms?|gpt[- ]?\d*|chatgpt|openai|anthropic|claude|gemini|deepmind|copilot|chatbots?|"
    r"generative|agentic|ai agents?|llama|mistral|nvidia|hugging ?face|sora|midjourney|diffusion)\b",
    re.I,
)
AI_TOKEN = re.compile(r"\bA\.?I\.?\b")  # case sensitive "AI"

CATEGORY_RULES = [  # first match wins
    ("भारत", re.compile(r"\b(india|indian|delhi|mumbai|bengaluru|bangalore|hyderabad|isro|meity|reliance|tata|infosys)\b", re.I)),
    ("सेफ्टी", re.compile(r"\b(safety|alignment|risk|regulat\w*|ban|law|lawsuit|privacy|deepfake|misuse|oversight|guardrails?|copyright|policy)\b", re.I)),
    ("रिसर्च", re.compile(r"\b(research|researchers?|study|paper|arxiv|scientists?|benchmark|experiment)\b", re.I)),
    ("मॉडल्स", re.compile(r"\b(model|gpt[- ]?\d*|gemini|claude|llama|mistral|deepseek|qwen|release[sd]?|launch(?:es|ed)?)\b", re.I)),
    ("कंपनियां", re.compile(r"\b(funding|raises?|raised|valuation|acquire[sd]?|acquisition|startup|ipo|revenue|investors?|billion|million|partnership)\b", re.I)),
]


def log(*a):
    print(*a, file=sys.stderr)


def http_get(url, timeout=20, limit=2_000_000):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(limit)


def strip_tags(s):
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s or "")
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def local(tag):
    return tag.rsplit("}", 1)[-1]


def child_text(node, name):
    for c in node:
        if local(c.tag) == name and (c.text or "").strip():
            return c.text.strip()
    return ""


def parse_date(s):
    if not s:
        return None
    try:
        d = parsedate_to_datetime(s)
    except Exception:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc)


def find_image(node, raw_html):
    for c in node.iter():
        t = local(c.tag)
        if t in ("content", "thumbnail") and c.tag.startswith("{" + NS["media"] + "}"):
            url = c.get("url")
            typ = (c.get("type") or "") + (c.get("medium") or "")
            if url and (t == "thumbnail" or "image" in typ or re.search(r"\.(jpe?g|png|webp)(\?|$)", url, re.I)):
                return url
        if t == "enclosure":
            if (c.get("type") or "").startswith("image") and c.get("url"):
                return c.get("url")
    m = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', raw_html or "", re.I)
    if m and m.group(1).startswith("http"):
        return m.group(1)
    return None


def parse_feed(data, source):
    root = ET.fromstring(data)
    out = []
    if local(root.tag) == "feed":  # Atom
        entries = [e for e in root if local(e.tag) == "entry"]
        for e in entries:
            link = ""
            for l in e:
                if local(l.tag) == "link" and (l.get("rel") in (None, "alternate")):
                    link = l.get("href") or link
            raw = child_text(e, "content") or child_text(e, "summary")
            out.append({
                "title": strip_tags(child_text(e, "title")),
                "link": link,
                "raw": raw,
                "published": parse_date(child_text(e, "published") or child_text(e, "updated")),
                "image": find_image(e, raw),
                "source": source,
            })
    else:  # RSS
        channel = next((c for c in root if local(c.tag) == "channel"), root)
        for it in channel:
            if local(it.tag) != "item":
                continue
            raw_full = ""
            raw_desc = ""
            for c in it:
                if local(c.tag) == "encoded":
                    raw_full = c.text or ""
                elif local(c.tag) == "description":
                    raw_desc = c.text or ""
            raw = raw_full or raw_desc
            out.append({
                "title": strip_tags(child_text(it, "title")),
                "link": child_text(it, "link") or child_text(it, "guid"),
                "raw": raw,
                "desc": strip_tags(raw_desc),
                "published": parse_date(child_text(it, "pubDate") or child_text(it, "date")),
                "image": find_image(it, raw),
                "source": source,
            })
    return out


def is_ai(title, text):
    blob = f"{title} {text[:600]}"
    return bool(AI_WORDS.search(blob) or AI_TOKEN.search(blob))


def categorize(title, text):
    blob = f"{title} {text[:500]}"
    for name, rx in CATEGORY_RULES:
        if rx.search(blob):
            return name
    return "सब"


def page_extras(url):
    """Open the article page once: og:image and paragraph text."""
    try:
        page = http_get(url, timeout=12, limit=1_500_000).decode("utf-8", "ignore")
    except Exception as e:
        log("  page fetch failed:", url, e)
        return None, ""
    img = None
    m = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', page, re.I) or \
        re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', page, re.I)
    if m:
        img = html.unescape(m.group(1))
    paras = [strip_tags(p) for p in re.findall(r"(?is)<p[^>]*>(.*?)</p>", page)]
    paras = [p for p in paras if len(p.split()) >= 12]
    return img, " ".join(paras[:8])


def lead_summary(text, lo=60, hi=80):
    """Take sentences from the start until we have about 60-80 words."""
    sents = re.split(r"(?<=[.!?])\s+", text.strip())
    out, n = [], 0
    for s in sents:
        w = len(s.split())
        if n and n + w > hi:
            break
        out.append(s)
        n += w
        if n >= lo:
            break
    summ = " ".join(out)
    words = summ.split()
    if len(words) > hi:  # one very long sentence
        summ = " ".join(words[:hi]).rstrip(",;:") + "..."
    return summ


GEMINI_FAILS = 0


def gemini_hindi(title, summary_en):
    global GEMINI_FAILS
    if GEMINI_FAILS >= 3:
        return "", ""
    """Optional: Hindi title + 70-80 word summary using a free-tier Gemini key."""
    prompt = (
        "Rewrite this AI news item in everyday spoken Hindi (Devanagari) for a news app. "
        "Use common English words people actually say (AI, डेटा, मॉडल, कंपनी) instead of heavy Hindi vocabulary. "
        "Use only facts present in the text; do not add numbers or claims. "
        "Summary must be 70-80 words. End sentences with a full stop (.) not the danda. "
        'Reply with JSON only: {"title": "...", "summary": "..."}\n\n'
        f"TITLE: {title}\nTEXT: {summary_en}"
    )
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.3},
    }).encode()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_KEY}"
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            resp = json.load(r)
        txt = resp["candidates"][0]["content"]["parts"][0]["text"]
        data = json.loads(txt)
        return data.get("title", "").strip(), data.get("summary", "").strip()
    except Exception as e:
        GEMINI_FAILS += 1
        log("  gemini failed:", e)
        return "", ""


def free_hindi(text):
    """No-key fallback: free Google Translate web endpoint (unofficial, may be rate limited)."""
    text = (text or "").strip()
    if not text:
        return ""
    parts = re.split(r"(?<=[.!?])\s+", text)
    out = []
    for part in parts:
        if not part:
            continue
        url = ("https://translate.googleapis.com/translate_a/single?client=gtx&sl=en&tl=hi&dt=t&q="
               + urllib.parse.quote(part))
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.load(r)
            out.append("".join(seg[0] for seg in data[0] if seg and seg[0]))
        except Exception as e:
            log("  translate failed:", e)
            return ""
        time.sleep(0.4)
    return " ".join(out).replace("।", ".").strip()


def main():
    feeds = json.load(open(FEEDS_FILE, encoding="utf-8"))
    old = {}
    if os.path.exists(OUT_FILE):
        try:
            for it in json.load(open(OUT_FILE, encoding="utf-8")).get("items", []):
                old[it["id"]] = it
        except Exception:
            pass

    fresh = []
    for f in feeds:
        try:
            log("feed:", f["name"])
            data = http_get(f["url"])
            entries = parse_feed(data, f["name"])
            log("  entries:", len(entries))
        except Exception as e:
            log("  FAILED:", f["name"], e)
            continue
        for e in entries:
            if not e["link"] or not e["title"]:
                continue
            text = strip_tags(e["raw"]) or e.get("desc", "")
            if not f.get("ai_only") and not is_ai(e["title"], text):
                continue
            e["_text"] = text
            fresh.append(e)

    cutoff = datetime.now(timezone.utc) - timedelta(days=10)
    items = dict(old)
    new_count = 0
    fresh.sort(key=lambda x: x["published"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    for e in fresh:
        iid = hashlib.sha1(e["link"].encode()).hexdigest()[:12]
        if iid in items:
            continue
        if e["published"] and e["published"] < cutoff:
            continue
        if new_count >= MAX_NEW:
            break
        text, image = e["_text"], e["image"]
        if FETCH_PAGES and (len(text.split()) < 55 or not image):
            og, body = page_extras(e["link"])
            image = image or og
            if len(text.split()) < 55 and body:
                text = (text + " " + body).strip()
        summary_en = lead_summary(text) if text else e["title"]
        item = {
            "id": iid,
            "title": e["title"],
            "summary_hi": "",
            "title_en": e["title"],
            "summary_en": summary_en,
            "category": categorize(e["title"], text),
            "source": e["source"],
            "url": e["link"],
            "image": image,
            "published": (e["published"] or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "likes": 0,
        }
        if GEMINI_KEY:
            t_hi, s_hi = gemini_hindi(e["title"], summary_en)
            if t_hi and s_hi:
                item["title"], item["summary_hi"] = t_hi, s_hi
                item["hi_src"] = "gemini"
            time.sleep(4)  # stay under free-tier rate limits
        if not item["summary_hi"]:
            t_hi = free_hindi(e["title"]); s_hi = free_hindi(summary_en)
            if t_hi and s_hi:
                item["title"], item["summary_hi"] = t_hi, s_hi
        items[iid] = item
        new_count += 1
        log("  +", e["title"][:70])

    # back-fill Hindi for older items that still lack it (a few per run)
    fixed = 0
    limit = 12 if GEMINI_KEY else 20
    for it in items.values():
        if fixed >= limit:
            break
        if not it.get("summary_en"):
            continue
        src_en = it.get("title_en") or it["title"]
        if GEMINI_KEY and it.get("hi_src") != "gemini":
            t_hi, s_hi = gemini_hindi(src_en, it["summary_en"])
            time.sleep(4)
            if t_hi and s_hi:
                it["title"], it["summary_hi"], it["hi_src"] = t_hi, s_hi, "gemini"
                fixed += 1
                continue
        if not it.get("summary_hi"):
            s_hi = free_hindi(it["summary_en"]); t_hi = free_hindi(src_en)
            if s_hi and t_hi:
                it["summary_hi"], it["title"] = s_hi, t_hi
                fixed += 1
    log(f"hindi back-filled: {fixed}")

    merged = sorted(items.values(), key=lambda x: x["published"], reverse=True)[:MAX_ITEMS]
    out = {"updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "sample": False, "items": merged}
    os.makedirs(os.path.dirname(OUT_FILE), exist_ok=True)
    with open(OUT_FILE, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)
    log(f"done: {new_count} new, {len(merged)} total")


if __name__ == "__main__":
    main()
