"""Read-only history and remote synthetic lock test. No booking imports."""
import os,json,urllib.request,sys
from pathlib import Path
def call(action,body):
    url=os.environ["GUARD_URL"].rstrip("/")
    if not url.startswith("https://"):
        raise ValueError("HTTPS required")
    req=urllib.request.Request(url+action,data=json.dumps(body).encode(),headers={"Authorization":"Bearer "+os.environ["GUARD_TOKEN"],"Content-Type":"application/json"})
    with urllib.request.urlopen(req,timeout=20) as r:
        return json.load(r)
def notify(message):
    req=urllib.request.Request(os.environ["DISCORD_WEBHOOK_URL"],data=json.dumps({"content":message,"allowed_mentions":{"parse":[]}}).encode(),headers={"Content-Type":"application/json"})
    with urllib.request.urlopen(req,timeout=20): pass
def main():
    cfg=json.loads(Path(__file__).with_name("config.json").read_text())
    if cfg["mode"]!="OFF" or cfg["single_live_test_enabled"] is not False or os.getenv("BOOKING_SUBMIT")!="NO" or os.getenv("BOOKING_MODE")!="OFF":
        raise ValueError("Unsafe configuration")
    from history import read_history
    counts=read_history()
    print("Official history read-only verified; sessions:",len(counts))
    body={"id":"test-"+os.environ["TEST_ID"],"before":0}
    if sys.argv[1]=="begin":
        assert call("/begin",body)["accepted"] is True
        print("Synthetic pending state saved")
    else:
        assert call("/status",body)["state"]["phase"]=="pending"
        assert call("/begin",body)["accepted"] is False
        notify("🧪 跨运行模拟安全锁定｜官网预约表只读核对成功｜重复请求已阻止｜未真实预约")
        print("Cross-run duplicate blocked")
if __name__=="__main__":
    main()
