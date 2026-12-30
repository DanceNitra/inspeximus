"""A wrong project label is contradicted by where the source lies (the question is u/Aztlan_CAR's, r/AI_Agents).

The project filter trusts the label a memory got at write time. With one wrong label the filter let the other project's
decision in, and the write order decided which one came first. The folder of the source file did not come from the label.
"""
import os
import subprocess

import pytest

from inspeximus import Inspeximus


def _repo(path, *files):
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True)
    for f in files or ("a.md",):
        (path / f).parent.mkdir(parents=True, exist_ok=True)
        (path / f).write_bytes(b"x\n")
    return path


@pytest.fixture
def two(tmp_path):
    return _repo(tmp_path / "falcon"), _repo(tmp_path / "harbor")


def _store(tmp_path, two, wrong="falcon", src=True, **kw):
    """falcon's own decision, then harbor's decision filed under `wrong`, and one ordinary record in each project."""
    falcon, harbor = two
    m = Inspeximus(path=str(tmp_path / "s.json"), **kw)
    m.remember("harbor uses the blue template", project="harbor")
    ok = m.remember("the deploy request was approved", project="falcon", source={"doc": str(falcon / "a.md")})
    bad = m.remember("the deploy request was refused", project=wrong, source={"doc": str(harbor / "a.md")} if src else None)
    return m, ok, bad


def _ask(m, **kw):
    return m.recall("was the deploy request approved or refused", k=5, reinforce=False, project="falcon", **kw)


def test_the_contradicted_memory_is_marked_ranked_after_and_reported(tmp_path, two):
    m, ok, bad = _store(tmp_path, two)
    hits = _ask(m)
    assert [h["id"] for h in hits][:2] == [ok, bad]
    assert [h.get("project_conflict") for h in hits][:2] == [None, "harbor"]
    rep = m.check_projects()
    assert rep["conflicts"] == [{"id": bad, "key": None, "project": "falcon", "source_project": "harbor"}]
    assert (rep["ok"], rep["verdict"], rep["counts"]["AGREES"]) == (False, "CONFLICT", 1)


def test_project_only_leaves_it_out(tmp_path, two):
    m, ok, bad = _store(tmp_path, two)
    assert [h["id"] for h in _ask(m, project_only=True)] == [ok]


def test_right_labels_are_clean(tmp_path, two):
    m, ok, bad = _store(tmp_path, two, wrong="harbor")
    rep = m.check_projects()
    assert rep["ok"] and rep["counts"]["AGREES"] == 2 and not any("project_conflict" in h for h in _ask(m))


def test_no_source_is_no_evidence_and_an_empty_check_is_not_a_pass(tmp_path, two):
    m, ok, bad = _store(tmp_path, two, src=False)
    assert m.check_projects()["counts"]["NO_EVIDENCE"] == 2 and not any("project_conflict" in h for h in _ask(m))
    e = Inspeximus(path=str(tmp_path / "e.json"))
    e.remember("x", project="falcon")
    assert (e.check_projects()["ok"], e.check_projects()["verdict"]) == (False, "NOTHING_COMPARED")


def test_a_project_may_have_any_name(tmp_path, two):
    """`payments` lives in the folder `falcon`. No project is called falcon, so nothing contradicts the label."""
    m = Inspeximus(path=str(tmp_path / "s.json"))
    m.remember("the deploy request was approved", project="payments", source={"doc": str(two[0] / "a.md")})
    assert m.check_projects()["counts"]["NOT_NAMED"] == 1
    m.remember("falcon is a project now", project="falcon")                  # a later write can start the contradiction
    assert m.check_projects()["conflicts"][0]["source_project"] == "falcon"
    assert m.recall("deploy request", project="payments")[0]["project_conflict"] == "falcon"


def test_several_projects_in_one_repository_and_a_worktree(tmp_path):
    mono = _repo(tmp_path / "platform", "billing/x.md", "refunds/x.md")
    m = Inspeximus(path=str(tmp_path / "s.json"))
    for p in ("platform", "billing", "refunds"):
        m.remember(f"{p} rule", project=p, source={"doc": str(mono / (p if p != "platform" else "billing") / "x.md")})
    assert m.check_projects()["ok"], "a label named by any folder on the path is supported"
    wrong = m.remember("wrong one", project="refunds", source={"doc": str(mono / "billing" / "x.md")})
    assert [(c["id"], c["source_project"]) for c in m.check_projects()["conflicts"]] == [(wrong, "billing")]
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", "-C", str(mono)]
    for args in (["add", "."], ["commit", "-qm", "x"], ["worktree", "add", "-q", "--detach", str(tmp_path / "wt")]):
        subprocess.run(git + args, check=True, capture_output=True)
    w = Inspeximus(path=str(tmp_path / "w.json"))
    w.remember("rule", project="platform", source={"doc": str(tmp_path / "wt" / "billing" / "x.md")})
    assert w.check_projects()["counts"]["AGREES"] == 1


def test_the_evidence_outlives_the_file_and_an_old_record_is_read_from_disk(tmp_path, two):
    m, ok, bad = _store(tmp_path, two)
    os.remove(two[1] / "a.md")
    assert m.check_projects()["conflicts"][0]["id"] == bad
    n, _, old = _store(tmp_path / "n", two) if (tmp_path / "n").mkdir() is None else None
    (two[1] / "a.md").write_bytes(b"x\n")
    rec = next(r for r in n.items if r["id"] == old)
    rec["meta"].pop("source_folders", None)
    assert n.check_projects()["conflicts"][0]["id"] == old


