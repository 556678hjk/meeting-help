"""Meeting Hub workflow: bind each live session to a meeting and reuse local engines."""
import asyncio, contextlib, json, re, tempfile, wave, shutil, os
from pathlib import Path
from datetime import datetime
from fastapi import HTTPException, WebSocket
from fastapi.responses import FileResponse, StreamingResponse
import requests, websockets
from hub_app import app, BASE, DATA, JOBS, store, headers, local_call, get_meeting, rows, recording, closing, sqlite3, lock, AUDIO, LIVE, with_corrections
from starlette.datastructures import UploadFile, Headers

with closing(sqlite3.connect(JOBS)) as c,c:
    c.execute("CREATE TABLE IF NOT EXISTS live_links (mid TEXT, sid TEXT PRIMARY KEY, created TEXT DEFAULT CURRENT_TIMESTAMP)")
    cols={r[1] for r in c.execute("PRAGMA table_info(live_links)")}
    if "save_audio" not in cols:c.execute("ALTER TABLE live_links ADD COLUMN save_audio INTEGER NOT NULL DEFAULT 0")
    if "audio_truncated" not in cols:c.execute("ALTER TABLE live_links ADD COLUMN audio_truncated INTEGER NOT NULL DEFAULT 0")
    if "mode" not in cols:c.execute("ALTER TABLE live_links ADD COLUMN mode TEXT NOT NULL DEFAULT 'legacy'")
RECORDINGS=DATA/"live-recordings"
RECORDINGS.mkdir(exist_ok=True)
def saved_wave(mid,sid):
    check(mid,sid)
    p=RECORDINGS/(sid+".wav")
    return p if p.is_file() and p.stat().st_size>44 else None
def live_mode(mid,sid):
    with closing(sqlite3.connect(JOBS)) as c:
        r=c.execute("SELECT mode FROM live_links WHERE mid=? AND sid=?",(mid,sid)).fetchone()
        return r[0] if r else "legacy"
def save_option(mid,sid):
    with closing(sqlite3.connect(JOBS)) as c:
        r=c.execute("SELECT save_audio,audio_truncated FROM live_links WHERE mid=? AND sid=?",(mid,sid)).fetchone()
        return tuple(r) if r else (0,0)
ORIGIN=os.getenv("MEETING_HUB_ORIGIN","http://127.0.0.1:8785")
def links(mid):
    get_meeting(mid)
    with closing(sqlite3.connect(JOBS)) as c:
        return [r[0] for r in c.execute("SELECT sid FROM live_links WHERE mid=? ORDER BY created DESC",(mid,))]
def check(mid,sid):
    if sid not in links(mid): raise HTTPException(404,"此即時錄音未關聯至本會議")
def capabilities():
    try:
        l=local_call(LIVE,"/api/info")
    except HTTPException:l={}
    try:
        a=local_call(AUDIO,"/api/info")
    except HTTPException:a={}
    cached=a.get("cached") or {}
    from paid_mode import config as paid_config
    cfg=paid_config()
    from local_ai import status as local_summary_status
    model_info={"local_minutes":local_summary_status(),"key_configured":bool(cfg.get("OPENAI_API_KEY")),"live_key_configured":any(p.get("id")=="openai" and p.get("available") for p in l.get("providers",[])),"local_live":next((p.get("detail") for p in l.get("providers",[]) if p.get("id")=="local"),None),"translation":l.get("translation",{}).get("model"),"live_summary":l.get("notes",{}).get("model"),"batch_summary":cfg.get("OPENAI_MODEL") or "gpt-5.4-mini","batch":"gpt-transcribe","cloud_diarization":"gpt-4o-transcribe-diarize"}
    return {"model_info":model_info,"live":bool(l),"record_audio":bool(l) and shutil.disk_usage(RECORDINGS).free>300*1024*1024,
            "translation":l.get("translation",{}).get("available",False),
            "cloud_notes":l.get("notes",{}).get("available",False),
            "batch_models":cached.get("whisper",[]),
            "diarization":bool(cached.get("diarization") and a.get("hf_token")),
            "diarization_cached":bool(cached.get("diarization")),
            "diarization_model":cached.get("diarization_model"),
            "batch":bool(a),"paid_live":any(p.get("id")=="openai" and p.get("available") for p in l.get("providers",[])),"paid_live_model":next((p.get("detail") for p in l.get("providers",[]) if p.get("id")=="openai"),None)}
