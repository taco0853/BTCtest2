#!/usr/bin/env python3
"""BTC 15-minute tracker for Kalshi (KXBTC15M). Read-only, no trading.

Optional settings (environment variables):
  KALSHI_KEY_ID, KALSHI_PRIVATE_KEY  use Kalshi's BRTI index instead of Coinbase
  SITE_PASSWORD                      ask for a password to open the site

Run:  python btc15.py     then open http://localhost:8000
"""
import base64, json, math, os, threading, time, urllib.request, webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KALSHI = "https://external-api.kalshi.com/trade-api/v2"
COINBASE = "https://api.exchange.coinbase.com/products/BTC-USD"
CACHE = {}


def get(url, ttl):
    now = time.time()
    hit = CACHE.get(url)
    if hit and now - hit[0] < ttl:
        return hit[1]
    req = urllib.request.Request(url, headers={"User-Agent": "btc15-tracker"})
    with urllib.request.urlopen(req, timeout=8) as r:
        data = json.load(r)
    CACHE[url] = (now, data)
    return data


def brti():
    """[(seconds, price)] from Kalshi's CF Benchmarks passthrough (needs an API key)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    path = "/cfbenchmarks/values"
    stamp = str(int(time.time() * 1000))
    pem = os.environ["KALSHI_PRIVATE_KEY"].replace("\\n", "\n").encode()
    key = serialization.load_pem_private_key(pem, password=None)
    message = (stamp + "GET/trade-api/v2" + path).encode()
    if hasattr(key, "private_numbers"):  # RSA key
        sig = key.sign(message, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                            salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
    else:  # Ed25519 key
        sig = key.sign(message)
    req = urllib.request.Request(f"{KALSHI}{path}?id=BRTI", headers={
        "KALSHI-ACCESS-KEY": os.environ["KALSHI_KEY_ID"], "KALSHI-ACCESS-TIMESTAMP": stamp,
        "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode()})
    with urllib.request.urlopen(req, timeout=8) as r:
        rows = json.load(r)["data"]["payload"]
    pts = sorted((float(x["time"]) / 1000, float(x["value"])) for x in rows)
    if not pts or time.time() - pts[-1][0] > 30:
        raise ValueError("index data is empty or old")
    return pts


def prices():
    """Return (spot, one-minute [time, price] list, source name, note)."""
    note, index = "", None
    if os.environ.get("KALSHI_KEY_ID"):
        try:
            index = brti()
        except Exception as e:
            note = f"Kalshi index unavailable ({e}). Showing Coinbase instead."
    if index:
        mins = {int(t // 60): [t, v] for t, v in index}
        series = [mins[k] for k in sorted(mins)][-61:]
        if len(series) >= 20:
            return index[-1][1], series, "Kalshi index (BRTI)", note
    candles = sorted(get(f"{COINBASE}/candles?granularity=60", 15))[-61:]
    series = [[c[0], c[4]] for c in candles]
    if index:
        return index[-1][1], series, "Kalshi index (BRTI)", "Chart history is from Coinbase."
    return float(get(f"{COINBASE}/ticker", 1)["price"]), series, "Coinbase", note


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def prob_above(spot, strike, sigma, secs):
    """Chance the final-minute average ends at or above the strike (random walk)."""
    minutes = secs / 60
    var_time = minutes - 1 + 1 / 3 if minutes >= 1 else max(minutes, 0.02) / 3
    z = math.log(spot / strike) / (sigma * math.sqrt(var_time))
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def fee(price):
    return 0.07 * price * (1 - price)  # approximate taker fee per contract


def snapshot():
    now = time.time()
    markets = get(f"{KALSHI}/markets?series_ticker=KXBTC15M&status=open&limit=20", 1)["markets"]
    live = sorted((m for m in markets if ts(m["close_time"]) > now), key=lambda m: ts(m["close_time"]))
    spot, series, source, note = prices()
    closes = [p[1] for p in series]
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:])]
    sigma = max(math.sqrt(sum(r * r for r in rets) / len(rets)), 1e-5) if rets else None

    out = {"spot": spot, "chart": series[-30:], "source": source, "note": note, "market": None}
    if live:
        m = live[0]
        secs = ts(m["close_time"]) - now
        strike = num(m.get("floor_strike"))
        yes_bid, yes_ask = num(m.get("yes_bid_dollars")), num(m.get("yes_ask_dollars"))
        info = {"ticker": m["ticker"], "secs": secs, "strike": strike,
                "yes_bid": yes_bid, "yes_ask": yes_ask,
                "model": None, "signal": "WAIT", "why": "Waiting for the target price and quotes"}
        if strike and sigma and yes_bid is not None and yes_ask is not None:
            p = info["model"] = prob_above(spot, strike, sigma, secs)
            up = down = -1
            if 0 < yes_ask < 1:
                up = p - yes_ask - fee(yes_ask)
            if 0 < yes_bid < 1:
                down = (1 - p) - (1 - yes_bid) - fee(1 - yes_bid)
            if secs < 60:
                info["why"] = "Final minute: settlement average is already forming"
            elif max(up, down) < 0.05:
                info["signal"], info["why"] = "NO EDGE", "Kalshi's price is close to the estimate"
            else:
                info["signal"] = "LEAN UP" if up > down else "LEAN DOWN"
                info["why"] = f"Estimate beats Kalshi's price by {max(up, down) * 100:.0f}c after fees"
        out["market"] = info

    done = get(f"{KALSHI}/markets?series_ticker=KXBTC15M&status=settled&limit=40", 20)["markets"]
    done.sort(key=lambda m: ts(m["close_time"]), reverse=True)
    out["history"] = [{"ticker": m["ticker"], "close": ts(m["close_time"]), "result": m.get("result")}
                      for m in done if m.get("result") in ("yes", "no")]
    return out


PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>BTC 15</title><style>
*{box-sizing:border-box}
body{margin:0;min-height:100vh;color:#eef2ff;font:15px system-ui,sans-serif;font-variant-numeric:tabular-nums;
 background:radial-gradient(900px 500px at 50% -10%,#1d2746,#080b14 70%) fixed #080b14}
main{max-width:760px;margin:auto;padding:20px 16px}
header{display:flex;justify-content:space-between;align-items:center;margin-bottom:14px}
h1{font-size:19px;margin:0}h1 i{color:#f7931a;font-style:normal}
.card{background:rgba(255,255,255,.045);border:1px solid rgba(255,255,255,.08);border-radius:22px;padding:20px;margin-bottom:14px}
.lbl{color:#8d97b5;font-size:13px}
.up{color:#2ee59d}.down{color:#ff5470}.flat{color:#8d97b5}
#hero{display:flex;align-items:center;gap:16px;padding:14px 20px;transition:box-shadow .5s,border-color .5s}
#hero.up{box-shadow:0 0 60px -20px #2ee59d;border-color:#2ee59d66}
#hero.down{box-shadow:0 0 60px -20px #ff5470;border-color:#ff547066}
#arrow{width:56px;height:56px;flex:none;fill:currentColor;transition:transform .4s,color .4s}
#signal{font-size:26px;font-weight:800}#why{color:#c3cbe6}
.price{display:flex;justify-content:space-between;align-items:flex-end;flex-wrap:wrap;gap:8px}
#spot{font-size:40px;font-weight:750}#move{font-size:18px;font-weight:600}
#tv{height:360px;margin-top:10px}
.row{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;text-align:center}
.row b{display:block;font-size:20px;margin-top:2px}
.odds>div:not(.bar){display:flex;justify-content:space-between;align-items:baseline;font-size:17px;font-weight:700}
.odds b{font-size:34px;font-weight:850}
summary{cursor:pointer;font-weight:600}
.bar{height:14px;border-radius:14px;background:#ffffff14;margin:6px 0 14px;overflow:hidden}
.bar div{height:100%;width:0;background:#2ee59d;transition:width .6s}
#hist span{display:inline-block;width:22px;text-align:center;font-size:18px}
footer{color:#8d97b5;font-size:12px;text-align:center}
</style></head><body><main>
<header><h1><i>&#8383;</i> Bitcoin 15</h1><span class="lbl" id="source">Connecting...</span></header>
<div id="err" class="down"></div>
<section class="card" id="hero">
<svg id="arrow" class="flat" viewBox="0 0 24 24"><path id="shape" d="M4 10h16v4H4z"/></svg>
<div><div id="signal">...</div><div id="why"></div></div></section>
<section class="card"><div class="price"><div><div class="lbl">Bitcoin now</div><div id="spot">-</div></div><div id="move" class="flat"></div></div>
<div id="tv" class="tradingview-widget-container"><div class="tradingview-widget-container__widget"></div>
<script src="https://s3.tradingview.com/external-embedding/embed-widget-advanced-chart.js" async>
{"symbol":"INDEX:BTCUSD","interval":"1","style":"3","theme":"dark","width":"100%","height":360,
"timezone":"America/Chicago","hide_side_toolbar":true,"allow_symbol_change":false,"save_image":false}
</script></div><div class="lbl">Chart by <a href="https://www.tradingview.com/" style="color:inherit">TradingView</a></div></section>
<section class="card row"><div><span class="lbl">Time left</span><b id="left">-</b></div>
<div><span class="lbl">Target</span><b id="strike">-</b></div><div><span class="lbl">From target</span><b id="gap">-</b></div></section>
<section class="card odds"><div><span>Kalshi odds of UP</span><b id="kal">-</b></div><div class="bar"><div id="kalbar"></div></div>
<div><span>Estimated odds of UP</span><b id="model">-</b></div><div class="bar"><div id="modelbar"></div></div></section>
<details class="card"><summary>Past results</summary><div class="lbl" style="margin-top:12px">Newest first</div><div id="hist"></div><div class="lbl" style="margin-top:12px">Signal scorecard</div><div id="score"></div></details>
<footer>An estimate, not advice. This page never places orders. <span id="ticker"></span></footer>
</main><script>
const $=id=>document.getElementById(id);
const usd=v=>'$'+v.toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
const pct=v=>v==null?'-':Math.round(v*100)+'%';
const UP='M12 2l10 11h-6v9H8v-9H2z',DOWN='M12 22L2 11h6V2h8v9h6z',FLAT='M4 10h16v4H4z';
let calls={};try{calls=JSON.parse(localStorage.getItem('calls'))||{}}catch(e){}
const save=()=>{try{localStorage.setItem('calls',JSON.stringify(calls))}catch(e){}};
let ticks=[],end=null,shown=null,target=null;
function frame(){
  if(target!=null){shown=shown==null?target:shown+(target-shown)*.15;$('spot').textContent=usd(shown)}
  if(end!=null){const s=Math.max(0,Math.ceil((end-Date.now())/1000));$('left').textContent=Math.floor(s/60)+':'+String(s%60).padStart(2,'0')}
  requestAnimationFrame(frame);
}
function show(d){
  target=d.spot;const now=Date.now()/1000;
  ticks.push([now,d.spot]);ticks=ticks.filter(p=>now-p[0]<=60);
  const diff=d.spot-ticks[0][1],dir=diff>0?'up':diff<0?'down':'flat';
  $('move').className=dir;$('move').textContent=(diff>0?'▲ ':diff<0?'▼ ':'')+usd(Math.abs(diff))+' in the last '+Math.round(now-ticks[0][0])+'s';
  $('source').textContent='Price: '+d.source;
  $('err').textContent=d.note;
  const m=d.market;
  const side=m&&m.signal=='LEAN UP'?'up':m&&m.signal=='LEAN DOWN'?'down':'flat';
  $('hero').className='card '+side;$('arrow').setAttribute('class',side);
  $('shape').setAttribute('d',side=='up'?UP:side=='down'?DOWN:FLAT);
  $('signal').className=side;$('signal').textContent=m?m.signal:'NO OPEN ROUND';$('why').textContent=m?m.why:'';
  end=m?Date.now()+m.secs*1000:null;
  const k=m&&m.strike,g=k?d.spot-k:null;
  $('strike').textContent=k?usd(k):'-';
  $('gap').textContent=g==null?'-':(g>=0?'▲ ':'▼ ')+usd(Math.abs(g));$('gap').className=g==null?'':g>=0?'up':'down';
  const kal=m&&m.yes_bid!=null&&m.yes_ask!=null?(m.yes_bid+m.yes_ask)/2:null,mod=m?m.model:null;
  $('kal').textContent=pct(kal);$('model').textContent=pct(mod);
  $('kalbar').style.width=(kal||0)*100+'%';$('modelbar').style.width=(mod||0)*100+'%';
  $('ticker').textContent=m?m.ticker:'';
  if(m&&side!='flat'&&!calls[m.ticker]){calls[m.ticker]={side:side=='up'?'yes':'no'};save()}
  d.history.forEach(h=>{const c=calls[h.ticker];if(c&&c.won==null){c.won=c.side==h.result;save()}});
  $('hist').innerHTML=d.history.map(h=>h.result=='yes'?'<span class="up">▲</span>':'<span class="down">▼</span>').join('');
  const done=Object.values(calls).filter(c=>c.won!=null),w=done.filter(c=>c.won).length;
  $('score').textContent=done.length?w+' right out of '+done.length+' ('+pct(w/done.length)+'). Win rate alone does not show profit.':'No finished calls yet. Leave the page open.';
}
async function poll(){
  try{const r=await fetch('/api',{signal:AbortSignal.timeout(8000)});const d=await r.json();if(!r.ok)throw Error(d.error);show(d)}
  catch(e){$('err').textContent='Data problem: '+e.message}
  setTimeout(poll,1000);
}
frame();poll();
</script></body></html>"""


