"""Warm worker: one JSON job per line on stdin, one JSON result per line on stdout."""
import importlib, json, sys
out, sys.stdout = sys.stdout, sys.stderr  # a job's print() must not reach the protocol
cache = {}
for line in sys.stdin:
    job = json.loads(line)
    try:
        path = job["task"]
        if path not in cache:
            mod, name = path.rsplit(".", 1); cache[path] = getattr(importlib.import_module(mod), name)
        kw = job["kwargs"] or {}; args = kw.pop("_args", [])
        r = cache[path](*args, **kw)
        out.write(json.dumps({"ok": True, "output": "" if r is None else str(r)}) + "\n")
    except Exception as e:
        out.write(json.dumps({"ok": False, "error": repr(e)}) + "\n")
    out.flush()
