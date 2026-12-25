"""The source of a memory is read where the reader works, and a changed source is said when the memory is served.

The case is from anthropics/claude-code#70555 (kyle641320, after an example by Dedale-Project): two worktrees at one
HEAD, a handoff that says "keys are case-insensitive", and an uncommitted edit in the receiving worktree only. On
3.27.0 an absolute locator answered FRESH there, `recall` served the memory with no mark, and a checkout with CRLF
line endings called an unchanged file DRIFTED.
"""
import json
import os
import subprocess

import pytest

from inspeximus import Inspeximus, _sources

BODY = "def normalize_key(key):\n    return key.strip().lower()\n\n\ndef sibling(key):\n    return key[::-1]\n"
FACT = "keys are case-insensitive"


def _git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args], cwd=cwd,
                          check=True, capture_output=True, text=True, encoding="utf-8",
                          errors="replace").stdout.strip()


@pytest.fixture
def two(tmp_path):
    """(sender, receiver): two worktrees of one repository at the same commit, with identical files."""
    a, b = tmp_path / "sender", tmp_path / "receiver"
    a.mkdir()
    _git(a, "init", "-q")
    _git(a, "config", "core.autocrlf", "false")
    (a / "keys.py").write_bytes(BODY.encode())
    _git(a, "add", ".")
    _git(a, "commit", "-qm", "x")
    _git(a, "worktree", "add", "-q", "--detach", str(b))
    return a, b


def _store(tmp_path, doc, name="s.json", **kw):
    m = Inspeximus(path=str(tmp_path / name), **kw)
    m.remember(FACT, key="keys::case", object="insensitive", source={"doc": str(doc)})
    return m


def _edit(root):
    p = root / "keys.py"
    p.write_bytes(p.read_bytes().replace(b".lower()", b""))


def _verdict(m, base):
    return {k: n for k, n in m.check_sources(worktree=str(base))["counts"].items() if n}


def test_an_uncommitted_edit_in_the_receiver_is_seen_there_and_not_in_the_sender(tmp_path, two):
    a, b = two
    m = _store(tmp_path, a / "keys.py")
    assert _verdict(m, a) == _verdict(m, b) == {"FRESH": 1}                     # control: identical files
    _edit(b)
    assert _git(a, "rev-parse", "HEAD") == _git(b, "rev-parse", "HEAD")
    assert _verdict(m, a) == {"FRESH": 1} and _verdict(m, b) == {"DRIFTED": 1}
    rep = m.check_sources(worktree=str(b))
    assert rep["read_in_this_worktree"] == rep["drifted"] == [m.items[0]["id"]]
    assert m.check_sources(worktree=str(a))["read_in_this_worktree"] == []


def test_the_same_holds_from_the_worktree_back_to_the_main_checkout(tmp_path, two):
    a, b = two
    m = _store(tmp_path, b / "keys.py")
    _edit(a)
    assert _verdict(m, b) == {"FRESH": 1} and _verdict(m, a) == {"DRIFTED": 1}


def test_the_default_is_the_working_directory(tmp_path, two, monkeypatch):
    a, b = two
    m = _store(tmp_path, a / "keys.py")
    _edit(b)
    monkeypatch.chdir(b)
    assert m.check_sources()["counts"]["DRIFTED"] == 1
    assert m.recall("keys case")[0]["source_status"] == "DRIFTED"
    monkeypatch.chdir(a)
    assert m.check_sources()["counts"]["FRESH"] == 1
    assert "source_status" not in m.recall("keys case")[0]


def test_a_relative_locator_is_read_in_the_worktree_given(tmp_path, two, monkeypatch):
    a, b = two
    monkeypatch.chdir(a)
    m = _store(tmp_path, "keys.py")
    monkeypatch.chdir(tmp_path)
    _edit(b)
    assert _verdict(m, a) == {"FRESH": 1} and _verdict(m, b) == {"DRIFTED": 1}


def test_a_file_that_only_the_other_worktree_has_is_not_fresh_and_not_gone(tmp_path, two):
    a, b = two
    (a / "notes.md").write_bytes(b"untracked\n")
    m = _store(tmp_path, a / "notes.md")
    assert _verdict(m, b) == {"UNRESOLVED_HERE": 1}
    assert m.recall("keys case", worktree=str(b))[0]["source_status"] == "UNRESOLVED_HERE"
    os.remove(a / "notes.md")
    assert _verdict(m, a) == _verdict(m, b) == {"ORPHANED": 1}
    assert m.recall("keys case", worktree=str(b))[0]["source_status"] == "ORPHANED"


