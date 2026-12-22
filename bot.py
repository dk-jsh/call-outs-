import os, sys, json, time, html, random, urllib.parse, threading
from http.server import HTTPServer, BaseHTTPRequestHandler
import requests

TOKEN = os.environ["TELEGRAM_TOKEN"].strip()
CHAT = os.environ.get("CHAT_ID", "").strip()
TG = f"https://api.telegram.org/bot{TOKEN}"
DS = "https://api.dexscreener.com"
STATE = "state.json"

# ---- tune these ----
MIN_LIQ, MIN_VOL_H1, MIN_MC, MAX_MC = 10_000, 6_000, 15_000, 3_000_000
MAX_TOP10, MIN_LP_LOCK, MAX_AGE_H = 35, 90, 72
MIN_HOLDERS, MAX_INSIDER_PCT, MAX_INSIDERS, MIN_AVG_TRADE = 150, 7, 15, 20
CALL_SCORE, WATCH_SCORE, MAX_PER_SCAN, EVERY = 70, 48, 5, 60

HYPE = ["🚨 WAKE UP, THIS ONE’S COOKING", "🔥 THE CHART JUST STOOD UP", "👀 SOMETHING’S BREWING HERE",
        "⚡ VOLUME CAME THROUGH THE DOOR", "🛎️ ORDER UP: FRESH MOMENTUM"]
WATCH = ["🔭 ON THE RADAR", "🧪 EARLY ONE, WATCH CLOSELY", "🐣 FRESH OUT THE SHELL"]

class PingHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is alive")
    def log_message(self, format, *args):
        pass

def start_keepalive():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), PingHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

def get(url):
    try:
        r = requests.get(url, timeout=20)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        print("fetch failed:", url, e, flush=True)

def tg(method, **data):
    try:
        r = requests.post(f"{TG}/{method}", json=data, timeout=40).json()
        if not r.get("ok"):
            print("telegram:", r.get("description"), flush=True)
        return r
    except Exception as e:
        print("telegram failed:", type(e).__name__, flush=True)
        return {}

def money(n):
    n = float(n or 0)
    if n >= 1e6: return f"${n/1e6:.2f}M"
    if n >= 1e3: return f"${n/1e3:.1f}K"
    return f"${n:.0f}"

def candidates():
    found = {}
    for path in ("/token-profiles/latest/v1", "/token-boosts/latest/v1",
                 "/token-boosts/top/v1", "/community-takeovers/latest/v1"):
        for t in get(DS + path) or []:
            if t.get("chainId") == "solana":
                found.setdefault(t["tokenAddress"], t)
    for path in ("new_pools?page=1", "new_pools?page=2", "trending_pools?page=1"):
        data = get("https://api.geckoterminal.com/api/v2/networks/solana/" + path) or {}
        for pool in data.get("data") or []:
            ref = ((pool.get("relationships") or {}).get("base_token") or {}).get("data") or {}
            if ref.get("id", "").startswith("solana_"):
                found.setdefault(ref["id"][7:], {})
    return found

def pairs(mints):
    best = {}
    for i in range(0, len(mints), 30):
        for p in get(f"{DS}/tokens/v1/solana/{','.join(mints[i:i+30])}") or []:
            m = p["baseToken"]["address"]
            liq = (p.get("liquidity") or {}).get("usd", 0)
            if m not in best or liq > (best[m].get("liquidity") or {}).get("usd", 0):
                best[m] = p
    return best

