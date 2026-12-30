"""No regular expression in inspeximus grows worse than linear on its own keywords (3.21.1, AUDIT-A F-1, F-4).

The class check, in CI. tests/_redos_attack.py collects every compiled pattern, every regex-looking string literal in
a module that imports `re`, and every object that stands in for a regex, and attacks each with input built from its
own keywords. The first 3.21.1 scan ran outside the repository and missed 13 patterns: strings in a list handed to
re.search at run time, and rules whose keyword its pumps never repeated. This test keeps that class closed: a new
pattern that backtracks fails here on the push that adds it.

EXCLUDED, BY NAME AND WITH THE REASON CHECKED: the seven key-extraction patterns and the clause split inside
derive_key. They backtrack on long runs of whitespace, which derive_key collapses to one space before any of them
runs (3.20). The test asserts that derive_key is their only caller, and attacks derive_key with each one's pumps."""
import ast
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _redos_attack as ra  # noqa: E402

from inspeximus import core  # noqa: E402

EXCLUDED_NAMES = ("_EX_REL", "_EX_OF", "_EX_HEAD", "_EX_MINE", "_EX_CHANGE", "_EX_VERB", "_EX_IS")
CLAUSE_SPLIT = r"[,;]|\s+--\s+|\s+—\s+"
OLD_FRAME = r"</([A-Za-z_][\w.:-]{1,32})>\s*(?:<([A-Za-z_][\w.:-]{1,32})>.*?</\2>\s*)+\Z"
OLD_CHECKOUT = r"\bgit\s+checkout\b[^\n]*?\s(?:--\s|-f\b|--force\b)"


def _excluded():
    return {getattr(core, n).pattern for n in EXCLUDED_NAMES} | {CLAUSE_SPLIT}


@pytest.fixture(scope="module")
def collected():
    return ra.everything()


def test_control_the_attack_flags_the_old_frame_guard_and_an_old_replay_rule():
    # The four kinds the 3.21.1 rounds fixed, as they were: exponential tags, a repeated keyword before a flag, a
    # pattern held as a string in _PRE_PATTERNS (two of them), and the memory index link reader.
    for pat, flags in ((OLD_FRAME, re.S), (OLD_CHECKOUT, re.I),
                       (r"gh\s+(issue|pr)\s+comment\b|gh\s+api[^|]*\bcomments\b", re.I),
                       (r"git\s+push\s+.*--force", re.I), (r"\]\(([^)]+\.md)\)", 0)):
        rx = re.compile(pat, flags)
        assert ra.attack(rx.search, ra.pumps(pat, flags)), "the harness cannot see a known quadratic pattern: %s" % pat


class _Modeled:
    """A callable whose time is MODELED, never measured: `seconds(len(text))`, plus `stall` on the first reading of
    the `stall_step`-th size the ladder reads as the minimum of 3, that is, a step of its growth phase.

    CLOCK-FREE (3.21.1, mutload pass 1): the first version busy-waited on the clock and stalled at a fixed size. Under
    load its screening calls crossed 2 ms at a smaller size, the growth window ended before that size, the stall was
    never read, and the control failed on correct code. A test of the rule must not depend on the clock it guards
    against, so `ra._best` reads this model instead (see the fixture `modeled`)."""

    def __init__(self, seconds, stall_step=None, stall=0.0):
        self.seconds, self.stall_step, self.stall = seconds, stall_step, stall
        self.growth, self.stalled = [], False

    def __call__(self, text):
        raise AssertionError("a modeled callable is read through ra._best, never called")

    def read(self, n, reps):
        t = self.seconds(n)
        if self.growth and n > 2 * max(self.growth):
            t += getattr(self, "spike", 0.0)              # a load phase on the confirmation's larger calls only
        if reps > 1 and n not in self.growth:
            self.growth.append(n)
            if len(self.growth) == self.stall_step and not self.stalled:
                self.stalled = True                       # one stall, on the first reading of one size only
                t += self.stall
        return t


@pytest.fixture
def modeled(monkeypatch):
    monkeypatch.setattr(ra, "_best", lambda fn, s, reps=3: fn.read(len(s), reps))


