import bench_setup,sys,time,json
from sqlery.compat import get_backend
from sqlery.core.attempts import attempt_of
b=get_backend(); mode,n=sys.argv[1],int(sys.argv[2])
def go(n):
    k=0
    while k<n:
        j=b.claim_job(["default"],"trigger-b")
        if j is None: break
        if mode=="both": b.mark_job_success(j.id,output="",expected_version=j.version,attempt=attempt_of(j))
        k+=1
    return k
go(20)   # warm up: imports, pool, prepared statements
t=time.perf_counter(); c=time.process_time(); k=go(n)
print(json.dumps({"jobs":k,"ms":(time.perf_counter()-t)*1e3,"cpu":(time.process_time()-c)*1e3}))