def test_the_writer_cannot_set_the_evidence(tmp_path, two):
    m = Inspeximus(path=str(tmp_path / "s.json"))
    m.remember("harbor rule", project="harbor")
    i = m.remember("x", project="falcon", source={"doc": str(two[1] / "a.md")}, meta={"source_folders": ["falcon"]})
    assert m.check_projects()["conflicts"][0]["id"] == i
    j = m.remember("y", project="falcon", meta={"source_folders": ["harbor"]})
    assert j not in [c["id"] for c in m.check_projects()["conflicts"]]


def test_an_unlabelled_memory_gets_a_suggestion_and_no_stamp(tmp_path, two):
    m = Inspeximus(path=str(tmp_path / "s.json"))
    m.remember("harbor rule", project="harbor")
    i = m.remember("x", source={"doc": str(two[1] / "a.md")})
    assert m.check_projects()["suggested"] == [{"id": i, "project": "harbor"}]
    assert "source_folders" not in m.items[-1]["meta"]


def test_a_tenant_sees_only_its_own_conflicts(tmp_path, two):
    m = Inspeximus(path=str(tmp_path / "s.json"))
    a, b = m.for_tenant("a"), m.for_tenant("b")
    a.remember("harbor rule", project="harbor")
    a.remember("deploy request", project="falcon", source={"doc": str(two[1] / "a.md")})
    b.remember("deploy request", project="falcon", source={"doc": str(two[1] / "a.md")})
    assert len(a.check_projects()["conflicts"]) == 1
    assert b.check_projects()["records"] == 1 and not b.check_projects()["conflicts"]
    assert "project_conflict" not in b.recall("deploy request", project="falcon")[0]


def test_the_mcp_tools_say_it(tmp_path, two, monkeypatch):
    pytest.importorskip("mcp")
    from inspeximus import mcp_server as srv
    m, ok, bad = _store(tmp_path, two)
    monkeypatch.setattr(srv, "_MEM", m)
    monkeypatch.setattr(srv, "_PROJECT", "falcon")
    marks = {h["id"]: h.get("project_conflict") for h in srv.recall("was the deploy request approved or refused")}
    assert marks[ok] is None and marks[bad] == "harbor"
    assert srv.check_sources(projects=True)["project_labels"]["verdict"] == "CONFLICT"
    assert "project_labels" not in srv.check_sources()


# ── the folder the memory was written from ──────────────────────────────────────────────────────────────────────
# u/Aztlan_CAR's second question: one model can write the text, the label and the source, all wrong in the same way.

def _agreeing(tmp_path, two, monkeypatch, wrote_in):
    """falcon's own decision written in falcon, and harbor's decision whose label AND source both say falcon."""
    falcon, harbor = two
    m = Inspeximus(path=str(tmp_path / "s.json"))
    monkeypatch.chdir(harbor)
    m.remember("harbor uses the blue template", project="harbor")
    monkeypatch.chdir(falcon)
    ok = m.remember("the deploy request was approved", project="falcon", source={"doc": str(falcon / "a.md")})
    monkeypatch.chdir(wrote_in)
    bad = m.remember("the deploy request was refused", project="falcon", source={"doc": str(falcon / "a.md")},
                     meta={"written_in": ["falcon"]})                       # the writer cannot set the evidence
    return m, ok, bad


def test_a_label_and_a_source_that_agree_are_contradicted_by_the_working_folder(tmp_path, two, monkeypatch):
    m, ok, bad = _agreeing(tmp_path, two, monkeypatch, two[1])
    hits = _ask(m)
    assert [h["id"] for h in hits][:2] == [ok, bad]
    assert [h.get("written_in_project") for h in hits][:2] == [None, "harbor"]
    assert [h["id"] for h in _ask(m, project_only=True)] == [ok]
    rep = m.check_projects()
    assert rep["written_elsewhere"] == [{"id": bad, "key": None, "project": "falcon", "written_in_project": "harbor"}]
    assert (rep["ok"], rep["verdict"], rep["conflicts"], rep["written_in_known"]) == (False, "WRITTEN_ELSEWHERE", [], 3)


def test_all_three_wrong_is_not_seen(tmp_path, two, monkeypatch):
    """The stated limit: written in falcon, labelled falcon, source in falcon. Nothing here can tell."""
    m, ok, bad = _agreeing(tmp_path, two, monkeypatch, two[0])
    assert m.check_projects()["ok"] and not any("written_in_project" in h for h in _ask(m))


def test_a_source_conflict_is_reported_once(tmp_path, two, monkeypatch):
    monkeypatch.chdir(two[1])
    m, ok, bad = _store(tmp_path, two)
    rep = m.check_projects()
    assert [c["id"] for c in rep["conflicts"]] == [bad] and [w["id"] for w in rep["written_elsewhere"]] == [ok]


def test_no_project_or_no_worktree_keeps_nothing(tmp_path, two, monkeypatch):
    m = Inspeximus(path=str(tmp_path / "s.json"))
    monkeypatch.chdir(two[0])
    m.remember("no project", meta={"written_in": ["harbor"]})
    monkeypatch.chdir(tmp_path)
    from inspeximus import _sources
    if _sources._root(str(tmp_path)) is None:
        m.remember("no worktree", project="falcon")
    assert not any("written_in" in r["meta"] for r in m.items)


def test_the_mcp_recall_shows_the_working_folder(tmp_path, two, monkeypatch):
    pytest.importorskip("mcp")
    from inspeximus import mcp_server as srv
    m, ok, bad = _agreeing(tmp_path, two, monkeypatch, two[1])
    monkeypatch.setattr(srv, "_MEM", m)
    monkeypatch.setattr(srv, "_PROJECT", "falcon")
    marks = {h["id"]: h.get("written_in_project") for h in srv.recall("was the deploy request approved or refused")}
    assert marks[ok] is None and marks[bad] == "harbor"
