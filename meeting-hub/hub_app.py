"""Meeting Hub: user-approved local upload and explicit transcript import."""
from __future__ import annotations
import os, hashlib, json, sqlite3, re, threading, secrets, time, uuid
from contextlib import closing
from pathlib import Path
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, StreamingResponse
import requests, logging, sys
from meeting_store import Store,StoreError
sys.path.insert(0,str(Path(__file__).resolve().parent.parent/"shared"))
import correction_memory as cm  # shared local correction memory (never sent to any API)

BASE=Path(__file__).parent
log=logging.getLogger("meeting-hub")
DATA=Path(os.getenv("MEETING_HUB_DATA",str(BASE/"data")))
DATA.mkdir(parents=True,exist_ok=True)
store=Store(DATA/"meetings.sqlite3")
JOBS=DATA/"jobs.sqlite3"
with closing(sqlite3.connect(JOBS)) as c, c:
    c.execute("CREATE TABLE IF NOT EXISTS jobs(mid TEXT, digest TEXT, jid TEXT, filename TEXT, state TEXT, PRIMARY KEY(mid,digest))")
lock=threading.Lock()
app=FastAPI(title="Meeting Hub")
AUDIO="http://127.0.0.1:8765"
LIVE="http://127.0.0.1:8771"
OWNER=os.environ.get("PREVIEW_OWNER_LOGIN","")
MAX=250*1024*1024
def headers():
    if not OWNER:raise HTTPException(503,"Local preview identity unavailable")
    return {"Tailscale-User-Login":OWNER}
def local_call(base,path,method="GET",**kwargs):
    try:
        r=requests.request(method,base+path,headers=headers(),timeout=(5,90),**kwargs)
        if r.status_code>=400:raise HTTPException(502,f"Local tool returned {r.status_code}")
        return r.json()
    except (requests.RequestException,ValueError):raise HTTPException(503,"Local tool unavailable; retry after checking its private page")
def get_meeting(mid):
    try:
        m=store.get(mid)
    except (KeyError,ValueError,LookupError):raise HTTPException(404,"Meeting unavailable")
    if not m:raise HTTPException(404,"Meeting unavailable")
    return m
def rows(mid):
    with closing(sqlite3.connect(JOBS)) as c, c:
        c.row_factory=sqlite3.Row
        return [dict(r) for r in c.execute("SELECT digest,jid,filename,state FROM jobs WHERE mid=? ORDER BY rowid DESC",(mid,))]
def check_link(mid,jid):
    get_meeting(mid)
    if not re.fullmatch(r"[a-f0-9]{12}",jid) or not any(r["jid"]==jid for r in rows(mid)):raise HTTPException(404,"Job not linked to this meeting")
@app.get("/",response_class=HTMLResponse)
def index():return (BASE/"index.html").read_text("utf-8-sig")
@app.get("/api/meetings")
def meetings():return store.list_meetings()
@app.get("/api/meetings/trash")
def trash_list():return store.trashed()

@app.post("/api/meetings/{mid}/trash")
def trash_meeting(mid:str,body:dict):
    if body.get("confirm") is not True:raise HTTPException(400,"請先確認刪除")
    with lock:
        get_meeting(mid)
        with closing(sqlite3.connect(JOBS)) as c:
            busy=c.execute("SELECT count(*) FROM paid_jobs WHERE mid=? AND state IN ('queued','running')",(mid,)).fetchone()[0]
            uncertain=c.execute("SELECT count(*) FROM jobs WHERE mid=? AND state IN ('submitting','needs_check')",(mid,)).fetchone()[0]
            sids={r[0] for r in c.execute("SELECT sid FROM live_links WHERE mid=?",(mid,))}
            jids={r[0] for r in c.execute("SELECT jid FROM jobs WHERE mid=? AND jid IS NOT NULL",(mid,))}
        if busy or uncertain:raise HTTPException(409,"會議仍有分析工作或待確認的提交")
        if sids:
            sessions=local_call(LIVE,"/api/sessions")
            if any(x.get("session_id") in sids and x.get("status") not in {"completed","interrupted","error"} for x in sessions):
                raise HTTPException(409,"錄音尚未結束")
        if jids:
            jobs=local_call(AUDIO,"/api/jobs")
            if any(x.get("id") in jids and x.get("status") in {"queued","running"} for x in jobs):
                raise HTTPException(409,"進階分析尚未完成")
        store.trash(mid)
    return {"trashed":True}

