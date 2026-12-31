import resource
from drive import *
import statistics as st
N=int(sys.argv[1]); R=int(sys.argv[2]); BL=S+"/../blood/proto/claimer"
res=collections.defaultdict(list)
def pgcpu():
    return 0
for r in range(R):
    for mode in ("claim","both"):
        arms=["python","raw","blood"]; arms=arms[r%3:]+arms[:r%3]
        for arm in arms:
            b=Bench("standalone","pg"); b.enqueue(N+40)
            if arm=="blood":
                q0=resource.getrusage(resource.RUSAGE_CHILDREN)
                o=subprocess.run(["docker","exec","-e","X=1","sqlery_bl","sh","-c",f"cat /proc/uptime >/dev/null; TIMEFORMAT='%U %S'; bash -c 'TIMEFORMAT=\"%U %S\"; time /w/claimer \"{b.url}?sslmode=disable\" {mode} {N+20}'"],capture_output=True,text=True)
                if o.returncode: raise SystemExit(o.stderr+o.stdout)
                d=json.loads(o.stdout); u,s=map(float,o.stderr.split()[-2:]); d["cpu"]=(u+s)*1e3; k=d["jobs"]
            else:
                f={"python":"arm_py.py","raw":"arm_raw.py"}[arm]
                o=subprocess.run([PY,S+"/"+f,mode,str(N)],cwd=S,env=b.env,capture_output=True,text=True)
                if o.returncode: raise SystemExit(o.stderr[-2000:])
                d=json.loads(o.stdout.splitlines()[-1])
            if mode=="both":
                h=b.done(); assert h>=d["jobs"],(arm,h,d)
                left=b.q("select count(*) from sqlery_job_attempt where finished_at is null")[0][0]; assert left==0
            res[mode,arm].append((d["ms"]/d["jobs"],d["cpu"]/d["jobs"])); b.drop()
print(f"{N} jobs x {R} rounds; median ms per job (min-max)")
for (m,a),v in sorted(res.items()):
    w=[x[0] for x in v]; c=[x[1] for x in v]
    print(f"{m:6} {a:7} wall {st.median(w):6.2f} ({min(w):.2f}-{max(w):.2f})   client CPU {st.median(c):6.3f} ({min(c):.3f}-{max(c):.3f})")