def test_one_stall_on_a_linear_call_is_not_a_verdict(modeled):
    # CI run 39372338135 flagged the linear _secrets._ASSIGN on one stall: 0.001 s at 7,047 characters, 0.015 s at
    # 28,863. Here a linear call (4 ms at 10,000 characters) stalls 40 ms once, at the 6th step of the growth phase.
    # The exponent over the ladder reads above 1.6, so the old rule flagged it; the confirmation at 4x must clear it.
    linear = _Modeled(lambda n: 4e-7 * n, stall_step=6, stall=0.04)
    assert ra.attack(linear, [("", "ab")]) is None
    assert linear.stalled, "the stall was never read: the test proves nothing"
    # CONTROL: the stall really reaches the ladder, and without the confirmation it is a verdict.
    seen = _Modeled(lambda n: 4e-7 * n, stall_step=6, stall=0.04)
    real, ra._confirmed = ra._confirmed, lambda *a: True
    try:
        assert ra.attack(seen, [("", "ab")]), "the stall no longer moves the exponent: the test proves nothing"
    finally:
        ra._confirmed = real
    # CONTROL: the confirmation passes a call that is quadratic (4 ms at 10,000 characters, 64 ms at 40,000).
    assert ra.attack(_Modeled(lambda n: 4e-11 * n * n), [("", "ab")])


def test_a_load_spike_on_the_larger_confirmation_calls_is_not_a_verdict(modeled):
    # Stress run 1 under load: core._INSTRUCTION_SHAPES, which is linear, read 0.056 s at 164,088 characters against
    # under 0.007 s at 41,022, because one load phase fell on the larger side only. Modeled here: a linear call
    # (4 ms at 10,000 characters) with a stall on its way up the ladder, then 60 ms more on every confirmation read
    # over twice the ladder's largest size. With the floor on the larger call, read back to back, this was a verdict;
    # with the smaller call grown to the floor itself and the sides interleaved, it is not.
    spiked = _Modeled(lambda n: 4e-7 * n, stall_step=6, stall=0.04)
    spiked.spike = 0.06
    assert ra.attack(spiked, [("", "ab")]) is None
    assert spiked.stalled, "the stall was never read, so the confirmation never ran: the test proves nothing"


class _Curve:
    """A modeled callable for `_confirmed` alone: `seconds(chars)`, and every size it was read at, with its time."""

    def __init__(self, seconds):
        self.seconds, self.reads = seconds, []

    def __call__(self, text):
        raise AssertionError("a modeled callable is read through ra._best, never called")

    def read(self, n, reps):
        t = self.seconds(n)
        self.reads.append((n, t))
        return t


def test_the_confirmation_of_an_exponential_pattern_never_makes_one_unbounded_call(modeled):
    # CI job 119669956499 (test (3.9), 2026-10-22): the old frame guard reached _confirmed, whose floor stopped at 306
    # characters (0.140 s), and its one call at 2k sat for 15 minutes until the session watchdog ended the run. Modeled
    # on the growth measured on PC1: x2.22 per 17-character repeat. The single call at 2k would take 2.4e5 s.
    unit = "</Aa> <Aa>a</Aa> "
    frame = _Curve(lambda n: 0.140 * 2.22 ** ((n - 306) / 17.0))
    assert ra._confirmed(frame, "", unit, "\x00!", 18, [])
    longest = max(t for _n, t in frame.reads)
    assert longest < 2.0, "a call of %.3g s at %d characters" % max((t, n) for n, t in frame.reads)


def test_one_stall_does_not_stand_in_for_the_confirmation_floor(modeled):
    # Full suite under load, 2026-12-30: claude_code._NO_REPLAY's `kill ... -name` stand-in, which is linear (13 ms at
    # 50,000 characters, 984 ms at 3,200,000), read 0.003 s at 11,690 characters against 0.087 s at 46,760. One stalled
    # reading had passed CONFIRM_FLOOR, so the smaller call stayed at 3 ms, where a load phase on the larger one decides.
    def stalled_once(seconds, spike=0.0):
        reads = []

        def f(n):
            reads.append(n)
            return seconds(n) + (0.06 if len(reads) == 1 else 0.0) + (spike if n > 400 else 0.0)
        return _Curve(f)
    linear = stalled_once(lambda n: 0.003 * n / 200.0, spike=0.06)
    assert not ra._confirmed(linear, "", "ab", "", 100, [])
    assert linear.reads[0][1] > ra.CONFIRM_FLOOR, "the stall never passed the floor: the test proves nothing"
    # CONTROL: the same stall on a quadratic call does not hide it.
    assert ra._confirmed(stalled_once(lambda n: 0.003 * (n / 200.0) ** 2), "", "ab", "", 100, [])


