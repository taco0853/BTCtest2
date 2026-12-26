#!/usr/bin/env python3
"""BTC or ETH 15-minute tracker for Kalshi. Set ASSET=ETH for Ethereum (default BTC). Read-only, no trading.

Optional settings (environment variables):
  KALSHI_KEY_ID, KALSHI_PRIVATE_KEY  use Kalshi's BRTI index instead of Coinbase
  SITE_PASSWORD                      ask for a password to open the site

Run:  python btc15.py     then open http://localhost:8000
"""
import base64, json, math, os, threading, time, urllib.request, webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KALSHI = "https://external-api.kalshi.com/trade-api/v2"
ASSET = os.environ.get("ASSET", "BTC").upper()
CFG = {"BTC": dict(name="Bitcoin", series="KXBTC15M", cb="BTC-USD", idx="BRTI", label="BRTI", tv="INDEX:BTCUSD", icon="&#8383;"),
       "ETH": dict(name="Ethereum", series="KXETH15M", cb="ETH-USD", idx="ETHUSD_RTI", label="ETHUSD_RTI", tv="INDEX:ETHUSD", icon="&#926;")}[ASSET]
COINBASE = "https://api.exchange.coinbase.com/products/" + CFG["cb"]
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
    req = urllib.request.Request(f"{KALSHI}{path}?id={CFG['idx']}", headers={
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
            return index[-1][1], series, f"Kalshi index ({CFG['label']})", note
    candles = sorted(get(f"{COINBASE}/candles?granularity=60", 15))[-61:]
    series = [[c[0], c[4]] for c in candles]
    if index:
        return index[-1][1], series, f"Kalshi index ({CFG['label']})", "Chart history is from Coinbase."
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
    markets = get(f"{KALSHI}/markets?series_ticker={CFG['series']}&status=open&limit=20", 1)["markets"]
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

    done = get(f"{KALSHI}/markets?series_ticker={CFG['series']}&status=settled&limit=40", 20)["markets"]
    done.sort(key=lambda m: ts(m["close_time"]), reverse=True)
    out["history"] = [{"ticker": m["ticker"], "close": ts(m["close_time"]), "result": m.get("result")}
                      for m in done if m.get("result") in ("yes", "no")]
    return out


PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{{ASSET}} 15</title><style>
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
.line{display:flex;justify-content:space-between;align-items:center;font-weight:700}.line b{font-size:26px}
.btns{display:flex;gap:10px}
button{flex:1;margin:10px 0;padding:13px;border-radius:14px;border:1px solid currentColor;background:#ffffff0d;font:700 16px system-ui;cursor:pointer}
#close{width:100%;color:#eef2ff}#advice{font-size:19px;font-weight:800}
input{width:56px;margin:0 3px;background:#ffffff12;color:#eef2ff;border:1px solid #ffffff22;border-radius:8px;padding:4px}
.chips{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin:6px 0;font-weight:600}
.chips button{flex:none;margin:0;padding:6px 12px;color:#8d97b5}.chips button.on{color:#2ee59d;background:#2ee59d22}
.scroll{max-height:300px;overflow:auto;margin-top:8px}table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:5px 4px;border-bottom:1px solid #ffffff14}
.tpsl{display:flex;gap:10px;margin-top:6px}
.tpsl label{flex:1;display:flex;align-items:center;justify-content:center;gap:4px;padding:10px;border-radius:14px;font-weight:800;font-size:17px}
.tpsl .tp{background:#2ee59d22;border:1px solid #2ee59d88;color:#2ee59d}.tpsl .sl{background:#ff547022;border:1px solid #ff547088;color:#ff5470}
.tpsl input{width:52px;font-size:17px;font-weight:800;text-align:center}
#today{text-align:center}#today b{font-size:28px;display:block}
#pop{position:fixed;left:50%;top:0;width:min(92vw,420px);transform:translate(-50%,-160%);transition:transform .5s cubic-bezier(.2,1.4,.4,1);z-index:9;text-align:center;
 padding:18px;border-radius:22px;font-size:26px;font-weight:900;pointer-events:none;color:#fff}
#pop.show{transform:translate(-50%,16px)}#pop small{display:block;font-size:15px;font-weight:600;opacity:.9}
#pop.up{background:linear-gradient(135deg,#12b57a,#2ee59d);box-shadow:0 10px 50px #2ee59d99}
#pop.down{background:linear-gradient(135deg,#d11e3c,#ff5470);box-shadow:0 10px 50px #ff547099}
.fall{position:fixed;top:-40px;font-size:28px;z-index:8;pointer-events:none;animation:fall 2.6s linear forwards}
@keyframes fall{to{transform:translateY(110vh) rotate(360deg)}}
summary{cursor:pointer;font-weight:600}
.bar{height:14px;border-radius:14px;background:#ffffff14;margin:6px 0 14px;overflow:hidden}
.bar div{height:100%;width:0;background:#2ee59d;transition:width .6s}
#hist span{display:inline-block;width:22px;text-align:center;font-size:18px}
footer{color:#8d97b5;font-size:12px;text-align:center}
.tabs{display:flex;gap:8px;margin-bottom:14px;flex-wrap:wrap}
.tabs a{padding:7px 16px;border-radius:999px;border:1px solid #ffffff22;color:#8d97b5;text-decoration:none;font-weight:700;font-size:14px}
.tabs a.on{color:#eef2ff;background:#ffffff18;border-color:#ffffff55}
.ringcell{display:flex;flex-direction:column;align-items:center}
.ring{position:relative;width:104px;height:104px;margin-top:2px}
.ring svg{width:100%;height:100%;transform:rotate(-90deg)}
.ring circle{fill:none;stroke-width:8;stroke-linecap:round}
.ring .bg{stroke:#ffffff14}.ring .fg{stroke:#2ee59d;transition:stroke-dashoffset .9s linear,stroke .4s}
.ring b{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;font-size:22px;margin:0}
#read,#read.up,#read.down{color:#eef2ff}#read{border-left:4px solid #8d97b5}#read.up{border-left-color:#2ee59d}#read.down{border-left-color:#ff5470}
#read .t{font-size:19px;font-weight:750;line-height:1.35}
#read .chips2{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px}
#read .chips2 span{font-size:12.5px;padding:4px 10px;border-radius:999px;background:#ffffff12;color:#c3cbe6;font-family:ui-monospace,Menlo,monospace}
</style></head><body><main>
{{TABS}}<header><h1><i>{{ICON}}</i> {{NAME}} 15</h1><span class="lbl" id="source">Connecting...</span></header>
<div id="err" class="down"></div><button id="sound" style="width:100%">Turn alert sound on</button><button id="mini" style="width:100%;margin-top:0">Pop out mini window</button>
<section class="card" id="hero">
<svg id="arrow" class="flat" viewBox="0 0 24 24"><path id="shape" d="M4 10h16v4H4z"/></svg>
<div><div id="signal">...</div><div id="why"></div></div></section>
<section class="card" id="scalp">
<div class="line"><span>Bias</span><b id="bias" class="flat">-</b></div>
<div id="entry" class="btns"><button id="buyUp" class="up">&#9650; I took UP</button><button id="buyDown" class="down">&#9660; I took DOWN</button></div>
<div id="pos" hidden><div class="line"><span id="posname"></span><b id="pl"></b></div><div id="advice"></div><button id="close">I’m out</button></div>
<div class="chips">Profit target: <button data-c="5">5&cent;</button><button data-c="10">10&cent;</button><button data-c="15">15&cent;</button><button data-c="20">20&cent;</button></div>
<div class="tpsl"><label class="tp">&#127919; TP +<input id="goal" type="number" value="10" min="1">&cent;</label><label class="sl">&#128721; SL &minus;<input id="stop" type="number" value="10" min="1">&cent;</label></div>
</section>
<section class="card"><div class="price"><div><div class="lbl">{{NAME}} now</div><div id="spot">-</div></div><div id="move" class="flat"></div></div>
<div id="tv" class="tradingview-widget-container"><div class="tradingview-widget-container__widget"></div>
<script src="https://s3.tradingview.com/external-embedding/embed-widget-advanced-chart.js" async>
{"symbol":"{{TV}}","interval":"1","style":"3","theme":"dark","width":"100%","height":360,
"timezone":"America/Chicago","hide_side_toolbar":true,"allow_symbol_change":false,"save_image":false}
</script></div><div class="lbl">Chart by <a href="https://www.tradingview.com/" style="color:inherit">TradingView</a></div></section>
<section class="card row"><div class="ringcell"><span class="lbl">Time left</span><div class="ring"><svg viewBox="0 0 100 100"><circle class="bg" cx="50" cy="50" r="42"/><circle class="fg" id="ringfg" cx="50" cy="50" r="42" stroke-dasharray="263.9" stroke-dashoffset="0"/></svg><b id="left">-</b></div></div>
<div><span class="lbl">Target</span><b id="strike">-</b></div><div><span class="lbl">From target</span><b id="gap">-</b></div></section>
<section class="card" id="read"><div class="lbl">The read</div><div class="t" id="readtxt">Waiting for data...</div><div class="chips2" id="readchips"></div></section>
<section class="card odds"><div><span>Kalshi odds of UP</span><b id="kal">-</b></div><div class="bar"><div id="kalbar"></div></div>
<div><span>Estimated odds of UP</span><b id="model">-</b></div><div class="bar"><div id="modelbar"></div></div></section>
<details class="card"><summary>Trade history</summary>
<div id="totals"></div><div class="scroll"><table><thead><tr><th>Time</th><th>Who</th><th>Side</th><th>In</th><th>Out</th><th>Target</th><th>Result</th></tr></thead><tbody id="rows"></tbody></table></div>
<button id="clear" style="width:100%">Clear trade history</button></details>
<details class="card"><summary>Past results</summary><div class="lbl" style="margin-top:12px">Newest first</div><div id="hist"></div><div class="lbl" style="margin-top:12px">Signal scorecard</div><div id="score"></div></details>
<section class="card" id="today"></section>
<div id="pop"></div>
<footer>An estimate, not advice. This page never places orders. <span id="ticker"></span></footer>
</main><script>
const $=id=>document.getElementById(id);
const usd=v=>'$'+v.toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
const pct=v=>v==null?'-':Math.round(v*100)+'%';
const UP='M12 2l10 11h-6v9H8v-9H2z',DOWN='M12 22L2 11h6V2h8v9h6z',FLAT='M4 10h16v4H4z';
let calls={};try{calls=JSON.parse(localStorage.getItem('calls'))||{}}catch(e){}
const save=()=>{try{localStorage.setItem('calls',JSON.stringify(calls))}catch(e){}};
let ticks=[],end=null,shown=null,target=null;
let pos=null,bias={},cur=null;
try{pos=JSON.parse(localStorage.getItem('pos'))}catch(e){}
const keep=()=>{try{localStorage.setItem('pos',JSON.stringify(pos))}catch(e){}};
const fee=p=>.07*p*(1-p), cents=v=>Math.round(v*100);
function scalp(){
  const m=cur,p=m&&m.model;
  if(!m||bias.ticker!=m.ticker)bias={ticker:m&&m.ticker,side:null};
  // bias only flips after a clear move (57% / 43%), so it does not flicker around 50%
  if(p!=null){if(p>=.57)bias.side='up';else if(p<=.43)bias.side='down'}
  $('bias').className=bias.side||'flat';
  $('bias').textContent=bias.side=='up'?'\u25B2 UP':bias.side=='down'?'\u25BC DOWN':'NOT CLEAR YET';
  $('entry').style.display=pos?'none':'flex';$('pos').hidden=!pos;
  if(!pos)return;
  $('posname').textContent='Your '+pos.side.toUpperCase()+' from '+cents(pos.price)+'\u00A2';
  const bid=!m||m.ticker!=pos.ticker?null:pos.side=='up'?m.yes_bid:m.yes_ask==null?null:1-m.yes_ask;
  let text,cls='flat',pl=null;
  if(!m||m.ticker!=pos.ticker)text='That round has ended. Check Kalshi, then tap I’m out.';
  else if(!(bid>0&&bid<1))text='No price to sell at right now. Check Kalshi.';
  else{
    pl=cents(bid-pos.price-fee(bid)-fee(pos.price));
    if(bias.side&&bias.side!=pos.side){text='BIAS FLIPPED against you. Consider getting out.';cls='down'}
    else if(pl>=+$('goal').value){text='PROFIT GOAL HIT. Consider taking it.';cls='up'}
    else if(pl<=-$('stop').value){text='LOSS LIMIT HIT. Consider getting out.';cls='down'}
    else text='Holding. Nothing has triggered.';
  }
  $('pl').textContent=pl==null?'-':(pl>0?'+':'')+pl+'\u00A2 each';$('pl').className=pl>0?'up':pl<0?'down':'flat';
  $('advice').textContent=text;$('advice').className=cls;
}
function take(side){
  const m=cur;if(!m)return;
  const ask=side=='up'?m.yes_ask:m.yes_bid==null?null:1-m.yes_bid;
  const typed=prompt('What price did you pay, in cents?',ask==null?'':cents(ask));
  const v=Number(typed)/100;
  if(!(v>0&&v<1))return;
  pos={ticker:m.ticker,side:side,price:v};keep();scalp();
}
$('buyUp').onclick=()=>take('up');$('buyDown').onclick=()=>take('down');
$('close').onclick=()=>{
  const bid=cur&&cur.ticker==pos.ticker?sellPrice(cur,pos.side):null;
  const typed=prompt('What price did you sell at, in cents? (100 if it won at the end, 0 if it lost. Leave blank to remove without saving.)',bid==null?'':cents(bid));
  if(typed===null)return;
  const v=Number(typed)/100;
  if(typed.trim()!==''){if(!(v>=0&&v<=1))return;log('You',pos,v,net(pos.price,v))}
  pos=null;keep();scalp();
};
let paper={open:null,done:[]},streak={side:null,n:0},wait=0,flash=null,last='',audio=null;
try{paper=JSON.parse(localStorage.getItem('paper'))||paper}catch(e){}
const store=()=>{try{localStorage.setItem('paper',JSON.stringify(paper))}catch(e){}};
$('sound').onclick=()=>{audio=audio?null:new AudioContext();$('sound').textContent=audio?'Alert sound is on':'Turn alert sound on';beep()};
function beep(){
  if(!audio)return;const o=audio.createOscillator(),g=audio.createGain();
  o.connect(g);g.connect(audio.destination);g.gain.value=.15;o.frequency.value=880;o.start();o.stop(audio.currentTime+.35);
}
const sellPrice=(m,side)=>side=='up'?m.yes_bid:m.yes_ask==null?null:1-m.yes_ask;
const buyPrice=(m,side)=>side=='up'?m.yes_ask:m.yes_bid==null?null:1-m.yes_bid;
const net=(entry,exit)=>cents(exit-entry-fee(entry)-fee(exit));
function exitReason(m,t){
  const bid=sellPrice(m,t.side);if(!(bid>0&&bid<1))return null;
  const pl=net(t.price,bid);
  if(bias.side&&bias.side!=t.side)return 'Bias flipped';
  if(pl>=+$('goal').value)return 'Profit goal hit';
  if(pl<=-$('stop').value)return 'Loss limit hit';
  if(m.secs<60)return 'Final minute';
  return null;
}
function say(side,title,why){
  $('hero').className='card '+side;$('arrow').setAttribute('class',side);
  $('shape').setAttribute('d',side=='up'?UP:side=='down'?DOWN:FLAT);
  $('signal').className=side;$('signal').textContent=title;$('why').textContent=why;
  if(title!=last&&/^(BUY|SELL)/.test(title))beep();
  last=title;
}
function engine(d){
  const m=d.market,now=Date.now();
  let t=paper.open;
  if(t&&(!m||m.ticker!=t.ticker)){ // round ended while still in: settle it
    const h=d.history.find(h=>h.ticker==t.ticker);
    if(h){const out=(h.result=='yes')==(t.side=='up')?1:0;paper.open=null;log('Site',t,out,cents(out-t.price-fee(t.price)));t=null}
  }
  if(!m)return say('flat','WAIT','No open round');
  if(t&&t.ticker==m.ticker){
    const why=exitReason(m,t);
    if(why){const bid=sellPrice(m,t.side);paper.open=null;log('Site',t,bid,net(t.price,bid));wait=now+45000;
      flash={ticker:m.ticker,until:now+15000,title:'SELL '+t.side.toUpperCase()+' NOW',why:why+' (about '+cents(bid)+'\u00A2)'};t=null}
  }
  if(pos&&pos.ticker==m.ticker){ // your own trade comes first
    const why=exitReason(m,pos);
    if(why&&popped!=pos.ticker+why){popped=pos.ticker+why;if(why=='Profit goal hit')pop('up','TAKE PROFIT','Your profit target was hit');else if(why=='Loss limit hit')pop('down','STOP LOSS','Your loss limit was hit')}
    return why?say('down','SELL NOW',why+' on your '+pos.side.toUpperCase()):say(pos.side,'HOLD '+pos.side.toUpperCase(),'No exit signal yet');
  }
  if(flash&&flash.ticker==m.ticker&&now<flash.until)return say('down',flash.title,flash.why);
  if(t&&t.ticker==m.ticker)return say(t.side,now-t.at<20000?'BUY '+t.side.toUpperCase()+' NOW':'HOLD '+t.side.toUpperCase(),'Called at '+cents(t.price)+'\u00A2, now '+cents(sellPrice(m,t.side)||0)+'\u00A2');
  const side=bias.side,ask=side?buyPrice(m,side):null;
  const edge=ask&&m.model!=null?(side=='up'?m.model:1-m.model)-ask-fee(ask):0;
  const good=!t&&now>wait&&m.secs>120&&m.secs<840&&ask>.15&&ask<.85&&m.yes_ask-m.yes_bid<=.045&&edge>=.03;
  streak=good?{side:side,n:streak.side==side?streak.n+1:1}:{side:null,n:0};
  if(streak.n>=3){paper.open={ticker:m.ticker,side:side,price:ask,at:now};store();streak={side:null,n:0};
    return say(side,'BUY '+side.toUpperCase()+' NOW','Around '+cents(ask)+'\u00A2');}
  say('flat','WAIT',m.secs<=120?'Too late to start a new trade':'No good entry right now');
}
function chips(){document.querySelectorAll('.chips button').forEach(b=>b.className=b.dataset.c==$('goal').value?'on':'')}
['goal','stop'].forEach(id=>{
  try{const v=localStorage.getItem(id);if(v>0)$(id).value=v}catch(e){}
  $(id).oninput=()=>{try{localStorage.setItem(id,$(id).value)}catch(e){}chips()};
});
document.querySelectorAll('.chips button').forEach(b=>b.onclick=()=>{$('goal').value=b.dataset.c;$('goal').oninput();scalp()});
function log(who,t,out,result){
  paper.done.push({at:Date.now(),who:who,side:t.side,in:cents(t.price),out:cents(out),goal:+$('goal').value,pl:result});
  paper.done=paper.done.slice(-300);store();history_();
  pop(result>0?'up':'down',result>0?'TAKE PROFIT':'STOP LOSS',who+' trade '+(result>0?'+':'')+result+'\u00A2');
}
function history_(){
  const list=paper.done.filter(x=>typeof x=='object'),sign=v=>(v>0?'+':'')+v+'\u00A2';
  $('totals').innerHTML=['Site','You'].map(who=>{
    const l=list.filter(x=>x.who==who),sum=l.reduce((a,x)=>a+x.pl,0);
    return '<div><b>'+(who=='Site'?'Site practice calls':'Your trades')+':</b> '+(l.length?l.length+' trades, '+l.filter(x=>x.pl>0).length+' won, <span class="'+(sum>0?'up':sum<0?'down':'flat')+'">'+sign(sum)+'</span>':'none yet')+'</div>';
  }).join('');
  const d0=new Date().toDateString(),td=list.filter(x=>new Date(x.at).toDateString()==d0),tsum=td.reduce((a,x)=>a+x.pl,0);
  $('today').innerHTML='<span class="lbl">Today\u2019s record</span><b class="'+(tsum>0?'up':tsum<0?'down':'flat')+'">'+(tsum>0?'+':'')+tsum+'\u00A2</b>'+
    td.filter(x=>x.pl>0).length+' wins \u00B7 '+td.filter(x=>x.pl<=0).length+' losses \u00B7 '+td.length+' trades';
  $('rows').innerHTML=list.slice().reverse().map(x=>'<tr><td>'+new Date(x.at).toLocaleString('en-US',{month:'numeric',day:'numeric',hour:'numeric',minute:'2-digit'})+'</td><td>'+x.who+'</td><td class="'+x.side+'">'+x.side.toUpperCase()+'</td><td>'+x.in+'\u00A2</td><td>'+x.out+'\u00A2</td><td>+'+x.goal+'\u00A2</td><td class="'+(x.pl>0?'up':'down')+'">'+sign(x.pl)+'</td></tr>').join('');
}
$('clear').onclick=()=>{if(confirm('Delete all trade history?')){paper.done=[];store();history_()}};
chips();history_();
let popT=null,popped='';
function pop(kind,title,sub){
  const p=$('pop');p.className=kind+' show';p.innerHTML=(kind=='up'?'&#127881; ':'&#10060; ')+title+(kind=='up'?' &#127881;':' &#10060;')+'<small>'+sub+'</small>';
  clearTimeout(popT);popT=setTimeout(()=>p.className=kind,5000);
  const e=kind=='up'?['🎉','💰','✨']:['❌'];
  for(let i=0;i<(kind=='up'?18:8);i++){const f=document.createElement('div');f.className='fall';f.textContent=e[i%e.length];
    f.style.left=Math.random()*95+'vw';f.style.animationDelay=Math.random()*.8+'s';document.body.appendChild(f);setTimeout(()=>f.remove(),3600)}
  if(kind=='up')beep();
}
let mini=null;
function paintMini(){
  const x=mini.c.getContext('2d'),side=$('signal').className.trim()||'flat',col=side=='up'?'#2ee59d':side=='down'?'#ff5470':'#8d97b5';
  x.fillStyle='#0b0f1c';x.fillRect(0,0,320,180);x.fillStyle=col;x.fillRect(0,0,320,8);
  x.textAlign='center';x.font='800 40px system-ui';x.fillText($('signal').textContent,160,72);
  x.fillStyle='#eef2ff';x.font='700 20px system-ui';
  x.fillText(!$('pos').hidden?'Your trade: '+$('pl').textContent:$('spot').textContent,160,112);
  x.fillStyle='#8d97b5';x.font='600 16px system-ui';x.fillText('Time left '+$('left').textContent+'   '+$('gap').textContent,160,148);
}
$('mini').onclick=async()=>{
  try{
    if(!mini){
      const c=document.createElement('canvas');c.width=320;c.height=180;
      const v=document.createElement('video');v.muted=true;v.playsInline=true;v.setAttribute('playsinline','');
      v.style.cssText='position:fixed;width:2px;height:2px;opacity:.01;pointer-events:none';document.body.appendChild(v);
      mini={c:c,v:v};paintMini();setInterval(paintMini,400);
      v.srcObject=c.captureStream(10);
    }
    await mini.v.play();
    if(mini.v.requestPictureInPicture)await mini.v.requestPictureInPicture();
    else if(mini.v.webkitSetPresentationMode)mini.v.webkitSetPresentationMode('picture-in-picture');
    else throw Error('not supported');
    $('mini').textContent='Mini window is on';
  }catch(e){$('mini').textContent='Mini window not available in this browser';}
};
function frame(){
  if(target!=null){shown=shown==null?target:shown+(target-shown)*.15;$('spot').textContent=usd(shown)}
  if(end!=null){const s=Math.max(0,Math.ceil((end-Date.now())/1000));$('left').textContent=Math.floor(s/60)+':'+String(s%60).padStart(2,'0');
    const f=$('ringfg');f.style.strokeDashoffset=263.9*(1-Math.min(1,s/900));f.style.stroke=s<60?'#ff5470':s<180?'#f7b955':'#2ee59d'}
  requestAnimationFrame(frame);
}
function writeRead(d,m,g,kal,mod,diff,side){
  const box=$('read'),t=$('readtxt'),c=$('readchips');
  if(!m||g==null||mod==null){t.textContent='Waiting for the target price and Kalshi quotes.';c.innerHTML='';box.className='card';return}
  const mins=Math.floor(m.secs/60),secs=Math.round(m.secs%60),left=mins+':'+String(secs).padStart(2,'0');
  const where=g>=0?usd(Math.abs(g))+' above':usd(Math.abs(g))+' below';
  const lean=side=='up'?'Leaning UP':side=='down'?'Leaning DOWN':'No clear edge';
  const mom=Math.abs(diff)<d.spot*0.00003?'flat':diff>0?'rising':'falling';
  let txt=lean+'. Price is '+where+' the target with '+left+' left, and it has been '+mom+' over the last minute.';
  if(kal!=null){const gapPts=Math.round((mod-kal)*100);
    txt+=side=='flat'?' Our estimate and Kalshi agree closely.':' Our estimate is '+pct(mod)+' for UP; Kalshi is at '+pct(kal)+' ('+(gapPts>=0?'+':'')+gapPts+' pts).'}
  if(m.secs<120)txt+=' Very little time left, so small moves matter a lot.';
  t.textContent=txt;box.className='card '+side;
  c.innerHTML=['odds '+pct(mod),'kalshi '+pct(kal),'gap '+(g>=0?'+':'-')+usd(Math.abs(g)),'momentum '+mom,left+' left'].map(x=>'<span>'+x+'</span>').join('');
}
function show(d){
  setTimeout(()=>engine(d));
  target=d.spot;const now=Date.now()/1000;
  ticks.push([now,d.spot]);ticks=ticks.filter(p=>now-p[0]<=60);
  const diff=d.spot-ticks[0][1],dir=diff>0?'up':diff<0?'down':'flat';
  $('move').className=dir;$('move').textContent=(diff>0?'▲ ':diff<0?'▼ ':'')+usd(Math.abs(diff))+' in the last '+Math.round(now-ticks[0][0])+'s';
  $('source').textContent='Price: '+d.source;
  $('err').textContent=d.note;
  const m=d.market;cur=m;scalp();
  const side=m&&m.signal=='LEAN UP'?'up':m&&m.signal=='LEAN DOWN'?'down':'flat';
  end=m?Date.now()+m.secs*1000:null;
  const k=m&&m.strike,g=k?d.spot-k:null;
  $('strike').textContent=k?usd(k):'-';
  $('gap').textContent=g==null?'-':(g>=0?'▲ ':'▼ ')+usd(Math.abs(g));$('gap').className=g==null?'':g>=0?'up':'down';
  const kal=m&&m.yes_bid!=null&&m.yes_ask!=null?(m.yes_bid+m.yes_ask)/2:null,mod=m?m.model:null;
  $('kal').textContent=pct(kal);$('model').textContent=pct(mod);
  $('kalbar').style.width=(kal||0)*100+'%';$('modelbar').style.width=(mod||0)*100+'%';
  $('ticker').textContent=m?m.ticker:'';
  writeRead(d,m,g,kal,mod,diff,side);
  if(m&&side!='flat'&&!calls[m.ticker]){calls[m.ticker]={side:side=='up'?'yes':'no'};save()}
  d.history.forEach(h=>{const c=calls[h.ticker];if(c&&c.won==null){c.won=c.side==h.result;save()}});
  $('hist').innerHTML=d.history.map(h=>h.result=='yes'?'<span class="up">▲</span>':'<span class="down">▼</span>').join('');
  const done=Object.values(calls).filter(c=>c.won!=null),w=done.filter(c=>c.won).length;
  $('score').textContent=done.length?w+' right out of '+done.length+' ('+pct(w/done.length)+'). Win rate alone does not show profit.':'No finished calls yet. Leave the page open.';
}
async function poll(){
  try{const r=await fetch('/api',{signal:AbortSignal.timeout(8000)});const d=await r.json();if(!r.ok)throw Error(d.error);show(d)}
  catch(e){$('err').textContent='Data problem: '+e.message+'. Numbers are frozen, check Kalshi.'}
  setTimeout(poll,1000);
}
frame();poll();
</script></body></html>"""


def tabs_html():
    """Optional coin tabs. Set LINKS="BTC=https://your-btc-site,ETH=https://your-eth-site" in Render."""
    raw = os.environ.get("LINKS", "").strip()
    if not raw:
        return ""
    out = []
    for part in raw.split(","):
        if "=" in part:
            name, url = part.split("=", 1)
            name, url = name.strip().upper(), url.strip()
            if url.startswith("https://") and '"' not in url and "<" not in url:
                out.append(f'<a href="{url}"' + (' class="on"' if name == ASSET else "") + f">{name}</a>")
    return '<nav class="tabs">' + "".join(out) + "</nav>" if out else ""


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
                self.send_header("WWW-Authenticate", 'Basic realm="15-minute tracker"')
                self.end_headers()
                return
        code, kind = 200, "application/json"
        if self.path == "/":
            body, kind = (PAGE.replace("{{ASSET}}", ASSET).replace("{{ICON}}", CFG["icon"]).replace("{{NAME}}", CFG["name"])
                          .replace("{{TV}}", CFG["tv"]).replace("{{TABS}}", tabs_html()), "text/html; charset=utf-8")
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
