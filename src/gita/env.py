"""Load .env once, from a fixed path, before any Anthropic client is built.

Every entrypoint that can reach a paid call -- the server, scripts/ask.py, the
enrich/translate CLIs, the eval scripts -- constructs an `anthropic.Anthropic()`
client somewhere underneath it, and that constructor reads `ANTHROPIC_API_KEY`
straight out of `os.environ` (see answer/generate.py's `_client()`). So the
credential just has to be IN `os.environ` before that constructor runs
anywhere; it does not need to be threaded through every call site.

Deliberately not relying on python-dotenv's own cwd-based auto-discovery
(`load_dotenv()` with no path). These scripts are routinely run from the repo
root, from `scripts/`, or invoked by an editor/IDE with an arbitrary working
directory -- auto-discovery would load a stray `.env` sitting in whatever
directory the process happened to start in, or silently load nothing at all
one directory over. Pointed explicitly at the repo root instead, so behaviour
does not depend on where the command was typed from.

    from gita.env import load_env
    load_env()   # before constructing a Pipeline or an Anthropic client
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = ROOT / ".env"

_loaded = False


def load_env() -> None:
    """Idempotent: safe to call from every entrypoint without re-reading the
    file or overwriting a value the shell environment already set. An
    explicit `export ANTHROPIC_API_KEY=...` in the caller's own shell should
    win over whatever .env says, which is python-dotenv's own default
    (override=False) and is kept rather than changed."""
    global _loaded
    if _loaded:
        return
    _loaded = True

    if not ENV_FILE.exists():
        return
    try:
        from dotenv import load_dotenv
    except ImportError:
        # python-dotenv is only needed for this convenience; its absence
        # must not break scripts that don't need a credential at all
        # (ingestion, retrieval, --preview all run with nothing installed).
        return
    load_dotenv(ENV_FILE)
