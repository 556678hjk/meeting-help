"""Local, deterministic, extractive meeting highlights.

Usage:
    result = highlights({"segments": [...], "max_highlights": 10})

Each segment is a dict with:
    text                      - str, quoted verbatim in output (never modified)
    start_time | start        - timestamp, passed through unchanged if JSON-safe
    speaker_id | speaker      - speaker label; missing/empty -> unassigned

Output:
    {
        "highlights": [
            {
                "rank": int,
                "segment_index": int,
                "excerpt": str,              # exact original text
                "timestamp": str|int|float|None,  # exact original value
                "speaker": str|None,         # None means unassigned
                "categories": [str, ...],    # keyword categories matched
                "matched_keywords": {category: [keyword, ...]},
                "score": float,
            },
            ...
        ],
        "speakers": {
            label_or_"unassigned": [
                {"segment_index": int, "timestamp": ..., "excerpt": str}, ...
            ]
        },
    }

This module only selects and quotes existing segments. It never generates
summaries, conclusions, owners, or deadlines. Category labels describe which
keywords matched, not an interpretation of meaning. No network access and no
third-party dependencies.
"""

import math
import re

__all__ = ["highlights", "UNASSIGNED"]

UNASSIGNED = "未辨識"
DEFAULT_MAX_HIGHLIGHTS = 10
HARD_MAX_HIGHLIGHTS = 200

# Weighted keyword lexicons. English keywords match on word boundaries,
# case-insensitively. Chinese keywords (Traditional and Simplified) match
# as substrings.
_LEXICON = {
    "decision": {
        "en": {
            "decided": 3.0, "decide": 2.0, "decision": 3.0, "agreed": 3.0,
            "agree": 1.5, "approved": 3.0, "approve": 2.0, "conclusion": 2.5,
            "concluded": 2.5, "resolved": 2.5, "finalized": 3.0,
            "finalize": 2.0, "final": 1.0, "go with": 2.0, "settled": 2.0,
            "consensus": 3.0, "confirmed": 2.0, "sign off": 2.0,
            "signed off": 2.5, "let's go with": 3.0, "we will go": 2.5,
        },
        "zh": {'決定': 3, '同意': 3, '確認': 2, '結論': 2, '通過': 2, '採用': 2, '共識': 3},
    },
    "action": {
        "en": {
            "action item": 3.0, "action items": 3.0, "todo": 2.5,
            "to-do": 2.5, "follow up": 2.5, "follow-up": 2.5,
            "next step": 2.5, "next steps": 2.5, "need to": 1.5,
            "needs to": 1.5, "i'll": 1.5, "we'll": 1.5, "i will": 1.5,
            "we will": 1.5, "will": 0.5, "should": 0.75, "assign": 2.0,
            "assigned": 2.0, "owner": 2.0, "deadline": 2.5, "due": 1.5,
            "take care of": 2.0, "responsible": 2.0, "deliver": 1.5,
            "send": 1.0, "prepare": 1.0, "schedule": 1.0, "review": 0.75,
            "by tomorrow": 2.0, "by next week": 2.0, "by end of": 2.0,
        },
        "zh": {'待辦': 3, '負責': 2, '完成': 2, '需要': 1, '提交': 2, '整理': 1, '跟進': 2, '截止': 2, '下週': 2, '明天': 2, '請': 1},
    },
    "question": {
        "en": {
            "what": 0.75, "why": 1.0, "how": 0.75, "when": 0.5, "who": 0.75,
            "where": 0.5, "which": 0.5, "could we": 1.0, "can we": 1.0,
            "should we": 1.5, "any questions": 2.0, "question": 1.5,
            "unclear": 1.5, "not sure": 1.0, "wonder": 1.0, "clarify": 1.5,
            "open issue": 2.0, "concern": 1.0,
        },
        "zh": {'問題': 2, '確認': 1, '為什麼': 2, '如何': 1, '是否': 2, '疑問': 2, '哪個': 1},
    },
}

# Punctuation signals (counted once per segment).
_PUNCT_SIGNALS = {
    "question": {"?": 2.0, "？": 2.0},
}

_CATEGORY_CAP = 6.0          # max contribution per category
_SIM_PENALTY = 3.0           # MMR-style lexical redundancy penalty
_SPEAKER_PENALTY = 0.75      # per already-selected excerpt from same speaker
_CATEGORY_PENALTY = 0.5      # per already-selected excerpt w/ same primary cat
_DUPLICATE_SIM = 0.9         # near-duplicates at/above this are skipped

_WORD_CHARS = "A-Za-z0-9"
_EN_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:'[A-Za-z]+)?")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")


def _compile_en(keyword):
    return re.compile(
        r"(?<![" + _WORD_CHARS + r"])"
        + re.escape(keyword)
        + r"(?![" + _WORD_CHARS + r"])",
        re.IGNORECASE,
    )


_COMPILED = {
    cat: {
        "en": sorted(
            ((kw, w, _compile_en(kw)) for kw, w in langs["en"].items()),
            key=lambda t: t[0],
        ),
        "zh": sorted(langs["zh"].items(), key=lambda t: t[0]),
    }
    for cat, langs in _LEXICON.items()
}
_CATEGORY_ORDER = ("decision", "action", "question")


def _normalize_for_matching(text):
    # Used only for matching; output always uses the original text.
    return (
        text.replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u00a0", " ")
    )