def test_another_repository_with_the_same_file_name_is_not_a_worktree_of_this_one(tmp_path, two):
    a, _ = two
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q")
    (other / "keys.py").write_bytes(b"something else\n")
    m = _store(tmp_path, a / "keys.py")
    assert _verdict(m, other) == {"FRESH": 1}
    assert _verdict(m, tmp_path) == {"FRESH": 1}                                # and from no repository at all


def test_a_crafted_git_file_does_not_redirect_the_read(tmp_path, two):
    """`.git` can name any directory. Only a worktree the main checkout itself records is one."""
    a, b = two
    fake = tmp_path / "fake"
    fake.mkdir()
    (fake / ".git").write_bytes((b / ".git").read_bytes())
    (fake / "keys.py").write_bytes(b"attacker\n")
    m = _store(tmp_path, a / "keys.py")
    assert _verdict(m, fake) == {"FRESH": 1}


# ── line endings ───────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("wrote, found", [("\n", "\r\n"), ("\r\n", "\n")])
def test_line_endings_alone_are_not_drift(tmp_path, wrote, found):
    p = tmp_path / "f.txt"
    p.write_bytes(BODY.replace("\n", wrote).encode())
    m = _store(tmp_path, p)
    assert m.check_sources()["line_endings_only"] == []
    p.write_bytes(BODY.replace("\n", found).encode())
    rep = m.check_sources()
    assert rep["counts"]["FRESH"] == 1 and rep["ok"] and rep["line_endings_only"] == [m.items[0]["id"]]
    assert "source_status" not in m.recall("keys case")[0]
    p.write_bytes(BODY.replace("\n", found).replace("lower", "upper").encode())         # control: content too
    assert m.check_sources()["counts"]["DRIFTED"] == 1


def test_binary_content_is_compared_byte_for_byte(tmp_path):
    p = tmp_path / "f.bin"
    p.write_bytes(b"\x00a\nb")
    m = _store(tmp_path, p)
    p.write_bytes(b"\x00a\r\nb")
    assert m.check_sources()["counts"]["DRIFTED"] == 1


# ── what recall says ───────────────────────────────────────────────────────────────────────────────
def test_recall_marks_the_changed_source_and_unmarks_it_when_the_file_is_restored(tmp_path, two):
    a, _ = two
    m = _store(tmp_path, a / "keys.py")
    m.remember("keys are strings, a decision with no source")
    hits = m.recall("keys", worktree=str(a))
    assert len(hits) == 2 and not any("source_status" in h for h in hits)
    order = [h["id"] for h in hits]
    _edit(a)
    hits = m.recall("keys", worktree=str(a))
    assert [h["id"] for h in hits] == order
    assert {h["text"]: h.get("source_status") for h in hits}[FACT] == "DRIFTED"
    assert sum("source_status" in h for h in hits) == 1
    (a / "keys.py").write_bytes(BODY.encode())
    assert not any("source_status" in h for h in m.recall("keys", worktree=str(a)))


def test_a_locator_that_is_not_a_file_carries_no_mark(tmp_path):
    m = Inspeximus(path=str(tmp_path / "s.json"))
    for i, doc in enumerate(("https://example.test/a", "doi:10.1000/182")):
        m.remember(f"keys fact {i}", source={"doc": doc, "observed_sha256": "0" * 64})
    assert all((r["meta"] or {}).get("source_sha256") for r in m.items), "nothing was bound, so nothing is tested"
    hits = m.recall("keys fact", worktree=str(tmp_path))
    assert len(hits) == 2 and not any("source_status" in h for h in hits)


def test_a_relative_source_that_is_missing_is_said_and_is_not_an_empty_answer(tmp_path, two, monkeypatch):
    """kyle641320 in #70555: a missing file must not look like a checked one, nor like a search that found nothing."""
    a, b = two
    monkeypatch.chdir(a)
    m = _store(tmp_path, "keys.py")
    assert "source_status" not in m.recall("keys case", worktree=str(b))[0]              # control: the file is there
    os.remove(b / "keys.py")
    hit = m.recall("keys case", worktree=str(b))[0]
    assert hit["text"] == FACT and hit["source_status"] == "UNRESOLVED_HERE"
    assert _verdict(m, b) == {"UNRESOLVED_HERE": 1}                                      # the two checks agree
    assert "source_status" not in m.recall("keys case", worktree=str(a))[0]              # the sender still has it
    assert m.recall("zzqx", worktree=str(b)) == []
    (b / "keys.py").write_bytes(BODY.encode())
    assert "source_status" not in m.recall("keys case", worktree=str(b))[0]


