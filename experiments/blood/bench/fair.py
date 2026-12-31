from seq import *
import statistics as st
N,R=int(os.environ.get("N","300")),int(os.environ.get("ROUNDS","3")); T=collections.defaultdict(list); shapes={}
def norm(b):
    # every history column of one job, with ids, times and pids reduced to "set / not set"
    c=psycopg.connect(b.url); cur=c.execute("select * from sqlery_job_history order by created_at limit 1"); n=[d[0] for d in cur.description]; v=dict(zip(n,cur.fetchone()))
    assert v["duration_seconds"]>0; c.close()
    r=v["runs"]; r=json.loads(r) if isinstance(r,str) else r; v["runs"]=[{k:(type(y).__name__ if k in("started_at","finished_at","duration") else y) for k,y in x.items()} for x in r]
    for k in ("id","created_at","started_at","finished_at","scheduled_at","worker_pid","child_pid","duration_seconds"): v[k]=v[k] is not None
    return v
for r in range(R):
    for mode in ("claim","both"):
        for a in ARMS[r%5:]+ARMS[:r%5]:
            b=Bench("standalone","pg"); b.enqueue(N+30); d=run_arm(b,a,mode,N); assert d["jobs"]==N
            T[mode,a].append((d["ms"]/N,d["cpu"]/N))
            if mode=="both" and a not in shapes: shapes[a]=norm(b)
            b.drop()
print(f"{N} jobs x {R} rounds, median (min-max) ms per job")
for m in ("claim","both"):
    for a in ARMS:
        w,c=zip(*T[m,a]); print(f"{m:6}{a:17} wall {st.median(w):6.2f} ({min(w):.2f}-{max(w):.2f})  CPU {st.median(c):6.2f} ({min(c):.2f}-{max(c):.2f})")
for a in ARMS[1:]:
    diff={k:(shapes["python"][k],shapes[a][k]) for k in shapes[a] if shapes[a][k]!=shapes["python"][k]}; print("history row vs today:",a,diff or "same")
