"""Version of the running app: git version and build date, computed once at startup."""
import subprocess
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCES = ("*.py", "static/*", "*.ps1", "*.sh", "requirements.txt")


def _git(*args):
    try:
        out = subprocess.run(["git", "-C", str(HERE), *args], capture_output=True, text=True, timeout=5)
        return out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _latest_mtime():
    times = [p.stat().st_mtime for pattern in SOURCES for p in HERE.glob(pattern) if p.is_file()]
    return datetime.fromtimestamp(max(times), timezone.utc).astimezone().isoformat(timespec="seconds") if times else ""


def _from_archive():
    """VERSION.txt is expanded by `git archive` (export-subst, e.g. GitHub ZIP downloads): '<hash> <ISO date> <refs>'."""
    try:
        text = (HERE / "VERSION.txt").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text or text.startswith("$Format"):
        return None
    commit, _, rest = text.partition(" ")
    date, _, refs = rest.partition(" ")
    tag = next((r.strip()[5:] for r in refs.split(",") if r.strip().startswith("tag: ")), "")
    return {"version": tag or commit, "commit": commit, "branch": "", "commitDate": date, "buildDate": date,
            "dirty": False, "source": "archive"}


def detect():
    commit = _git("rev-parse", "--short", "HEAD")
    if commit:
        dirty = bool(_git("status", "--porcelain", "--untracked-files=no", "--", "."))
        commit_date = _git("log", "-1", "--format=%cI")
        return {"version": _git("describe", "--tags", "--always", "--dirty") or commit, "commit": commit,
                "branch": _git("rev-parse", "--abbrev-ref", "HEAD"), "commitDate": commit_date,
                # uncommitted changes: the code that runs is newer than the commit
                "buildDate": _latest_mtime() if dirty else commit_date, "dirty": dirty, "source": "git"}
    archived = _from_archive()
    if archived:
        return archived
    date = _latest_mtime()
    return {"version": "unknown", "commit": "", "branch": "", "commitDate": "", "buildDate": date, "dirty": False, "source": "files"}


INFO = detect()
INFO["startedAt"] = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def label():
    return f"{INFO['version']} (built {INFO['buildDate'] or 'unknown'})"