def test_a_slow_step_of_the_doubling_is_compared_not_flagged(modeled):
    # The doubling stops at the first step past SLOW_SECONDS. That stop is not a verdict: a LINEAR call that is slow
    # already at k (0.45 s at 200 characters) crosses 0.5 s on its first eighth-step and must still be cleared, by the
    # same exponent the 4x comparison uses, read at that step.
    linear = _Curve(lambda n: 0.45 * n / 200.0)
    assert not ra._confirmed(linear, "", "ab", "", 100, [])
    assert max(t for _n, t in linear.reads) > ra.SLOW_SECONDS, "the doubling never passed SLOW_SECONDS: no proof"
    # CONTROL: a quadratic call that crosses 0.5 s on the same step is still a verdict.
    assert ra._confirmed(_Curve(lambda n: 0.45 * (n / 200.0) ** 2), "", "ab", "", 100, [])


def test_control_the_collection_reaches_the_patterns_the_first_scan_missed(collected):
    rows, skipped, _failed = collected
    pats = {p for _w, p, _f, _u in rows}
    assert r"git\s+add\s+(-f|--force)\b" in pats, "the _PRE_PATTERNS strings are not collected"
    from inspeximus import claude_code as cc
    stand_ins = {p for w, p, _f, _u in rows if w.endswith("[stand-in]")}
    for pat in (cc._GhComments.pattern, cc._ForcePush.pattern, core._SMUGGLED_PARAMS.pattern, cc._CMD_POS.pattern,
                core._RESTORE_INTENT, cc._RmRecursive.pattern, OLD_CHECKOUT):
        assert pat in stand_ins, "not attacked through its stand-in: %s" % pat
        assert pat not in {p for w, p, _f, _u in rows if not w.endswith("[stand-in]")}, "a reference copy is attacked"
    assert len(rows) > 300, len(rows)


# ---- R2-2: who may use the excluded patterns, across the whole package ----
GUARDED = set(EXCLUDED_NAMES) | {"_ex_parse_clause"}


def _excluded_uses(sources):
    """Every use of an excluded pattern, or of _ex_parse_clause, that is not one of the three allowed ones: the
    module-level definition in core.py, a use inside _ex_parse_clause, and the call inside derive_key. Counted by name
    anywhere in the package: an import from .core, an alias, an attribute (`core._EX_REL`), and a string that names
    one (`globals()["_EX_OF"]`, `getattr(core, "_EX_OF")`)."""
    bad = []
    for rel, src in sources.items():
        tree = ast.parse(src)
        parents = {}
        for n in ast.walk(tree):
            for c in ast.iter_child_nodes(n):
                parents[c] = n

        def inside(node):
            while node in parents:
                node = parents[node]
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    return node.name
            return None
        for n in ast.walk(tree):
            name = (n.id if isinstance(n, ast.Name) else n.attr if isinstance(n, ast.Attribute)
                    else n.name.split(".")[-1] if isinstance(n, ast.alias)
                    else n.value if isinstance(n, ast.Constant) and isinstance(n.value, str) else None)
            if name not in GUARDED:
                continue
            fn = inside(n)
            ok = rel.endswith("inspeximus/core.py") and (
                (isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and fn is None
                 and isinstance(parents.get(n), ast.Assign))                       # the definition
                or (fn == "_ex_parse_clause" and name in EXCLUDED_NAMES)
                or (fn == "derive_key" and name == "_ex_parse_clause" and isinstance(parents.get(n), ast.Call)))
            if not ok:
                bad.append("%s:%d %s (%s)" % (rel, getattr(n, "lineno", 0), name, type(n).__name__))
    return bad


def _package_sources():
    out = {}
    for dp, _d, fs in os.walk(os.path.dirname(core.__file__)):
        for f in fs:
            if f.endswith(".py"):
                p = os.path.join(dp, f)
                out[p.replace(os.sep, "/")] = open(p, encoding="utf-8").read()
    return out


