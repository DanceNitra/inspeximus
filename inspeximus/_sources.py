"""Is the source of a memory still what the memory was written from, in the worktree that is active NOW? (3.28.0)

One comparison for `check_sources`, `verify_witness`, `recall` and the prompt hook, so they cannot disagree.
Three defects, all reproduced from one case: two worktrees of a repository at the same HEAD, and an uncommitted edit
in the receiving one (kyle641320 and Dedale-Project, anthropics/claude-code#70555).

1. An ABSOLUTE locator names a file in the worktree that WROTE the memory. Read from another worktree of the same
   repository, it answered FRESH about a file the reader does not use. The locator is now read in the active worktree.
2. `recall` served such a memory with nothing to say that its source had changed.
3. A checkout that converts line endings changed the digest of every file, so nothing else had to change for DRIFTED.
"""
from __future__ import annotations

import hashlib
import os
import re
import time

FRESH, DRIFTED, ORPHANED = "FRESH", "DRIFTED", "ORPHANED"
UNRESOLVED_HERE, NOT_CHECKED = "UNRESOLVED_HERE", "NOT_CHECKED"

#: `recall` runs on every question, so it does not hash a file larger than this. It says NOT_CHECKED instead.
RECALL_MAX_BYTES = 16 * 1024 * 1024

#: A locator that starts with a scheme (https:, doi:) names no local file. One letter is a Windows drive.
_SCHEME = re.compile(r"\A[A-Za-z][A-Za-z0-9+.-]+:")

_DIGESTS: dict = {}          # (path, size, mtime_ns) -> digests, for the recall path only
_DIGESTS_MAX = 512


def digests(blob: bytes) -> tuple:
    """The sha256 of `blob` as it is, then with every line ending as LF and as CRLF. Binary content has only the first."""
    raw = hashlib.sha256(blob).hexdigest()
    if b"\0" in blob or b"\n" not in blob:
        return (raw,)
    lf = blob.replace(b"\r\n", b"\n")
    return (raw, hashlib.sha256(lf).hexdigest(), hashlib.sha256(lf.replace(b"\n", b"\r\n")).hexdigest())


def _norm(p) -> str:
    return os.path.normcase(os.path.realpath(p))


def _root(path):
    """The root of the git worktree that holds `path` (a file or directory that need not exist), or None."""
    d = os.path.realpath(path)
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            return d
        up = os.path.dirname(d)
        if up == d:
            return None
        d = up


def _repository(root):
    from ._storelink import main_checkout
    return _norm(main_checkout(root) or root)


def _is_remote(path) -> bool:
    return str(path).replace("\\", "/").startswith("//")


def locate(doc: str, base=None) -> tuple:
    """(path, moved): where `doc` is read for a reader working in `base` (default: the working directory).

    A relative locator is read against `base`. An absolute one stays as it is, unless it lies in ANOTHER worktree of the
    repository `base` is in: then `path` is the same file in the reader's worktree and `moved` is True."""
    base = os.path.abspath(base or os.getcwd())
    if not os.path.isabs(doc):
        return os.path.join(base, doc), False
    if _is_remote(doc):
        return doc, False
    try:
        theirs, mine = _root(os.path.dirname(doc)), _root(base)
        if theirs and mine and _norm(theirs) != _norm(mine) and _repository(theirs) == _repository(mine):
            real = os.path.join(os.path.realpath(os.path.dirname(doc)), os.path.basename(doc))
            return os.path.join(mine, os.path.relpath(real, theirs)), True
    except (OSError, ValueError):
        pass
    return doc, False


def compare(fingerprint: str, found: tuple) -> tuple:
    """(verdict, only_line_endings) for the recorded fingerprint against `digests()` of what is there now."""
    if fingerprint == found[0]:
        return FRESH, False
    return (FRESH, True) if fingerprint in found else (DRIFTED, False)


#: What a reader of a printed memory line is told.
NOTES = {DRIFTED: "[source changed since this was written: read it again]",
         ORPHANED: "[its source file is gone]",
         UNRESOLVED_HERE: "[its source file was not found here]",
         NOT_CHECKED: "[its source file was not checked]"}


def note(verdict) -> str:
    """The suffix for a printed memory line: empty when there is nothing to say."""
    return " " + NOTES[verdict] if verdict in NOTES else ""


