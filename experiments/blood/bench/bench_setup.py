"""Shared setup: MODE=django|standalone, DBURL=postgresql://.. or sqlite path, TIMELOG=dir for SQL timing."""
import atexit, collections, json, os, re, time
MODE=os.environ["MODE"]; DBURL=os.environ["DBURL"]; PG=DBURL.startswith("postgres")
NOTIFY=os.environ.get("NOTIFY","1")=="1"
OPTS={"TRIGGER_MODE":"daemon","ENABLE_DAEMON":False,"WORKER_QUEUES":["default"],"WORKER_ALIVE_TIMEOUT":float(os.environ.get("ALIVE","30")),"WORKER_POLL_INTERVAL":float(os.environ.get("POLL","5")),"SQLERY_PG_NOTIFY":NOTIFY and PG}
if MODE=="django":
    import django
    from django.conf import settings
    from urllib.parse import urlparse
    if PG:
        b=urlparse(DBURL); db={"ENGINE":"django.db.backends.postgresql","NAME":b.path[1:],"USER":b.username,"PASSWORD":b.password or "","HOST":b.hostname,"PORT":b.port or 5432}
    else: db={"ENGINE":"django.db.backends.sqlite3","NAME":DBURL}
    settings.configure(DATABASES={"default":db},INSTALLED_APPS=["sqlery.django_sqlery"],USE_TZ=True,DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",SECRET_KEY="x",DJANGO_SQL_JOBS=OPTS,BASE_DIR=os.getcwd())
    django.setup()
else:
    from sqlery.compat import initialize
    initialize(database_url=DBURL.replace("postgresql://","postgresql+psycopg://") if PG else "sqlite:///"+DBURL,max_workers=0,enable_daemon=False)
    from sqlery.compat import set_config
    for k,v in OPTS.items(): set_config(k,v)
if os.environ.get("TIMELOG"):
    D=os.environ["TIMELOG"]
    def rec(sql,dt):
        with open(f"{D}/{os.getpid()}.sql","a") as f: f.write(json.dumps([time.time(),dt,re.sub(r"\s+"," ",str(sql))[:400]])+"\n")
    if PG:
        import psycopg
        def wrap(cls,name):
            o=getattr(cls,name)
            def w(self,*a,**k):
                t=time.perf_counter()
                try: return o(self,*a,**k)
                finally: rec(a[0] if a else name.upper(),time.perf_counter()-t)
            setattr(cls,name,w)
        wrap(psycopg.Cursor,"execute"); wrap(psycopg.Connection,"commit"); wrap(psycopg.Connection,"rollback")