@app.get("/api/workflow/capabilities")
def caps(): return capabilities()
@app.get("/pcm-worklet.js")
def worklet():
    return FileResponse(BASE.parent/"stream-scribe"/"frontend"/"public"/"pcm-worklet.js",media_type="application/javascript")
@app.post("/api/meetings/{mid}/live")
def start_live(mid:str,body:dict):
    m=get_meeting(mid)
    if body.get("consent") is not True:raise HTTPException(400,"請確認已取得錄音及處理同意")
    if body.get("translate") and body.get("cloud_consent") is not True:raise HTTPException(400,"即時翻譯需同意將文字傳送 OpenAI")
    mode=body.get("mode","local")
    if mode not in {"local","paid"}:raise HTTPException(400,"Invalid mode")
    if mode=="paid" and (body.get("cloud_consent") is not True or not capabilities().get("paid_live")):raise HTTPException(400,"Paid mode requires cloud consent and configured API")
    if mode=="local" and body.get("translate"):raise HTTPException(400,"Local mode cannot use cloud translation")
    language=body.get("language","auto")
    if language not in {"auto","zh","en"}:raise HTTPException(400,"不支援的語言")
    with lock:
        if any(x.get("status") in {"recording","paused"} for x in local_call(LIVE,"/api/sessions")):
            raise HTTPException(409,"已有即時錄音進行中")
        if any(x.get("status") in {"running","queued"} for x in local_call(AUDIO,"/api/jobs")):
            raise HTTPException(409,"進階分析進行中，請等完成再錄音")
        sid=local_call(LIVE,"/api/sessions","POST",json={"title":m["title"][:200],"language":language,"provider":"openai" if mode=="paid" else "local","translate":bool(body.get("translate")),"record_audio":False})["session_id"]
        if not re.fullmatch(r"[0-9a-f-]{36}",sid):raise HTTPException(502,"無效錄音編號")
        with closing(sqlite3.connect(JOBS)) as c,c:c.execute("INSERT INTO live_links(mid,sid,save_audio,mode) VALUES(?,?,?,?)",(mid,sid,int(bool(body.get("save_audio"))),mode))
    return {"sid":sid,"sample_rate":24000 if mode=="paid" else 16000,"mode":mode}
@app.get("/api/meetings/{mid}/live")
def live_list(mid:str):
    out=[]
    versions=store.transcript_versions(mid)
    batch_ids={x["source_id"] for x in versions if x["source"]=="batch"}
    with closing(sqlite3.connect(JOBS)) as c:
        paid_rows=c.execute("SELECT jid,filename FROM paid_jobs WHERE mid=?",(mid,)).fetchall()
    names={x["filename"] for x in rows(mid) if x["jid"] in batch_ids}
    names.update(name for jid,name in paid_rows if jid in batch_ids)
    for sid in links(mid):
        try:
            s=local_call(LIVE,"/api/sessions/"+sid)
            row={k:s.get(k) for k in ("session_id","status","audio_file","record_audio","complete","duration_seconds","translate","usage","asr_provider")}
            local=saved_wave(mid,sid)
            row.update(analyzed=(sid+".wav" in names or sid+".mp3" in names),segment_count=len(s.get("segments",[])),audio_file=local.name if local else s.get("audio_file"),record_audio=bool(save_option(mid,sid)[0] or s.get("record_audio")),audio_truncated=bool(save_option(mid,sid)[1]))
            out.append(row)
        except HTTPException:out.append({"session_id":sid,"status":"unavailable"})
    return out
