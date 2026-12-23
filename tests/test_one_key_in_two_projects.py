"""One supersession key used by two projects: each project keeps its own current value.

THE DEFECT. Supersession compared the key and the tenant and never the project. "Production deploy is approved"
recorded for Atlas was retired by "Production deploy is refused" recorded for Falcon under the same topic, and a
recall scoped to Atlas then returned nothing. A read filter over a shared key space turned a leak into a loss.

THE RULE. Two records stamped with DIFFERENT projects never retire each other. An unstamped record is global, as in
`recall(project=...)`, and collides with every project. 21 of the first 24 tests here fail on 3.27.0; the other
three pin what did not change.
"""
import pytest

from inspeximus import Inspeximus

K = "decision::production deploy"


def _store(tmp_path, name="s.json", **kw):
    return Inspeximus(path=str(tmp_path / name), **kw)


def _two(m):
    a = m.remember_decision("Production deploy is approved", topic="production deploy", project="atlas")
    b = m.remember_decision("Production deploy is refused", topic="production deploy", project="falcon")
    return a, b


def _active(m, key=K):
    return {r["id"] for r in m.items if r.get("key") == key and r["status"] == "active"}


def _texts(m, project, q="production deploy"):
    return [h["text"] for h in m.recall(q, k=10, project=project)]


# ── the write path ──────────────────────────────────────────────────────────────────────────────────
def test_both_decisions_stay_current_and_each_project_reads_its_own(tmp_path):
    m = _store(tmp_path)
    a, b = _two(m)
    assert _active(m) == {a, b}
    assert any("approved" in t for t in _texts(m, "atlas")) and not any("refused" in t for t in _texts(m, "atlas"))
    assert any("refused" in t for t in _texts(m, "falcon")) and not any("approved" in t for t in _texts(m, "falcon"))


def test_control_inside_one_project_a_correction_still_retires_the_old_value(tmp_path):
    m = _store(tmp_path)
    a, b = _two(m)
    a2 = m.remember_decision("Production deploy is paused", topic="production deploy", project="atlas")
    assert _active(m) == {a2, b}
    assert not any("approved" in t for t in _texts(m, "atlas"))


def test_control_without_projects_nothing_changed(tmp_path):
    m = _store(tmp_path)
    m.remember("db is postgres", key="db", object="postgres")
    n = m.remember("db is sqlite", key="db", object="sqlite")
    assert _active(m, "db") == {n}


def test_control_an_unstamped_value_and_a_project_value_still_retire_each_other(tmp_path):
    """The documented limit: an unstamped record is global. A store that adopts a project must be able to
    correct what it wrote before, so a scoped write retires it, and a global write replaces every project's."""
    m = _store(tmp_path)
    m.remember("db is postgres", key="db", object="postgres")
    a = m.remember("db is sqlite", key="db", object="sqlite", project="atlas")
    assert _active(m, "db") == {a}
    b = m.remember("db is mysql", key="db", object="mysql", project="falcon")
    assert _active(m, "db") == {a, b}
    g = m.remember("db is oracle", key="db", object="oracle")
    assert _active(m, "db") == {g}


def test_the_echo_guard_reads_only_its_own_projects_history(tmp_path):
    """`postgres` was retired in Atlas. That says nothing about Falcon choosing it."""
    m = _store(tmp_path, echo_guard=True)
    m.remember("db is postgres", key="db", object="postgres", project="atlas")
    m.remember("db is sqlite", key="db", object="sqlite", project="atlas")
    m.remember("db is mysql", key="db", object="mysql", project="falcon")
    f = m.remember("db is postgres", key="db", object="postgres", project="falcon")
    assert f in _active(m, "db"), m.last_write
    back = m.remember("db is postgres", key="db", object="postgres", project="atlas")     # control: the guard works
    assert back not in _active(m, "db")


def test_a_second_projects_first_write_does_not_report_dropped_lineage(tmp_path):
    m = _store(tmp_path)
    src = m.remember("vendor sheet")
    m.remember("db is postgres", key="db", object="postgres", project="atlas", derived_from=[src])
    m.remember("db is sqlite", key="db", object="sqlite", project="falcon")
    assert not (m.last_write or {}).get("lineage_dropped")


