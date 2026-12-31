"""The reference worker: today's ``sqlery.core.worker_runner``, unchanged, in both modes."""

import os


def main() -> None:
    from sqlery.core import worker_runner

    if "DJANGO_SETTINGS_MODULE" not in os.environ:
        import parity_standalone

        parity_standalone.configure()
    worker_runner.main()


if __name__ == "__main__":
    main()
