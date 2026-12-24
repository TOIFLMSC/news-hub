"""Trusted pull-cd adapter for News Hub and its single SQLite database."""

import argparse
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

DATABASE = "news.sqlite3"
TABLES = ("sources", "posts", "ratings", "jobs", "worker_state")
SCHEMA_VERSION = 1
BOOTSTRAP_ID = 0x4E485530  # NHU0, only for the verified first-install snapshot.


def runtime_python(release):
    return release / "runtime" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def app_command(release, *args):
    return [runtime_python(release), "-B", "-m", "news_hub", *args]


def stage(release):
    lock = release / "requirements.lock"
    wheels = release / "install-inputs"
    if not (release / "news_hub" / "__main__.py").is_file() or not any(wheels.glob("*.whl")):
        raise ValueError("incomplete News Hub release")
    # --no-index alone would still allow direct URLs or nested requirement files.
    for line in lock.read_text(encoding="utf-8").splitlines():
        pin = line.partition("#")[0].strip()
        if pin and not re.fullmatch(r"[A-Za-z0-9_.-]+==[A-Za-z0-9_.!+-]+", pin):
            raise ValueError("expected a pinned offline dependency")
    subprocess.run([sys.executable, "-I", "-B", "-m", "venv", release / "runtime"], check=True)
    pip = [
        runtime_python(release),
        "-I",
        "-B",
        "-m",
        "pip",
        "--isolated",
        "--disable-pip-version-check",
        "--no-cache-dir",
    ]
    subprocess.run(
        [
            *pip,
            "install",
            "--no-index",
            "--only-binary=:all:",
            "--no-deps",
            "--no-compile",
            "--find-links",
            wheels,
            "-r",
            lock,
        ],
        check=True,
    )
    subprocess.run([*pip, "check"], check=True)
    # Run the actual migration on disposable data, never the running database.
    with tempfile.TemporaryDirectory(dir=release) as scratch:
        folder = Path(scratch)
        bootstrap(folder / DATABASE)
        migrate(release, folder)


def check_files(path):
    for suffix in ("", "-wal", "-shm", "-journal"):
        item = path.with_name(path.name + suffix)
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"unsafe SQLite file: {item.name}")
        if suffix and not path.exists():
            raise ValueError("orphaned SQLite sidecar")


def connect(path, mode="ro", timeout=5):
    check_files(path)
    return sqlite3.connect(path.absolute().as_uri() + "?mode=" + mode, uri=True, timeout=timeout)


def verify(folder):
    with closing(connect(folder / DATABASE)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite integrity check failed")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("broken SQLite foreign keys")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        marker = db.execute("PRAGMA application_id").fetchone()[0]
        if (
            version == 0
            and marker == BOOTSTRAP_ID
            and db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is None
        ):
            return None
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        if version != SCHEMA_VERSION or marker == BOOTSTRAP_ID or not tables.issuperset(TABLES):
            raise ValueError("unexpected News Hub schema")
        return tuple(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in TABLES)


def bootstrap(path):
    path.touch(mode=0o600, exist_ok=False)
    with closing(connect(path, "rw")) as db:
        db.execute(f"PRAGMA application_id={BOOTSTRAP_ID}")


def copy_database(source, destination):
    with closing(connect(source)) as original, closing(connect(destination, "rw")) as target:
        if source.samefile(destination):
            raise ValueError("source and destination must differ")
        # SQLite's backup transaction includes committed WAL pages and permits a retry.
        original.backup(target)


def standalone(path):
    with closing(connect(path, "rw")) as db:
        if db.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
            raise ValueError("expected a standalone SQLite snapshot")


def snapshot(data, folder):
    live, target = data / DATABASE, folder / DATABASE
    check_files(live)
    check_files(target)
    if live.exists():
        target.touch(mode=0o600, exist_ok=False)
        copy_database(live, target)
        standalone(target)
    elif os.environ.get("PULL_CD_BOOTSTRAP") == "1":
        bootstrap(target)
    else:
        raise FileNotFoundError("missing live database")
    verify(folder)


def migrate(release, folder):
    before = verify(folder)
    path = folder / DATABASE
    subprocess.run(
        app_command(release, "migrate", path),
        cwd=release,
        check=True,
        env=dict(os.environ, PULL_CD_DATA=str(folder)),
    )
    standalone(path)
    if before is None:
        with closing(connect(path, "rw")) as db:
            if db.execute("PRAGMA application_id").fetchone() == (BOOTSTRAP_ID,):
                db.execute("PRAGMA application_id=0")
    after = verify(folder)
    if after is None or (before is not None and after != before):
        raise ValueError("migration failed to preserve News Hub records")


def apply(data, folder):
    if (folder / ".restore-quarantine").exists() or (data / ".restore-quarantine").exists():
        raise ValueError("quarantined restore is for verification only")
    expected = verify(folder)
    live = data / DATABASE
    check_files(live)
    if not live.exists():
        # The controller owns this file. Its setgid directory supplies the app group.
        live.touch(mode=0o660, exist_ok=False)
        live.chmod(0o660)
    copy_database(folder / DATABASE, live)
    if verify(data) != expected:
        raise ValueError("applied database differs from snapshot")


def can_stop(data):
    # The unit owns all writers. Leased jobs can resume after a restart.
    try:
        with closing(connect(data / DATABASE, "rw", timeout=0)) as db:
            db.execute("BEGIN IMMEDIATE")
            db.rollback()
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 255 in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        ):
            raise SystemExit(75) from exc
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    operations = parser.add_subparsers(dest="operation", required=True)
    for name in ("stage", "start", "migrate"):
        operation = operations.add_parser(name)
        operation.add_argument("release", type=Path)
        if name == "migrate":
            operation.add_argument("folder", type=Path)
    for name in ("snapshot", "verify", "apply"):
        operations.add_parser(name).add_argument("folder", type=Path)
    operations.add_parser("can-stop")
    args = parser.parse_args()
    if args.operation == "stage":
        stage(args.release.resolve())
    elif args.operation == "migrate":
        migrate(args.release.resolve(), args.folder.resolve())
    elif args.operation == "verify":
        verify(args.folder.resolve())
        print("News Hub SQLite snapshot verified")
    else:
        data = Path(os.environ["PULL_CD_DATA"]).resolve()
        if args.operation == "snapshot":
            snapshot(data, args.folder.resolve())
        elif args.operation == "apply":
            apply(data, args.folder.resolve())
        elif args.operation == "can-stop":
            can_stop(data)
        elif args.operation == "start":
            release = args.release.resolve()
            os.chdir(release)
            command = app_command(release, "serve")
            os.execv(command[0], command)


if __name__ == "__main__":
    main()
