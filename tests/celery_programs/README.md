Short Celery programs, written for Celery 5.5. `tests/test_compat_celery_programs.py` copies them,
replaces `from celery` with `from sqlery.compat.celery`, changes nothing else, and runs them with a
real sqlery worker.