def test_reload_and_import_do_not_retire_the_other_projects_value(tmp_path):
    m = _store(tmp_path)
    a, b = _two(m)
    m.flush()
    m.reload()
    assert _active(m) == {a, b}
    n = _store(tmp_path, "peer.json")
    n.import_changeset(m.export_changeset())
    assert _active(n) == {a, b}


def test_a_merge_with_a_newer_global_value_ends_as_the_same_writes_in_order_would(tmp_path):
    """falcon t1, global t2, atlas t3. Written in order the global value retires falcon's and atlas's retires the
    global one. A merge that settles atlas first must not leave falcon's value standing."""
    m = _store(tmp_path)
    ids = {}
    for i, (p, v) in enumerate((("falcon", "a"), (None, "b"), ("atlas", "c"))):
        ids[p] = m.remember(f"db is {v}{v}{v}{v}", key="db", object=v * 4, project=p)
        next(r for r in m.items if r["id"] == ids[p])["ts"] = 1000.0 + i
    for r in m.items:
        r["status"] = "active"
    m._reapply_key_lww("t", "t")
    assert _active(m, "db") == {ids["atlas"]}


# ── reads by key ────────────────────────────────────────────────────────────────────────────────────
def test_current_history_and_as_of_answer_for_the_project_asked(tmp_path):
    m = _store(tmp_path)
    a, b = _two(m)
    for _ in range(2):                                              # the second round is served by the L1
        assert m.current(K, project="atlas")["id"] == a
        assert m.current(K, project="falcon")["id"] == b
    assert [h["id"] for h in m.history(K, project="atlas")] == [a]
    assert {h["project"] for h in m.history(K)} == {"atlas", "falcon"}
    now = max(r["ts"] for r in m.items) + 5
    got = m.as_of(K, now, project="atlas")
    assert got["id"] == a and got["invalidated_at"] is None, "falcon's later write did not end atlas's value"
    assert m.as_of(K, now, as_recorded=now, project="atlas")["id"] == a
    assert m.believed_at(K, now, project="atlas")["id"] == a


def test_decisions_in_force_lists_each_projects_decision(tmp_path):
    m = _store(tmp_path)
    a, b = _two(m)
    assert {r["id"] for r in m.decisions_in_force()} == {a, b}
    assert [r["id"] for r in m.decisions_in_force(project="atlas")] == [a]


def test_verify_claim_judges_against_the_projects_own_value(tmp_path):
    m = _store(tmp_path)
    m.remember("db is postgres", key="db", object="postgres", project="atlas")
    m.remember("db is sqlite", key="db", object="sqlite", project="falcon")
    assert m.verify_claim("db is postgres", key="db", object="postgres", project="atlas")["verdict"] == "supported"
    assert m.verify_claim("db is sqlite", key="db", object="sqlite", project="atlas")["verdict"] == "contradicted"
    assert m.verify_claim("db is sqlite", key="db", object="sqlite", project="falcon")["verdict"] == "supported"


def test_value_suppression_does_not_call_the_other_projects_current_value_stale(tmp_path):
    m = _store(tmp_path)
    a = m.remember("the database is postgres", key="db", object="postgres", project="atlas")
    b = m.remember("the database is sqlite", key="db", object="sqlite", project="falcon")
    for p, i in (("atlas", a), ("falcon", b)):
        assert i in {h["id"] for h in m.recall("database", k=5, project=p, suppress_stale_values=True)}
    m.remember("the database is mysql", key="db", object="mysql", project="atlas")
    note = m.remember("falcon note: postgres is our database", project="falcon")
    echo = m.remember("atlas note: postgres is our database", project="atlas")
    kept = {h["id"] for h in m.recall("database", k=10, suppress_stale_values=True)}
    assert note in kept and b in kept, "postgres is retired in atlas only"
    assert echo not in kept, "control: suppression still works inside the project"