@app.post("/api/meetings/{mid}/restore")
def restore_meeting(mid:str):
    try:store.restore(mid)
    except (StoreError,ValueError):raise HTTPException(404,"找不到垃圾桶紀錄")
    return {"restored":True}

_purge_challenges={}
def in_trash(mid):
    if not any(x["id"]==mid for x in store.trashed()):
        raise HTTPException(404,"找不到垃圾桶紀錄")

@app.post("/api/meetings/{mid}/purge/start")
def purge_start(mid:str):
    with lock:
        in_trash(mid)
        now=time.monotonic()
        for token,value in list(_purge_challenges.items()):
            if value[2]<now or value[0]==mid:_purge_challenges.pop(token,None)
        token=secrets.token_urlsafe(32)
        _purge_challenges[token]=(mid,1,now+300)
        return {"token":token,"step":1}

def purge_owned_files_and_records(mid):
    in_trash(mid)
    with closing(sqlite3.connect(JOBS)) as c,c:
        if c.execute("SELECT count(*) FROM paid_jobs WHERE mid=? AND state IN ('queued','running')",(mid,)).fetchone()[0]:
            raise HTTPException(409,"會議分析尚未完成")
        sids=[r[0] for r in c.execute("SELECT sid FROM live_links WHERE mid=?",(mid,))]
        uploads=[r[0] for r in c.execute("SELECT file FROM paid_upload_paths WHERE mid=?",(mid,))]
        paths=[]
        for sid in sids:
            try: valid=str(uuid.UUID(sid))==sid
            except (ValueError,TypeError):valid=False
            if not valid:raise HTTPException(409,"錄音識別碼無效，未執行永久刪除")
            root=(DATA/"live-recordings").resolve()
            candidate=root/(sid+".wav")
            if candidate.resolve().parent!=root:raise HTTPException(409,"錄音位置無效")
            paths.append(candidate)
        for filename in uploads:
            if not re.fullmatch(r"[a-f0-9]{32}\.(wav|mp3|m4a|mp4|webm|ogg|flac|mov|aac|mkv)",filename):
                raise HTTPException(409,"檔案位置無效")
            root=(DATA/"paid-audio").resolve();candidate=root/filename
            if candidate.resolve().parent!=root:raise HTTPException(409,"檔案位置無效")
            paths.append(candidate)
        # Only exact Hub-owned paths; never remove standalone app recordings or downloads.
        for file in paths:
            if file.exists() and not file.is_file():raise HTTPException(409,"無法辨識錄音檔")
        for file in paths:
            try:file.unlink(missing_ok=True)
            except OSError:raise HTTPException(409,"錄音檔正在使用，請關閉後重試")
        store.purge(mid)
        for table in ("jobs","live_links","paid_jobs","paid_live_usage","paid_upload_paths","generated_minutes_cache"):
            c.execute("DELETE FROM "+table+" WHERE mid=?",(mid,))

@app.post("/api/meetings/{mid}/purge/confirm")
def purge_confirm(mid:str,body:dict):
    with lock:
        in_trash(mid)
        token=body.get("token","")
        if not isinstance(token,str):raise HTTPException(400,"確認無效")
        item=_purge_challenges.get(token)
        if not item or item[0]!=mid or item[2]<time.monotonic() or item[1]!=body.get("step"):
            raise HTTPException(409,"確認已失效，請重新開始")
        _purge_challenges.pop(token,None)
        if item[1]<3:
            next_token=secrets.token_urlsafe(32);step=item[1]+1
            _purge_challenges[next_token]=(mid,step,item[2])
            return {"token":next_token,"step":step}
        purge_owned_files_and_records(mid)
        return {"purged":True}

