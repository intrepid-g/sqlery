"""Fail unless every arm sends the same statements, in the same order, as today's Python."""
from drive import *
def run_arm(b,arm,mode,n):
    name,_,prep=arm.partition("-")
    if name=="blood": o=subprocess.run(["docker","exec","-w","/w","sqlery_bl","bash","-c",f"TIMEFORMAT='%U %S'; time /w/claimer '{b.url}?sslmode=disable' {mode} {n} {prep}"],capture_output=True,text=True)
    else: o=subprocess.run([PY,S+"/"+{"python":"arm_py.py","raw":"arm_raw.py"}[name],mode,str(n),prep],cwd=S,env=b.env,capture_output=True,text=True)
    if o.returncode: raise SystemExit(f"{arm}: {o.stderr[-1500:]}")
    d=json.loads(o.stdout.splitlines()[-1])
    if name=="blood": d["cpu"]=sum(map(float,o.stderr.split()[-2:]))*1e3
    return d
def seq(arm):
    b=Bench("standalone","pg"); b.enqueue(60); admin(f"ALTER DATABASE {b.name} SET log_statement='all'"); run_arm(b,arm,"both",15)
    time.sleep(.5); L=subprocess.run("docker logs sqlery_bl_pg 2>&1",shell=True,capture_output=True,text=True).stdout
    out=[]
    for r in re.split(r"\n(?=\w*\|\d*\|)",L):
        m=re.match(re.escape(b.name)+r"\|(\d+)\|LOG:\s+(statement|execute (\S+)): (.*)",r,re.S)
        if m: out.append((m[3],re.sub(r"\s+"," ",m[4]).strip()))
    b.drop(); i=[k for k,x in enumerate(out) if x[1].startswith("SELECT sqlery_job_ready.slot")]
    return out[i[-3]:i[-2]]
ARMS=["python","raw-unprepared","raw-prepared","blood-unprepared","blood-prepared"]
if __name__=="__main__":
    want=None
    for a in ARMS:
        got=seq(a); sql=[s for _,s in got]; named=sum(1 for n,_ in got if n and n!="<unnamed>")
        want=want or sql
        print(f"{a:17} {len(sql)} statements, {named} prepared, identical to today: {sql==want}")
        if sql!=want:
            for x,y in zip(want,sql):
                if x!=y: print("  today:",x[:300]); print("  this :",y[:300]); break