# ── undoing and ending ──────────────────────────────────────────────────────────────────────────────
def test_revert_restores_the_projects_own_previous_value(tmp_path):
    m = _store(tmp_path)
    m.remember("db is postgres", key="db", object="postgres", project="atlas")
    m.remember("db is sqlite", key="db", object="sqlite", project="atlas")
    m.remember("db is mysql", key="db", object="mysql", project="falcon")
    f = m.remember("db is oracle", key="db", object="oracle", project="falcon")
    assert m.revert("db", project="atlas")["ok"]
    assert m.current("db", project="atlas")["object"] == "postgres"
    assert m.current("db", project="falcon")["id"] == f


def test_revert_without_a_project_refuses_when_two_projects_hold_the_key(tmp_path):
    m = _store(tmp_path)
    a, b = _two(m)
    out = m.revert(K)
    assert (out["ok"], out["reason"], out["projects"]) == (False, "ambiguous_project", ["atlas", "falcon"])
    out = m.revert(K, project="orion")
    assert (out["ok"], out["reason"]) == (False, "held_by_another_project")
    assert _active(m) == {a, b}


def test_a_revert_capability_is_bound_to_the_projects_value(tmp_path):
    m = _store(tmp_path, revert_authority="s3cret")
    for p in ("atlas", "falcon"):
        m.remember(f"db is one-{p}", key="db", object=f"one-{p}", project=p)
        m.remember(f"db is two-{p}", key="db", object=f"two-{p}", project=p)
    cap = m.revert_capability("db", project="atlas")
    assert m.revert("db", capability=cap, project="falcon")["reason"] == "authorization_required"
    assert m.revert("db", capability=cap, project="atlas")["ok"]
    assert m.current("db", project="atlas")["object"] == "one-atlas"
    assert m.current("db", project="falcon")["object"] == "two-falcon"


def test_a_routed_go_back_stays_inside_the_project(tmp_path):
    m = _store(tmp_path)
    m.remember("region is osaka", key="region", object="osaka", project="atlas")
    m.remember("region is tokyo", key="region", object="tokyo", project="atlas")
    m.remember("region is paris", key="region", object="paris", project="falcon")
    f = m.remember("region is madrid", key="region", object="madrid", project="falcon")
    m.route("go back to the original region", key="region", project="atlas")
    assert m.current("region", project="atlas")["object"] == "osaka"
    assert m.current("region", project="falcon")["id"] == f


def test_an_atlas_revert_lands_after_falcon_wrote_and_a_restore_reaches_atlas(tmp_path):
    m = _store(tmp_path)
    m.remember("db is postgres", key="db", object="postgres", project="atlas")
    m.remember("db is sqlite", key="db", object="sqlite", project="atlas")
    f = m.remember("db is postgres", key="db", object="postgres", project="falcon")
    assert m.revert_now("db", project="atlas")["ok"]
    assert m.current("db", project="atlas")["object"] == "postgres"
    out = m.restore_now("db", "sqlite", project="atlas")
    assert out["ok"] and out["restored"]
    assert m.current("db", project="atlas")["object"] == "sqlite"
    assert m.current("db", project="falcon")["id"] == f


def test_a_signed_revert_restores_into_the_project_it_names(tmp_path):
    m = _store(tmp_path)
    m.remember("db is postgres", key="db", object="postgres", project="atlas")
    a = m.remember("db is sqlite", key="db", object="sqlite", project="atlas")
    m.remember("db is mysql", key="db", object="mysql", project="falcon")
    m.remember("db is oracle", key="db", object="oracle", project="falcon")
    assert m.revert_now("db")["reason"] == "ambiguous_project"
    assert m.submit_revert(m.revert_intent("db", project="falcon"))["ok"]
    assert m.current("db", project="atlas")["id"] == a, "atlas's value is untouched"
    assert m.current("db", project="falcon")["object"] == "mysql"


def test_retire_ends_the_key_for_one_project_and_names_the_others(tmp_path):
    m = _store(tmp_path)
    a, b = _two(m)
    out = m.retire(K, "withdrawn", project="atlas")
    assert out["ids"] == [a] and out["still_active_in_projects"] == ["falcon"]
    assert _active(m) == {b}
    assert m.retire(K, "withdrawn everywhere")["ids"] == [b]


