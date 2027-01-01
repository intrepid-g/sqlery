import bench_setup, os, json, time, atexit
from sqlery.core.worker import WorkerProcess
import sqlery.core.worker as W, sqlery.core.claiming as C, sqlery.core.db_resilience as D
from sqlery.compat import get_backend
P=os.environ.get("PATCH","").split(","); be=get_backend(); B=type(be)
if "nodispose" in P:
    o=D._install_standalone_pg_settings
    def f(s):
        from sqlery.fastapi_sqlery.database import get_engine
        if getattr(get_engine(),"_sqlery_pg_guard_installed",False) and D._standalone_session_settings==s: return
        o(s)
    D._install_standalone_pg_settings=f
if "dsn" in P:
    from sqlery.core.pg_notify import resolve_pg_dsn
    g=W.get_config; W.get_config=lambda k,d=None:(resolve_pg_dsn() if k=="DATABASE_URL" else g(k,d))
if "stopearly" in P and bench_setup.MODE=="django":
    # once a queue's lock is unavailable, leave its non-parallel jobs out of this claim scan
    oa=B.acquire_tag_locks; ql=C.queue_locked; oc=B.get_claimable_jobs; ocl=B.claim_job
    st={"b":False}
    def acq(s,tags):
        r=oa(s,tags)
        if r is False and any(t.startswith(C.QUEUE_LOCK_PREFIX) for t in tags): st["b"]=True
        return r
    def qq(*a,**k):
        r=ql(*a,**k)
        if r: st["b"]=True
        return r
    def gc(s,*a,**k): return [] if st["b"] else oc(s,*a,**k)
    def cl(s,*a,**k): st["b"]=False; return ocl(s,*a,**k)
    B.acquire_tag_locks=acq; C.queue_locked=qq; B.get_claimable_jobs=gc; B.claim_job=cl
if os.environ.get("CLAIMLOG"):
    n={"pages":0,"lockfail":0,"qlocked":0}
    def cnt(o,k,pred=lambda r:True):
        def w(*a,**kw):
            r=o(*a,**kw); n[k]+=bool(pred(r)); return r
        return w
    B.get_claimable_jobs=cnt(B.get_claimable_jobs,"pages"); B.acquire_tag_locks=cnt(B.acquire_tag_locks,"lockfail",lambda r:r is False); C.queue_locked=cnt(C.queue_locked,"qlocked")
    oj=B.claim_job; F=open(os.environ["CLAIMLOG"]+f".{os.getpid()}","a",buffering=1)
    def cj(*a,**k):
        for x in n: n[x]=0
        t=time.perf_counter(); r=None; e=None
        try: r=oj(*a,**k); return r
        except Exception as ex: e=type(ex).__name__; raise
        finally: F.write(json.dumps([time.time(),(time.perf_counter()-t)*1e3,bool(r),dict(n),e])+"\n")
    B.claim_job=cj
    on=WorkerProcess._wait_for_notify
    def wn(s):
        t=time.perf_counter(); r=on(s); F.write(json.dumps(["wait",(time.perf_counter()-t)*1e3,bool(r)])+"\n"); return r
    WorkerProcess._wait_for_notify=wn
WorkerProcess(queues=["default"]).run()
