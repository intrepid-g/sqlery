import json,os,re,sys,time,uuid
from datetime import datetime,timezone
import psycopg
PREP=sys.argv[3]=='prepared'
Q={k:re.sub(r"\$\d+","%s",v.replace("%","%%")) for k,v in json.load(open("../blood/proto/q.json")).items()}
O={k:[int(x) for x in re.findall(r"\$(\d+)",v)] for k,v in json.load(open("../blood/proto/q.json")).items()}
c=psycopg.connect(os.environ["DBURL"],autocommit=True); cur=c.cursor()
def run(k,*p): return cur.execute(Q[k],[p[i-1] for i in O[k]],prepare=PREP)
def x(s): cur.execute(s,prepare=False)
def open_tx(): x(";"); x("BEGIN")
def claim():
    now=datetime.now(timezone.utc); open_tx()
    e=run("next","default",now,1).fetchone()
    if e is None: x("COMMIT"); return None
    slot,i,_,_,created,_=e
    j=run("job",i,created).fetchone(); assert j[5]=="queued" and j[10] and not j[15] and not j[18] and j[21] is None
    assert run("running",i,1).fetchone() is None
    assert run("dele",slot,i).rowcount==1
    assert run("lock",i,created).fetchone()==("queued",j[24])
    assert run("running",i,1).fetchone() is None
    tok=str(uuid.uuid4()); a=run("open",i,tok,None,1,None,now,None,None,"raw").fetchone()[0]
    x("COMMIT"); return i,j[24],a,tok,now
def complete(i,v,a,tok,at):
    open_tx(); run("jobid",i).fetchone(); run("attempt",i).fetchone(); x("COMMIT" if PREP else "ROLLBACK")
    open_tx(); now=datetime.now(timezone.utc)
    run("jobid",i).fetchone(); run("attempt",i).fetchone()
    assert run("close",now,"success",a,tok).rowcount==1
    assert run("lock2",i,v).fetchone()
    runs=json.dumps([{"attempt_number":0,"started_at":at.isoformat(),"finished_at":now.isoformat(),"status":"success","duration":(now-at).total_seconds(),"output":"","error":""}])
    assert run("hist","success",1,None,1,runs,None,at,now,(now-at).total_seconds(),"",i,v).fetchone()
    assert run("deljob",i,v).rowcount==1
    run("strag",now,"success",i); x("COMMIT")
    open_tx(); run("blocked",i).fetchall(); x("COMMIT" if PREP else "ROLLBACK")
    open_tx(); run("jobid",i).fetchone(); assert run("histid",i).fetchone(); x("COMMIT" if PREP else "ROLLBACK")
mode,n=sys.argv[1],int(sys.argv[2])
def go(n):
    k=0
    while k<n:
        j=claim()
        if j is None: break
        if mode=="both": complete(*j)
        k+=1
    return k
go(20); t=time.perf_counter(); p=time.process_time(); k=go(n)
print(json.dumps({"jobs":k,"ms":(time.perf_counter()-t)*1e3,"cpu":(time.process_time()-p)*1e3}))
