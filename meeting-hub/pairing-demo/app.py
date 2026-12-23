"""Isolated synthetic pairing demo. Never connects to Meeting Hub databases."""
import base64, hashlib, hmac, io, os, secrets, threading, time
from collections import deque
from datetime import datetime, timezone
from urllib.parse import urlparse
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
import qrcode
from qrcode.image.svg import SvgPathImage
import uvicorn

COOKIE = "__Host-meeting_pair_demo"
INVITE_TTL, SESSION_TTL, MAX_TRIES, MAX_ACTIVE = 300, 3600, 5, 10
CSS = """*{box-sizing:border-box}body{margin:0;background:#edf3f3;color:#203a40;font:16px system-ui,sans-serif;line-height:1.55}main{max-width:720px;margin:24px auto;padding:20px}.card{background:#fff;border:1px solid #d3e3e4;border-radius:16px;padding:20px;margin:16px 0}h1{margin:0;font-size:1.75rem}h2{font-size:1.2rem;margin:.4rem 0}p{margin:.5rem 0}button{border:1px solid #256e73;border-radius:9px;color:white;background:#256e73;padding:11px 16px;font-size:1rem;cursor:pointer}button.secondary{background:white;color:#256e73;margin:4px}button.danger{background:#fff2f2;color:#a43c3c;border-color:#e7bfbf}input{width:100%;font-size:1rem;border:1px solid #bccfd1;border-radius:9px;padding:12px;margin:8px 0}input.code{font:1.7rem monospace;letter-spacing:.35em;text-align:center}.code-display{font:2.1rem monospace;letter-spacing:.15em;text-align:center;padding:.5rem;color:#194d53}.muted{color:#617478;font-size:.9rem}.badge{display:inline-block;background:#e2efee;color:#256e73;padding:4px 10px;border-radius:20px}.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}img{max-width:220px;width:100%;display:block;margin:auto}#feedback{color:#256e73;min-height:1.5em}#sessions{padding:0;list-style:none}.device-row{display:flex;align-items:center;gap:10px;flex-wrap:wrap;border:1px solid #d3e3e4;border-radius:10px;padding:12px}.device-info{flex:1;min-width:180px}.device-info:empty{display:none}.device-info strong{overflow-wrap:anywhere}.device-info p{margin:.25rem 0}li{margin:.6rem 0}a{color:#24686c;overflow-wrap:anywhere}[hidden]{display:none!important}@media(max-width:520px){main{margin:8px auto;padding:12px}.card{padding:16px}button{min-height:44px}}"""
ADMIN_JS = """const $=s=>document.querySelector(s);let current=null;
async function req(path,body){let r=await fetch(path,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{});if(!r.ok)throw Error('操作失敗，請重新整理');return r.json()}
async function refresh(){try{let rows=await req('/api/status');let list=$('#sessions');list.replaceChildren();for(const r of rows){const li=document.createElement('li'),label=document.createElement('span'),b=document.createElement('button'),info=document.createElement('div');info.className='device-info';label.textContent=r.state==='paired'?'已配對':r.state==='pending'?'等待手機配對':r.state==='locked'?'已鎖定':r.state==='revoked'?'已撤銷':'已逾時';if(r.device){let title=document.createElement('strong'),detail=document.createElement('p');title.textContent=r.device.name;detail.className='muted';detail.textContent=[r.device.device,r.device.system,r.device.browser,new Date(r.device.paired_at).toLocaleString('zh-TW',{timeZone:'Asia/Taipei',hour12:false})].join(' · ');info.append(title,detail)}b.textContent='撤銷';b.className='danger';b.disabled=!['pending','paired'].includes(r.state);b.onclick=async()=>{try{await req('/api/revoke',{invite:r.invite});$('#feedback').textContent='已撤銷';if(current===r.invite)$('#ticket').hidden=true;refresh()}catch(e){$('#feedback').textContent=e.message}};li.className='device-row';li.append(info,label,b);list.append(li)}}catch(e){$('#feedback').textContent=e.message}}
$('#create').onclick=async()=>{try{let r=await req('/api/invite',{});current=r.invite;$('#ticket').hidden=false;$('#link').value=r.url;$('#qr').src=r.qr;$('#code').textContent=r.code;$('#feedback').textContent='配對碼 5 分鐘內有效；成功後即失效。';refresh()}catch(e){$('#feedback').textContent=e.message}};
$('#copy').onclick=async()=>{try{await navigator.clipboard.writeText($('#link').value);$('#feedback').textContent='已複製手機連結'}catch{ $('#link').select();$('#feedback').textContent='請手動複製連結'}};
refresh();setInterval(refresh,3000);"""
GUEST_JS = r"""const $=s=>document.querySelector(s);let invite=location.hash.slice(1);if(invite)history.replaceState(null,'',location.pathname);let msg=$('#feedback');
async function meeting(){let r=await fetch('/api/meeting',{cache:'no-store'});if(!r.ok){$('#meeting').hidden=true;$('#pair').hidden=false;return}let data=await r.json();$('#pair').hidden=true;$('#meeting').hidden=false;$('#content').textContent=data.text;msg.textContent='已配對';}
$('#submit').onclick=async()=>{if(!invite){msg.textContent='請由桌面重新掃描 QR Code';return}let code=$('#code').value.trim();if(!/^\d{6}$/.test(code)){msg.textContent='請輸入 6 位數字';return}try{let r=await fetch('/api/redeem',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({invite,code,name:$('#deviceName').value.trim()})});$('#code').value='';if(!r.ok){msg.textContent='配對失敗，請確認配對碼或請桌面重新生成';return}invite='';await meeting()}catch{msg.textContent='連線失敗，請重試'}};
meeting();setInterval(async()=>{if(!$('#meeting').hidden)await meeting()},3000);"""
def page(title, body, script):
    return HTMLResponse(f'<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title><style>{CSS}</style><main>{body}</main><script>{script}</script></html>')