def test_observe_reopens_the_projects_record_and_reaffirm_returns_to_it(tmp_path):
    m = _store(tmp_path)
    m.remember("db is postgres", key="db", object="postgres", project="atlas")
    a = m.remember("db is sqlite", key="db", object="sqlite", project="atlas")
    f = m.remember("db is mysql", key="db", object="mysql", project="falcon")
    out = m.observe("put the db back", key="db", project="atlas")
    assert out["reopened"] and out["surfaced_prior"] == "postgres"
    m.resolve_reopened(a, "reaffirm_prior", project="falcon")       # a steward sitting in another project
    assert m.current("db", project="atlas")["object"] == "postgres"
    assert m.current("db", project="falcon")["id"] == f


def test_rectify_reports_the_value_it_really_corrected(tmp_path):
    from inspeximus.subject_rights import rectify
    m = _store(tmp_path)
    m.remember("email is x@a", key="email", object="x@a", project="atlas")
    b = m.remember("email is x@b", key="email", object="x@b", project="falcon")
    out = rectify(m, "email", "email is y@b", actor="dpo", reason="typo", project="falcon", object="y@b")
    assert out["previous_id"] == b and out["previous_status"] == "superseded"


@pytest.mark.parametrize("view", ["for_tenant", "as_agent"])
def test_the_same_holds_through_a_bound_view(tmp_path, view):
    m = _store(tmp_path)
    v = getattr(m, view)("acme")
    a, b = _two(v)
    assert v.current(K, project="atlas")["id"] == a and v.current(K, project="falcon")["id"] == b
    assert v.revert(K)["reason"] == "ambiguous_project"


# ── the MCP tools ───────────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def mcp(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    import inspeximus.mcp_server as s
    m = _store(tmp_path, "mcp.json")
    monkeypatch.setattr(s, "_MEM", m)
    monkeypatch.setattr(s, "_PROJECT", None)

    def as_project(name):
        monkeypatch.setattr(s, "_PROJECT", name)
        return s
    return as_project, m


def test_mcp_two_servers_on_one_store_keep_their_own_decision(mcp):
    as_project, m = mcp
    a = as_project("atlas").remember_decision("deploy approved", topic="deploy")["id"]
    b = as_project("falcon").remember_decision("deploy refused", topic="deploy")["id"]
    s = as_project("atlas")
    assert [h["text"] for h in s.recall("deploy") if "refused" in h["text"]] == []
    assert s.provenance(key="decision::deploy")["current"]["id"] == a
    assert {h["project"] for h in s.history("decision::deploy")["history"]} == {"atlas", "falcon"}
    assert s.retire_key("decision::deploy", "done")["ids"] == [a]
    assert m.current("decision::deploy", project="falcon")["id"] == b
    # a key only the other project holds is still found by a read, as recall(all_projects=True) finds it
    m.remember("color is red", key="color", object="red", project="falcon")
    assert s.verify_claim("color is red", key="color", object="red")["verdict"] == "supported"


def test_a_value_an_older_version_retired_across_projects_comes_back_by_writing_it_again(tmp_path):
    """The upgrade path docs/API.md states: the old retirement stands until the decision is written again."""
    m = _store(tmp_path, echo_guard=True)
    a, b = _two(m)
    old = next(r for r in m.items if r["id"] == a)
    old["status"] = "superseded"                                    # what 3.27.0 left on disk
    old["meta"].update(superseded_by_policy="keyed_lww", superseded_by_toggle=b)
    assert m.current(K, project="atlas") is None
    again = m.remember_decision("Production deploy is approved", topic="production deploy", project="atlas")
    assert _active(m) == {again, b}


@pytest.mark.parametrize("key", ["lim", None])
@pytest.mark.parametrize("maintain", ["consolidate", "consolidate_clusters", "sleep"])
def test_maintenance_does_not_retire_the_other_projects_fact(tmp_path, key, maintain):
    """Two near-identical texts with different numbers look like a state change. Across projects they are not."""
    m = _store(tmp_path)
    a = m.remember("the retry limit is 5", key=key, object="5", project="atlas")
    b = m.remember("the retry limit is 9", key=key, object="9", project="falcon")
    getattr(m, maintain)()
    assert {r["id"] for r in m.items if r["status"] == "active"} == {a, b}