def safety(mint):
    r = get(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report")
    if not r or r.get("rugged") or r.get("mintAuthority") or r.get("freezeAuthority"):
        return None
    if any(x.get("level") == "danger" for x in r.get("risks") or []):
        return None
    pools = {a for a, v in (r.get("knownAccounts") or {}).items() if v.get("type") == "AMM"}
    holders = [h for h in r.get("topHolders") or []
               if h.get("owner") not in pools and h.get("address") not in pools]
    top10 = sum(h.get("pct", 0) for h in holders[:10])
    lp_list = [(m.get("lp") or {}).get("lpLockedPct", 0) for m in r.get("markets") or []]
    lp = max(lp_list) if lp_list else 0
    if not holders or top10 > MAX_TOP10 or lp < MIN_LP_LOCK:
        return None
    n = r.get("totalHolders") or 0
    insiders = r.get("graphInsidersDetected") or 0
    supply = (r.get("token") or {}).get("supply") or 0
    linked = sum(x.get("tokenAmount") or 0 for x in r.get("insiderNetworks") or [])
    held = max(sum(h.get("pct", 0) for h in holders if h.get("insider")),
               100 * linked / supply if supply else 0)
    if n < MIN_HOLDERS or insiders > MAX_INSIDERS or held > MAX_INSIDER_PCT:
        print("skipped", mint, "holders", n, "insiders", insiders, f"insider% {held:.1f}", flush=True)
        return None
    return {"top10": top10, "lp": lp, "insiders": insiders, "holders": n, "held": held}

def score(p, s):
    tx = (p.get("txns") or {}).get("h1") or {}
    buys, sells = tx.get("buys", 0), tx.get("sells", 0)
    vol = (p.get("volume") or {}).get("h1", 0)
    chg = (p.get("priceChange") or {}).get("h1", 0)
    info = p.get("info") or {}
    pts = 20
    pts += min(20, max(0, (buys / max(sells, 1) - 1) * 40))
    pts += min(20, vol / p["liquidity"]["usd"] * 10)
    pts += min(10, (buys + sells) / 50)
    pts += 10 if 5 <= chg <= 150 else (-20 if chg < -15 or chg > 400 else 0)
    pts += 8 if info.get("socials") else 0
    pts += 4 if info.get("websites") else 0
    pts += 8 if s["top10"] < 22 else 0
    pts -= min(20, s["insiders"] / 2)
    return int(max(0, min(100, pts)))

def card(mint, p, s, pts, profile):
    base, info = p["baseToken"], p.get("info") or {}
    sym = html.escape(base["symbol"][:15])
    mc = p.get("marketCap") or p.get("fdv") or 0
    age = (time.time() - p.get("pairCreatedAt", 0) / 1000) / 3600
    chg = (p.get("priceChange") or {}).get("h1", 0)
    tx = (p.get("txns") or {}).get("h1") or {}
    call = pts >= CALL_SCORE and age >= 1
    text = (f"<b>{random.choice(HYPE if call else WATCH)}</b>\n\n"
            f"<b>{html.escape(base['name'][:40])} (${sym})</b>\n"
            f"{'🟢 CALL-OUT' if call else '🟡 WATCHLIST'} · Score <b>{pts}/100</b>\n\n"
            f"💰 MC {money(mc)}  💧 Liq {money(p['liquidity']['usd'])}\n"
            f"📊 1h vol {money(p['volume']['h1'])}  📈 {chg:+.0f}%\n"
            f"🛒 {tx.get('buys',0)} buys / {tx.get('sells',0)} sells  ⏱ {age:.1f}h old\n"
            f"🛡 Top 10: {s['top10']:.0f}% · LP locked {s['lp']:.0f}% \n👥 {s['holders']:,} holders · insiders hold {s['held']:.1f}%\n\n"
            f"📋 CA (tap to copy)\n<code>{mint}</code>\n\n"
            f"<i>Memecoins can go to zero. DYOR.</i>")
    tweet = (f"👀 ${base['symbol']} is on my radar\n\nMC {money(mc)} | 1h vol {money(p['volume']['h1'])} "
             f"| {chg:+.0f}% 1h\n\nCA: {mint}\n\nNFA, DYOR")
    # Telegram requires every inline-button URL to be a valid absolute URL.
    # Keep the trading-site buttons on their homepages rather than appending
    # the mint to the hostname (which creates an invalid hostname).
    chart_url = p.get("url") or f"https://dexscreener.com/solana/{mint}"
    tweet_url = "https://x.com/intent/tweet?text=" + urllib.parse.quote(tweet, safe="")
    rows = [
        [{"text": "⚡ AXIOM", "url": f"https://axiom.trade{mint}"}],
        [{"text": "🟣 FOMO", "url": f"https://fomo.family/tokens/solana/{mint}?r=DKJSH"}],
        [{"text": "📈 Chart", "url": chart_url},
         {"text": "🐦 Post tweet", "url": tweet_url}]
    ]
    x = [l.get("url", "") for l in profile.get("links") or []
         if l.get("type") == "twitter" and
         isinstance(l.get("url"), str) and
         l["url"].startswith(("https://", "http://"))]
    if x:
        rows.append([{"text": "🔎 Coin’s X", "url": x[0]}])
    return text, {"inline_keyboard": rows}, info.get("imageUrl") or profile.get("icon")

def send(text, markup=None, image=None, reply=None):
    extra = {"chat_id": CHAT, "parse_mode": "HTML"}
    if markup: extra["reply_markup"] = markup
    if reply: extra["reply_parameters"] = {"message_id": reply, "allow_sending_without_reply": True}
    if image:
        r = tg("sendPhoto", photo=image, caption=text, **extra)
        if r.get("ok"): return r
    return tg("sendMessage", text=text, **extra)

def follow_ups(state):
    live = {m: c for m, c in state.items() if time.time() - c["t"] < 86400 * 3}
    for m, p in pairs(list(live)).items():
        c = live[m]
        x = float(p.get("marketCap") or p.get("fdv") or 0) / c["mc"]
        hits = [n for n in (2, 3, 5, 10, 25) if x >= n]
        hit = max(hits) if hits else 0
        if hit > c["best"]:
            c["best"] = hit
            send(f"🚀🚀 <b>${html.escape(c['sym'])} JUST DID {hit}X</b> since the alert!", reply=c["id"])
        elif x <= 0.5 and not c.get("dumped"):
            c["dumped"] = True
            send(f"🩸 <b>${html.escape(c['sym'])} is down 50%+</b> since the alert. Heads up.", reply=c["id"])

def scan(state):
    follow_ups(state)
    found = candidates()
    ready = []
    for m, p in pairs([m for m in found if m not in state]).items():
        liq = (p.get("liquidity") or {}).get("usd", 0)
        mc = p.get("marketCap") or p.get("fdv") or 0
        age = (time.time() - p.get("pairCreatedAt", 0) / 1000) / 3600
        if (liq < MIN_LIQ or (p.get("volume") or {}).get("h1", 0) < MIN_VOL_H1
                or p["volume"]["h1"] / max(sum(((p.get("txns") or {}).get("h1") or {}).values()), 1) < MIN_AVG_TRADE
                or not MIN_MC <= mc <= MAX_MC or age > MAX_AGE_H):
            continue
        s = safety(m)
        time.sleep(0.5)
        if s and (pts := score(p, s)) >= WATCH_SCORE:
            ready.append((pts, m, p, s))
    for pts, m, p, s in sorted(ready, key=lambda r: r[0], reverse=True)[:MAX_PER_SCAN]:
        r = send(*card(m, p, s, pts, found[m]))
        if r.get("ok"):
            state[m] = {"t": time.time(), "mc": float(p.get("marketCap") or p["fdv"]),
                        "sym": p["baseToken"]["symbol"], "id": r["result"]["message_id"], "best": 0}
    with open(STATE, "w") as f:
        json.dump(state, f)
    print(f"scanned {len(found)} coins, {len(ready)} passed", flush=True)

def main():
    global CHAT
    start_keepalive()
    if not CHAT:
        for u in reversed(tg("getUpdates").get("result", [])):
            msg = u.get("message") or u.get("channel_post")
            if msg:
                CHAT = str(msg["chat"]["id"])
                break
        if not CHAT:
            sys.exit("Send your bot a message in Telegram first, then run again.")
        print("Your CHAT_ID is", CHAT, flush=True)
    try:
        with open(STATE) as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
        send("🤖 DK Callouts is LIVE. Hunting now… 👀")
    while True:
        try:
            scan(state)
        except Exception as e:
            print("scan error:", e, flush=True)
        if "--once" in sys.argv:
            break
        time.sleep(EVERY)

if __name__ == "__main__":
    main()
