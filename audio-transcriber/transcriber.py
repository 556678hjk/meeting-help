"""錄音檔 → 帶時間與發言人的逐字稿。

流程：ffmpeg 轉 16 kHz 單聲道 → faster-whisper 語音辨識（逐字時間）
     → pyannote 分辨發言人 → 依發言人和停頓把字組成段落。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import traceback
import warnings
import wave
from contextlib import contextmanager
from fnmatch import fnmatch
from pathlib import Path
from typing import Callable

# 不要自動帶上電腦裡存的 Hugging Face 權杖（過期的權杖會讓公開模型也下載失敗）；
# 發言人辨識需要的權杖由網頁設定、明確傳入
os.environ.setdefault("HF_HUB_DISABLE_IMPLICIT_TOKEN", "1")

# pyannote 4 用 torchcodec 讀音檔，需要 ffmpeg 的 DLL；這裡一律先把聲音讀進記憶體再交給它，
# 用不到 torchcodec，所以不顯示「torchcodec is not installed correctly」的警告
warnings.filterwarnings("ignore", message=r"\s*torchcodec is not installed correctly")

import numpy as np
import torch

# Windows：讓 faster-whisper（CTranslate2）找到 PyTorch 內附的 CUDA / cuDNN DLL
_torch_lib = Path(torch.__file__).parent / "lib"
if os.name == "nt" and _torch_lib.exists():
    os.add_dll_directory(str(_torch_lib))
    os.environ["PATH"] = str(_torch_lib) + os.pathsep + os.environ.get("PATH", "")

import requests  # noqa: E402
from faster_whisper import WhisperModel  # noqa: E402
from faster_whisper.utils import _MODELS as WHISPER_REPOS  # noqa: E402
from huggingface_hub import configure_http_backend, scan_cache_dir  # noqa: E402
from huggingface_hub.utils._http import OfflineAdapter  # noqa: E402
from huggingface_hub import file_download as _hf_fd  # noqa: E402

# Windows 沒開「開發人員模式」時不能建立 symlink。huggingface_hub 檢查能不能用 symlink 時，
# 會先記成「可以」再測試，多執行緒同時下載就可能在測試結束前去建 symlink，出現 WinError 1314。
# 加鎖讓檢查一次只跑一個，其他執行緒會等到正確的結果（不能用就改成直接放檔案）。
_symlink_check_lock = threading.Lock()
_orig_are_symlinks_supported = _hf_fd.are_symlinks_supported


def _locked_are_symlinks_supported(cache_dir=None):
    with _symlink_check_lock:
        return _orig_are_symlinks_supported(cache_dir)


_hf_fd.are_symlinks_supported = _locked_are_symlinks_supported

SAMPLE_RATE = 16000
DEVICE = "cuda" if torch.cuda.is_available() else "cpu"
ZH_PROMPT = "以下是繁體中文的會議錄音逐字稿，使用台灣用語和全形標點符號。"

Progress = Callable[[str, float], None]  # (階段說明, 0~1 的整體進度)


def device_info() -> dict:
    info = {"device": DEVICE, "gpu": None}
    if DEVICE == "cuda":
        info["gpu"] = torch.cuda.get_device_name(0)
    return info


# ---------------------------------------------------------------- 音訊
def ffmpeg_exe() -> str:
    """ffmpeg 的位置：優先用 pip 安裝的 imageio-ffmpeg（setup.bat 會裝，不用另外安裝 ffmpeg），
    沒有的話才找電腦裡安裝的 ffmpeg。"""
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001 — 還沒重新執行 setup.bat：改用系統的 ffmpeg
        exe = shutil.which("ffmpeg")
        if exe:
            return exe
    raise RuntimeError("找不到 ffmpeg（轉換錄音格式需要它）。請重新執行 setup.bat，會自動安裝。")


def to_wav(src: Path, dst: Path) -> None:
    cmd = [ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error",
           "-i", str(src), "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "wav", str(dst)]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError("無法讀取這個音訊檔：" + (r.stderr.strip() or "ffmpeg 失敗"))


def load_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        data = w.readframes(w.getnframes())
    return np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0


# ---------------------------------------------------------------- 離線模式
DIARIZATION_REPO = "pyannote/speaker-diarization-community-1"
DIARIZATION_REPOS = (DIARIZATION_REPO,)


def _offline_session() -> requests.Session:
    s = requests.Session()
    s.mount("http://", OfflineAdapter())
    s.mount("https://", OfflineAdapter())
    return s


@contextmanager
def _hub_offline():
    """這段期間 Hugging Face 的所有連線都會被擋下，只能用本機已下載的模型。"""
    configure_http_backend(_offline_session)
    try:
        yield
    finally:
        configure_http_backend()


def load_offline_first(what: str, loader: Callable, strict: bool, local_complete: bool = True):
    """離線優先：先只用本機檔案；本機沒有才連網下載。strict=True（強制離線）時絕不連網。

    local_complete=False 表示本機的模型缺檔案：不先試離線（缺檔時模型可能「載入成功」但結果是錯的），
    直接連網，把缺少的檔案補下載。
    """
    if not local_complete:
        if strict:
            raise RuntimeError(f"強制離線模式：這台電腦的{what}不完整（下載時中斷或缺少檔案）。"
                               "請先關閉「強制離線」並連上網路處理一次，補齊後就能離線使用。")
    else:
        try:
            with _hub_offline():
                return loader()
        except Exception as e:  # noqa: BLE001
            if strict:
                raise RuntimeError(f"強制離線模式：這台電腦還沒有下載{what}。"
                                   "請先關閉「強制離線」並連上網路處理一次，下載完成後就能離線使用。") from e
    result = loader()
    try:
        model_inventory()  # 剛下載完：把位置記到 data/models.json
    except Exception:  # noqa: BLE001 — 記錄失敗不影響處理
        traceback.print_exc()
    return result


# ---------------------------------------------------------------- 本機模型清單
WHISPER_NAMES = ("large-v3", "large-v3-turbo", "medium", "small")
# 預估下載容量（位元組），用在下載前的確認視窗
WHISPER_SIZES = {"large-v3": 3_090_000_000, "large-v3-turbo": 1_620_000_000,
                 "medium": 1_530_000_000, "small": 484_000_000}
DIARIZATION_SIZE = 34_000_000
# community-1 是一個 repo，裡面放了設定檔和全部子模型
DIARIZATION_LABELS = {DIARIZATION_REPO: "發言人辨識 community-1"}
# 每個模型一定要有的檔案。少了其中一個，模型有時還是能「載入成功」，但結果是錯的：
# 例如 large-v3 少了 preprocessor_config.json，會改用預設的 80 個特徵（它需要 128 個），辨識時才失敗。
WHISPER_REQUIRED = ("config.json", "model.bin", "tokenizer.json", "vocabulary.*")
WHISPER_128_MELS = ("large-v3", "large-v3-turbo")  # 只有這兩個有 preprocessor_config.json
DIARIZATION_REQUIRED = {
    DIARIZATION_REPO: ("config.yaml",
                       "segmentation/pytorch_model.bin",  # 找出誰在什麼時候說話
                       "embedding/pytorch_model.bin",     # 聲紋，判斷是不是同一個人
                       "plda/plda.npz", "plda/xvec_transform.npz"),  # 把聲紋分群
}
MODEL_RECORD = Path(__file__).resolve().parent / "data" / "models.json"
_record_lock = threading.Lock()


def cache_dirs() -> dict[str, Path]:
    """模型下載到哪裡：pyannote 4 起和 Whisper 一樣用 Hugging Face 的資料夾。"""
    from huggingface_hub.constants import HF_HUB_CACHE

    hub = Path(HF_HUB_CACHE).resolve()
    return {"whisper": hub, "diarization": hub}


def _label(repo_id: str) -> tuple[str, str] | None:
    """(種類, 顯示名稱)；和這個工具無關的模型回傳 None。"""
    for name in WHISPER_NAMES:
        if WHISPER_REPOS.get(name) == repo_id:
            return "whisper", f"語音辨識 {name}"
    if repo_id in DIARIZATION_LABELS:
        return "diarization", DIARIZATION_LABELS[repo_id]
    return None


def _required_files(repo_id: str) -> tuple[str, ...]:
    for name in WHISPER_NAMES:
        if WHISPER_REPOS.get(name) == repo_id:
            return WHISPER_REQUIRED + (("preprocessor_config.json",) if name in WHISPER_128_MELS else ())
    return DIARIZATION_REQUIRED.get(repo_id, ())


def _repo_complete(repo) -> bool:
    """本機這個模型的檔案是否齊全。看 main 指向的版本（離線載入用的就是它）；沒有 main 就看任一版本。"""
    need = _required_files(repo.repo_id)
    revisions = [r for r in repo.revisions if "main" in r.refs] or list(repo.revisions)
    for rev in revisions:
        # 用相對路徑比對：community-1 的子模型都叫 pytorch_model.bin，只是放在不同資料夾
        names = {Path(f.file_path).relative_to(rev.snapshot_path).as_posix() for f in rev.files}
        if all(any(fnmatch(n, pattern) for n in names) for pattern in need):
            return True
    return False


def _read_record() -> dict:
    try:
        return json.loads(MODEL_RECORD.read_text("utf-8"))
    except Exception:  # noqa: BLE001 — 還沒有紀錄或檔案壞掉
        return {}


def model_inventory() -> list[dict]:
    """掃描本機已下載的模型（位置、大小），並把新發現的寫進 data/models.json。"""
    with _record_lock:
        return _scan_inventory()


def _scan_inventory() -> list[dict]:
    record = _read_record()
    changed = False
    out = []
    for cache in dict.fromkeys(cache_dirs().values()):
        try:
            repos = scan_cache_dir(cache).repos
        except Exception:  # noqa: BLE001 — 還沒有這個快取資料夾
            continue
        for r in repos:
            info = _label(r.repo_id)
            if not info or r.size_on_disk <= 0:
                continue
            path = str(Path(r.repo_path).resolve())
            rec = record.get(path)
            if not rec:  # 第一次看到：用資料夾最後修改時間當作下載時間
                rec = record[path] = {"repo": r.repo_id, "downloaded": round(r.last_modified)}
                changed = True
            if rec.get("size") != r.size_on_disk:
                rec["size"] = r.size_on_disk
                changed = True
            out.append({"kind": info[0], "name": info[1], "repo": r.repo_id, "path": path,
                        "size": r.size_on_disk, "downloaded": rec["downloaded"],
                        "complete": _repo_complete(r)})
    # 已經被刪掉的模型不再列出
    alive = {m["path"] for m in out}
    for path in [p for p in record if p not in alive]:
        record.pop(path)
        changed = True
    if changed:
        MODEL_RECORD.parent.mkdir(parents=True, exist_ok=True)
        tmp = MODEL_RECORD.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, MODEL_RECORD)
    out.sort(key=lambda m: (m["kind"] != "whisper", m["name"]))
    return out


def model_groups(inventory: list[dict]) -> list[dict]:
    """給網頁看的清單：每個語音辨識模型一列，發言人辨識合併成一列。"""
    out = []
    for name in WHISPER_NAMES:
        for m in inventory:
            if m["repo"] == WHISPER_REPOS[name]:
                out.append({"name": f"語音辨識模型（{name}）", "detail": m["repo"], "size": m["size"],
                            "path": m["path"], "downloaded": m["downloaded"], "complete": m["complete"]})
                break
    for m in inventory:
        if m["repo"] == DIARIZATION_REPO:
            out.append({"name": "發言人辨識模型（pyannote community-1）",
                        "detail": "包含 segmentation（誰在什麼時候說話）、聲紋、分群模型", "size": m["size"],
                        "path": m["path"], "downloaded": m["downloaded"], "complete": m["complete"]})
            break
    return out


def cached_models(inventory: list[dict] | None = None) -> dict:
    """回報本機已下載、而且檔案齊全的模型。"""
    inventory = model_inventory() if inventory is None else inventory
    repos = {m["repo"] for m in inventory if m["complete"]}
    return {
        "whisper": [n for n in WHISPER_NAMES if WHISPER_REPOS.get(n) in repos],
        "diarization": all(r in repos for r in DIARIZATION_REPOS),
    }


def download_plan(model: str, diarize: bool) -> dict:
    """處理前要先下載哪些模型、預估多大、存到哪裡、磁碟還剩多少空間。"""
    have = cached_models()
    dirs = cache_dirs()
    items = []
    if model not in have["whisper"]:
        items.append({"name": f"語音辨識模型 {model}", "repo": WHISPER_REPOS[model],
                      "size": WHISPER_SIZES[model], "path": str(dirs["whisper"])})
    if diarize and not have["diarization"]:
        items.append({"name": "發言人辨識模型（pyannote community-1）", "repo": DIARIZATION_REPO,
                      "size": DIARIZATION_SIZE, "path": str(dirs["diarization"])})
    for it in items:
        p = Path(it["path"])
        while not p.exists() and p.parent != p:  # 資料夾還沒建立：看它所在的磁碟
            p = p.parent
        it["free"] = shutil.disk_usage(p).free
    return {"items": items, "total": sum(it["size"] for it in items)}


# ---------------------------------------------------------------- 模型（載入一次，重複使用）
_lock = threading.Lock()
_whisper: dict[str, WhisperModel] = {}
_diarizer = {"token": None, "pipe": None}


def _has_incomplete(repo_ids) -> bool:
    """這些模型裡，有沒有「已經下載過、但缺檔案」的。完全沒下載過的不算（照原本流程，離線找不到就下載）。"""
    try:
        inventory = model_inventory()
    except Exception:  # noqa: BLE001 — 掃描失敗就照原本的離線優先流程
        traceback.print_exc()
        return False
    return any(m["repo"] in repo_ids and not m["complete"] for m in inventory)


def get_whisper(name: str, strict_offline: bool = False) -> WhisperModel:
    if name not in _whisper:
        _whisper.clear()  # 只留一個，避免顯示卡記憶體不夠
        if DEVICE == "cuda":
            torch.cuda.empty_cache()
        compute = "float16" if DEVICE == "cuda" else "int8"
        _whisper[name] = load_offline_first(
            f"語音辨識模型 {name}",
            lambda: WhisperModel(name, device=DEVICE, compute_type=compute),
            strict_offline, local_complete=not _has_incomplete([WHISPER_REPOS[name]]))
    return _whisper[name]


def get_diarizer(token: str, strict_offline: bool = False):
    if _diarizer["pipe"] is None or _diarizer["token"] != token:
        pipe = load_offline_first("發言人辨識模型", lambda: _load_pipeline(token), strict_offline,
                                  local_complete=not _has_incomplete(DIARIZATION_REPOS))
        pipe.to(torch.device(DEVICE))
        _diarizer.update(token=token, pipe=pipe)
    return _diarizer["pipe"]


def _load_pipeline(token: str):
    from pyannote.audio import Pipeline

    msg = ("無法下載發言人辨識模型。請確認 Hugging Face 權杖正確，並已登入後在 "
           f"https://huggingface.co/{DIARIZATION_REPO} 同意使用條款。")
    try:
        pipe = Pipeline.from_pretrained(DIARIZATION_REPO, token=token)
    except (AttributeError, OSError) as e:  # 沒同意條款、權杖錯誤或下載失敗
        raise RuntimeError(msg) from e
    if pipe is None:
        raise RuntimeError(msg)
    return pipe


# ---------------------------------------------------------------- 各步驟
def transcribe(audio: np.ndarray, model_name: str, language: str | None,
               progress: Callable[[float], None], strict_offline: bool = False,
               ) -> tuple[list[tuple[float, float, str]], str]:
    model = get_whisper(model_name, strict_offline)
    segments, info = model.transcribe(
        audio,
        language=language,
        initial_prompt=ZH_PROMPT if language in (None, "zh") else None,
        word_timestamps=True,
        vad_filter=True,
        condition_on_previous_text=False,  # 降低重複句子的機率
        beam_size=5,
    )
    duration = max(info.duration, 1e-6)
    words: list[tuple[float, float, str]] = []
    for seg in segments:
        if seg.words:
            words.extend((w.start, w.end, w.word) for w in seg.words)
        else:
            words.append((seg.start, seg.end, seg.text))
        progress(min(seg.end / duration, 1.0))
    return words, info.language


def diarize(audio: np.ndarray, token: str, num_speakers: int | None,
            progress: Callable[[float], None], strict_offline: bool = False) -> list[tuple[float, float, str]]:
    pipe = get_diarizer(token, strict_offline)
    weights = {"segmentation": (0.0, 0.3), "speaker_counting": (0.3, 0.35),
               "embeddings": (0.35, 0.95), "discrete_diarization": (0.95, 1.0)}

    def hook(step_name, _artifact, file=None, total=None, completed=None):
        lo, hi = weights.get(step_name, (0.0, 0.0))
        frac = (completed / total) if total and completed is not None else 1.0
        progress(lo + (hi - lo) * frac)

    kwargs = {"num_speakers": num_speakers} if num_speakers else {}
    waveform = torch.from_numpy(audio).unsqueeze(0)
    result = pipe({"waveform": waveform, "sample_rate": SAMPLE_RATE}, hook=hook, **kwargs)
    # exclusive：同一時間只標一個人，給逐字稿對齊字詞用（官方建議和語音辨識結果合併時用這個）
    annotation = result.exclusive_speaker_diarization
    return [(t.start, t.end, spk) for t, _, spk in annotation.itertracks(yield_label=True)]


def assign_speakers(words, turns) -> list[str | None]:
    """每個字給重疊時間最長的發言人；沒有重疊就給時間最近的。"""
    if not turns:
        return [None] * len(words)
    starts = np.array([t[0] for t in turns])
    ends = np.array([t[1] for t in turns])
    labels = [t[2] for t in turns]
    out = []
    for ws, we, _ in words:
        overlap = np.minimum(ends, we) - np.maximum(starts, ws)
        i = int(np.argmax(overlap))
        if overlap[i] <= 0:
            mid = (ws + we) / 2
            i = int(np.argmin(np.minimum(np.abs(starts - mid), np.abs(ends - mid))))
        out.append(labels[i])
    return out


SENTENCE_END = tuple("。！？.!?")


def build_segments(words, speakers) -> list[dict]:
    segs: list[dict] = []
    for (ws, we, text), spk in zip(words, speakers):
        cur = segs[-1] if segs else None
        new = (
            cur is None
            or spk != cur["raw_speaker"]
            or ws - cur["end"] > 1.5                                           # 停頓太久
            or (we - cur["start"] > 30 and cur["text"].rstrip().endswith(SENTENCE_END))
            or we - cur["start"] > 60                                          # 太長強制切段
        )
        if new:
            segs.append({"start": ws, "end": we, "raw_speaker": spk, "text": text})
        else:
            cur["end"] = we
            cur["text"] += text
    for s in segs:
        s["text"] = s["text"].strip()
    return [s for s in segs if s["text"]]


_CJK = r"[㐀-鿿豈-﫿]"
_PUNCT = {",": "，", "?": "？", "!": "！", ":": "：", ";": "；"}


def fullwidth_punct(text: str) -> str:
    """中文字旁邊的半形標點改成全形，例如「好,我」→「好，我」。"""
    import re
    return re.sub(rf"(?<={_CJK})\s*([,?!:;])\s*|\s*([,?!:;])\s*(?={_CJK})",
                  lambda m: _PUNCT[m.group(1) or m.group(2)], text)


# ---------------------------------------------------------------- 主流程
def run(src: Path, work_dir: Path, *, model: str = "large-v3", language: str | None = "zh",
        num_speakers: int | None = None, hf_token: str | None = None,
        traditional: bool = True, strict_offline: bool = False,
        progress: Progress = lambda s, p: None) -> dict:
    with _lock:  # 一次只處理一個檔案（共用顯示卡）
        wav = work_dir / "_16k.wav"
        progress("轉換音訊格式", 0.01)
        to_wav(src, wav)
        audio = load_wav(wav)
        wav.unlink(missing_ok=True)
        duration = len(audio) / SAMPLE_RATE

        diar_on = bool(hf_token)
        t_end = 0.65 if diar_on else 0.95
        progress("載入語音辨識模型（沒下載過的話會先下載，約 3 GB）", 0.03)
        words, lang = transcribe(audio, model, language,
                                 lambda f: progress("語音辨識中", 0.05 + f * (t_end - 0.05)), strict_offline)

        turns = []
        if diar_on:
            progress("載入發言人辨識模型", t_end)
            turns = diarize(audio, hf_token, num_speakers,
                            lambda f: progress("分辨發言人中", t_end + f * (0.97 - t_end)), strict_offline)

        progress("整理逐字稿", 0.98)
        segs = build_segments(words, assign_speakers(words, turns))

        # 發言人代號照出現順序編號：S1, S2, ...
        ids: dict[str | None, str] = {}
        for s in segs:
            raw = s.pop("raw_speaker")
            if raw not in ids:
                ids[raw] = f"S{len(ids) + 1}"
            s["speaker"] = ids[raw]
            s["start"], s["end"] = round(s["start"], 2), round(s["end"], 2)

        if lang == "zh":
            cc = None
            if traditional:
                from opencc import OpenCC
                cc = OpenCC("s2twp")
            for s in segs:
                s["text"] = fullwidth_punct(cc.convert(s["text"]) if cc else s["text"])

        speakers = {sid: (f"講者 {sid[1:]}" if diar_on else "講者") for sid in ids.values()}
        return {
            "duration": round(duration, 2),
            "language": lang,
            "diarized": diar_on,
            "speakers": speakers,
            "segments": segs,
        }