LATEST = {"at": 0, "code": 502, "body": json.dumps({"error": "Starting up"}), "seen": 0}


def refresh():
    """Fetch in the background so the page never waits on slow data sources."""
    while True:
        if time.time() - LATEST["seen"] < 30:
            try:
                LATEST.update(code=200, body=json.dumps(snapshot()), at=time.time())
            except Exception as e:
                if time.time() - LATEST["at"] > 10:
                    LATEST.update(code=502, body=json.dumps({"error": str(e)}))
        time.sleep(1)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        password = os.environ.get("SITE_PASSWORD")
        if password:
            try:
                login = base64.b64decode(self.headers.get("Authorization", "")[6:]).decode()
            except ValueError:
                login = ""
            if login.partition(":")[2] != password:
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="BTC 15"')
                self.end_headers()
                return
        code, kind = 200, "application/json"
        if self.path == "/":
            body, kind = PAGE, "text/html; charset=utf-8"
        elif self.path == "/api":
            if time.time() - LATEST["seen"] >= 30:
                LATEST.update(code=502, body=json.dumps({"error": "Waking up"}), at=0)
            LATEST["seen"] = time.time()
            code, body = LATEST["code"], LATEST["body"]
        else:
            code, body = 404, "{}"
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    host = "0.0.0.0" if "PORT" in os.environ else "127.0.0.1"
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"Open http://localhost:{port}  (Ctrl+C to stop)")
    if "PORT" not in os.environ:
        webbrowser.open(f"http://localhost:{port}")
    threading.Thread(target=refresh, daemon=True).start()
    server.serve_forever()
