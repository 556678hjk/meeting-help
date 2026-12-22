"""Normalize AI meeting-note fields into human-readable Markdown."""
def clean(value):
    if value is None:return ""
    if isinstance(value,str):return value.strip()
    if isinstance(value,(int,float)):return str(value)
    if isinstance(value,list):return "；".join(x for x in (clean(v) for v in value) if x)
    if isinstance(value,dict):
        for key in ("text","point","summary","description","content","title"):
            if key in value:
                v=clean(value[key])
                if v:return v
        for key in ("points","items","key_points","details"):
            if key in value:
                v=clean(value[key])
                if v:return v
    return ""
def flatten(value):
    if isinstance(value,list):return [line for v in value for line in flatten(v)]
    if isinstance(value,dict):
        for key in ("points","items","key_points","details"):
            if key in value:return flatten(value[key])
        x=clean(value);return [x] if x else []
    x=clean(value);return [x] if x else []
def bullets(value):
    return ["- "+x for x in flatten(value)] or ["- 未明確提及"]
def format_minutes(notes,known_speakers=()):
    if not isinstance(notes,dict):raise ValueError("Invalid notes")
    groups={}
    def add(name,items):
        name=clean(name)
        lines=flatten(items)
        if name and lines:
            current=groups.setdefault(name,[])
            for x in lines:
                if x not in current:current.append(x)
    key_points=notes.get("key_points") or []
    kp=[]
    if isinstance(key_points,dict):
        if "speaker" in key_points:add(key_points.get("speaker"),key_points.get("points"))
        else:
            for name,items in key_points.items():add(name,items)
        kp=flatten(key_points) if "speaker" in key_points else [x for group in groups.values() for x in group]
    else:
        for x in key_points if isinstance(key_points,list) else [key_points]:
            if isinstance(x,dict) and x.get("speaker"):add(x["speaker"],x.get("points",x))
            kp.extend(flatten(x))
    speakers=notes.get("speakers") or {}
    if isinstance(speakers,dict):
        for name,items in speakers.items():add(name,items)
    elif isinstance(speakers,list):
        for obj in speakers:
            if isinstance(obj,dict):add(obj.get("speaker") or obj.get("name") or obj.get("id"),obj.get("points") or obj.get("key_points") or obj.get("summary"))
    if not groups and len(known_speakers)==1 and kp:add(known_speakers[0],kp)
    lines=["# 會議記錄","## 會議目的",clean(notes.get("purpose")) or "未明確提及","## 會議重點",*(["- "+x for x in kp] or ["- 未明確提及"]),"## 決議"]
    for value in notes.get("conclusions",[]) if isinstance(notes.get("conclusions"),list) else [notes.get("conclusions")]:
        text=clean(value)
        if text:lines.append("- "+text)
    if lines[-1]=="## 決議":lines.append("- 未明確提及")
    lines.append("## 待辦事項")
    todos=notes.get("todos") or []
    for x in todos if isinstance(todos,list) else [todos]:
        text=clean(x)
        if not text:continue
        if isinstance(x,dict):
            owner=clean(x.get("owner"));due=clean(x.get("deadline") or x.get("due"))
            if owner:text+="（負責人："+owner+"）"
            if due:text+="（期限："+due+"）"
        lines.append("- "+text)
    if lines[-1]=="## 待辦事項":lines.append("- 未明確提及")
    open_items=notes.get("open_items") or []
    if open_items:lines+=["## 待確認事項",*bullets(open_items)]
    if groups:
        lines.append("## 各發言人重點")
        for name,items in groups.items():lines+=["### "+name,*["- "+x for x in items]]
    else:lines+=["## 各發言人重點","- 尚未取得可區分的發言人重點。"]
    return "\n".join(lines)


def legacy_report_preview(text):
    """Format old dict-valued AI bullet lines for display without changing the saved report."""
    if not isinstance(text,str) or not text.startswith("# 會議記錄（AI 整理，待核對）") or "- {" not in text:return text
    import ast
    sections={"會議目的":"purpose","會議重點":"key_points","決議":"conclusions","待辦事項":"todos","待確認事項":"open_items","各發言人重點":"speakers"}
    notes={"key_points":[],"conclusions":[],"todos":[],"open_items":[],"speakers":{}};field=None;name=None;changed=False
    for line in text.splitlines():
        if line.startswith("## "):field=sections.get(line[3:].strip());name=None;continue
        if line.startswith("### ") and field=="speakers":name=line[4:].strip();continue
        if field=="purpose" and line.strip():notes["purpose"]=line.strip();continue
        if line.startswith("- ") and field:
            value=line[2:]
            if value.startswith("{") and len(value)<20000:
                try:
                    obj=ast.literal_eval(value)
                    if isinstance(obj,dict):value=obj;changed=True
                except (ValueError,SyntaxError,MemoryError,RecursionError):pass
            if field=="speakers" and name:notes["speakers"].setdefault(name,[]).append(value)
            elif field in ("key_points","conclusions","todos","open_items"):notes[field].append(value)
    return format_minutes(notes) if changed else text