@app.post("/api/meetings")
def create(body:dict):
    try:return store.create(body.get("title",""),body.get("date",""))
    except (ValueError,TypeError) as e:raise HTTPException(400,str(e))
@app.get("/api/meetings/{mid}")
def meeting(mid:str):
    m=get_meeting(mid);m["transcripts"]=store.transcript_versions(mid);m["minutes_history"]=store.minutes_history(mid);m["quick_note"]=store.quick_note(mid)
    if m.get("minutes"):
        from minutes_format import legacy_report_preview
        m["minutes"]["preview_text"]=legacy_report_preview(m["minutes"]["text"])
    return {"meeting":m,"jobs":rows(mid)}
@app.post("/api/meetings/{mid}/recording")
def recording(mid:str,file:UploadFile=File(...),language:str=Form("zh"),consent:bool=Form(False),model:str=Form("large-v3"),diarize:bool=Form(False),num_speakers:int=Form(0),rerun:bool=Form(False)):
    get_meeting(mid)
    if not consent:raise HTTPException(400,"Confirm permission to process the recording first")
    if language not in {"zh","en","auto"}:raise HTTPException(400,"Unsupported language")
    name=Path(file.filename or "audio.wav").name
    if Path(name).suffix.lower() not in {".wav",".mp3",".m4a",".mp4",".webm",".ogg",".flac",".mov",".aac",".mkv"}:raise HTTPException(400,"Unsupported recording format")
    h=hashlib.sha256();total=0
    while chunk:=file.file.read(1024*1024):
        total+=len(chunk)
        if total>MAX:raise HTTPException(413,"250 MiB limit")
        h.update(chunk)
    if not total:raise HTTPException(400,"Empty file")
    if model not in {"large-v3","large-v3-turbo","medium","small"}:raise HTTPException(400,"Unsupported model")
    if diarize:
        cap=local_call(AUDIO,"/api/info")
        if not cap.get("cached",{}).get("diarization") or not cap.get("hf_token"):raise HTTPException(400,"Speaker model unavailable")
    if not 0<=num_speakers<=20:raise HTTPException(400,"Invalid speaker count")
    digest=h.hexdigest() if model=="large-v3" and not diarize and num_speakers==0 else hashlib.sha256((h.hexdigest()+f"|{model}|{diarize}|{num_speakers}").encode()).hexdigest()
    if rerun:digest=hashlib.sha256((digest+"|rerun|"+uuid.uuid4().hex).encode()).hexdigest()
    with lock:
        old=next((r for r in rows(mid) if r["digest"]==digest),None)
        if old:return old
        # Respect live sessions if the live service is running. No silent recording.
        try:
            live=local_call(LIVE,"/api/sessions")
        except HTTPException:live=[]
        if any(x.get("status") in {"recording","paused"} for x in live if isinstance(x,dict)):
            raise HTTPException(409,"Live transcription active; wait before starting batch processing")
        # Reserve before upload, so an uncertain submission is not retried as duplicate.
        with closing(sqlite3.connect(JOBS)) as c, c:c.execute("INSERT INTO jobs VALUES(?,?,?,?,?)",(mid,digest,None,name,"submitting"))
        file.file.seek(0)
        try:
            job=local_call(AUDIO,"/api/jobs","POST",files={"file":(name,file.file,file.content_type or "application/octet-stream")},data={"model":model,"language":("" if language=="auto" else language),"traditional":"true","diarize":str(diarize).lower(),"num_speakers":str(num_speakers)})
            jid=job["id"]
            if not re.fullmatch(r"[a-f0-9]{12}",jid):raise ValueError("Invalid job ID")
        except (HTTPException,KeyError,ValueError):
            with closing(sqlite3.connect(JOBS)) as c, c:c.execute("UPDATE jobs SET state='needs_check' WHERE mid=? AND digest=?",(mid,digest))
            raise HTTPException(503,"Submission uncertain; check original audio tool before retrying; duplicate upload blocked")
        with closing(sqlite3.connect(JOBS)) as c, c:c.execute("UPDATE jobs SET jid=?,state='submitted' WHERE mid=? AND digest=?",(jid,mid,digest))
        return {"jid":jid,"digest":digest,"filename":name,"state":"submitted"}
