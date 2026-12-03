"""Read-only diagnostic circuit breakers; persisted in coverage cache."""
import time

class CircuitOpen(RuntimeError):
    pass

class Circuit:
    def __init__(self, coverage, channel, save=lambda:None, clock=time.time, simulated=False):
        self.state=coverage.setdefault("_connection_circuits",{}).setdefault(channel,{})
        self.channel=channel
        self.save=save
        self.clock=clock
        self.prefix="OFFLINE SIMULATED CIRCUIT" if simulated else "LIVE CIRCUIT"
    def allow(self):
        until=self.state.get("until",0)
        if until>self.clock():
            print(self.prefix+" OPEN",self.channel,flush=True)
            return False
        if until:
            print(self.prefix+" HALF OPEN",self.channel,flush=True)
        return True
    def success(self):
        if self.state.get("until"): print(self.prefix+" RECOVERED",self.channel,flush=True)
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
            print(self.prefix+" TRIPPED",self.channel,flush=True)
        self.save()

def selftest():
    t=[1000]
    data={}
    a=Circuit(data,"mobile",clock=lambda:t[0],simulated=True)
    b=Circuit(data,"desktop",clock=lambda:t[0],simulated=True)
    a.failure(True)
    assert a.allow()
    a.failure(True)
    assert not a.allow() and b.allow()
    a=Circuit(data,"mobile",clock=lambda:t[0],simulated=True)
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
