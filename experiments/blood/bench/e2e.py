from drive import *
import statistics as st
from concurrent.futures import ThreadPoolExecutor
N=300
def bl(b,mode,n):
    o=subprocess.run(["docker","exec","-w","/w","sqlery_bl","/w/claimer",b.url+"?sslmode=disable",mode,str(n)],capture_output=True,text=True)
    if o.returncode: raise SystemExit(f"{o.returncode} {o.stderr} {o.stdout}")
    return json.loads(o.stdout)
def check(b,n):
    rows=b.q("select status,count(*) from sqlery_job_history group by 1"); left=b.q("select (select count(*) from sqlery_queued_job),(select count(*) from sqlery_job_ready),(select count(*) from sqlery_job_attempt where finished_at is null),(select count(*) from sqlery_job_attempt),(select count(distinct job_id) from sqlery_job_attempt)")[0]
    assert rows==[("success",n)] and left==(0,0,0,n,n),(rows,left)
R=collections.defaultdict(list)
for r in range(3):
    for W in (1,4):
        for arm in (("today","blood") if r%2 else ("blood","today")):
            b=Bench("standalone","pg"); b.enqueue(N)
            if arm=="blood":
                with ThreadPoolExecutor(W) as ex: ds=list(ex.map(lambda _:bl(b,"serve",N),range(W)))
                rate=N/(max(d["ms"] for d in ds)/1e3)
            else:
                ps=[b.worker() for _ in range(W)]
                b.wait(20); t=time.time(); k=b.done(); b.wait(N); rate=(N-k)/(time.time()-t); b.stop(ps)
            check(b,N); R[W,arm].append(rate); b.drop()
for k,v in sorted(R.items()): print(k,"jobs/s median %.1f (%.1f-%.1f)"%(st.median(v),min(v),max(v)))
b=Bench("standalone","pg"); b.enqueue(400)
ps=[b.worker()]; 
with ThreadPoolExecutor(3) as ex: ds=list(ex.map(lambda _:bl(b,"serve",400),range(3)))
b.wait(400); b.stop(ps); check(b,400); print("mixed: 400 jobs, each run once; blood did",[d["jobs"] for d in ds]); b.drop()
b=Bench("standalone","pg"); b.enqueue(3,par=False)
o=subprocess.run(["docker","exec","sqlery_bl","/w/claimer",b.url+"?sslmode=disable","serve","3"],capture_output=True,text=True); print("non-parallel:",o.returncode,o.stderr.strip(),b.q("select count(*) from sqlery_job_ready"),b.q("select count(*) from sqlery_job_attempt")); b.drop()
