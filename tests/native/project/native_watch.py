"""Looks at the native engine as a daemon or a dashboard does: options as JSON on stdin (the
seconds from now of each look, and configuration), the report on stdout."""

import json
import sys
from datetime import timedelta


def main(options: dict) -> dict:
    from sqlery.core import worker_runner

    worker_runner.setup_project(create_schema=False)
    from sqlery.compat import is_django_mode, set_config
    from sqlery.core import engine_watch

    for name, value in options.get("config", {}).items():
        if is_django_mode():
            from django.conf import settings

            settings.DJANGO_SQL_JOBS[name] = value
        else:
            set_config(name, value)
    if "reset" in options:
        return {"nodes": engine_watch.reset(options["reset"])}
    watch, now = engine_watch.Watch(), engine_watch.utcnow()
    for seconds in options.get("looks", [0]):
        watch.look(now + timedelta(seconds=seconds))
    return engine_watch.build_report()


if __name__ == "__main__":
    print("\n=>" + json.dumps(main(json.load(sys.stdin))))
