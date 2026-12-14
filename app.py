"""Vercel entrypoint (FastAPI is detected automatically).

Vercel's filesystem is read-only except /tmp, and Madhav opens its SQLite
files read-write (WAL journal, a local cache/history db). So on Vercel the
corpus is copied to /tmp once per instance and both paths are pointed there
before the app is imported. Locally and on Render nothing changes: run
uvicorn on gita.api.app as before.
"""
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

if os.environ.get("VERCEL"):
    tmp = Path("/tmp/madhav")
    tmp.mkdir(parents=True, exist_ok=True)
    corpus = tmp / "gita.sqlite3"
    if not corpus.exists():
        part = tmp / "gita.sqlite3.part"
        shutil.copyfile(ROOT / "data" / "gita.sqlite3", part)
        part.replace(corpus)
    os.environ.setdefault("MADHAV_DB", str(corpus))
    os.environ.setdefault("MADHAV_LOCAL_DB", str(tmp / "local.sqlite3"))

from gita.api.app import app  # noqa: E402

__all__ = ["app"]
