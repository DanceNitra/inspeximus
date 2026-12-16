"""A record's `iso` must be the rendering of that record's own `ts`.

`remember` wrote the two fields from two separate clock reads: `ts = time.time()` and then
`iso = strftime(gmtime())`. When the second ticks between them, the record carries an `iso` one
second away from its own `ts`, and anything that re-derives the string disagrees with the stored one.
`_normalise_loaded` does exactly that for a record that lacks `iso`, so AUDIT-B's control
(test_open_infers_and_formats_only_what_a_record_lacks) failed in CI on 2026-12-16: it stripped a
stored iso of ...58Z and got ...59Z back.

That control can only catch this when the clock happens to tick in the gap, so it is a flake on a real
defect. Here the gap is forced, and the check is deterministic in both directions: on the two-read
code this test fails every run, not one in a hundred.
"""
import os
import sys
import time as _time
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import inspeximus.core as core  # noqa: E402
from inspeximus._surface import open_store  # noqa: E402


@pytest.fixture
def clean_home(tmp_path, monkeypatch):
    for k in [k for k in os.environ if k.startswith("INSPEXIMUS_")]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    return tmp_path


def test_iso_renders_the_records_own_ts_when_the_second_ticks(clean_home, monkeypatch):
    m = open_store(str(clean_home / "s.json"))

    # The clock ticks once between the two reads remember() made. A no-argument gmtime() therefore
    # answers one second later than the ts the same record stores.
    frozen = _time.time()
    proxy = types.SimpleNamespace(**{k: getattr(_time, k) for k in dir(_time) if not k.startswith("__")})
    proxy.time = lambda: frozen
    proxy.gmtime = lambda *a: _time.gmtime(a[0] if a else frozen + 1)
    monkeypatch.setattr(core, "time", proxy)
    try:
        rid = m.remember("a record written while the second ticks")
    finally:
        monkeypatch.setattr(core, "time", _time)

    rec = next(r for r in m._items if r["id"] == rid)
    want = _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(rec["ts"]))
    assert rec["iso"] == want, (
        f"the record stores ts={rec['ts']!r}, which renders as {want!r}, but its iso is {rec['iso']!r}")
