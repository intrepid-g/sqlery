"""Check that this machine is the one the tests expect, before any test runs (tests/ci.sh check).

A wrong database, Python or Django, or a run inside Docker that should be outside, otherwise shows
only after the whole suite: as skipped tests or as a long wait. Only what is set is checked:

    EXPECT_PYTHON=3.13  EXPECT_DJANGO=6.1  EXPECT_POSTGRES=15  EXPECT_DOCKER=0 (or 1)

EXPECT_POSTGRES needs SQLERY_TEST_PG_URL, and the server must answer within five seconds.
"""

import os
import sys
from pathlib import Path


def in_docker() -> bool:
    """True inside a Docker or Podman container."""
    return Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


def postgres_version(url: str) -> str:
    """The major version of the server at ``url``; raises when it does not answer."""
    import psycopg

    with psycopg.connect(url, connect_timeout=5) as connection:
        return str(connection.info.server_version // 10000)


def problems(env: dict[str, str]) -> list[str]:
    """What differs from the EXPECT_* variables in ``env``, one sentence each."""
    found = []

    def compare(name: str, expected: str | None, actual: str) -> None:
        if expected and expected != actual:
            found.append(f"{name} is {actual}, but this run expects {expected}.")

    compare("Python", env.get("EXPECT_PYTHON"), "{}.{}".format(*sys.version_info))
    if env.get("EXPECT_DJANGO"):
        import django

        compare("Django", env["EXPECT_DJANGO"], "{}.{}".format(*django.VERSION))
    if env.get("EXPECT_DOCKER") in ("0", "1") and (env["EXPECT_DOCKER"] == "1") != in_docker():
        found.append(
            "This runs inside a container, but it should run directly on the machine."
            if in_docker()
            else "This runs directly on the machine, but it should run in Docker (make test-docker)."
        )
    if env.get("EXPECT_POSTGRES"):
        url = env.get("SQLERY_TEST_PG_URL")
        if not url:
            found.append("SQLERY_TEST_PG_URL is not set: every PostgreSQL test would be skipped.")
        else:
            try:
                compare("PostgreSQL", env["EXPECT_POSTGRES"], postgres_version(url))
            except Exception as error:  # whatever the reason, the tests cannot use this server
                found.append(f"PostgreSQL does not answer: {error}")
    return found


if __name__ == "__main__":
    wrong = problems(dict(os.environ))
    for problem in wrong:
        print(f"PREFLIGHT FAILED: {problem}")
    if not wrong:
        print("Preflight: the environment is the expected one.")
    sys.exit(bool(wrong))