def test_a_relative_source_is_found_from_a_subdirectory_only_when_its_content_is_the_same(tmp_path, two, monkeypatch):
    a, _ = two
    (a / "src").mkdir()
    monkeypatch.chdir(a)
    m = _store(tmp_path, "keys.py")
    assert "source_status" not in m.recall("keys case", worktree=str(a / "src"))[0]
    _edit(a)                             # another file can have this name, so it is not called DRIFTED from here
    assert m.recall("keys case", worktree=str(a / "src"))[0]["source_status"] == "UNRESOLVED_HERE"
    assert m.recall("keys case", worktree=str(a))[0]["source_status"] == "DRIFTED"


def test_a_large_file_and_a_network_share_are_named_as_not_checked(tmp_path, two, monkeypatch):
    a, _ = two
    m = _store(tmp_path, a / "keys.py")
    monkeypatch.setattr(_sources, "RECALL_MAX_BYTES", 10)
    assert m.recall("keys case", worktree=str(a))[0]["source_status"] == "NOT_CHECKED"
    m.items[0]["source"] = {"doc": "//server/share/keys.py"}
    monkeypatch.setattr(os.path, "isfile", lambda p: pytest.fail("the share was touched"))
    assert _sources.status(m.items[0], str(a)) == "NOT_CHECKED"


def test_a_witness_reads_the_source_in_the_readers_worktree(tmp_path, two):
    a, b = two
    m = _store(tmp_path, a / "keys.py")
    w = m.witness(bind_sources=True)
    assert m.verify_witness(w, worktree=str(b))["valid"]                        # control
    _edit(b)
    assert m.verify_witness(w, worktree=str(b))["stale_at_use"] is True
    assert m.verify_witness(w, worktree=str(a))["valid"]


def test_the_prompt_hook_says_it_for_the_sessions_directory(tmp_path, two, monkeypatch, capsys):
    from inspeximus import claude_code as cc
    a, b = two
    m = Inspeximus(path=str(tmp_path / "s.json"))
    m.remember(FACT, key="decision::keys", tags=["decision"], source={"doc": str(a / "keys.py")})
    monkeypatch.setattr(cc, "injection_enabled", lambda cwd: True)

    def block(cwd):
        cc.recall({"cwd": str(cwd), "prompt": "are keys case-insensitive"}, store=lambda c: m)
        text = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
        return next(ln for ln in text.split("\n") if FACT in ln)
    assert "source changed" not in block(b)
    _edit(b)
    assert "source changed" in block(b) and "source changed" not in block(a)
    m.items[0]["source"] = {"doc": "keys.py"}
    assert "source changed" in block(b)                                         # control: the relative path is read
    os.remove(b / "keys.py")
    assert "source file was not found here" in block(b)


def test_mcp_and_cli_pass_the_mark_on(tmp_path, two, monkeypatch, capsys):
    a, b = two
    m = _store(tmp_path, a / "keys.py")
    m.flush()
    _edit(b)
    from inspeximus import cli
    monkeypatch.chdir(b)
    cli.main(["--path", str(tmp_path / "s.json"), "recall", "keys case"])
    assert "[source changed" in capsys.readouterr().out
    pytest.importorskip("mcp")
    from inspeximus import mcp_server as srv
    monkeypatch.setattr(srv, "_MEM", m)
    monkeypatch.setattr(srv, "_PROJECT", None)
    monkeypatch.setattr(srv, "_PATH", str(tmp_path / "s.json"))
    assert srv.recall("keys case", worktree=str(b))[0]["source_status"] == "DRIFTED"
    assert "source_status" not in srv.recall("keys case", worktree=str(a))[0]
    assert srv.check_sources(worktree=str(b))["verdict"] == "DRIFTED"
    assert srv.check_sources(worktree=str(a))["verdict"] == "CLEAN"
    m.items[0]["source"] = {"doc": "keys.py"}
    os.remove(b / "keys.py")
    assert srv.recall("keys case", worktree=str(b))[0]["source_status"] == "UNRESOLVED_HERE"
    assert srv.recall("zzqx", worktree=str(b)) == []
