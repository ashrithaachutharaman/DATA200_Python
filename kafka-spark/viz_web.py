import json
import threading
import time
import uuid
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from confluent_kafka import Consumer

NAMES = {
    "SF": "Muni (SFMTA)", "SC": "VTA", "BA": "BART", "AC": "AC Transit",
    "CT": "Caltrain", "GG": "Golden Gate Transit", "SM": "SamTrans",
    "RG": "Regional feed (agencies not split)", "SIM": "Simulator",
    "WAYMO": "Waymo (autonomous replay)",
}
BUCKET = 10      # seconds per timeline bucket
BUCKETS = 60     # 60 x 10 s = last 10 minutes

lock = threading.Lock()
trails = defaultdict(lambda: deque(maxlen=30))
route_counts = defaultdict(int)                      # (source, route) -> events
timeline = defaultdict(lambda: defaultdict(int))     # source -> bucket start -> events
sources = defaultdict(lambda: {"events": 0, "vehicles": set(), "last": 0,
                               "ages": deque(maxlen=200)})


def consume():
    c = Consumer({"bootstrap.servers": "localhost:29092",
                  "group.id": f"viz-{uuid.uuid4()}",
                  "auto.offset.reset": "earliest"})
    c.subscribe(["vehicle-positions"])
    while True:
        msg = c.poll(1.0)
        if msg is None or msg.error():
            continue
        e = json.loads(msg.value())
        if e.get("lat") is None or e.get("lon") is None:
            continue
        src = e.get("source") or "unknown"
        vid = e.get("vehicle_id") or "?"
        route = e.get("route_id") or "unknown"
        bucket = int(time.time() // BUCKET) * BUCKET
        with lock:
            trails[(src, vid)].append([e["lon"], e["lat"]])
            route_counts[(src, route)] += 1
            timeline[src][bucket] += 1
            s = sources[src]
            s["events"] += 1
            s["vehicles"].add(vid)
            s["last"] = max(s["last"], e.get("event_ts") or 0)
            if e.get("ingest_ts") and e.get("event_ts"):
                s["ages"].append(e["ingest_ts"] - e["event_ts"])


def snapshot():
    now_bucket = int(time.time() // BUCKET) * BUCKET
    with lock:
        top_routes = sorted(route_counts.items(), key=lambda kv: -kv[1])[:15]
        return {
            "names": {k: NAMES.get(k, k) for k in sources},
            "sources": {k: {"events": v["events"], "vehicles": len(v["vehicles"]),
                            "last": v["last"],
                            "age": (sum(v["ages"]) / len(v["ages"])) if v["ages"] else None}
                        for k, v in sources.items()},
            "trails": [{"src": k[0], "id": k[1], "pts": list(p)} for k, p in trails.items()],
            "routes": [{"src": k[0], "route": k[1], "n": n} for k, n in top_routes],
            "timeline": {src: [tl.get(now_bucket - BUCKET * i, 0) for i in range(BUCKETS - 1, -1, -1)]
                         for src, tl in timeline.items()},
        }


PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Fleet telemetry live</title>
<style>
body{font-family:-apple-system,Helvetica,Arial,sans-serif;margin:20px;background:#fafafa;color:#222}
h1{font-size:20px;margin:0 0 4px} #stats{color:#555;margin-bottom:14px}
.row{display:flex;gap:20px;flex-wrap:wrap;align-items:flex-start;margin-bottom:20px}
.card{background:#fff;border:1px solid #ddd;border-radius:8px;padding:12px}
.card h2{font-size:14px;margin:0 0 8px}
canvas{display:block}
table{border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:5px 10px;border-bottom:1px solid #eee}
.sw{display:inline-block;width:12px;height:12px;border-radius:50%;margin-right:6px;vertical-align:middle}
.note{color:#777;font-size:12px;margin-top:8px;max-width:520px}
.bar{display:flex;align-items:center;margin:3px 0;font-size:13px}
.bar span.l{width:90px} .bar small{color:#888}
.bar div{height:14px;margin-right:6px;border-radius:2px}
</style></head><body>
<h1>Fleet telemetry live</h1>
<div id="stats">waiting for data...</div>
<div class="row">
  <div class="card"><h2>Where vehicles are, by agency (last 30 points per vehicle)</h2>
    <canvas id="map" width="600" height="420"></canvas></div>
  <div class="card"><h2>Who is reporting</h2>
    <table id="tbl"></table>
    <div class="note">Each color is one source. Muni and VTA come from the 511 feed by agency;
    SIM is the simulator; WAYMO appears once the autonomous-vehicle replay publishes data.
    BART has no vehicle-position feed, so it is not on the map.
    "Data age" is how old a report was when our producer received it.</div>
  </div>
</div>
<div class="row">
  <div class="card"><h2>Events per route (top 15)</h2><div id="bars"></div></div>
  <div class="card"><h2>Events per 10 seconds, last 10 minutes</h2>
    <canvas id="tl" width="600" height="260"></canvas>
    <div id="legend" class="note"></div></div>
</div>
<script>
const PALETTE=["#3b7dd8","#e0573d","#2f9e6e","#9b59b6","#e0a21b","#17a2b8","#7f8c8d","#d6336c"];
const cv=document.getElementById("map"), ctx=cv.getContext("2d");
const tl=document.getElementById("tl"), tctx=tl.getContext("2d");

function drawMap(d,col){
  ctx.clearRect(0,0,cv.width,cv.height);
  const pts=[]; d.trails.forEach(t=>t.pts.forEach(p=>pts.push(p)));
  if(!pts.length) return;
  const xs=pts.map(p=>p[0]), ys=pts.map(p=>p[1]);
  const x0=Math.min(...xs),x1=Math.max(...xs),y0=Math.min(...ys),y1=Math.max(...ys);
  const pad=30,w=cv.width-2*pad,h=cv.height-2*pad;
  const sx=x=>pad+(x1===x0?w/2:(x-x0)/(x1-x0)*w);
  const sy=y=>cv.height-pad-(y1===y0?h/2:(y-y0)/(y1-y0)*h);
  d.trails.forEach(t=>{
    ctx.strokeStyle=col[t.src]; ctx.fillStyle=col[t.src];
    ctx.globalAlpha=0.45; ctx.beginPath();
    t.pts.forEach((p,i)=>{i?ctx.lineTo(sx(p[0]),sy(p[1])):ctx.moveTo(sx(p[0]),sy(p[1]));});
    ctx.stroke(); ctx.globalAlpha=1;
    const l=t.pts[t.pts.length-1]; ctx.beginPath(); ctx.arc(sx(l[0]),sy(l[1]),4,0,6.3); ctx.fill();
  });
  ctx.fillStyle="#666"; ctx.font="11px sans-serif";
  ctx.fillText("lon "+x0.toFixed(3)+" to "+x1.toFixed(3)+", lat "+y0.toFixed(3)+" to "+y1.toFixed(3),pad,cv.height-8);
}

function drawTimeline(d,col){
  tctx.clearRect(0,0,tl.width,tl.height);
  const keys=Object.keys(d.timeline).sort(); const L=60;
  let max=1; keys.forEach(k=>d.timeline[k].forEach(v=>{if(v>max)max=v;}));
  const padL=36,padB=22,padT=10,padR=10,w=tl.width-padL-padR,h=tl.height-padT-padB;
  tctx.font="11px sans-serif";
  for(let i=0;i<=4;i++){
    const y=padT+h-i*h/4;
    tctx.strokeStyle="#e5e5e5"; tctx.beginPath(); tctx.moveTo(padL,y); tctx.lineTo(padL+w,y); tctx.stroke();
    tctx.fillStyle="#666"; tctx.fillText(String(Math.round(max*i/4)),4,y+4);
  }
  tctx.fillStyle="#666";
  tctx.fillText("10 min ago",padL,tl.height-6); tctx.fillText("now",padL+w-20,tl.height-6);
  keys.forEach(k=>{
    tctx.strokeStyle=col[k]; tctx.lineWidth=2; tctx.beginPath();
    d.timeline[k].forEach((v,i)=>{const x=padL+i*w/(L-1), y=padT+h-v/max*h; i?tctx.lineTo(x,y):tctx.moveTo(x,y);});
    tctx.stroke();
  });
  tctx.lineWidth=1;
  document.getElementById("legend").innerHTML=keys.map(k=>
    "<span class='sw' style='background:"+col[k]+"'></span>"+d.names[k]).join(" &nbsp; ");
}

async function tick(){
  try{
    const d=await (await fetch("/data")).json();
    const keys=Object.keys(d.sources).sort();
    const col={}; keys.forEach((k,i)=>col[k]=PALETTE[i%PALETTE.length]);
    const nveh=keys.reduce((a,k)=>a+d.sources[k].vehicles,0);
    const nev=keys.reduce((a,k)=>a+d.sources[k].events,0);
    document.getElementById("stats").textContent=nev+" events, "+nveh+" vehicles, "+keys.length+" sources";

    const now=Date.now()/1000;
    document.getElementById("tbl").innerHTML=
      "<tr><th>Source</th><th>Vehicles</th><th>Events</th><th>Data age</th><th>Last report</th></tr>"+
      keys.map(k=>{const s=d.sources[k];const ago=s.last?Math.max(0,Math.round(now-s.last)):null;
        return "<tr><td><span class='sw' style='background:"+col[k]+"'></span>"+d.names[k]+" ("+k+")</td><td>"+
          s.vehicles+"</td><td>"+s.events+"</td><td>"+(s.age===null?"-":Math.round(s.age)+" s")+"</td><td>"+
          (ago===null?"-":(ago<120?ago+" s ago":Math.round(ago/60)+" min ago"))+"</td></tr>";}).join("");

    drawMap(d,col);

    const top=d.routes; const mx=top.length?top[0].n:1;
    document.getElementById("bars").innerHTML=top.map(r=>
      '<div class="bar"><span class="l">'+r.route+' <small>'+r.src+'</small></span><div style="background:'+
      col[r.src]+';width:'+Math.max(2,r.n/mx*220)+'px"></div>'+r.n+'</div>').join("");

    drawTimeline(d,col);
  }catch(e){document.getElementById("stats").textContent="waiting for server...";}
}
tick(); setInterval(tick,2000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/data":
            body, ctype = json.dumps(snapshot()).encode(), "application/json"
        else:
            body, ctype = PAGE.encode(), "text/html"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


threading.Thread(target=consume, daemon=True).start()
print("Dashboard running: open http://localhost:8000  (Ctrl+C to stop)")
ThreadingHTTPServer(("127.0.0.1", 8000), Handler).serve_forever()