def test_control_consolidate_still_settles_a_toggle_inside_one_project(tmp_path):
    m = _store(tmp_path)
    m.remember("the retry limit is 5", project="atlas")
    b = m.remember("the retry limit is 9", project="atlas")
    m.consolidate()
    assert {r["id"] for r in m.items if r["status"] == "active"} == {b}


def test_check_conflict_and_the_code_guard_answer_for_the_project(tmp_path):
    from inspeximus.code_guard import check_code, deprecate_symbol, symbol_status
    m = _store(tmp_path)
    m.remember("db is postgres", key="db", object="postgres", project="atlas")
    m.remember("db is sqlite", key="db", object="sqlite", project="falcon")
    assert m.check_conflict("db is sqlite", key="db", object="sqlite", project="falcon") == []
    assert m.check_conflict("db is mysql", key="db", object="mysql", project="falcon")            # control
    deprecate_symbol(m, "old_fn", "atlas_fn", project="atlas")
    deprecate_symbol(m, "old_fn", "falcon_fn", project="falcon")
    for p in ("atlas", "falcon"):
        assert symbol_status(m, "old_fn", project=p)["replacement"] == p + "_fn"
        assert [h["replacement"] for h in check_code(m, "old_fn()", project=p)] == [p + "_fn"]
    assert check_code(m, "old_fn()", project="orion") == []


def test_a_session_digest_does_not_substitute_the_other_projects_value(tmp_path):
    m = _store(tmp_path)
    a, _b = _two(m)
    m.close_session("s1")
    m.retire(K, "withdrawn", project="atlas")
    text = str(m.session_context())
    assert text.count("refused") <= 1, "falcon's decision stands once, never in atlas's place"


# ── found by an independent review of the first version of this fix ─────────────────────────────────
def _two_each(m):
    for p in ("atlas", "falcon"):
        m.remember(f"db is one-{p}", key="db", object=f"one-{p}", project=p)
        m.remember(f"db is two-{p}", key="db", object=f"two-{p}", project=p)


def test_a_capability_for_one_project_cannot_act_on_both_when_the_project_is_left_out(tmp_path):
    m = _store(tmp_path, revert_authority="s3cret")
    _two_each(m)
    cap, before = m.revert_capability("db", project="falcon"), _active(m, "db")
    assert m.route("forget that", key="db", capability=cap)["reason"] == "ambiguous_project"
    assert m.route("go back to the original", key="db", capability=cap)["reason"] == "ambiguous_project"
    assert m.route("db is one-falcon", key="db", object="one-falcon", policy="trusting",
                   capability=cap)["reason"] == "ambiguous_project"
    with pytest.raises(PermissionError, match="project="):
        m.remember("db is one-falcon", key="db", object="one-falcon", reaffirm=True, capability=cap)
    assert _active(m, "db") == before
    assert m.route("forget that", key="db", capability=cap, project="falcon")["forgotten"] == 1    # control
    assert m.current("db", project="atlas")["object"] == "two-atlas"


@pytest.mark.parametrize("obj", ["mysql", None])
def test_a_global_write_has_to_pass_every_projects_guard(tmp_path, obj):
    """A value stale in Atlas passed unstamped because another project held it, and it retired Atlas's value."""
    m = _store(tmp_path, echo_guard=True)
    m.remember("db is mysql", key="db", object="mysql", project="atlas")
    a = m.remember("db is postgres", key="db", object="postgres", project="atlas")
    o = m.remember("db is mysql", key="db", object="mysql", project="orion")
    m.remember("db is mysql", key="db", object=obj)
    assert m.last_write["blocked"] and _active(m, "db") == {a, o}
    g = m.remember("db is oracle", key="db", object="oracle")                                     # control
    assert _active(m, "db") == {g}