def digest(value):return hashlib.sha256(value.encode()).hexdigest()
class Redeem(BaseModel):
    invite: str
    code: str
    name: str = Field(default="", max_length=40)
class Revoke(BaseModel):
    invite: str

def device_summary(ua, name):
    # Coarse browser-reported metadata only. Never store raw User-Agent, IP, or hardware ID.
    u=ua[:512].lower()
    if "iphone" in u: system, device="iOS","iPhone"
    elif "ipad" in u: system, device="iPadOS","iPad"
    elif "android" in u: system, device="Android","Android 手機" if "mobile" in u else "Android 裝置"
    elif "windows" in u: system, device="Windows","Windows 電腦"
    elif "macintosh" in u or "mac os x" in u: system, device="macOS／iPadOS（依瀏覽器）","Apple 裝置"
    elif "linux" in u: system,device="Linux","Linux 裝置"
    else: system,device="未知系統","未知裝置"
    if "line/" in u: browser="LINE 內建瀏覽器"
    elif any(x in u for x in ("edgios","edga","edg/")): browser="Edge"
    elif "crios" in u or "chrome/" in u: browser="Chrome"
    elif "fxios" in u or "firefox/" in u: browser="Firefox"
    elif "safari/" in u and "version/" in u: browser="Safari"
    else: browser="其他瀏覽器"
    clean="".join(c for c in name.strip() if c.isprintable())[:40]
    return {"name": clean or device, "device": device, "system":system, "browser":browser, "paired_at":datetime.now(timezone.utc).isoformat()}
