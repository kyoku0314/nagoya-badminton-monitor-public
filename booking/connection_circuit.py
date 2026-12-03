"""Read-only diagnostic circuit breakers; persisted in coverage cache."""
import time

class CircuitOpen(RuntimeError):
    pass

class Circuit:
    def __init__(self, coverage, channel, save=lambda:None, clock=time.time):
        self.state=coverage.setdefault("_connection_circuits",{}).setdefault(channel,{})
        self.channel=channel
        self.save=save
        self.clock=clock
    def allow(self):
        until=self.state.get("until",0)
        if until>self.clock():
            print("CIRCUIT OPEN",self.channel,flush=True)
            return False
        if until:
            print("CIRCUIT HALF OPEN",self.channel,flush=True)
        return True
    def success(self):
        if self.state.get("until"): print("CIRCUIT RECOVERED",self.channel,flush=True)
        self.state.update(streak=0,until=0)
        self.save()
    def failure(self, timeout):
        if not timeout:
            if not self.state.get("until"): self.state["streak"]=0
            self.save()
            return
        self.state["streak"]=self.state.get("streak",0)+1
        if self.state["streak"]>=2 or self.state.get("until"):
            self.state["until"]=self.clock()+300
            print("CIRCUIT TRIPPED",self.channel,flush=True)
        self.save()

def selftest():
    t=[1000]
    data={}
    a=Circuit(data,"mobile",clock=lambda:t[0])
    b=Circuit(data,"desktop",clock=lambda:t[0])
    a.failure(True)
    assert a.allow()
    a.failure(True)
    assert not a.allow() and b.allow()
    a=Circuit(data,"mobile",clock=lambda:t[0])
    assert not a.allow()
    t[0]+=300
    assert a.allow()
    a.failure(True)
    assert not a.allow()
    t[0]+=300
    assert a.allow()
    a.success()
    assert a.allow() and a.state["streak"]==0
    print("OFFLINE CIRCUIT SAFETY PASSED",flush=True)