def test_rectify_names_the_projects_that_still_hold_the_key(tmp_path):
    from inspeximus.subject_rights import rectify
    m = _store(tmp_path)
    a = m.remember("phone is 111", key="phone", object="111", project="atlas")
    out = rectify(m, "phone", "phone is 222", actor="dpo", reason="typo", project="falcon", object="222")
    assert out["previous_id"] is None and out["still_active_in_projects"] == ["atlas"]
    b = out["new_id"]
    out = rectify(m, "phone", "phone is 333", actor="dpo", reason="typo", object="333")
    assert set(out["previous_ids"]) == {a, b} and "still_active_in_projects" not in out


def test_route_reports_what_happened_when_projects_share_the_key(tmp_path):
    m = _store(tmp_path, echo_guard=True)
    m.remember("k is xray", key="k", object="xray", project="atlas")
    m.remember("k is yankee", key="k", object="yankee", project="falcon")
    out = m.route("k is xray", key="k", object="xray")
    assert (out["action"] == "blocked") == (out["id"] not in _active(m, "k"))


@pytest.mark.parametrize("guard", [True, False])
def test_route_writes_a_value_another_project_retired(tmp_path, guard):
    """The global value was retired by Falcon, so Atlas has none: repeating it is a write, not a duplicate."""
    m = _store(tmp_path, echo_guard=guard)
    m.remember("k is golf", key="k", object="golf")
    m.remember("k is bravo", key="k", object="bravo", project="falcon")
    out = m.route("k is golf", key="k", object="golf", project="atlas")
    assert out["action"] == "remembered" and m.current("k", project="atlas")["id"] == out["id"]
    assert m.route("k is golf", key="k", object="golf", project="atlas")["action"] == "noop"      # control


def test_as_of_and_believed_at_see_that_another_project_ended_the_global_value(tmp_path):
    m = _store(tmp_path)
    g = m.remember("k is golf", key="k", object="golf")
    now = m.items[0]["ts"] + 5
    assert m.as_of("k", now, project="atlas")["id"] == g == m.believed_at("k", now, project="atlas")["id"]
    m.remember("k is bravo", key="k", object="bravo", project="falcon")
    now = max(r["ts"] for r in m.items) + 5
    assert m.current("k", project="atlas") is None
    assert m.as_of("k", now, project="atlas") is None
    assert m.as_of("k", now, as_recorded=now, project="atlas") is None
    assert m.believed_at("k", now, project="atlas") is None


def test_a_tenants_restore_does_not_depend_on_another_tenants_projects(tmp_path):
    stamps = []
    for other in (False, True):
        m = _store(tmp_path, f"t{other}.json")
        v = m.for_tenant("acme")
        v.remember("k is one", key="k", object="one", project="atlas")
        v.remember("k is two", key="k", object="two", project="atlas")
        if other:
            m.for_tenant("globex").remember("k is x", key="k", object="x", project="falcon")
        rid = v.restore_now("k", "one")["restored"]
        stamps.append(next(r for r in v.items if r["id"] == rid)["meta"].get("project"))
    assert stamps == ["atlas", "atlas"]


def test_session_context_and_index_lines_keep_both_projects_apart(tmp_path):
    m = _store(tmp_path)
    a, b = _two(m)
    m.close_session("s1")
    text = str(m.session_context())
    assert "approved" in text and "refused" in text
    assert m.set_index_line(K, "deploy decision")["reason"] == "ambiguous_project"
    assert m.set_index_line(a, "atlas deploys")["records"] == 1
    assert "index_line" not in next(r for r in m.items if r["id"] == b)["meta"]


def test_rederive_gives_each_derived_fact_its_own_projects_correction(tmp_path):
    m = _store(tmp_path)
    for p in ("atlas", "falcon"):
        root = m.remember("host is OLDHOST", key="host", object="OLDHOST", project=p, source={"doc": "vendor"})
        m.remember(f"{p} backups go to OLDHOST", project=p, derived_from=[root])
    m.retract_lineage("vendor")
    m.remember("host is NEWA", key="host", object="NEWA", project="atlas", source={"doc": "ops"})
    m.remember("host is NEWB", key="host", object="NEWB", project="falcon", source={"doc": "ops"})
    assert m.rederive("vendor")["rederived"] == 2
    live = {r["text"]: r["meta"].get("project") for r in m.items if r["status"] == "active" and not r.get("key")}
    assert live == {"atlas backups go to NEWA": "atlas", "falcon backups go to NEWB": "falcon"}


