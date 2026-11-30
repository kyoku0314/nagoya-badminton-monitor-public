"""Offline guard. Storage and notification adapters must be supplied explicitly."""
import json
from pathlib import Path
import os
from smart_simulation import topup_controller

class Journal:
    def __init__(self,path):
        self.path=Path(path)
    def load(self):
        obj=json.loads(self.path.read_text())
        if not isinstance(obj,dict) or set(obj)!={"pending"}:
            raise ValueError("Invalid journal")
        return obj
    def save(self,obj):
        tmp=self.path.with_suffix(".tmp")
        with tmp.open("w") as f:
            json.dump(obj,f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp,self.path)
        fd=os.open(self.path.parent,os.O_RDONLY)
        try: os.fsync(fd)
        finally: os.close(fd)

def guarded_topup(journal,key,read_history,query_free,submit_one,notify,lock,limit):
    # Lock must cover all callers sharing the same durable store.
    if not lock.acquire(blocking=False):
        return "STOP_BUSY"
    try:
        data=journal.load()
        if data["pending"] is not None:
            pending=data["pending"]
            # Counts alone cannot prove which request succeeded. Never unlock automatically.
            observed=read_history() if pending["key"]==key else None
            notify(f"⚠️ 预约状态锁定｜官网记录核对：{observed}｜需人工确认，禁止重试")
            return "STOP_LOCKED"
        from threading import Lock
        before=None
        def read():
            nonlocal before
            n=read_history()
            if type(n) is not int or n<0:
                raise ValueError("Invalid history")
            pending=journal.load()["pending"]
            if pending is not None:
                if pending["key"]!=key or n!=pending["before"]+1 or not pending["ack"]:
                    raise ValueError("Unconfirmed submission")
                journal.save({"pending":None})
            before=n
            return n
        def submit():
            journal.save({"pending":{"key":key,"before":before,"ack":False}})
            result=submit_one()
            if result=="SUCCESS":
                journal.save({"pending":{"key":key,"before":before,"ack":True}})
            return result
        return topup_controller(read,query_free,submit,notify,Lock(),limit)
    except Exception:
        notify("⚠️ 持久化状态或预约记录异常｜禁止预约及重试")
        return "STOP_LOCKED"
    finally:
        lock.release()
