"""3.16.3: the run-end guard counts a chain head as this run's only when its store is under this run's own temp root.

Measured 2026-10-05: a -m mutation run failed the guard on 6 heads of temporary `s.json` stores, and each of the 4
mutation-marked files, run alone with a watcher polling the heads directory every 0.1 s, wrote none. The guard
attributed a head by whether its store sat under the SYSTEM temp directory, so another session's temp store
failed this run. The conftest now points TEMP, TMP and TMPDIR at a root it creates, and the guard counts a head
as a leak only when its store is under that root. A head it cannot read, or one that names no store, still fails:
what the guard cannot attribute is never excused.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _home_guard  # noqa: E402

HEADS = os.path.join("AppData", "Roaming", "inspeximus", "heads")


def _home(tmp_path):
    home = tmp_path / "realhome"
    (home / HEADS).mkdir(parents=True)
    return str(home)


def _head(home, name, store):
    with open(os.path.join(home, HEADS, name), "w", encoding="utf-8") as fh:
        if store is None:
            fh.write("{not json")
        else:
            json.dump({"path": store} if store else {"genesis": "x"}, fh)


def _classify(tmp_path, store):
    home = _home(tmp_path)
    run_root = tmp_path / "this-run"
    other = tmp_path / "another-process-temp"
    run_root.mkdir()
    other.mkdir()
    before = _home_guard.snapshot(home)
    _head(home, "h1.json", store(str(run_root), str(other)))
    after = _home_guard.snapshot(home)
    return _home_guard.classify(before, after, home, temp_roots=[str(run_root)])


def test_a_head_of_another_process_temp_store_is_reported_not_failed(tmp_path):
    fail, info = _classify(tmp_path, lambda run, other: os.path.join(other, "tmpabc", "s.json"))
    assert not fail, fail
    assert any("another process" in x for x in info), info


def test_a_head_of_a_store_under_this_runs_temp_root_fails(tmp_path):
    fail, info = _classify(tmp_path, lambda run, other: os.path.join(run, "tmpxyz", "s.json"))
    assert fail and any("new files in the real key home" in x for x in fail), (fail, info)


def test_a_head_the_guard_cannot_read_fails(tmp_path):
    """G-1b: a foreign head is written atomically, so an unreadable one is not a live writer's."""
    fail, _ = _classify(tmp_path, lambda run, other: None)
    assert fail and any("h1.json" in x for x in fail), fail


def test_a_head_that_names_no_store_fails(tmp_path):
    fail, _ = _classify(tmp_path, lambda run, other: "")
    assert fail and any("h1.json" in x for x in fail), fail


def test_every_test_and_its_children_use_this_runs_temp_root():
    """The attribution above is only as good as this: TEMP points at the run's root in every worker."""
    root = os.environ.get("PYTEST_INSPEXIMUS_RUN_TMP")
    assert root and os.path.isdir(root), "the conftest did not create this run's temp root"
    r = os.path.normcase(os.path.realpath(root))
    for name in ("TEMP", "TMP", "TMPDIR"):      # a fixture may narrow it to a subdirectory; never outside
        v = os.environ.get(name) or ""
        assert os.path.normcase(os.path.realpath(v)).startswith(r), (name, v, root)
    assert os.path.normcase(os.path.realpath(tempfile.gettempdir())).startswith(r)
    assert os.path.normcase(os.path.realpath(tempfile.mkdtemp())).startswith(r)


# ── the whole key home, in both views (AUDIT-A, 2026-10-08) ─────────────────────────────────────────────────────
KEYS = os.path.join("AppData", "Roaming", "inspeximus", "keys")
PKG = os.path.join("AppData", "Local", "Packages", "PythonSoftwareFoundation.Python.3.12_qbz5n2kfra8p0", "LocalCache",
                   "Roaming", "inspeximus")


def _run_temp_head(home, name, tag, run_root, view=os.path.join("AppData", "Roaming", "inspeximus")):
    os.makedirs(os.path.join(home, view, "heads"), exist_ok=True)
    with open(os.path.join(home, view, "heads", tag + ".json"), "w", encoding="utf-8") as fh:
        json.dump({"path": os.path.join(run_root, "tmpq", "s.json")}, fh)


