"""Rows written by sqlery's real backends, and the same values written by Blood: the stored bytes must not differ."""

import json
import random
import shutil
import sqlite3
import subprocess
import sys
import zoneinfo
from datetime import datetime, timezone
from pathlib import Path

import pytest


def stored(path, table, columns):
    c = sqlite3.connect(path)
    parts = ", ".join(f'typeof("{n}"), quote("{n}")' for n, _ in columns)
    rows = c.execute(f"SELECT {parts} FROM {table} ORDER BY id").fetchall()
    c.close()
    return rows


@pytest.mark.parametrize(
    "mode, engine, zone",
    [("standalone", "sqlite", []), ("django", "sqlite", []), ("libsql", "libsql", []), ("django", "sqlite", ["1", "America/New_York"]), ("django", "sqlite", ["0", "Europe/Dublin"]), ("libsql", "libsql", ["0", "America/New_York"])],
)
def test_blood_stores_what_python_stores(probe, tmp_path, mode, engine, zone):
    theirs, ours = tmp_path / "python.db", tmp_path / "blood.db"
    seed = random.randrange(2**32)
    print("seed", seed)
    done = subprocess.run([sys.executable, Path(__file__).parent / "rows_writer.py", mode, theirs, str(seed), *zone], cwd=tmp_path, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    tables = json.loads(done.stdout.splitlines()[-1])
    c = sqlite3.connect(theirs)
    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    c.close()
    shutil.copy(theirs, ours)
    django = {"writer": "django", "use_tz": zone[:1] != ["0"], "zone": zone[1] if zone else "", "paths": list(zoneinfo.TZPATH)}
    options = {} if mode == "standalone" else django
    p = probe(engine, ours, **options)
    convert, kinds, cells = probe(), set(), 0
    for table, (columns, rows) in tables.items():
        p.run(f"DELETE FROM {table}")
        names, marks = ", ".join(f'"{n}"' for n, _ in columns), ", ".join("?" * len(columns))
        p.ask("begin", mode="immediate")
        for row in rows:
            row = [["json", convert.ask("convert", what="json", text=v[1])["out"]] if v and v[0] == "json" else v for v in row]
            assert p.run(f"INSERT INTO {table} ({names}) VALUES ({marks})", *row)["affected"] == 1
        p.ask("commit")
        want, got = stored(theirs, table, columns), stored(ours, table, columns)
        assert len(want) == len(rows) == 200
        for w, g in zip(want, got, strict=True):
            for (name, _), i in zip(columns, range(0, len(w), 2)):
                assert g[i : i + 2] == w[i : i + 2], (table, name)
                cells += 1
        kinds |= {k for _, k in columns}
        # And back: Blood reads Python's timestamps as Python does.
        reader = probe(engine, theirs, **options)
        for name in [n for n, k in columns if k == "time"]:
            i = [n for n, _ in columns].index(name)
            reader.send("times", sql=f"SELECT {name} FROM {table} ORDER BY id")
            for got, row in zip(json.loads(reader.process.stdout.readline()), rows, strict=True):
                assert (got is None) == (row[i] is None)
                if got and row[i][0] == "local":
                    assert got[1] == int(row[i][1])
                elif got:
                    assert got[0] == (datetime.fromisoformat(row[i][1]) - datetime(1970, 1, 1, tzinfo=timezone.utc)) // datetime.resolution
    assert kinds == {"json", "time", "bool", "float", "int", "uuid", "text"}
    print(f"{mode} {zone}: {cells} cells identical")
