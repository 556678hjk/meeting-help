"""會議錄音逐字稿：本機網頁伺服器。啟動後開 http://127.0.0.1:8765"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

import requests
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

import package
import polisher
import transcriber

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE.parent / "shared"))
import correction_memory as cm  # noqa: E402  與 Meeting Hub 共用的「訂正資料庫」（只存在本機，不會傳到 API）
DATA = BASE / "data" / "jobs"
CONFIG = BASE / "config.json"
DATA.mkdir(parents=True, exist_ok=True)

MODELS = {"large-v3", "large-v3-turbo", "medium", "small"}
DEFAULT_RECORD_DIR = Path.home() / "Documents" / "會議錄音"

jobs: dict[str, dict] = {}
work_q: "queue.Queue[str]" = queue.Queue()


@asynccontextmanager
async def lifespan(_app):
    # 只在伺服器真正啟動時才開始處理工作；單純 import 這個檔案不會動到任何資料
    migrate_settings()
    load_jobs()
    threading.Thread(target=worker, daemon=True).start()
    yield


app = FastAPI(title="會議錄音逐字稿", lifespan=lifespan)


@app.middleware("http")
async def no_stale_page(request, call_next):
    """網頁檔（html/js/css）每次都向伺服器確認有沒有新版，更新程式後不會還看到舊畫面。"""
    response = await call_next(request)
    if not request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


# ---------------------------------------------------------------- 設定 / 工作資料
def write_json(path: Path, obj) -> None:
    """先寫到暫存檔再取代：寫入失敗時，原本的檔案不會被清空。"""
    data = json.dumps(obj, ensure_ascii=False, indent=1).encode("utf-8")
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


ENV_FILE = BASE / ".env"


TOKEN_KEYS = ("HF_TOKEN", "HUGGINGFACE_TOKEN", "HUGGING_FACE_HUB_TOKEN")
DEFAULT_OPENAI_MODEL = "gpt-5.4-mini"
TRUE_WORDS = ("1", "true", "yes", "on")


def read_env() -> dict:
    """讀 .env：KEY=值 的格式；只放一行 hf_xxx 也當作 HF_TOKEN。"""
    env: dict[str, str] = {}
    if not ENV_FILE.exists():
        return env
    for line in ENV_FILE.read_text("utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            key, _, val = line.partition("=")
            key, val = key.strip().upper(), val.strip().strip("'\"")
            env["HF_TOKEN" if key in TOKEN_KEYS else key] = val
        elif line.strip("'\"").startswith("hf_"):
            env.setdefault("HF_TOKEN", line.strip("'\""))
    return env


ENV_HEADER = ("# 會議錄音逐字稿的金鑰設定（等同帳號密碼，不要分享、不要上傳到 GitHub）\n"
              "# HF_TOKEN：Hugging Face 權杖，分辨發言人用  https://huggingface.co/settings/tokens\n"
              "# OPENAI_API_KEY：OpenAI API 金鑰，AI 潤稿用  https://platform.openai.com/api-keys\n")


def write_env(updates: dict[str, str | None]) -> None:
    """更新 .env 裡的設定：保留其他行和註解；值是空的就刪掉那一行；統一成 KEY=值 的格式。"""
    lines = ENV_FILE.read_text("utf-8-sig").splitlines() if ENV_FILE.exists() else []
    if not any(l.strip().startswith("#") for l in lines):
        lines = ENV_HEADER.splitlines() + [""] + lines
    out, done = [], set()
    for line in lines:
        raw = line.strip()
        key = None
        if raw and not raw.startswith("#"):
            if "=" in raw:
                key = raw.partition("=")[0].strip().upper()
                key = "HF_TOKEN" if key in TOKEN_KEYS else key
            elif raw.strip("'\"").startswith("hf_"):  # 舊格式：只有一行權杖
                key = "HF_TOKEN"
                line = f"HF_TOKEN={raw.strip(chr(39) + chr(34))}"
        if key in updates:
            if key in done:
                continue  # 重複的設定只留一行
            done.add(key)
            if updates[key]:
                out.append(f"{key}={updates[key]}")
            continue
        out.append(line)
    out += [f"{k}={v}" for k, v in updates.items() if k not in done and v]
    tmp = ENV_FILE.with_suffix(".tmp")
    tmp.write_text("\n".join(out).rstrip("\n") + "\n", "utf-8")
    os.replace(tmp, ENV_FILE)


def read_config_file() -> dict:
    return json.loads(CONFIG.read_text("utf-8")) if CONFIG.exists() else {}


def migrate_settings() -> None:
    """金鑰統一存在 .env：把舊版存在 config.json 的權杖搬過去，並把 .env 整理成 KEY=值 的格式。"""
    cfg = read_config_file()
    moved = {"HF_TOKEN": cfg.pop("hf_token", None), "OPENAI_API_KEY": cfg.pop("openai_key", None),
             "OPENAI_MODEL": cfg.pop("openai_model", None)}
    moved = {k: v for k, v in moved.items() if v}
    env = read_env()
    old_format = ENV_FILE.exists() and any(
        l.strip() and not l.strip().startswith("#") and "=" not in l
        for l in ENV_FILE.read_text("utf-8-sig").splitlines())
    if moved or old_format:
        write_env({**{k: env[k] for k in ("HF_TOKEN",) if env.get(k)}, **moved})
    if CONFIG.exists():
        save_config(cfg)


def load_config() -> dict:
    """金鑰在 .env；「強制離線」的網頁設定在 config.json（沒設定時看 .env 的 OFFLINE）。"""
    cfg, env = read_config_file(), read_env()
    hf = env.get("HF_TOKEN") or ""
    cfg["hf_token"] = hf if hf.startswith("hf_") else None
    if "offline" not in cfg:
        cfg["offline"] = env.get("OFFLINE", "").lower() in TRUE_WORDS
    cfg["openai_key"] = env.get("OPENAI_API_KEY") or None
    cfg["openai_model"] = env.get("OPENAI_MODEL") or DEFAULT_OPENAI_MODEL
    cfg["openai_base_url"] = env.get("OPENAI_BASE_URL") or polisher.DEFAULT_BASE_URL
    cfg["record_dir"] = cfg.get("record_dir") or str(DEFAULT_RECORD_DIR)
    return cfg


def save_config(cfg: dict) -> None:
    write_json(CONFIG, cfg)


def job_dir(jid: str) -> Path:
    if not jid.isalnum():
        raise HTTPException(400, "錯誤的工作編號")
    return DATA / jid


def save_meta(job: dict) -> None:
    write_json(job_dir(job["id"]) / "meta.json", job)


def get_job(jid: str) -> dict:
    job = jobs.get(jid)
    if not job:
        raise HTTPException(404, "找不到這個工作")
    return job


def load_jobs() -> None:
    for d in DATA.iterdir():
        meta = d / "meta.json"
        if not meta.exists():
            continue
        job = json.loads(meta.read_text("utf-8"))
        jobs[job["id"]] = job
        old_backup = d / "result.original.json"
        if old_backup.exists():
            os.replace(d / "result.json", d / RESULT_FILES["polished"])
            os.replace(old_backup, d / "result.json")
            job.get("polish", {}).pop("restorable", None)
            save_meta(job)
        if job["status"] in ("queued", "running"):  # 伺服器上次被關掉：重新排隊
            job.update(status="queued", progress=0, stage="等待處理")
            save_meta(job)
        if (job.get("polish") or {}).get("status") == "running":
            job["polish"] = {"status": "error", "error": "伺服器重新啟動，潤稿中斷，請再試一次"}
            save_meta(job)
        if (job.get("summary") or {}).get("status") == "running":
            job["summary"] = {"status": "error", "error": "伺服器重新啟動，重點整理中斷，請再試一次"}
            save_meta(job)
    for job in sorted(jobs.values(), key=lambda j: j["created"]):
        if job["status"] == "queued":
            work_q.put(job["id"])


# ---------------------------------------------------------------- 背景處理
def worker() -> None:
    while True:
        jid = work_q.get()
        job = jobs.get(jid)
        if not job or job["status"] != "queued":
            continue
        job.update(status="running", stage="準備中", progress=0, started=time.time())
        save_meta(job)

        def progress(stage: str, p: float) -> None:
            job["stage"], job["progress"] = stage, round(p, 3)

        try:
            opts = job["options"]
            result = transcriber.run(
                job_dir(jid) / job["audio"], job_dir(jid),
                model=opts["model"], language=opts["language"] or None,
                num_speakers=opts["num_speakers"] or None,
                hf_token=load_config().get("hf_token") if opts["diarize"] else None,
                traditional=opts["traditional"], strict_offline=load_config()["offline"],
                progress=progress,
            )
            result["filename"] = job["filename"]
            result = apply_corrections(jid, result)
            write_json(job_dir(jid) / "result.json", result)
            job.update(status="done", stage="完成", progress=1, finished=time.time(),
                       duration=result["duration"])
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            job.update(status="error", stage="失敗", error=str(e))
        save_meta(job)


# ---------------------------------------------------------------- API
@app.get("/api/info")
def info():
    cfg = load_config()
    models = transcriber.model_inventory()
    return {**transcriber.device_info(), "hf_token": bool(cfg.get("hf_token")),
            "offline": cfg["offline"], "cached": transcriber.cached_models(models),
            "openai_key": bool(cfg.get("openai_key")), "openai_model": cfg["openai_model"],
            "models": transcriber.model_groups(models), "cache_dirs": {k: str(v) for k, v in transcriber.cache_dirs().items()},
            "record_dir": cfg["record_dir"]}


@app.get("/api/download-plan")
def download_plan(model: str, diarize: bool = False):
    """開始處理前：還要下載哪些模型、預估容量。"""
    if model not in MODELS:
        raise HTTPException(400, "不支援的模型")
    return transcriber.download_plan(model, diarize and bool(load_config().get("hf_token")))


@app.post("/api/open-folder")
def open_folder(body: dict):
    """在檔案總管打開模型資料夾或錄音資料夾（只接受這些位置）。"""
    path = str(body.get("path", ""))
    allowed = {m["path"] for m in transcriber.model_groups(transcriber.model_inventory())}
    allowed |= {str(v) for v in transcriber.cache_dirs().values()}
    allowed.add(load_config()["record_dir"])
    if path == load_config()["record_dir"]:
        Path(path).mkdir(parents=True, exist_ok=True)
    if path not in allowed or not Path(path).is_dir():
        raise HTTPException(400, "找不到這個資料夾")
    if os.name != "nt":
        raise HTTPException(400, "只支援 Windows")
    os.startfile(path)  # noqa: S606
    return {"ok": True}


@app.post("/api/settings")
def settings(body: dict):
    env_keys = {"hf_token": "HF_TOKEN", "openai_key": "OPENAI_API_KEY", "openai_model": "OPENAI_MODEL"}
    updates = {env_keys[k]: str(body[k]).strip() for k in env_keys if k in body}
    if updates.get("HF_TOKEN") and not updates["HF_TOKEN"].startswith("hf_"):
        raise HTTPException(400, "Hugging Face 權杖應該是 hf_ 開頭")
    if updates.get("OPENAI_API_KEY") and (not updates["OPENAI_API_KEY"].startswith("sk-")
                                          or len(updates["OPENAI_API_KEY"]) < 40):
        raise HTTPException(400, OPENAI_KEY_HINT)
    if updates:
        write_env(updates)  # 金鑰存在 .env
    if "offline" in body:
        cfg = read_config_file()
        cfg["offline"] = bool(body["offline"])
        save_config(cfg)
    if "record_dir" in body:
        d = Path(str(body["record_dir"]).strip()).expanduser()
        if not d.is_absolute():
            raise HTTPException(400, "請輸入完整的資料夾路徑，例如 D:\\會議錄音")
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise HTTPException(400, f"無法建立這個資料夾：{e}") from e
        cfg = read_config_file()
        cfg["record_dir"] = str(d)
        save_config(cfg)
    return {"ok": True}


@app.post("/api/pick-folder")
def pick_folder():
    """跳出 Windows 的「選擇資料夾」視窗，回傳選到的路徑（取消時是空字串）。"""
    start = load_config()["record_dir"]
    script = ("import sys, tkinter as tk; from tkinter import filedialog; r = tk.Tk(); r.withdraw(); "
              "r.attributes('-topmost', True); "
              "p = filedialog.askdirectory(parent=r, initialdir=sys.argv[1], title='選擇錄音存放的資料夾'); "
              "sys.stdout.buffer.write((p or '').encode('utf-8'))")
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").exists():
        exe = exe.with_name("python.exe")  # pythonw 沒有 stdout，拿不到結果
    try:
        r = subprocess.run([str(exe), "-c", script, start], capture_output=True, check=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.CalledProcessError) as e:
        raise HTTPException(500, f"無法打開選擇資料夾的視窗，請直接輸入路徑（{e}）") from e
    p = r.stdout.decode("utf-8").strip()
    return {"path": str(Path(p)) if p else ""}


@app.post("/api/recordings")
def save_recording(file: UploadFile = File(...)):
    """把網頁錄好的音存到「錄音存放位置」，檔名重複時自動加 (2)、(3)…"""
    d = Path(load_config()["record_dir"])
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise HTTPException(400, f"無法建立錄音資料夾 {d}：{e}") from e
    name = Path(file.filename or "錄音.webm").name
    name = "".join("_" if c in '<>:"/\\|?*' or ord(c) < 32 else c for c in name).strip(" .") or "錄音.webm"
    target, n = d / name, 2
    while target.exists():
        target = d / f"{Path(name).stem} ({n}){Path(name).suffix}"
        n += 1
    with open(target, "wb") as f:
        shutil.copyfileobj(file.file, f, length=1 << 20)
    return {"path": str(target)}


PROMPTS = {"polish": (polisher.POLISH_DEFAULT, polisher.POLISH_FORMAT),
           "summary": (polisher.SUMMARY_DEFAULT, polisher.SUMMARY_FORMAT)}


@app.get("/api/prompts")
def get_prompts():
    """AI 潤稿、重點整理的 prompt：預設內容、自訂內容（沒有自訂是 null）、固定的輸出格式。"""
    cfg = read_config_file()
    return {k: {"default": d, "custom": cfg.get(f"{k}_prompt") or None, "format": f}
            for k, (d, f) in PROMPTS.items()}


@app.post("/api/prompts")
def save_prompt(body: dict):
    """存自訂 prompt（存在 config.json）；text 是空的就改回使用預設。"""
    kind = body.get("kind")
    if kind not in PROMPTS:
        raise HTTPException(400, "錯誤的種類")
    text = str(body.get("text") or "").strip()
    if len(text) > 20000:
        raise HTTPException(400, "prompt 太長了")
    cfg = read_config_file()
    if text and text != PROMPTS[kind][0].strip():
        cfg[f"{kind}_prompt"] = text
    else:
        cfg.pop(f"{kind}_prompt", None)
    save_config(cfg)
    return {"ok": True}


def check_hf(token: str) -> dict:
    """權杖有效嗎？pyannote 模型的使用條款同意了嗎？"""
    h = {"Authorization": f"Bearer {token}"}
    r = requests.get("https://huggingface.co/api/whoami-v2", headers=h, timeout=10)
    if r.status_code == 401:
        return {"ok": False, "reason": "invalid"}
    r.raise_for_status()
    need = []
    for repo in transcriber.DIARIZATION_REPOS:
        f = requests.head(f"https://huggingface.co/{repo}/resolve/main/config.yaml", headers=h,
                          timeout=10, allow_redirects=False)
        if f.status_code in (401, 403):
            need.append(repo)
    if need:
        return {"ok": False, "reason": "terms", "repos": need}
    return {"ok": True, "user": r.json().get("name")}


OPENAI_KEY_HINT = ("這不是 OpenAI API 金鑰。金鑰是 sk- 開頭、很長的一串字（例如 sk-proj-…）；"
                   "key_ 開頭的是金鑰的編號（Key ID），不能使用。金鑰只在建立時顯示一次，"
                   "看不到的話請到 API keys 頁面重新建立一個。")


def check_openai(key: str, base_url: str) -> dict:
    if not key.startswith("sk-") and base_url == polisher.DEFAULT_BASE_URL:
        return {"ok": False, "reason": "format", "message": OPENAI_KEY_HINT}
    try:
        polisher.list_models(key, base_url)
    except polisher.PolishError:
        return {"ok": False, "reason": "invalid"}
    return {"ok": True}


@app.get("/api/check-keys")
def check_keys():
    """檢查 .env 裡的權杖和金鑰還能不能用（強制離線時不檢查）。"""
    cfg = load_config()
    out: dict = {"hf": None, "openai": None}
    if cfg["offline"]:
        return out
    for name, key, fn in (("hf", cfg.get("hf_token"), lambda: check_hf(cfg["hf_token"])),
                          ("openai", cfg.get("openai_key"),
                           lambda: check_openai(cfg["openai_key"], cfg["openai_base_url"]))):
        if not key:
            continue
        try:
            out[name] = fn()
        except Exception:  # noqa: BLE001 — 沒有網路：不代表權杖失效
            out[name] = {"ok": None, "reason": "network"}
    return out


@app.get("/api/jobs")
def list_jobs():
    return sorted(jobs.values(), key=lambda j: j["created"], reverse=True)


@app.post("/api/jobs")
def create_job(
    file: UploadFile = File(...),
    model: str = Form("large-v3"),
    language: str = Form("zh"),
    num_speakers: int = Form(0),
    traditional: bool = Form(True),
    diarize: bool = Form(True),
    file_mtime: float = Form(0),  # 瀏覽器提供的檔案修改時間（毫秒），用來推算會議時間
):
    if model not in MODELS:
        raise HTTPException(400, "不支援的模型")
    jid = uuid.uuid4().hex[:12]
    d = job_dir(jid)
    d.mkdir(parents=True)
    ext = Path(file.filename or "audio").suffix.lower()[:10] or ".bin"
    with open(d / f"audio{ext}", "wb") as f:
        shutil.copyfileobj(file.file, f, length=1 << 20)
    job = {
        "id": jid, "filename": file.filename or f"audio{ext}", "audio": f"audio{ext}",
        "created": time.time(), "status": "queued", "stage": "等待處理", "progress": 0,
        "file_mtime": file_mtime / 1000 if file_mtime > 0 else None,
        "options": {"model": model, "language": language, "num_speakers": max(0, min(num_speakers, 20)),
                    "traditional": traditional, "diarize": diarize},
    }
    jobs[jid] = job
    save_meta(job)
    work_q.put(jid)
    return job


@app.get("/api/jobs/{jid}")
def job_status(jid: str):
    return get_job(jid)


RESULT_FILES = {"original": "result.json", "polished": "result.polished.json"}  # 原始逐字稿 / AI 潤稿版
# 機器辨識結果（含自動訂正）的固定副本：學習人工訂正時用來比較，不會被編輯覆蓋
MACHINE_FILE = "result.machine.json"


def apply_corrections(jid: str, result: dict) -> dict:
    """新辨識完成的逐字稿：套用訂正資料庫裡已確認的訂正（原文保留在每段的 asr_text）。"""
    try:
        result = cm.memory().apply_payload(result, source_app="audio", doc_key="audio:" + jid,
                                           language=result.get("language"))
    except (cm.CorrectionMemoryError, ValueError, TypeError) as e:
        print(f"訂正資料庫暫時無法使用，這次沒有自動訂正：{e}")
    write_json(job_dir(jid) / MACHINE_FILE, result)
    return result


def snapshot_machine(jid: str) -> None:
    """舊的工作沒有機器辨識副本：第一次儲存前，先把目前的逐字稿留下來當比較基準。"""
    d = job_dir(jid)
    if not (d / MACHINE_FILE).exists() and (d / RESULT_FILES["original"]).exists():
        shutil.copyfile(d / RESULT_FILES["original"], d / MACHINE_FILE)


def learn_corrections(jid: str, body: dict, indices: set[int]) -> dict | None:
    """把使用者確認過（改完離開）的段落文字記到訂正資料庫（只比較文字，不含發言人名字；AI 潤稿版不學）。"""
    try:
        machine = json.loads((job_dir(jid) / MACHINE_FILE).read_text("utf-8"))
        segs, finals = machine.get("segments") or [], body["segments"]
        if len(segs) != len(finals):
            return {"error": "段落數量和原始辨識不同，這次沒有記住訂正"}
        scope = cm.detect_scope(machine.get("language"),
                                [s.get("text", "") for s in segs if isinstance(s, dict)])
        items = [(str(i), m, f["text"]) for i, (m, f) in enumerate(zip(segs, finals))
                 if i in indices and isinstance(m, dict) and isinstance(f, dict) and isinstance(f.get("text"), str)]
        return cm.memory().learn("audio", "audio:" + jid, scope, items)
    except (OSError, ValueError, TypeError, cm.CorrectionMemoryError) as e:
        print(f"訂正資料庫暫時無法使用：{e}")
        return {"error": "訂正資料庫暫時無法使用；逐字稿已儲存"}


def result_path(jid: str, version: str) -> Path:
    if version not in RESULT_FILES:
        raise HTTPException(400, "錯誤的版本")
    return job_dir(jid) / RESULT_FILES[version]


@app.get("/api/jobs/{jid}/result")
def job_result(jid: str, version: str = "original"):
    get_job(jid)
    p = result_path(jid, version)
    if not p.exists():
        raise HTTPException(404, "還沒有結果")
    return json.loads(p.read_text("utf-8"))


@app.put("/api/jobs/{jid}/result")
def save_result(jid: str, body: dict, version: str = "original", learn: str = ""):
    """learn=段落編號（逗號分隔）：使用者改完這些段落的文字（離開該段）時，把確認的修改記到訂正資料庫。"""
    if learn and not re.fullmatch(r"\d{1,6}(,\d{1,6}){0,999}", learn):
        raise HTTPException(400, "錯誤的段落編號")
    if version == "polished" and polishing(get_job(jid)):
        raise HTTPException(409, "AI 潤稿進行中，完成後才能修改")
    get_job(jid)
    if not isinstance(body.get("segments"), list) or not isinstance(body.get("speakers"), dict):
        raise HTTPException(400, "資料格式錯誤")
    for seg in body["segments"]:  # 被改掉的自動訂正不再標示（asr_text 原文保留）
        if isinstance(seg, dict) and isinstance(seg.get("text"), str) and seg.get("auto_corrections"):
            cm.prune_auto_corrections(seg, seg["text"])
    if version == "original":
        snapshot_machine(jid)
    try:
        write_json(result_path(jid, version), body)
    except UnicodeEncodeError:
        raise HTTPException(400, "內容含有無效的字元，沒有儲存")
    out = {"ok": True}
    if learn and version == "original":
        out["corrections"] = learn_corrections(jid, body, {int(x) for x in learn.split(",")})
    return out


# ---------------------------------------------------------------- 訂正資料庫（與 Meeting Hub 共用）
@app.get("/api/corrections")
def corrections_list():
    try:
        return {"rules": cm.memory().list_rules()}
    except cm.CorrectionMemoryError as e:
        raise HTTPException(503, str(e)) from e


@app.patch("/api/corrections/{rid}")
def corrections_toggle(rid: int, body: dict):
    if not isinstance(body.get("enabled"), bool):
        raise HTTPException(400, "資料格式錯誤")
    try:
        return cm.memory().set_enabled(rid, body["enabled"])
    except KeyError:
        raise HTTPException(404, "找不到這筆訂正") from None
    except cm.CorrectionMemoryError as e:
        raise HTTPException(503, str(e)) from e


@app.delete("/api/corrections/{rid}")
def corrections_delete(rid: int):
    try:
        cm.memory().delete_rule(rid)
    except KeyError:
        raise HTTPException(404, "找不到這筆訂正") from None
    except cm.CorrectionMemoryError as e:
        raise HTTPException(503, str(e)) from e
    return {"ok": True}


@app.get("/api/jobs/{jid}/audio")
def job_audio(jid: str):
    job = get_job(jid)
    return FileResponse(job_dir(jid) / job["audio"])


@app.get("/api/jobs/{jid}/package")
def job_package(jid: str):
    """下載資料包（ZIP）：錄音、逐字稿 CSV（有潤稿版就兩份）、會議記錄 Markdown（含重點整理）。"""
    job = get_job(jid)
    if job["status"] != "done":
        raise HTTPException(400, "逐字稿還沒完成")
    d = job_dir(jid)

    def load(name: str):
        p = d / name
        return json.loads(p.read_text("utf-8")) if p.exists() else None

    original = load(RESULT_FILES["original"])
    if original is None:
        raise HTTPException(404, "還沒有結果")
    summary = load("summary.json")
    meeting = (summary or {}).get("meeting") or meeting_time(job)
    path = package.build(d / job["audio"], original, load(RESULT_FILES["polished"]), summary, meeting)
    return FileResponse(path, media_type="application/zip", filename=f"{package.safe_name(job['filename'])}.zip",
                        background=BackgroundTask(path.unlink, missing_ok=True))


@app.delete("/api/jobs/{jid}")
def delete_job(jid: str):
    job = get_job(jid)
    if job["status"] == "running" or polishing(job) or summarizing(job):
        raise HTTPException(409, "處理中的工作不能刪除")
    jobs.pop(jid)
    shutil.rmtree(job_dir(jid), ignore_errors=True)
    return {"ok": True}


# ---------------------------------------------------------------- AI 潤稿（OpenAI）
def polishing(job: dict) -> bool:
    return (job.get("polish") or {}).get("status") == "running"


@app.get("/api/openai/models")
def openai_models():
    cfg = load_config()
    if not cfg.get("openai_key"):
        raise HTTPException(400, "還沒有設定 OpenAI API 金鑰")
    try:
        return polisher.list_models(cfg["openai_key"], cfg["openai_base_url"])
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"無法連線到 OpenAI：{e}")


@app.post("/api/jobs/{jid}/polish")
def start_polish(jid: str, body: dict):
    job = get_job(jid)
    cfg = load_config()
    if job["status"] != "done":
        raise HTTPException(400, "逐字稿還沒完成")
    if polishing(job):
        raise HTTPException(409, "已經在潤稿了")
    if cfg["offline"]:
        raise HTTPException(400, "目前是「強制離線」，AI 潤稿需要連網，請先關閉強制離線")
    if not cfg.get("openai_key"):
        raise HTTPException(400, "還沒有設定 OpenAI API 金鑰")
    model = str(body.get("model") or cfg["openai_model"]).strip()
    glossary = str(body.get("glossary") or "")[:2000]
    d = job_dir(jid)
    result = json.loads((d / "result.json").read_text("utf-8"))
    job["polish"] = {"status": "running", "progress": 0, "model": model}
    save_meta(job)

    def run():
        def progress(p: float) -> None:
            job["polish"]["progress"] = round(p, 3)
        try:
            new = polisher.polish(result, cfg["openai_key"], model, base_url=cfg["openai_base_url"],
                                  glossary=glossary, prompt=cfg.get("polish_prompt"), progress=progress)
            write_json(d / RESULT_FILES["polished"], new)  # 原始逐字稿不動，另存一份潤稿版
            job["polish"] = {"status": "done", "model": model, "time": time.time()}
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            job["polish"] = {"status": "error", "error": str(e)}
        save_meta(job)

    threading.Thread(target=run, daemon=True).start()
    return job


# ---------------------------------------------------------------- AI 重點整理
def summarizing(job: dict) -> bool:
    return (job.get("summary") or {}).get("status") == "running"


def meeting_time(job: dict) -> dict:
    """會議時間：錄音檔內記錄的建立時間 → 檔案的修改時間 → 上傳時間。"""
    try:
        # 用 ffmpeg 讀檔頭（imageio-ffmpeg 只附 ffmpeg，沒有 ffprobe）：資訊印在 stderr，找 creation_time
        r = subprocess.run([transcriber.ffmpeg_exe(), "-hide_banner", "-i", str(job_dir(job["id"]) / job["audio"])],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
        m = re.search(r"^\s*creation_time\s*:\s*(\S+)", r.stderr, re.M)
        ct = m.group(1) if m else None
        if ct:
            ts = datetime.fromisoformat(ct.replace("Z", "+00:00")).timestamp()
            if ts > 946684800:  # 2000 年以前的值多半是沒設定
                return {"time": ts, "source": "錄音檔記錄的建立時間"}
    except Exception:  # noqa: BLE001
        pass
    if job.get("file_mtime"):
        return {"time": job["file_mtime"], "source": "錄音檔的修改時間"}
    return {"time": job["created"], "source": "上傳時間（錄音檔沒有記錄建立時間）"}


@app.post("/api/jobs/{jid}/summary")
def start_summary(jid: str, body: dict):
    job = get_job(jid)
    cfg = load_config()
    if job["status"] != "done":
        raise HTTPException(400, "逐字稿還沒完成")
    if summarizing(job):
        raise HTTPException(409, "已經在整理了")
    if polishing(job):
        raise HTTPException(409, "AI 潤稿進行中，完成後再整理重點")
    if cfg["offline"]:
        raise HTTPException(400, "目前是「強制離線」，AI 重點整理需要連網，請先關閉強制離線")
    if not cfg.get("openai_key"):
        raise HTTPException(400, "還沒有設定 OpenAI API 金鑰")
    model = str(body.get("model") or cfg["openai_model"]).strip()
    d = job_dir(jid)
    src = result_path(jid, "polished")
    if not src.exists():
        src = result_path(jid, "original")
    result = json.loads(src.read_text("utf-8"))
    job["summary"] = {"status": "running", "progress": 0, "model": model}
    save_meta(job)

    def run():
        def progress(p: float) -> None:
            job["summary"]["progress"] = round(p, 3)
        try:
            summary = polisher.summarize(result, cfg["openai_key"], model, base_url=cfg["openai_base_url"],
                                         prompt=cfg.get("summary_prompt"), progress=progress)
            summary["meeting"] = meeting_time(job)
            write_json(d / "summary.json", summary)
            job["summary"] = {"status": "done", "model": model, "time": summary["time"]}
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            job["summary"] = {"status": "error", "error": str(e), "exists": (d / "summary.json").exists()}
        save_meta(job)

    threading.Thread(target=run, daemon=True).start()
    return job


@app.get("/api/jobs/{jid}/summary")
def get_summary(jid: str):
    get_job(jid)
    p = job_dir(jid) / "summary.json"
    if not p.exists():
        raise HTTPException(404, "還沒有重點整理")
    return json.loads(p.read_text("utf-8"))


@app.put("/api/jobs/{jid}/summary")
def save_summary(jid: str, body: dict):
    """儲存勾選的待辦事項、修改過的內容。"""
    job = get_job(jid)
    if summarizing(job):
        raise HTTPException(409, "重點整理進行中")
    if not isinstance(body.get("speakers"), list):
        raise HTTPException(400, "資料格式錯誤")
    write_json(job_dir(jid) / "summary.json", body)
    return {"ok": True}


@app.delete("/api/jobs/{jid}/polished")
def delete_polished(jid: str):
    """刪除 AI 潤稿版（原始逐字稿不受影響）。"""
    job = get_job(jid)
    if polishing(job):
        raise HTTPException(409, "AI 潤稿進行中")
    result_path(jid, "polished").unlink(missing_ok=True)
    job.pop("polish", None)
    save_meta(job)
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
@app.get("/index.html", response_class=HTMLResponse)
def index_page():
    """首頁：app.js、style.css 後面加上檔案修改時間當版本號。
    檔案一改，網址就跟著變，瀏覽器一定會拿新版，不會沿用快取裡的舊檔。"""
    static = BASE / "static"
    html = (static / "index.html").read_text("utf-8")
    for name in ("app.js", "style.css"):
        v = int((static / name).stat().st_mtime)
        html = html.replace(f'"{name}"', f'"{name}?v={v}"')
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


app.mount("/", StaticFiles(directory=BASE / "static", html=True), name="static")


if __name__ == "__main__":
    import uvicorn
    import webbrowser

    url = "http://127.0.0.1:8765"
    print(f"\n  會議錄音逐字稿已啟動：{url}\n  關閉這個視窗即可停止。\n")
    threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host="127.0.0.1", port=8765, log_level="warning")