def status(rec: dict, base=None):
    """The verdict to show beside a served record, or None when there is nothing to say.

    None covers FRESH, a record with no fingerprint, and a locator that names no local file (a URL). A relative path that
    does not exist here is UNRESOLVED_HERE, never ORPHANED: it may exist where the memory was written. Until kyle641320
    asked (anthropics/claude-code#70555) it was None, so a missing file looked like a checked one. The digest is cached
    by path, size and modification time; `check_sources` always reads the file again."""
    fp = (rec.get("meta") or {}).get("source_sha256")
    src = rec.get("source")
    doc = src.get("doc") if isinstance(src, dict) else src
    if not fp or not isinstance(doc, str) or not doc:
        return None
    try:
        path, moved = locate(doc, base)
        if _is_remote(path):
            return NOT_CHECKED                      # a share that is gone can block a read for a long time
        if not os.path.isfile(path):
            if moved and os.path.isfile(doc):
                return UNRESOLVED_HERE              # it exists only in the other worktree
            if os.path.isabs(doc):
                return ORPHANED
            if _SCHEME.match(doc):
                return None
            # The reader may stand in a subdirectory. A file of this name at the root of the worktree counts only when
            # its content is the recorded one: another file can have the same name.
            root = _root(base or os.getcwd())
            path = os.path.join(root, doc) if root else path
            return None if os.path.isfile(path) and _compare_file(fp, path) == FRESH else UNRESOLVED_HERE
        verdict = _compare_file(fp, path)
        return None if verdict == FRESH else verdict
    except (OSError, ValueError):
        return NOT_CHECKED


def _compare_file(fp, path):
    """The verdict for the recorded fingerprint against the file at `path`, whose digest is cached."""
    st = os.stat(path)
    if st.st_size > RECALL_MAX_BYTES:
        return NOT_CHECKED
    key = (path, st.st_size, st.st_mtime_ns)
    found = _DIGESTS.get(key)
    if found is None:
        with open(path, "rb") as fh:
            found = digests(fh.read())
        if len(_DIGESTS) >= _DIGESTS_MAX:
            _DIGESTS.clear()
        _DIGESTS[key] = found
    return compare(fp, found)[0]


# ── which project does the source belong to? (3.28.0) ──────────────────────────────────────────────────────────────
# A project label is a claim made at write time, and the project filter trusts it. The folder the source lies in was not
# chosen by whoever chose the label, so it can contradict one. The question came from u/Aztlan_CAR (r/AI_Agents).
def folders(doc, base=None):
    """The folder names that can name the project of a local source file, the widest first: the main checkout, the git
    worktree, then each folder down to the file. None when `doc` is not an existing file in a git worktree."""
    try:
        if not isinstance(doc, str) or not doc or _is_remote(doc):
            return None
        path = os.path.realpath(os.path.join(base or os.getcwd(), doc))
        if _is_remote(path) or not os.path.isfile(path):
            return None
        return _names(os.path.dirname(path))
    except (OSError, ValueError):
        return None


def _names(directory):
    root = _root(directory)
    if not root:
        return None
    from ._storelink import main_checkout
    out = [os.path.basename(main_checkout(root) or root), os.path.basename(root)]
    out += os.path.relpath(directory, root).replace("\\", "/").split("/")
    return list(dict.fromkeys(n for n in out if n and n != "."))


#: [directory, time, names] of the last read: a bulk write asks once a second, not once a record (2.6 ms each).
_HERE = (None, 0.0, None)
_HERE_SECONDS = 1.0


def working_folders():
    """The same names for the directory this process works in, or None outside a git worktree.

    `remember` reads it itself and takes no argument for it. A model that writes the text, the project label and the
    source can get all three wrong in the same way, and then they agree; this is the one that it did not write."""
    global _HERE
    try:
        cwd, now, last = os.getcwd(), time.monotonic(), _HERE          # one tuple, so a thread never reads half of it
        if last[0] == cwd and now - last[1] < _HERE_SECONDS:
            return list(last[2]) if last[2] else None
        here = os.path.realpath(cwd)
        names = None if _is_remote(here) else _names(here)
        _HERE = (cwd, now, names)
        return list(names) if names else None
    except (OSError, ValueError):
        return None


def contradicts(label, names, labels):
    """The project the source folders name instead of `label`, or None.

    Only a folder that carries the name of ANOTHER project of this store is evidence. A label that no folder carries is
    not: a project may be called anything. The deepest such folder wins, so a repository with several projects works."""
    if not label or not names:
        return None
    have = {n.casefold() for n in names}
    if str(label).casefold() in have:
        return None
    known = {str(p).casefold(): p for p in labels() if p}
    return next((known[n.casefold()] for n in reversed(names) if n.casefold() in known), None)
