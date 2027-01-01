def noop(): return None
import os,time
def excl():
    # true mutual-exclusion probe: O_EXCL file held while the body runs
    p=os.environ["EXCL"]
    try: fd=os.open(p,os.O_CREAT|os.O_EXCL)
    except FileExistsError: raise RuntimeError("OVERLAP")
    try: time.sleep(0.03)
    finally: os.close(fd); os.unlink(p)
def flk():
    import fcntl
    f=open(os.environ["EXCL"],"w")
    try: fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except OSError: raise RuntimeError("OVERLAP")
    time.sleep(0.03)