def test_the_excluded_patterns_are_used_only_inside_derive_key_anywhere_in_the_package():
    src = open(core.__file__, encoding="utf-8").read()
    assert CLAUSE_SPLIT in src and src.count(CLAUSE_SPLIT) == 1
    assert _excluded_uses(_package_sources()) == []


AUDIT_A_BYPASSES = {
    # AUDIT-A R2-2: each passed the first version of the check above
    "inspeximus/_ex_user.py": "from .core import _EX_REL, _ex_parse_clause\n\ndef raw_match(text):\n"
                              "    return _EX_REL.match(text)\n",
    "inspeximus/core.py": "import re\n_EX_REL = re.compile('x')\n_ALIAS = _EX_REL\n\ndef f(t):\n    return _ALIAS.match(t)\n\n"
                          "def g(t):\n    return globals()['_EX_OF'].match(t)\n",
}


def test_control_the_walk_reports_audit_as_three_bypasses():
    bad = _excluded_uses(AUDIT_A_BYPASSES)
    assert any("_ex_user.py" in b and "_EX_REL" in b for b in bad), bad            # another module imports it
    assert any("core.py:3 _EX_REL" in b for b in bad), bad                          # a module-level alias
    assert any("core.py:9 _EX_OF (Constant)" in b for b in bad), bad               # globals()['_EX_OF']


# ---- R2-1: every re call whose pattern is not a plain literal is on this reviewed list ----
# (file, enclosing function, pattern source) -> why it cannot backtrack, or which attack covers it. A new site, or a
# changed one, fails test_every_re_call_with_a_built_pattern_is_reviewed until it is read and added here.
REVIEWED = {
    ("inspeximus/context_saver.py", "_span", "re.escape(s)"):
        "an escaped question stem: a literal with no quantifier, so finditer scans once: linear",
    ("inspeximus/_storelink.py", "_components", "'[' + re.escape(seps) + ']+'"):
        "one character class with +: linear",
    ("inspeximus/archive.py", "_segment_rx", "re.escape(p.stem) + '\\\\.archive-\\\\d{4}-\\\\d{2}\\\\.\\\\d+' + re.escape(p.suffix) + '$'"):
        "an escaped file stem, fixed digit runs and an escaped suffix, anchored at $: linear; reads file names",
    ("inspeximus/archive.py", "segment_files", "rx.pattern[:-1] + '\\\\.tmp\\\\.\\\\d+$'"):
        "_segment_rx's pattern plus a fixed digit tail: linear",
    ("inspeximus/claude_code.py", "_LineFlag.__init__", "flag"):
        "compiled from a literal in _NO_REPLAY; collected at runtime from the stand-in and attacked",
    ("inspeximus/claude_code.py", "_LineFlag.__init__", "kw"):
        "compiled from a literal in _NO_REPLAY; collected at runtime from the stand-in and attacked",
    ("inspeximus/claude_code.py", "_PipeThen.__init__", "after"):
        "compiled from a literal in _NO_REPLAY; collected at runtime from the stand-in and attacked",
    ("inspeximus/claude_code.py", "_PipeThen.__init__", "kw"):
        "compiled from a literal in _NO_REPLAY; collected at runtime from the stand-in and attacked",
    ("inspeximus/claude_code.py", "pre_tool_use", "pat"):
        "the _PRE_PATTERNS strings: each a literal, collected by the literal pass and attacked",
    ("inspeximus/code_guard.py", "_pattern_for", "_ident(subject)"):
        "_ident: an escaped symbol between fixed lookarounds: linear",
    ("inspeximus/code_guard.py", "check_code", "_pattern_for(sym, code)"):
        "_pattern_for returns _ident(...): an escaped symbol between fixed lookarounds: linear",
    ("inspeximus/code_guard.py", "scan_lines", "_pattern_for(sym, code or '')"):
        "_pattern_for returns _ident(...): an escaped symbol between fixed lookarounds: linear",
    ("inspeximus/core.py", "<module>", "'[' + ''.join(map(chr, _RE_I_ASCII_FOLD)) + ']'"):
        "one character class: linear",
    ("inspeximus/core.py", "<module>", "'^\\\\s*(?:(?:' + '|'.join(_EX_MARK_ADV) + ')\\\\b[\\\\s]*[:,;.!-]*\\\\s*|(?:' + "
     "'|'.join(_EX_MARK_NOUN) + ')\\\\b\\\\s*[:,;-]+\\\\s*)+'"):
        "_EX_LEAD: kept at module level, collected at runtime and attacked",
    ("inspeximus/core.py", "Inspeximus._route_key", "'(?<![a-z0-9])' + re.escape(k.lower()) + '(?![a-z0-9])'"):
        "an escaped key between fixed lookarounds: linear",
    ("inspeximus/core.py", "Inspeximus._save_temps", "re.escape(base) + '\\\\.[a-z0-9_]{8}\\\\.tmp$'"):
        "an escaped file name and a fixed tail, anchored: linear; reads file names",
    ("inspeximus/core.py", "Inspeximus._save_temps", "re.escape(base) + '\\\\.rows-tmp$'"):
        "an escaped file name and a fixed tail, anchored: linear; reads file names",
    ("inspeximus/core.py", "Inspeximus._store_siblings", "Inspeximus._OWN_COPY_RE.pattern"):
        "a class attribute compiled at import: collected at runtime and attacked",
    ("inspeximus/core.py", "Inspeximus._store_siblings", "Inspeximus._SIDECAR_RE.pattern"):
        "a class attribute compiled at import: collected at runtime and attacked",
    ("inspeximus/core.py", "Inspeximus._store_siblings", "re.escape(base) + '\\\\.'"):
        "an escaped file name and a dot: linear",
    ("inspeximus/core.py", "Inspeximus.check_self_narration", "'(?<![a-z])' + re.escape(phrase) + '(?![a-z])'"):
        "an escaped phrase between fixed lookarounds: linear",
    ("inspeximus/core.py", "Inspeximus.erasure_audit",
     "'(?<![\\\\w\\\\-/:+])(?<!\\\\w\\\\.)' + re.escape(v) + '(?![\\\\w\\\\-/:+])(?!\\\\.\\\\w)'"):
        "an escaped value between fixed lookarounds: linear",
    ("inspeximus/core.py", "Inspeximus.rederive.rewrite", "re.escape(old)"):
        "an escaped literal: linear",
    ("inspeximus/core.py", "Inspeximus.route", "f'\\\\b{re.escape(str(v).lower())}\\\\b'"):
        "an escaped value between word boundaries: linear",
    ("inspeximus/core.py", "Inspeximus.verify_claim._matches", "'(?<![a-z0-9])' + re.escape(v) + '(?![a-z0-9])'"):
        "an escaped value between fixed lookarounds: linear",
    ("inspeximus/erasure_auditor.py", "TextStoreProbe.recover",
     "'(?<![a-z0-9])' + re.escape(v.lower()) + '(?![a-z0-9])'"):
        "an escaped value between fixed lookarounds: linear",
}