@app.get("/api/meetings/{mid}/jobs/{jid}")
def status(mid:str,jid:str):
    check_link(mid,jid)
    result=local_call(AUDIO,"/api/jobs/"+jid)
    return {k:result.get(k) for k in ("id","status","progress","stage","error")}
@app.post("/api/meetings/{mid}/jobs/{jid}/import")
def import_result(mid:str,jid:str):
    check_link(mid,jid)
    job=local_call(AUDIO,"/api/jobs/"+jid)
    if job.get("status")!="done":raise HTTPException(409,"The batch job has not completed")
    payload=local_call(AUDIO,"/api/jobs/"+jid+"/result?version=original")
    if not isinstance(payload.get("segments"),list):raise HTTPException(502,"Invalid result schema")
    try:return store.import_transcript(mid,"batch",jid,payload)
    except StoreError as e:raise HTTPException(400,str(e))
@app.post("/api/meetings/{mid}/import-json")
def import_json(mid:str,body:dict):
    get_meeting(mid)
    payload=body.get("payload")
    if not isinstance(payload,dict) or not isinstance(payload.get("segments"),list):raise HTTPException(400,"JSON requires segments")
    if len(json.dumps(payload,ensure_ascii=False))>15_000_000:raise HTTPException(413,"JSON too large")
    source_id=str(payload.get("session_id") or body.get("source_id") or "manual")[:200]
    try:return store.import_transcript(mid,"live" if payload.get("session_id") else "manual",source_id,payload)
    except StoreError as e:raise HTTPException(400,str(e))
@app.get("/api/meetings/{mid}/transcripts/{vid}")
def transcript(mid:str,vid:str):
    get_meeting(mid)
    try:return store.transcript(mid,vid)
    except StoreError as e:raise HTTPException(404,str(e))
def review_source(mid,vid):
    get_meeting(mid)
    try:
        r=store.transcript(mid,vid)
        seen=set()
        while r["source"]=="manual" and r["source_id"].startswith("review:"):
            parent=r["source_id"][7:]
            if parent in seen:raise ValueError("circular source")
            seen.add(parent);r=store.transcript(mid,parent)
        return r
    except (StoreError,ValueError):raise HTTPException(404,"找不到來源逐字稿")

@app.post("/api/meetings/{mid}/transcripts/{vid}/review")
def save_review(mid:str,vid:str,body:dict):
    get_meeting(mid)
    try:r=store.transcript(mid,vid)
    except (StoreError,ValueError):raise HTTPException(404,"找不到逐字稿")
    root=review_source(mid,vid)  # machine version this review descends from
    payload=r["payload"];segments=payload["segments"];edits=body.get("segments");names=body.get("speakers")
    if not isinstance(edits,list) or len(edits)!=len(segments) or not isinstance(names,dict) or len(names)>1000:
        raise HTTPException(400,"校訂格式無效")
    if any(not isinstance(k,str) or not isinstance(v,str) or not k or len(k)>200 or not v.strip() or len(v)>200 for k,v in names.items()):
        raise HTTPException(400,"發言人名稱無效")
    for seg,e in zip(segments,edits):
        if not isinstance(e,dict) or not isinstance(e.get("text"),str) or not e["text"].strip() or not isinstance(e.get("speaker"),str) or e["speaker"] not in names:
            raise HTTPException(400,"文字或發言人無效")
        if seg.get("text")!=e["text"]:
            # Translation and summary may no longer be correct after editing.
            seg.pop("translation",None);seg.pop("translation_language",None)
            cm.prune_auto_corrections(seg,e["text"])
        seg["text"]=e["text"];seg["speaker"]=e["speaker"];seg.pop("speaker_id",None)
    payload["speakers"]=names
    # Original AI summary stays with the original source version.
    payload.pop("notes",None);payload.pop("usage",None)
    try:saved=store.import_transcript(mid,"manual","review:"+vid,payload)
    except StoreError as e:raise HTTPException(400,str(e))
    # Learn only after the human revision was stored; text only (never speaker names).
    saved["corrections"]=learn_review(mid,root,[e["text"] for e in edits])
    return saved

