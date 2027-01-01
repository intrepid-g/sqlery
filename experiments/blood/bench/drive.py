import glob,json,os,re,signal,sqlite3,subprocess,sys,time,collections,shutil,uuid
R2=os.environ.get('SRC',os.path.abspath(os.path.dirname(os.path.abspath(__file__))+'/../../..')); S=os.path.dirname(os.path.abspath(__file__)); PY=os.environ.get("PYTHON",sys.executable); IP=os.environ.get("PGIP","127.0.0.1:55916")
import psycopg
def admin(q):
    with psycopg.connect(f"postgresql://postgres:x@{IP}/postgres",autocommit=True) as c: return c.execute(q).fetchall() if q.startswith("SELECT") else c.execute(q)
TCK=os.sysconf("SC_CLK_TCK")
def children(p):
    r=[p]
    for t in glob.glob(f"/proc/{p}/task/*/children"):
        for c in open(t).read().split(): r+=children(int(c))
    return r
def cpu(p):
    f=open(f"/proc/{p}/stat").read().rsplit(")",1)[1].split(); return (int(f[11])+int(f[12]))/TCK
def pss(p):
    m=re.search(r"^Pss:\s+(\d+)",open(f"/proc/{p}/smaps_rollup").read(),re.M); return int(m[1])/1024
class Bench:
    def __init__(s,mode,db,**env):
        s.pg=db=="pg"; s.mode=mode
        s.name="p"+uuid.uuid4().hex[:8]
        if s.pg: admin(f"CREATE DATABASE {s.name}"); s.url=f"postgresql://postgres:x@{IP}/{s.name}"
        else: s.url=f"{S}/{s.name}.sqlite3"
        s.env={**os.environ,"MODE":mode,"DBURL":s.url,"PYTHONPATH":f"{R2}/src:{S}",**env}
        s.py("import bench_setup"+("\nfrom django.core.management import call_command\ncall_command('migrate',verbosity=0)" if mode=="django" else ""))
    def py(s,code,**e):
        r=subprocess.run([PY,"-c",code],cwd=S,env={**s.env,**e},capture_output=True,text=True)
        if r.returncode: raise SystemExit(r.stderr[-3000:])
        return r.stdout
    def q(s,sql):
        if s.pg:
            with psycopg.connect(s.url,autocommit=True) as c: return c.execute(sql).fetchall()
        c=sqlite3.connect(s.url,timeout=30)
        try: return c.execute(sql).fetchall()
        finally: c.close()
    def done(s): return s.q("SELECT count(*) FROM sqlery_job_history")[0][0]
    def enqueue(s,n,par=True): return float(s.py(f"import bench_setup,time\nfrom sqlery import enqueue\nenqueue('noopmod.noop',allow_parallel={par})\nt=time.perf_counter()\nfor _ in range({n-1}): enqueue('noopmod.noop',allow_parallel={par})\nprint((time.perf_counter()-t)/{n-1}*1000)"))
    def worker(s,pre=(),**e):
        return subprocess.Popen([*pre,PY,S+"/worker_main.py"],cwd=S,env={**s.env,**e},stdout=subprocess.DEVNULL,stderr=open(S+"/worker.err","w"))
    def wait(s,n,t=180):
        end=time.time()+t
        while s.done()<n:
            if time.time()>end: raise TimeoutError(f"timeout {s.done()}/{n}")
            time.sleep(.05)
    def stop(s,ps):
        for p in ps: p.send_signal(signal.SIGTERM)
        for p in ps:
            try: p.wait(15)
            except subprocess.TimeoutExpired: p.kill()
    def drop(s):
        if s.pg: admin(f"DROP DATABASE {s.name} WITH (FORCE)")
        else:
            for f in glob.glob(s.url+"*"): os.remove(f)