def test_every_re_call_with_a_built_pattern_is_reviewed():
    sites, _folded = ra.dynamic_sites()
    new = sorted(k for k in sites if k not in REVIEWED)
    gone = sorted(k for k in REVIEWED if k not in sites)
    assert not new, "re calls with a built pattern that nobody has reviewed (add each to REVIEWED with its reason):\n" + \
        "\n".join("  %s :: %s :: %s (line %d)" % (k + (sites[k],)) for k in new)
    assert not gone, "REVIEWED names sites that no longer exist: %s" % gone


AUDIT_A_PLANTED = r"""
import re
def control_literal(t):
    return re.search(r"\bdemoa\b[^\n]*?\s-zz\b", t)
def by_concat_in_function(t):
    return re.search(r"\bdemob\b" + r"[^\n]*?\s-zz\b", t)
def by_join_in_function(t):
    return re.compile("(?:" + "|".join(["democ", "demod"]) + r")\b[^\n]*?\s-zz\b").search(t)
_PAT = r"\bdemoe\b" + r"[^\n]*?\s-zz\b"
def by_global_string(t):
    return re.search(_PAT, t)
def by_format(t, kw="demof"):
    return re.search(r"\b{}\b[^\n]*?\s-zz\b".format(kw), t)
def by_fstring(t, kw="demog"):
    return re.search(rf"\b{kw}\b[^\n]*?\s-zz\b", t)
def _mk(a, b):
    return a + b
def by_helper(t):
    p = _mk(r"\bdemoh\b", r"[^\n]*?\s-zz\b")
    return re.search(p, t)
"""