def build_apps(owner_login, admin_base, guest_base, clock=time.monotonic):
    if not owner_login or any(urlparse(u).scheme!='https' or urlparse(u).path not in ('','/') for u in (admin_base,guest_base)):
        raise ValueError("owner and exact HTTPS origins required")
    admin_base, guest_base=admin_base.rstrip('/'),guest_base.rstrip('/')
    if admin_base==guest_base:raise ValueError("distinct origins required")
    admin=FastAPI(docs_url=None,redoc_url=None,openapi_url=None)
    guest=FastAPI(docs_url=None,redoc_url=None,openapi_url=None)
    key=secrets.token_bytes(32); lock=threading.RLock(); invites={}; sessions={}
    def code_mac(code):return hmac.new(key,code.encode(),hashlib.sha256).digest()
    def info_state(row,now):
        if row["state"]=="pending" and now>=row["expires"]:return "expired"
        if row["state"]=="paired" and now>=row["session_expiry"]:return "expired"
        return row["state"]
    def cleanup(now):
        for handle in [h for h,r in sessions.items() if r["expires"]<=now]: sessions.pop(handle,None)
        for i in [i for i,r in invites.items() if info_state(r,now) in ("expired","locked","revoked") and now>=r["created"]+SESSION_TTL]: invites.pop(i,None)
    def check_owner(req):
        if not hmac.compare_digest(req.headers.get("Tailscale-User-Login","").encode(),owner_login.encode()):raise HTTPException(403)
    def check_origin(req,expected):
        if req.headers.get("Origin")!=expected or not req.headers.get("Content-Type","").startswith("application/json"):raise HTTPException(403)
    for service in (admin,guest):
        @service.middleware("http")
        async def security(req,call_next):
            resp=await call_next(req)
            resp.headers.update({"Cache-Control":"no-store","Referrer-Policy":"no-referrer","X-Content-Type-Options":"nosniff","Content-Security-Policy":"default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'","Permissions-Policy":"camera=(), microphone=(), geolocation=()"})
            return resp
    @admin.get("/")
    def admin_page(req:Request):
        check_owner(req)
        return page("Meeting Hub｜手機配對測試",'<h1>Meeting Hub</h1><p class="badge">手機配對・合成資料測試</p><section class="card"><h2>分享手機連結</h2><p>建立單次邀請，掃描 QR Code 或開啟連結後，輸入畫面上的 6 位配對碼。</p><button id="create">生成手機連結</button><div id="ticket" hidden><img id="qr" alt="手機配對 QR Code"><div class="code-display" id="code"></div><input id="link" readonly aria-label="手機連結"><button class="secondary" id="copy">複製連結</button></div><p id="feedback" role="status"></p><p class="muted">測試版不讀取任何真實會議，也不開啟麥克風。</p></section><section class="card"><h2>配對狀態</h2><ul id="sessions"></ul></section>',ADMIN_JS)
    @admin.post("/api/invite")
    def invite(req:Request):
        check_owner(req);check_origin(req,admin_base)
        with lock:
            now=clock();cleanup(now)
            if sum(info_state(r,now) in ("pending","paired") for r in invites.values())>=MAX_ACTIVE or len(invites)>=100:raise HTTPException(429,"請稍後重試")
            i=secrets.token_urlsafe(24);code=f"{secrets.randbelow(1_000_000):06d}"
            invites[i]={"mac":code_mac(code),"state":"pending","created":now,"expires":now+INVITE_TTL,"tries":0,"session_expiry":0}
        url=guest_base+"/#"+i;buf=io.BytesIO();qrcode.make(url,image_factory=SvgPathImage).save(buf)
        return {"invite":i,"code":code,"url":url,"qr":"data:image/svg+xml;base64,"+base64.b64encode(buf.getvalue()).decode()}
    @admin.get("/api/status")
    def status(req:Request):
        check_owner(req)
        with lock:
            now=clock();cleanup(now);return [{"invite":i,"state":info_state(r,now),"device":r.get("device")} for i,r in invites.items()]
    @admin.post("/api/revoke")
    def revoke(req:Request,data:Revoke):
        check_owner(req);check_origin(req,admin_base)
        with lock:
            r=invites.get(data.invite)
            if r:r["state"]="revoked";r["mac"]=b""
            for h in [h for h,s in sessions.items() if s["invite"]==data.invite]:sessions.pop(h,None)
        return {"ok":True}
    hits=deque()
    @guest.middleware("http")
    async def public_limits(req,call_next):
        if req.method=="POST" and req.url.path=="/api/redeem":
            try: size=int(req.headers.get("Content-Length","0"))
            except ValueError: size=0
            if not 0<size<=1024 or req.headers.get("Origin")!=guest_base:
                return JSONResponse({"detail":"無法配對"},status_code=403,headers={"Cache-Control":"no-store"})
            with lock:
                now=clock()
                while hits and hits[0]<=now-60: hits.popleft()
                if len(hits)>=100:return JSONResponse({"detail":"請稍後再試"},status_code=429,headers={"Cache-Control":"no-store"})
                hits.append(now)
        return await call_next(req)
    @guest.get("/")
    def guest_page():
        return page("Meeting Hub｜手機配對",'<h1>Meeting Hub</h1><p class="badge">手機端測試</p><section id="pair" class="card"><h2>輸入配對碼</h2><p>請輸入桌面畫面顯示的 6 位數字。</p><label for="deviceName">裝置名稱（選填）</label><input id="deviceName" maxlength="40" placeholder="例如 我的 iPhone" autocomplete="off"><p class="muted">配對後，桌面將顯示裝置名稱、推測系統、瀏覽器及配對時間。此測試不儲存 IP、完整瀏覽器識別字串或硬體 ID。</p><input id="code" class="code" inputmode="numeric" pattern="[0-9]{6}" maxlength="6" autocomplete="one-time-code" aria-label="6 位配對碼"><button id="submit">配對</button></section><section id="meeting" class="card" hidden><h2>配對成功</h2><p>以下是合成測試內容，不是實際會議資料。</p><p id="content"></p></section><p role="status" id="feedback"></p>',GUEST_JS)
    @guest.post("/api/redeem")
    def redeem(req:Request,data:Redeem):
        check_origin(req,guest_base)
        if len(data.invite)>100 or len(data.code)>16:raise HTTPException(401,"無法配對")
        with lock:
            now=clock();cleanup(now);r=invites.get(data.invite)
            if not r or info_state(r,now)!="pending" or r["tries"]>=MAX_TRIES:raise HTTPException(401,"無法配對")
            r["tries"]+=1
            if len(data.code)!=6 or not data.code.isascii() or not data.code.isdigit() or not hmac.compare_digest(r["mac"],code_mac(data.code)):
                if r["tries"]>=MAX_TRIES:r["state"]="locked";r["mac"]=b""
                raise HTTPException(401,"無法配對")
            r["state"]="paired";r["mac"]=b"";r["session_expiry"]=now+SESSION_TTL;r["device"]=device_summary(req.headers.get("User-Agent",""),data.name)
            token=secrets.token_urlsafe(32);sessions[digest(token)]={"invite":data.invite,"expires":r["session_expiry"]}
        resp=JSONResponse({"ok":True});resp.set_cookie(COOKIE,token,max_age=SESSION_TTL,secure=True,httponly=True,samesite="strict",path="/");return resp
    @guest.get("/api/meeting")
    def meeting(req:Request):
        token=req.cookies.get(COOKIE,"")
        if not token or len(token)>100:raise HTTPException(401)
        with lock:
            now=clock();record=sessions.get(digest(token))
            if not record or now>=record["expires"]:raise HTTPException(401)
            row=invites.get(record["invite"])
            if not row or info_state(row,now)!="paired":raise HTTPException(401)
        return {"demo":True,"text":"合成會議：確認下週工作進度，下一步整理簡報。"}
    return admin,guest

if __name__=="__main__":
    a,g=build_apps(os.environ["PAIR_OWNER_LOGIN"],os.environ["PAIR_ADMIN_BASE"],os.environ["PAIR_GUEST_BASE"])
    owner=uvicorn.Server(uvicorn.Config(a,host="127.0.0.1",port=8790,access_log=False))
    visitor=uvicorn.Server(uvicorn.Config(g,host="127.0.0.1",port=8791,access_log=False))
    t=threading.Thread(target=owner.run,daemon=True);t.start()
    try:visitor.run()
    finally:owner.should_exit=True;t.join(timeout=5)