def _new_file(tmp_path, rel, name, head_store=None, head_view=None):
    """Create `rel/name` after the snapshot; with `head_store`, a head with the same tag names that store."""
    home = _home(tmp_path)
    os.makedirs(os.path.join(home, rel), exist_ok=True)
    before = _home_guard.snapshot(home)
    with open(os.path.join(home, rel, name), "w", encoding="utf-8") as fh:
        fh.write("00" * 32)
    if head_store is not None:
        view = head_view or os.path.dirname(rel)
        os.makedirs(os.path.join(home, view, "heads"), exist_ok=True)
        with open(os.path.join(home, view, "heads", name.split(".")[0] + ".json"), "w", encoding="utf-8") as fh:
            json.dump({"path": head_store}, fh)
    after = _home_guard.snapshot(home)
    return _home_guard.classify(before, after, home, temp_roots=[str(tmp_path / "this-run")])


def test_control_a_key_that_pairs_with_a_head_of_a_run_temp_store_fails_the_run(tmp_path):
    """The float16 probe wrote keys here and the guard, which listed only heads, saw nothing."""
    store = str(tmp_path / "this-run" / "tmpq" / "s.json")
    fail, _ = _new_file(tmp_path, KEYS, "6cf7868f990c36a8.guards.key", head_store=store)
    assert fail and any("6cf7868f990c36a8.guards.key" in x for x in fail), fail


def test_a_key_that_pairs_with_no_run_head_is_reported_not_failed(tmp_path):
    """G-1: a live hook or session writes keys while a suite runs. Measured 2026-10-08: 6cf7868f990c36a8 appeared two
    minutes into a run that had written none."""
    fail, info = _new_file(tmp_path, KEYS, "6cf7868f990c36a8.guards.key")
    assert not fail, fail
    assert any("6cf7868f990c36a8.guards.key" in x and "modified" in x for x in info), info


def test_a_key_that_pairs_with_a_head_of_another_process_is_reported_not_failed(tmp_path):
    other = str(tmp_path / "elsewhere" / "s.json")
    fail, info = _new_file(tmp_path, KEYS, "abc.guards.key", head_store=other)
    assert not fail and any("abc.guards.key" in x and "elsewhere" in x for x in info), (fail, info)


def test_a_salt_that_pairs_with_a_run_head_fails_and_one_that_does_not_is_information(tmp_path):
    salts = os.path.join("AppData", "Roaming", "inspeximus", "salts")
    store = str(tmp_path / "a" / "this-run" / "tmpq" / "s.json")
    fail, _ = _new_file(tmp_path / "a", salts, "x.salt", head_store=store)
    assert fail, fail
    fail, info = _new_file(tmp_path / "b", salts, "x.salt")
    assert not fail and info, (fail, info)


def test_a_stamp_auto_record_that_names_a_run_store_fails(tmp_path):
    rel = os.path.join("AppData", "Roaming", "inspeximus", "stamp-auto")
    home = _home(tmp_path)
    os.makedirs(os.path.join(home, rel))
    before = _home_guard.snapshot(home)
    with open(os.path.join(home, rel, "t.json"), "w", encoding="utf-8") as fh:
        json.dump({"store": str(tmp_path / "this-run" / "tmpq" / "s.json")}, fh)
    fail, _ = _home_guard.classify(before, _home_guard.snapshot(home), home, temp_roots=[str(tmp_path / "this-run")])
    assert fail and any("t.json" in x for x in fail), fail


def test_a_removal_still_fails_the_run(tmp_path):
    home = _home(tmp_path)
    os.makedirs(os.path.join(home, KEYS))
    with open(os.path.join(home, KEYS, "old.guards.key"), "w", encoding="utf-8") as fh:
        fh.write("00")
    before = _home_guard.snapshot(home)
    os.remove(os.path.join(home, KEYS, "old.guards.key"))
    fail, _ = _home_guard.classify(before, _home_guard.snapshot(home), home, temp_roots=[str(tmp_path / "this-run")])
    assert fail and any("-1" in x for x in fail), fail


def test_a_key_in_the_store_pythons_package_copy_pairs_with_a_run_head_there(tmp_path):
    """A Store Python redirects writes under APPDATA into its package folder; that view is listed as well."""
    store = str(tmp_path / "this-run" / "tmpq" / "s.json")
    fail, _ = _new_file(tmp_path, os.path.join(PKG, "keys"), "abc.guards.key", head_store=store, head_view=PKG)
    assert fail and any("Packages" in x for x in fail), fail


def test_a_live_head_in_the_package_copy_is_reported_not_failed(tmp_path):
    home = _home(tmp_path)
    os.makedirs(os.path.join(home, PKG, "heads"))
    before = _home_guard.snapshot(home)
    with open(os.path.join(home, PKG, "heads", "h.json"), "w", encoding="utf-8") as fh:
        json.dump({"path": str(tmp_path / "elsewhere" / "s.json")}, fh)
    fail, info = _home_guard.classify(before, _home_guard.snapshot(home), home,
                                      temp_roots=[str(tmp_path / "this-run")])
    assert not fail and info, (fail, info)