@app.websocket("/ws/meetings/{mid}/{sid}")
async def live_socket(ws:WebSocket,mid:str,sid:str):
    try:check(mid,sid)
    except HTTPException:return await ws.close(code=1008)
    if ws.headers.get("origin")!=ORIGIN:return await ws.close(code=1008)
    await ws.accept()
    recorder=None
    captured=0
    truncated=False
    try:
        if save_option(mid,sid)[0]:
            wav=RECORDINGS/(sid+".wav")
            # Refuse a second capture rather than overwriting a previous recording.
            if wav.exists():raise RuntimeError("Recording already exists")
            recorder=wave.open(str(wav),"wb")
            recorder.setparams((1,2,24000 if live_mode(mid,sid)=="paid" else 16000,0,"NONE","not compressed"))
        async with websockets.connect("ws://127.0.0.1:8771/ws/transcribe/"+sid,additional_headers=headers(),max_size=2**20,open_timeout=10) as upstream:
            async def send():
                nonlocal captured,truncated
                while True:
                    event=await ws.receive()
                    if event["type"]=="websocket.disconnect":return
                    data=event.get("bytes")
                    if data is None:data=event.get("text")
                    if isinstance(data,bytes) and recorder and not truncated:
                        if len(data)%2==0 and captured+len(data)<249*1024*1024 and shutil.disk_usage(RECORDINGS).free>32*1024*1024:
                            recorder.writeframesraw(data)
                            captured+=len(data)
                        else:
                            truncated=True
                            with closing(sqlite3.connect(JOBS)) as c,c:c.execute("UPDATE live_links SET audio_truncated=1 WHERE sid=?",(sid,))
                            await ws.send_json({"type":"error","message":"錄音檔已達容量限制，音檔不完整；逐字稿繼續辨識。"})
                    if data is not None:await upstream.send(data)
            async def receive():
                nonlocal recorder
                async for event in upstream:
                    if isinstance(event,str) and recorder and json.loads(event).get("type")=="completed":
                        recorder.close()
                        recorder=None
                    if isinstance(event,bytes):await ws.send_bytes(event)
                    else:await ws.send_text(event)
            tasks=[asyncio.create_task(send()),asyncio.create_task(receive())]
            done,pending=await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
            for t in pending:t.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
    except Exception:
        with contextlib.suppress(Exception):await ws.send_json({"type":"error","message":"即時辨識連線中斷；已確認文字仍保留在桌機"})
    finally:
        if recorder:
            with contextlib.suppress(Exception):recorder.close()
        with contextlib.suppress(Exception):await ws.close()
def extractive(payload):
    try:
        from highlights import highlights
        # Existing batch output emits a generic S1 even when diarization is disabled.
        p=dict(payload)
        p["segments"]=[dict(x) for x in payload.get("segments",[])]
        for x in p["segments"]:
            if payload.get("diarized"):
                k=x.get("speaker_id") or x.get("speaker")
                if k:x["speaker_id"]=payload.get("speakers",{}).get(k,k)
            elif "diarized" in payload:
                x.pop("speaker",None)
                x.pop("speaker_id",None)
        return highlights(p)
    except ImportError:
        result={"highlights":[],"speakers":{}}
        for x in payload.get("segments",[]):
            t=x.get("text","").strip()
            if not t:continue
            speaker=x.get("speaker") or x.get("speaker_id") or "未辨識"
            speaker=payload.get("speakers",{}).get(speaker,speaker)
            item={"text":t,"start":x.get("start",x.get("start_time")),"speaker":speaker}
            result["speakers"].setdefault(speaker,[]).append(item)
            if len(result["highlights"])<8:result["highlights"].append(item)
        return result
@app.post("/api/meetings/{mid}/live/{sid}/finish")
def finish(mid:str,sid:str):
    check(mid,sid)
    s=local_call(LIVE,"/api/sessions/"+sid)
    if s["status"] in {"recording","paused"}:raise HTTPException(409,"錄音尚未結束")
    if not s.get("segments"):return {"session":s["status"],"version":None,"highlights":[]}
    if live_mode(mid,sid)=="paid":
        from paid_mode import save_live_usage
        save_live_usage(mid,sid,s.get("usage",{}))
    s=with_corrections(mid,"live",sid,s)  # shared correction memory; replayed on re-import
    r=store.import_transcript(mid,"live",sid,s)
    return {"session":s["status"],"version":r,"summary":None if live_mode(mid,sid)=="paid" else extractive(s),"audio":bool(saved_wave(mid,sid) or s.get("audio_file")),"audio_truncated":bool(save_option(mid,sid)[1])}