def correction_doc(mid):return "hub:"+mid
def with_corrections(mid,source,source_id,payload):
    """Apply shared correction memory once per recognized source; a re-import replays the
    corrections the first import received, so nothing is applied twice or retroactively."""
    try:
        prior=[v for v in store.transcript_versions(mid) if v["source"]==source and v["source_id"]==source_id]
        if prior:return cm.replay_payload(payload,store.transcript(mid,prior[-1]["version_id"])["payload"])
        return cm.memory().apply_payload(payload,source_app="hub",doc_key=correction_doc(mid),seg_prefix=f"{source}:{source_id}:")
    except (cm.CorrectionMemoryError,StoreError,ValueError,TypeError,KeyError) as e:
        log.warning("Correction memory skipped: %s",e)
        return payload
def learn_review(mid,root,texts):
    segs=root["payload"].get("segments") or []
    if len(segs)!=len(texts):return None
    prefix=f'{root["source"]}:{root["source_id"]}:'
    try:
        scope=cm.detect_scope(root["payload"].get("language"),[s.get("text","") for s in segs if isinstance(s,dict)])
        return cm.memory().learn("hub",("audio:"+root["source_id"] if root["source"]=="batch" and root["payload"].get("asr_provider")!="openai" else correction_doc(mid)),scope,[(prefix+str(i),seg,t) for i,(seg,t) in enumerate(zip(segs,texts))])
    except (cm.CorrectionMemoryError,ValueError,TypeError) as e:
        log.warning("Correction memory not updated: %s",e)
        return {"error":"訂正資料庫暫時無法使用；校訂已儲存"}

@app.get("/api/corrections")
def corrections_list():
    try:return {"rules":cm.memory().list_rules()}
    except cm.CorrectionMemoryError as e:raise HTTPException(503,str(e))
@app.patch("/api/corrections/{rid}")
def corrections_toggle(rid:int,body:dict):
    if not isinstance(body.get("enabled"),bool):raise HTTPException(400,"格式無效")
    try:return cm.memory().set_enabled(rid,body["enabled"])
    except KeyError:raise HTTPException(404,"找不到訂正規則")
    except cm.CorrectionMemoryError as e:raise HTTPException(503,str(e))
@app.delete("/api/corrections/{rid}")
def corrections_delete(rid:int):
    try:cm.memory().delete_rule(rid)
    except KeyError:raise HTTPException(404,"找不到訂正規則")
    except cm.CorrectionMemoryError as e:raise HTTPException(503,str(e))
    return {"deleted":True}

def stream_source(url,request):
    h=headers()
    if request.headers.get("range"):h["Range"]=request.headers["range"]
    try:r=requests.get(url,headers=h,stream=True,timeout=(5,90))
    except requests.RequestException:raise HTTPException(503,"錄音服務暫時無法連線")
    if r.status_code not in (200,206,416):
        r.close();raise HTTPException(404,"找不到對應錄音")
    response_headers={k:v for k,v in r.headers.items() if k.lower() in {"content-type","content-length","content-range","accept-ranges"}}
    def chunks():
        try:yield from r.iter_content(1024*256)
        finally:r.close()
    return StreamingResponse(chunks(),status_code=r.status_code,headers=response_headers)