# ── G-1a: a key of a temp store with no head is found by hashing the run's temp tree ─────────────────────────────────────
def _tag_of(path):
    import hashlib
    return hashlib.sha256(os.path.abspath(path).encode("utf-8")).hexdigest()[:16]


def _key_for(tmp_path, make_store=True, as_dir=False):
    home = _home(tmp_path)
    run = tmp_path / "this-run"
    store = run / "tmpq" / ("coding" if as_dir else "s.json")
    store.parent.mkdir(parents=True)
    if as_dir:
        store.mkdir()
    elif make_store:
        store.write_text("[]")
    keys = os.path.join(home, KEYS)
    os.makedirs(keys, exist_ok=True)
    before = _home_guard.snapshot(home)
    with open(os.path.join(keys, _tag_of(str(store)) + ".guards.key"), "w", encoding="utf-8") as fh:
        fh.write("00" * 32)
    return _home_guard.classify(before, _home_guard.snapshot(home), home, temp_roots=[str(run)])


def test_a_key_of_a_run_temp_store_with_no_head_fails(tmp_path):
    """AUDIT-A's head-less harness keys: their tag is the hash of a path the run created."""
    fail, info = _key_for(tmp_path)
    assert fail and any(".guards.key" in x for x in fail), (fail, info)


def test_a_key_of_a_run_temp_folder_fails_too(tmp_path):
    fail, _ = _key_for(tmp_path / "d", as_dir=True)
    assert fail, fail


def test_a_key_whose_tag_matches_nothing_under_the_run_is_still_information(tmp_path):
    fail, info = _new_file(tmp_path, KEYS, "0123456789abcdef.guards.key")
    assert not fail and info, (fail, info)


# ── a session set removed while the suite runs (G-1c, 2026-12-23) ───────────────────────────────────────────────
KH = os.path.join("AppData", "Roaming", "inspeximus")


def _removed(tmp_path, rel, age_days, transcript=None, times=True):
    """Classify a run during which `rel` (under the key home), last written `age_days` ago, disappears."""
    import time
    home = _home(tmp_path)
    p = os.path.join(home, KH, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("{}")
    t = time.time() - age_days * 86400
    os.utime(p, (t, t))
    if transcript:
        d = os.path.join(home, ".claude", "projects", "p")
        os.makedirs(d)
        with open(os.path.join(d, transcript + ".jsonl"), "w", encoding="utf-8") as fh:
            fh.write("{}")
    before, seen = _home_guard.snapshot(home), _home_guard.seen_times(home)
    os.unlink(p)
    return _home_guard.classify(before, _home_guard.snapshot(home), home, temp_roots=[str(tmp_path / "this-run")],
                                seen_before=seen if times else None)


def test_an_expired_session_set_removed_by_a_live_hook_is_reported_not_failed(tmp_path):
    fail, info = _removed(tmp_path, os.path.join("seen", "a.json"), 7.01)
    assert not fail, fail
    assert any("a.json" in x and "removed by live sessions" in x for x in info), info


def test_a_fresh_set_of_a_live_session_is_reported_not_failed(tmp_path):
    import hashlib
    sid = "2bd3daea-959e-40be-9a9d-ca9be0412f4b"
    name = os.path.join("seen", hashlib.sha256(sid.encode("utf-8")).hexdigest()[:32] + ".json")
    fail, info = _removed(tmp_path / "a", name, 0.1, transcript=sid)
    assert not fail and info, (fail, info)
    fail, _ = _removed(tmp_path / "b", name, 0.1, transcript="another-session")
    assert fail, "a set of a session with no transcript here is not a live session's"


def test_control_every_other_removed_file_still_fails(tmp_path):
    for i, (rel, age, times) in enumerate(((os.path.join("seen", "a.json"), 6.9, True),
                                           (os.path.join("seen", "a.json"), 30, False),
                                           (os.path.join("keys", "a.guards.key"), 30, True),
                                           (os.path.join("heads", "a.json"), 30, True))):
        fail, info = _removed(tmp_path / str(i), rel, age, times=times)
        assert fail and any("-1" in x for x in fail), (rel, age, times, fail, info)


def test_the_name_of_a_set_is_the_one_the_hook_writes():
    """The attribution depends on the file name `_seen` builds from a session id."""
    import hashlib
    from inspeximus import _seen
    assert os.path.basename(_seen._path("abc")) == hashlib.sha256(b"abc").hexdigest()[:32] + ".json"