def _json_safe_timestamp(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return None


def _pick(seg, primary, fallback):
    value = seg.get(primary)
    if value is None:
        value = seg.get(fallback)
    return value


def _speaker_label(seg):
    value = _pick(seg, "speaker_id", "speaker")
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        label = str(value)
    elif isinstance(value, str):
        label = value
    else:
        return None
    return label if label.strip() else None


def _score_text(text):
    norm = _normalize_for_matching(text)
    matched = {}
    cat_scores = {}
    for cat in _CATEGORY_ORDER:
        hits = []
        total = 0.0
        for kw, weight, pattern in _COMPILED[cat]["en"]:
            if pattern.search(norm):
                hits.append(kw)
                total += weight
        for kw, weight in _COMPILED[cat]["zh"]:
            if kw in norm:
                hits.append(kw)
                total += weight
        for sym, weight in sorted(_PUNCT_SIGNALS.get(cat, {}).items()):
            if sym in norm:
                hits.append(sym)
                total += weight
        if hits:
            matched[cat] = hits
            cat_scores[cat] = min(total, _CATEGORY_CAP)
    raw = sum(cat_scores.values())
    if raw <= 0:
        return 0.0, {}, None
    # Mildly discount very short fragments (e.g. "OK?", "憟賢?").
    length = len(norm.strip())
    length_factor = 0.5 + 0.5 * min(1.0, length / 40.0)
    primary = max(
        _CATEGORY_ORDER,
        key=lambda c: (cat_scores.get(c, 0.0), -_CATEGORY_ORDER.index(c)),
    )
    return raw * length_factor, matched, primary


def _tokens(text):
    norm = _normalize_for_matching(text).lower()
    toks = set(t for t in _EN_TOKEN_RE.findall(norm) if len(t) >= 2)
    for run in _CJK_RE.findall(norm):
        if len(run) == 1:
            toks.add(run)
        else:
            for i in range(len(run) - 1):
                toks.add(run[i:i + 2])
    return frozenset(toks)


def _jaccard(a, b):
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / float(len(a | b))


def _max_highlights(payload):
    value = payload.get("max_highlights", DEFAULT_MAX_HIGHLIGHTS)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return DEFAULT_MAX_HIGHLIGHTS
    if isinstance(value, float):
        if not math.isfinite(value):
            return DEFAULT_MAX_HIGHLIGHTS
        value = int(value)
    return max(0, min(int(value), HARD_MAX_HIGHLIGHTS))


def highlights(payload):
    """Select and quote diverse, keyword-relevant segments verbatim."""
    empty = {"highlights": [], "speakers": {}}
    if not isinstance(payload, dict):
        return empty
    segments = payload.get("segments")
    if not isinstance(segments, (list, tuple)):
        return empty
    limit = _max_highlights(payload)
    if limit == 0:
        return empty

    candidates = []
    for index, seg in enumerate(segments):
        if not isinstance(seg, dict):
            continue
        text = seg.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        score, matched, primary = _score_text(text)
        if score <= 0:
            score = 0.01
        candidates.append({
            "index": index,
            "text": text,
            "timestamp": _json_safe_timestamp(_pick(seg, "start_time", "start")),
            "speaker": _speaker_label(seg),
            "score": score,
            "matched": matched,
            "primary": primary,
            "tokens": _tokens(text),
        })

    selected = []
    speaker_counts = {}
    category_counts = {}
    remaining = list(candidates)

    while remaining and len(selected) < limit:
        best = None
        best_key = None
        survivors = []
        for cand in remaining:
            max_sim = 0.0
            for chosen in selected:
                sim = _jaccard(cand["tokens"], chosen["tokens"])
                if sim > max_sim:
                    max_sim = sim
            if max_sim >= _DUPLICATE_SIM:
                continue  # drop near-duplicates permanently
            survivors.append(cand)
            spk_key = cand["speaker"] if cand["speaker"] is not None else None
            adjusted = (
                cand["score"]
                - _SIM_PENALTY * max_sim
                - _SPEAKER_PENALTY * speaker_counts.get(spk_key, 0)
                - _CATEGORY_PENALTY * category_counts.get(cand["primary"], 0)
            )
            # Deterministic tie-break: higher adjusted, higher raw, earlier index.
            key = (round(adjusted, 9), round(cand["score"], 9), -cand["index"])
            if best_key is None or key > best_key:
                best_key = key
                best = cand
        remaining = survivors
        if best is None:
            break
        selected.append(best)
        remaining = [c for c in remaining if c is not best]
        speaker_counts[best["speaker"]] = speaker_counts.get(best["speaker"], 0) + 1
        category_counts[best["primary"]] = category_counts.get(best["primary"], 0) + 1

    out_highlights = []
    for rank, cand in enumerate(selected, start=1):
        categories = [c for c in _CATEGORY_ORDER if c in cand["matched"]]
        out_highlights.append({
            "rank": rank,
            "segment_index": cand["index"],
            "excerpt": cand["text"],
            "timestamp": cand["timestamp"],
            "speaker": cand["speaker"],
            "categories": categories,
            "matched_keywords": {c: list(cand["matched"][c]) for c in categories},
            "score": round(cand["score"], 4),
        })

    speakers = {}
    for cand in sorted(candidates, key=lambda c: c["index"]):
        label = cand["speaker"] if cand["speaker"] is not None else UNASSIGNED
        speakers.setdefault(label, []).append({
            "segment_index": cand["index"],
            "timestamp": cand["timestamp"],
            "excerpt": cand["text"],
        })

    return {"highlights": out_highlights, "speakers": speakers}