@app.get("/api/meetings/{mid}/transcripts/{vid}/audio")
def transcript_audio(mid:str,vid:str,request:Request):
    r=review_source(mid,vid);sid=r["source_id"]
    from workflow import saved_wave,links
    if r["source"]=="live" and sid in links(mid):
        wav=saved_wave(mid,sid)
        if wav:return FileResponse(wav,media_type="audio/wav")
        return stream_source(LIVE+"/api/sessions/"+sid+"/audio",request)
    if r["source"]=="batch":
        if re.fullmatch(r"[a-f0-9]{12}",sid) and any(x["jid"]==sid for x in rows(mid)):
            return stream_source(AUDIO+"/api/jobs/"+sid+"/audio",request)
        with closing(sqlite3.connect(JOBS)) as c:
            mapping=c.execute("SELECT filename,source_file FROM paid_jobs WHERE mid=? AND jid=?",(mid,sid)).fetchone()
        if mapping:
            filename,source=mapping
            # A paid job from a live WAV has its original session ID as the file name.
            possible=Path(filename).stem
            if filename==possible+".wav" and possible in links(mid):
                wav=saved_wave(mid,possible)
                if wav:return FileResponse(wav,media_type="audio/wav")
            if source and re.fullmatch(r"[a-f0-9]{32}\.(wav|mp3|m4a|mp4|webm|ogg|flac|mov|aac|mkv)",source):
                root=(DATA/"paid-audio").resolve();path=root/source
                if path.resolve().parent==root and path.is_file():return FileResponse(path)
    raise HTTPException(404,"此版本沒有可播放的對應錄音")

@app.post("/api/meetings/{mid}/transcripts/{vid}/generate-minutes")
def generate_minutes(mid:str,vid:str,body:dict):
    get_meeting(mid)
    try:r=store.transcript(mid,vid)
    except StoreError:raise HTTPException(404,"找不到逐字稿")
    mode=body.get("mode","local")
    if mode not in {"local","paid"}:raise HTTPException(400,"運算模式無效")
    p=r["payload"]
    if mode=="paid":
        if body.get("cloud_consent") is not True:raise HTTPException(400,"請先同意付費 API 處理")
        from paid_mode import generated_minutes
        return {"text":generated_minutes(mid,vid,r)}
    from local_ai import generate
    return {"text":generate(p)}

@app.post("/api/meetings/{mid}/quick-note")
def save_quick_note(mid:str,body:dict):
    get_meeting(mid)
    try:return store.save_quick_note(mid,body.get("text",""),body.get("expected_revision",0))
    except (StoreError,ValueError,RuntimeError,TypeError) as e:raise HTTPException(409,str(e))

@app.post("/api/meetings/{mid}/minutes")
def minutes(mid:str,body:dict):
    get_meeting(mid)
    try:return store.save_minutes(mid,body.get("text",""),body.get("expected_revision",0))
    except (StoreError,ValueError,RuntimeError,TypeError) as e:raise HTTPException(409,str(e))
@app.post("/api/meetings/{mid}/minutes/approve")
def save_approved(mid:str,body:dict):
    get_meeting(mid)
    try:return store.save_approved_minutes(mid,body.get("text",""),body.get("expected_revision",0))
    except (StoreError,ValueError,RuntimeError,TypeError) as e:raise HTTPException(409,str(e))

@app.post("/api/meetings/{mid}/approve")
def approve(mid:str,body:dict):
    get_meeting(mid)
    try:return store.approve_minutes(mid,body.get("expected_revision",0))
    except (StoreError,ValueError,RuntimeError,TypeError) as e:raise HTTPException(409,str(e))

import workflow  # unified interface routes
import paid_mode  # explicit paid mode and usage ledger

