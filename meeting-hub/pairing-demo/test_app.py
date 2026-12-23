from fastapi.testclient import TestClient
from app import build_apps, COOKIE
def test_pairing():
    time=[0]; admin,guest=build_apps("test@example.invalid","https://owner.test","https://guest.test",lambda:time[0])
    a=TestClient(admin,base_url="https://owner.test")
    g=TestClient(guest,base_url="https://guest.test")
    owner={"Tailscale-User-Login":"test@example.invalid","Origin":"https://owner.test"}
    phone={"Origin":"https://guest.test"}
    assert a.get("/").status_code==403
    assert a.get("/",headers=owner).status_code==200
    assert g.get("/api/status").status_code==404
    assert g.post("/api/invite",json={},headers=owner).status_code==404
    assert a.post("/api/invite",json={},headers={"Tailscale-User-Login":"test@example.invalid"}).status_code==403
    assert g.get("/api/meeting").status_code==401
    def create():
        r=a.post("/api/invite",json={},headers=owner);assert r.status_code==200
        d=r.json();assert d["url"]=="https://guest.test/#"+d["invite"];assert d["qr"].startswith("data:image/svg+xml;base64,");return d
    d=create()
    assert g.post("/api/redeem",json={"invite":d["invite"],"code":d["code"]}).status_code==403
    r=g.post("/api/redeem",json={"invite":d["invite"],"code":d["code"],"name":"測試手機"},headers={**phone,"User-Agent":"Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Version/18.0 Mobile Safari/604.1"}); assert r.status_code==200
    info=next(row["device"] for row in a.get("/api/status",headers=owner).json() if row["invite"]==d["invite"])
    assert info["name"]=="測試手機" and info["device"]=="iPhone" and info["system"]=="iOS" and info["browser"]=="Safari" and info["paired_at"]
    assert set(info)=={"name","device","system","browser","paired_at"}
    assert g.get("/api/status").status_code==404
    assert "測試手機" not in g.get("/api/meeting").text
    cookie=r.headers["set-cookie"];assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=strict" in cookie
    assert g.get("/api/meeting").json()["demo"] is True
    assert g.post("/api/redeem",json={"invite":d["invite"],"code":d["code"]},headers=phone).status_code==401
    assert a.post("/api/revoke",json={"invite":d["invite"]},headers=owner).status_code==200
    assert g.get("/api/meeting").status_code==401
    d=create();wrong=f"{(int(d['code'])+1)%1_000_000:06d}"
    for _ in range(5): assert g.post("/api/redeem",json={"invite":d["invite"],"code":wrong},headers=phone).status_code==401
    assert g.post("/api/redeem",json={"invite":d["invite"],"code":d["code"]},headers=phone).status_code==401
    d=create();time[0]+=301
    assert g.post("/api/redeem",json={"invite":d["invite"],"code":d["code"]},headers=phone).status_code==401
    d=create();assert g.post("/api/redeem",json={"invite":d["invite"],"code":d["code"]},headers=phone).status_code==200
    time[0]+=3601;assert g.get("/api/meeting").status_code==401
    assert g.get("/").headers["cache-control"]=="no-store"
    assert g.get("/").headers["referrer-policy"]=="no-referrer"