@app.get("/api/meetings/{mid}/live/{sid}/audio")
def audio(mid:str,sid:str):
    check(mid,sid)
    wav=saved_wave(mid,sid)
    if wav:return FileResponse(wav,media_type="audio/wav")
    r=requests.get(LIVE+"/api/sessions/"+sid+"/audio",headers=headers(),stream=True,timeout=(5,90))
    if r.status_code!=200:r.close();raise HTTPException(404,"未保存錄音")
    def data():
        try:yield from r.iter_content(1024*1024)
        finally:r.close()
    return StreamingResponse(data(),media_type="audio/mpeg")
@app.post("/api/meetings/{mid}/live/{sid}/advanced")
def advanced(mid:str,sid:str,body:dict):
    check(mid,sid)
    s=local_call(LIVE,"/api/sessions/"+sid)
    wav=saved_wave(mid,sid)
    if save_option(mid,sid)[1]:raise HTTPException(409,"錄音檔不完整，請核對後再使用")
    if s["status"] in {"recording","paused"} or not (wav or s.get("audio_file")):raise HTTPException(409,"請先結束錄音並保存音檔")
    cap=capabilities()
    model=body.get("model","large-v3")
    diarize=body.get("diarize") is True
    if model not in cap["batch_models"]:raise HTTPException(400,"選擇的語音模型尚未下載")
    if diarize and not cap["diarization"]:raise HTTPException(400,"發言人模型尚未就緒")
    if wav:
        with wav.open("rb") as f:
            return recording(mid,UploadFile(f,filename=sid+".wav",headers=Headers({"content-type":"audio/wav"})),s.get("language","auto"),True,model,diarize,int(body.get("num_speakers",0)),body.get("rerun") is True)
    with tempfile.SpooledTemporaryFile(max_size=4*1024*1024) as f:
        with requests.get(LIVE+"/api/sessions/"+sid+"/audio",headers=headers(),stream=True,timeout=(5,90)) as r:
            if r.status_code!=200:raise HTTPException(404,"錄音不存在")
            n=0
            for chunk in r.iter_content(1024*1024):
                n+=len(chunk)
                if n>250*1024*1024:raise HTTPException(413,"錄音超過 250 MiB")
                f.write(chunk)
        f.seek(0)
        return recording(mid,UploadFile(f,filename=sid+".mp3",headers=Headers({"content-type":"audio/mpeg"})),s.get("language","auto"),True,model,diarize,int(body.get("num_speakers",0)),body.get("rerun") is True)
@app.get("/api/meetings/{mid}/transcripts/{vid}/report")
def report(mid:str,vid:str):
    get_meeting(mid)
    try:r=store.transcript(mid,vid)
    except Exception:raise HTTPException(404,"找不到逐字稿版本")
    p=r.get("payload",r)
    paid=p.get("asr_provider")=="openai"
    result={} if paid else extractive(p)
    return {"summary":result,"source":r.get("source"),"diarized":bool(p.get("diarized")),"paid":paid,"notes":p.get("notes") if paid else None}



@app.post("/api/meetings/{mid}/live/{sid}/ai-notes")
def ai_notes(mid:str,sid:str,body:dict):
    check(mid,sid)
    if live_mode(mid,sid)!="paid":raise HTTPException(400,"Cloud notes allowed only for paid recordings")
    if body.get("cloud_consent") is not True:
        raise HTTPException(400,"必須同意將這份會議逐字稿文字送往 OpenAI")
    s=local_call(LIVE,"/api/sessions/"+sid)
    if s.get("status") in {"recording","paused"}:
        raise HTTPException(409,"請先結束錄音")
    if not s.get("segments"):raise HTTPException(400,"沒有逐字稿可整理")
    if not capabilities().get("cloud_notes"):raise HTTPException(400,"原錄音專案的 OpenAI 金鑰尚未設定")
    result=s if isinstance(s.get("notes"),dict) and s["notes"] else local_call(LIVE,"/api/sessions/"+sid+"/notes","POST",json={})
    from paid_mode import save_live_usage
    save_live_usage(mid,sid,result.get("usage",{}))
    notes=result.get("notes")
    if not isinstance(notes,dict):raise HTTPException(502,"AI 未回傳會議重點")
    store.import_transcript(mid,"live",sid,with_corrections(mid,"live",sid,result))
    return {"notes":notes}