# ── a memory that names no project ─────────────────────────────────────────────────────────────────
def _own_and_unstamped(m, own_first=True):
    """Two memories equally relevant to the query. The unstamped one is about another project, unlabelled."""
    rows = [("Ana approved the deploy request for falcon", "falcon"), ("Ana refused the deploy request for harbor", None)]
    ids = {}
    for text, project in rows if own_first else rows[::-1]:
        ids[project] = m.remember(text, project=project)
    return ids["falcon"], ids[None]


Q = "Ana deploy request"


@pytest.mark.parametrize("own_first", [True, False])
def test_at_equal_relevance_the_projects_own_memory_comes_first_and_the_other_is_labelled(tmp_path, own_first):
    m = _store(tmp_path)
    own, loose = _own_and_unstamped(m, own_first)
    hits = m.recall(Q, k=5, project="falcon")
    assert hits[0]["relevance"] == hits[1]["relevance"], "the fixture no longer ties, so it proves nothing"
    assert [h["id"] for h in hits] == [own, loose]
    assert "project_unknown" not in hits[0] and hits[1]["project_unknown"] is True
    assert m.recall(Q, k=1, project="falcon")[0]["id"] == own


def test_a_more_relevant_unstamped_memory_still_comes_first(tmp_path):
    m = _store(tmp_path)
    own = m.remember("Ana likes tea", project="falcon")
    loose = m.remember("Ana approved the deploy request")
    assert [h["id"] for h in m.recall(Q, k=5, project="falcon")] == [loose, own]


def test_a_recall_with_no_project_carries_no_label(tmp_path):
    m = _store(tmp_path)
    _own_and_unstamped(m)
    hits = m.recall(Q, k=5)
    assert len(hits) == 2 and not any("project_unknown" in h for h in hits)


def test_project_only_leaves_the_unstamped_memory_out_on_every_repeat(tmp_path):
    """Repeated and interleaved: the pool is cached per argument set, and a key without the flag serves the wrong one."""
    m = _store(tmp_path)
    own, loose = _own_and_unstamped(m)
    for _ in range(4):
        assert {h["id"] for h in m.recall(Q, k=5, project="falcon")} == {own, loose}
        assert [h["id"] for h in m.recall(Q, k=5, project="falcon", project_only=True)] == [own]
    assert m.recall(Q, k=5, project="orion", project_only=True) == []


def test_project_only_inside_a_shared_report_pool(tmp_path):
    from inspeximus import core
    m = _store(tmp_path)
    own, loose = _own_and_unstamped(m)
    with core._shared_recall_pool(m):
        assert {h["id"] for h in m.recall(Q, k=5, project="falcon")} == {own, loose}
        assert [h["id"] for h in m.recall(Q, k=5, project="falcon", project_only=True)] == [own]


def test_project_only_without_a_project_is_an_error(tmp_path):
    m = _store(tmp_path)
    _own_and_unstamped(m)
    with pytest.raises(ValueError, match="needs project"):
        m.recall(Q, project_only=True)


def test_mcp_recall_labels_the_unstamped_memory_and_can_leave_it_out(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    from inspeximus import mcp_server as srv
    m = _store(tmp_path)
    own, loose = _own_and_unstamped(m)
    monkeypatch.setattr(srv, "_MEM", m)
    monkeypatch.setattr(srv, "_PROJECT", "falcon")
    hits = srv.recall(Q)
    assert [(h["id"], h.get("project_unknown")) for h in hits] == [(own, None), (loose, True)]
    assert [h["id"] for h in srv.recall(Q, project_only=True)] == [own]
    with pytest.raises(ValueError):
        srv.recall(Q, project_only=True, all_projects=True)