def test_control_every_pattern_audit_a_planted_is_caught():
    # AUDIT-A R2-1: seven quadratic patterns ("demoX " * n: 3.0 s at 8,000 repeats). Three are attacked and flagged:
    # the plain literal, the `+` of two literals inside a function and the module-level string built by `+` (both
    # fold to literals). The four built at run time (join, format, f-string, helper) are sites nobody has reviewed.
    sites, folded = ra.dynamic_sites({"inspeximus/_evade_demo.py": AUDIT_A_PLANTED})
    unreviewed = {k[1] for k in sites if k not in REVIEWED}
    assert unreviewed == {"by_join_in_function", "by_format", "by_fstring", "by_helper"}, sites
    attacked = [p for (p, _f) in folded] + [r"\bdemoa\b[^\n]*?\s-zz\b"]
    assert len(attacked) == 3, folded
    for pat in attacked:
        rx = re.compile(pat, re.I)
        assert ra.attack(rx.search, ra.pumps(pat, re.I)), "not flagged: %s" % pat


#: The excluded patterns the attack flags on their own: the same six in three runs before the 3.23.1 confirmation
#: change and three after it (PC1, 2026-10-26, agora_output/strategy/n322/base_*.json and after_*.json, 428 verdicts
#: each, identical). A change to the ladder that flags one more or one fewer changed what the attack detects.
FLAGGED_ON_THEIR_OWN = {"_EX_CHANGE", "_EX_IS", "_EX_MINE", "_EX_OF", "_EX_REL", "_EX_VERB"}


def test_derive_key_is_linear_on_the_input_that_blows_each_excluded_pattern_up():
    """For each excluded pattern: find the input that makes it worse than linear on its own (which proves the exclusion
    is needed at all), then hand exactly that input, and the same with spaces collapsed or not, to derive_key. The
    patterns flagged are exactly FLAGGED_ON_THEIR_OWN."""
    blown = set()
    for name in EXCLUDED_NAMES:
        rx = getattr(core, name)
        r = ra.attack(rx.search, ra.pumps(rx.pattern, re.I))
        if r is None:
            continue
        blown.add(name)
        pre, unit = r[3]
        tabs = unit.replace(" ", "\t")
        assert ra.attack(core.derive_key, [(pre, unit), (pre, tabs)]) is None, (name, pre, unit)
    split = re.compile(CLAUSE_SPLIT)
    r = ra.attack(split.search, ra.pumps(CLAUSE_SPLIT))
    assert r, "the clause split no longer backtracks on its own: drop it from the exclusions"
    assert ra.attack(core.derive_key, [r[3], ("a", r[3][1] * 1)]) is None, r[3]
    assert blown == FLAGGED_ON_THEIR_OWN, "the attack flags other excluded patterns than it did: %s" % sorted(
        blown ^ FLAGGED_ON_THEIR_OWN)


def test_no_pattern_in_the_package_grows_worse_than_linear(collected):
    rows, _skipped, _failed = collected
    excluded = _excluded()
    worse = []
    for where, pat, fn, units in rows:
        if pat in excluded:
            continue
        r = ra.attack(fn, units or ra.pumps(pat, re.I))
        if r:
            worse.append("%s %r on %r: %s" % (where, pat[:70], r[0], [(c, round(t, 3)) for c, t in r[2]]))
    assert not worse, "\n".join(worse)


def test_one_stall_is_not_a_slow_pattern_and_a_slow_pattern_still_is(monkeypatch):
    """CI run 51261467342: one stalled call on a linear pattern was the verdict. The control is slow on every call."""
    now, stalls = [0.0], []
    monkeypatch.setattr(ra.time, "perf_counter", lambda: now[0])

    def once(s):
        stall = len(s) > 5000 and not stalls
        if stall:
            stalls.append(1)
        now[0] += 0.8 if stall else len(s) * 1e-7

    def always(s):
        now[0] += 0.8 if len(s) > 5000 else len(s) * 1e-7
    assert ra.attack(once, [("", "a")]) is None and stalls, "the stall never happened, so nothing was tested"
    assert ra.attack(always, [("", "a")]), "a pattern that is slow every time is no longer flagged"
