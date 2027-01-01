"""``python -m sqlery.native``: one worker process on the native engine.

The same as ``python -m sqlery.core.worker_runner`` with ``SQLERY_WORKER_ENGINE=native``.

    --bootstrap package.module:function   call it before sqlery is set up, here and in every
                                          process of the engine (standalone configuration)
    --strict                              exit with status 2 instead of using the Python worker
"""

import argparse
import os
import sys


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m sqlery.native")
    parser.add_argument("--bootstrap", metavar="MODULE:FUNCTION")
    parser.add_argument("--strict", action="store_true")
    options = parser.parse_args()

    from ..core import worker_runner
    from . import launch
    from .host import run_bootstrap

    os.environ[launch.ENGINE_ENV] = launch.ENGINE_NATIVE
    if options.bootstrap:
        os.environ[launch.BOOTSTRAP_ENV] = options.bootstrap
    run_bootstrap()
    worker_runner.setup_project()
    worker_runner.run_worker(strict_engine=options.strict)


if __name__ == "__main__":
    sys.exit(main())
