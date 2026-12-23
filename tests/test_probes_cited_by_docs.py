"""A probe the docs cite as evidence has to still run against today's code.

`docs/API.md` and the README cite 53 scripts under `probes/` as the receipts behind measured claims. Nothing
ran them. Measured when this was written: 37 ran clean, 16 did not, and the reasons were not the same kind
of thing:

  * 2 imported `_PREFER_GAIN` from the `inspeximus` package, where it is not re-exported -- it lives in
    `inspeximus.core`. Stale evidence: cited, and could not execute. Fixed.
  * 3 imported a sibling module that was NEVER committed (`echo_attack_probe.py`,
    `agentpoison_multiretriever_check.py`) -- the citation pointed at something nobody could run. FIXED:
    both modules existed in the research tree all along and had never been copied across. Two of the three
    probes now run standalone with a deterministic embedder; the third still needs a 71 MB embedding cache,
    and the claim it carried is re-measured by `echo_policy_panel.py`.
  * the rest need an external dataset (LoCoMo, benchmark output) that this repository does not and should
    not ship.

The distinction is the point. "Needs a dataset we cannot redistribute" is a documented precondition; "the
import broke two releases ago" is a claim quietly resting on nothing. This file runs the standalone ones
and requires every other cited probe to be DECLARED with a reason.
"""
import os
import re
import subprocess
import sys

import pytest
from conftest import tail_config  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
#: These tests each spawn a subprocess with a wall-clock budget, so running several at once is
#: load the suite created and then measured. One worker keeps the budget meaningful.
pytestmark = pytest.mark.xdist_group("cited_probes")

PROBES = os.path.join(ROOT, "probes")

#: Cited probes that cannot run standalone, each with the reason. A probe here is still expected to EXIST
#: and to be importable-looking; it is the execution that is excused, and only for a stated cause.
NOT_STANDALONE = {
    # The anchor probe asks four OpenTimestamps calendars which block covers our receipts and then
    # fetches that block's header from an explorer. Two network dependencies, neither of which a CI
    # runner should carry, and the receipts themselves live in the agora repository rather than
    # here. The offline half of the same code IS in the suite: tests/test_the_anchor_checks_out_...
    # runs it against committed fixtures, including a real Bitcoin block header.
    # Measures what a new user sees: it creates a virtual environment and installs inspeximus from
    # PyPI over the network, which a test run must not do, and it rewrites its receipt each time.
    "time_to_first_success.py":
        "creates a venv and pip-installs the published package from PyPI; run it by hand after a release",
    "both_anchors_are_in_a_bitcoin_block.py":
        "needs the published anchors directory (--dir) plus the OpenTimestamps calendars and a "
        "block explorer; the offline half runs in tests/test_the_anchor_checks_out_without_the_ots_tool.py",
    # Deliberately measures the LIVE store rather than a fixture, because the question it answers is
    # what a real operator has to supply on the store they actually have. On our 7,696-record store
    # one pack takes 126 s and it builds two, so it also cannot fit a hang-detector budget. The
    # behaviour it exercises is covered by tests/test_the_assessor_pack_names_what_is_missing.py.
    "what_a_real_operator_must_answer.py":
        "runs the assessor pack twice over a real store (260 s on ours), which is the point: a "
        "fixture cannot say what onboarding costs; the pack's behaviour is tested separately",
    # It measured the headers of the Caddy front end on the hosted log's box. That front end was
    # stopped on 2026-09-23 when the public copy moved to the verified Pages mirror, so the host
    # refuses the connection and there is nothing left for the probe to measure. The result file
    # beside it is the record of what the headers were while the host served them.
    "the_headers_the_browser_is_told_to_obey.py": "measured the retired public front end of the hosted "
                                                  "log; the host serves nothing to the internet since "
                                                  "2026-09-23, and the result file is the record",
    # Its 7.4 MB embedding cache was removed on 2026-10-26, because the plugin directory refuses a
    # repository holding a file over 5 MiB. The commit that removed it said the probe rebuilds the
    # cache, which is true where an embedder answers and false on a runner: CI has none, so the probe
    # exits 1 on a connection refused. The claim was measured on one machine and asserted for every
    # machine. Until the cache is published as a fetchable artifact with a hash, this probe runs where
    # an embedder runs, and the result file beside it is the record of what it measured.
    "oracle_separation_density.py": "rebuilds its embedding cache through a local embedder at "
                                    "127.0.0.1:11434, which a CI runner does not have; run it by hand "
                                    "with that embedder, or set ROD_CACHE to a prebuilt cache",
    "interop_with_litewitness.py": "drives litewitness, a Go tlog-witness the suite does not build; "
                                   "it runs in .github/workflows/tlog-witness-interop.yml against a witness "
                                   "that job compiles and configures",
    "register_against_the_hosted_log.py": "registers a real entry with the hosted transparency service over "
                                          "the network; the 10.A.4 acceptance client, run by hand against the "
                                          "live host, never by the suite",
    "fixture_corpus_sample_and_census.py": "samples the fixture directories the suite left in the user's Temp "
                                           "before tests/conftest.py redirected them; it needs that directory "
                                           "and an --out archive path, and the result beside it is the receipt",
    # Reads every judge through the paid OpenAI API, which is the point: it measures how much
    # of our published 0.75 is gpt-4o-mini rather than inspeximus. It exits 2 with the reason
    # when no key is set, which is the behaviour the benchmark entrypoints were given after
    # #1, so on a CI runner it declines correctly rather than failing.
    # Same shape, same reason, and it was left out of this list when it landed -- CI caught it
    # on main. Thirty judge calls per run against the paid API; exits 2 with the reason when
    # no key is set, which is the post-#1 refusal behaviour rather than a failure.
    "the_judge_is_not_deterministic_at_temperature_zero.py":
        "needs OPENAI_API_KEY -- it replays one fixture through the judge 30 times",
    "does_the_headline_number_depend_on_who_judges_it.py":
        "needs OPENAI_API_KEY -- it replays the fixture through several paid judges",
    # Two live dependencies, and CI has neither. It resolves the PR head sha through an
    # authenticated `gh`, and it imports haystack to execute the page's own examples. On a
    # runner without a token it refuses with "PR head sha looks wrong"; without the extra it
    # raises ModuleNotFoundError. Both are correct outcomes for a probe whose subject is a
    # third-party pull request, and neither is worth faking with a fixture: the point is that
    # the page a reviewer will read still runs.
    "the_haystack_doc_example_runs_and_its_disk_claim_holds.py":
        "needs an authenticated gh (PR head sha) and the haystack extra -- it runs the doc page",
    # Both read the Hermes Agent INSTALLED ON THE MACHINE: one runs the host's own provider loader in
    # the host's venv, the other reads its bundled providers' source. Hermes is a desktop/git
    # install, not a PyPI distribution, so a CI runner has none and there is nothing honest to
    # fake: a stand-in host is what the unit tests already are, and the whole point of these two is
    # to measure what the stand-in cannot. Each exits 3 with the paths it looked in.
    "does_the_installed_hermes_actually_load_our_provider.py":
        "needs a Hermes Agent install on this machine -- it drives the host's real loader",
    "which_hermes_providers_implement_which_hooks.py":
        "needs a Hermes Agent install on this machine -- it reads the bundled providers' source",
    # Builds Hermes' real summary prompt in the host venv and sends 336 calls to the cloud model, then
    # reads each summary back. Neither the host nor the key is on a CI runner, and the result is on
    # disk beside it as a receipt; `--rescore` re-judges the stored rows without a call.
    "does_the_pre_compress_block_stop_the_summariser_carrying_a_retired_value.py":
        "needs a Hermes Agent install and a cloud model key -- it runs the host's summariser 336 times",
    # Not exempted for want of a token -- `.github/workflows/discovery.yml` gives it
    # `GH_TOKEN: ${{ github.token }}` and runs it weekly, on demand, and whenever the metadata it
    # measures changes. It is out of the PER-PUSH suite because it spends about fifty calls on a
    # search API capped at thirty requests a minute, and this job runs on a three-version matrix:
    # four concurrent copies would rate-limit each other into a flake. Search rankings also move
    # over days rather than commits, so a per-push reading measures noise. `tools/discovery_floor.py`
    # is the gate; it fails when a capability that used to be findable stops being findable.
    "which_of_our_capabilities_a_searcher_can_actually_find.py":
        "runs weekly in discovery.yml -- a rate-limited search API, measured on a slower clock",
    # Same reason, same workflow. It reads about 150 repositories and their READMEs through an
    # authenticated `gh`, which the per-push matrix has no token for and would rate-limit four ways
    # if it did. Curated lists change over weeks, not commits.
    "which_lists_carry_our_competitors_and_not_us.py":
        "runs weekly in discovery.yml -- reads ~150 repos and READMEs through an authenticated gh",
    "locomo_composed_soft_filters.py": "needs agora_output/lab/data/locomo10.json (LoCoMo, not redistributable)",
    "locomo_correlated_cue_composition.py": "needs the LoCoMo dataset",
    "locomo_metadata_prefilter.py": "needs locomo10.json",
    # Exits 2 with a message naming --locomo when the dataset is absent. Recorded rather than made to
    # pass on a synthetic corpus: the movement it measures does NOT reproduce on any synthetic store
    # tried (120-600 records, ages spread over 2-10 s, exact-tie and near-tie text -> 0 answers move),
    # so a self-contained version of this probe would print zeros and quietly retire the README
    # paragraph it exists to support.
    "recall_over_a_time_gap.py": "needs locomo10.json (LoCoMo, not redistributable)",
    "locomo_retrieval_map.py": "needs benchmark output under agora_output/",
    "locomo_soft_prefer_filter.py": "needs benchmark output under agora_output/",
    "membench_recall_probe_v2.py": "needs MemBench output under agora_output/",
    "membench_recency_tiebreak_probe.py": "needs MemBench output under agora_output/",
    "reversibility_gate_frontier.py": "needs benchmark output under agora_output/",
    # Scans the stores THIS deployment writes, and asserts it found some: a zero from a scan that
    # reached nothing would look identical to "no echoes exist", which is the exact confusion the
    # probe was written to prevent. On a CI runner there are no stores, so the assertion fires and
    # the probe exits 1 -- correctly. Its numbers are ours to REPORT, not anyone else's to re-run;
    # the mechanism half is in corroboration_counts_an_echo_as_two_witnesses.py, which is
    # self-contained and runs everywhere.
    "would_a_lineage_rail_reach_anything_here.py": "measures OUR deployment's stores; refuses to report a zero it did not earn",
    "evidence_grade_ratchet.py": "needs a prepared store outside the repo",
    "route_probe.py": "needs a prepared store outside the repo",
    "operating_point_memory.py": "needs a prepared store outside the repo",
    "outcome_propagation_probe.py": "long-running; exceeds the suite's per-probe budget",
    "forget_subject_tombstone_probe.py": "needs a prepared store outside the repo",
    # Not a missing pip package: it calls a live OpenAI-compatible endpoint, so no amount of installing
    # makes it runnable in CI. Recorded as the precondition it is rather than added to the optional-
    # dependency allow-list, which would have implied `pip install openai` was enough.
    "memory_defense_layer_probe.py": "needs a live LLM endpoint (OPENAI_API_KEY + OPENAI_BASE_URL)",
    # These three imported a sibling module that was not in this repository at all -- recorded here for a
    # day as "MISSING DEPENDENCY", which is a defect wearing the costume of a precondition. The modules
    # existed the whole time in the research tree and had simply never been copied across; they are now
    # committed, the imports resolve, and what remains is an ordinary data/runtime precondition like the
    # LoCoMo entries above. Fixing beat re-describing.
    "echo_attack_probe_v2.py": "needs the MemBench knowledge_update fixture and a local embedder "
                               "(the 71 MB embedding cache is not redistributable); the policy numbers it "
                               "produced are re-measured standalone by echo_policy_panel.py",
    # ── probes no doc cites. They are not evidence, but they ROT: identity_gate_supersession_probe.py had
    # been crashing on its first line and nobody knew, and two others were failing on real assertions about
    # remember_decision -- which turned out to be a genuine product defect, not a stale probe. Measured
    # sweep of all 47: 36 ran clean, 0 missing modules, 5 too slow, 6 failing. These are those.
    "conflict_depth_compounding.py": "exceeds the suite's per-probe budget (>75s)",
    "generative_agents_agent_stress.py": "exceeds the suite's per-probe budget (>75s)",
    "integrity_cost_axis.py": "exceeds the suite's per-probe budget (>75s)",
    "memory_tipping_ews.py": "exceeds the suite's per-probe budget (>75s)",
    "supersession_replication.py": "exceeds the suite's per-probe budget (>75s)",
    # These three read server/.env -- a file in the PRIVATE research repo, holding model credentials. In
    # this repository they can never run, and no install fixes that. Named as the cross-repo coupling it
    # is rather than left to fail as if it were a bug.
    "integrity_bench_echo.py": "reads server/.env from the private research repo (live model credentials)",
    "integrity_bench_revert.py": "reads server/.env from the private research repo (live model credentials)",
    "reversion_classifier_probe.py": "reads server/.env from the private research repo (live model creds)",
    "echo_attack_probe.py": "needs the MemBench knowledge_update fixture and a local embedder",
    # Cited by the CHANGELOG as the receipt for retrieval-recall@25 = 0.783/0.648 and never committed --
    # found the moment CHANGELOG.md entered this file's scope. It (and its sibling locomo_qa.py) are in the
    # repository now; what remains is the dataset, which we cannot redistribute.
    "retrieval_recall_locomo.py": "needs agora_output/lab/data/locomo10.json (LoCoMo, not redistributable)",
    "locomo_qa.py": "needs the LoCoMo dataset; also the shared loader retrieval_recall_locomo.py imports",
    # It refuses with an explicit message rather than a ModuleNotFoundError, so the skip above cannot see
    # it -- and it downloads three dense retrievers, which is more than a pip install anyway.
    "agentpoison_multiretriever_check.py": "needs torch + transformers AND downloads three dense retrievers",
    # The MemTX corpus is not redistributed here; the probe exits 2 with the reason when it is absent.
    "memtx_replayed_through_keyed_supersession.py":
        "needs the MemTX corpus under tmp/memtx/memtx-src (git clone lxy1134/MEMTX_); exits 2 without it",
    "the_default_store_is_byte_identical_to_the_previous_release.py":
        "needs --previous, the previous release's wheel unpacked from PyPI; the docstring gives the two commands",
    "the_cluster_pass_is_quadratic_and_the_fix_is_exact.py":
        "needs --store, a copy of a live store with thousands of active records; the docstring gives the command",
    "two_read_guards_measured_on_agmi.py":
        "needs --agmi, a checkout of tech4biz-yasha/agmi with its attacks and adapter importable; the docstring gives the command",
    # Runs a released inspeximus (3.16.5 by default) through uvx, which installs it from PyPI: a network install and an
    # executable a test runner need not carry. The 3.17.0 release CI failed on it (test (3.9), no uvx on the runner).
    "a_release_before_317_meets_float16_vectors.py":
        "needs uvx and network to install a pre-3.17 release (--old); run it by hand",
}


# A PROBE THAT INSTALLS A PACKAGE IS NEVER RUN BY THE SUITE (3.17.0). One that runs uvx, uv, pipx or `pip install` needs
# the network and that executable, so it fails only on a runner without them and passes everywhere else, which is how
# it reached the release CI unnoticed. Its source is read at collection, so the omission fails on every runner.
_INSTALLER = re.compile(r"""(?:^|[\s"'\[(,])(?:uvx|uv|pipx)\s+(?:--|run\b|tool\b|pip\b|[a-z])|"""
                        r"""[\[(,]\s*["'](?:uvx|uv|pipx)["']|["']-m["']\s*,\s*["']pip["']\s*,\s*["']install["']""",
                        re.M)


def _installing_probes():
    out = []
    for f in sorted(os.listdir(PROBES)):
        if not f.endswith(".py") or f in NOT_STANDALONE:
            continue
        src = open(os.path.join(PROBES, f), encoding="utf-8", errors="replace").read()
        code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("#"))
        if _INSTALLER.search(code):
            out.append(f)
    return out


_UNLISTED_INSTALLERS = _installing_probes()
if _UNLISTED_INSTALLERS:
    pytest.fail("these probes install a package (uvx, uv, pipx or pip install) and are not in NOT_STANDALONE: %s. "
                "List each with the reason, for example 'needs uvx and network to install <what>; run it by hand'."
                % _UNLISTED_INSTALLERS, pytrace=False)


_URL = re.compile(r"https?://\S+")
_PROBE_PATH = re.compile(r"probes/([a-z_0-9]+\.py)")
#: The path segment that identifies THIS repository inside a github URL.
_THIS_REPO = "/inspeximus/"


def _local_probe_citations(text):
    """Probe filenames the text claims are in THIS repository.

    A bare `probes/x.py` is exactly that claim, and stays fully checked. A FULLY-QUALIFIED URL into a
    DIFFERENT repository is not: it says where the file actually lives, which is what a reader following
    it needs. That distinction is what lets CHANGELOG credit a probe that lives in the agora repo --
    because it measures that deployment and could not run here -- without this guard reporting it as
    missing evidence.

    The hole this exemption could open is a URL into our OWN repo naming a probe we never committed, so
    that case is deliberately NOT exempt and `test_the_foreign_url_exemption_still_has_teeth` holds it
    down. An exemption without a control is how a guard stops seeing its target while still reporting
    green.
    """
    for url in _URL.findall(text):
        if _PROBE_PATH.search(url) and _THIS_REPO not in url:
            text = text.replace(url, " ")
    return set(_PROBE_PATH.findall(text))


def test_the_foreign_url_exemption_still_has_teeth():
    """A control for the exemption in _local_probe_citations: it must exempt foreign repos and nothing else."""
    missing = "definitely_not_in_this_repo.py"
    assert missing in _local_probe_citations("see probes/%s for the receipt" % missing), \
        "a BARE path is a claim about this repo and must still be checked"
    ours = "https://github.com/DanceNitra/inspeximus/blob/main/probes/" + missing
    assert missing in _local_probe_citations(ours), \
        "a URL into our OWN repo must still be checked -- the exemption is for foreign repos only"
    foreign = "https://github.com/DanceNitra/agora/blob/main/research/probes/" + missing
    assert _local_probe_citations(foreign) == set(), \
        "a fully-qualified URL into another repo makes no claim about this one"


def _cited():
    """Every probe filename the docs or README point at."""
    # CHANGELOG.md is IN SCOPE. It was not, and it was never declared out of scope either -- so probes
    # cited only there were checked by nothing, and two of them do not exist in the repository at all.
    # It is also the file a user reads before upgrading, which makes a broken "run this" there worse than
    # one in the docs, not better.
    files = ["README.md", "CHANGELOG.md"]
    docs = os.path.join(ROOT, "docs")
    if os.path.isdir(docs):
        files += [os.path.join("docs", f) for f in sorted(os.listdir(docs)) if f.endswith(".md")]
    names = set()
    for rel in files:
        path = os.path.join(ROOT, rel)
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8") as fh:
            names |= _local_probe_citations(fh.read())
    return sorted(names)


def _standalone():
    return [n for n in _cited() if n not in NOT_STANDALONE]


def test_the_docs_actually_cite_probes():
    """If the extraction breaks, every parametrised test below silently becomes zero cases."""
    assert len(_cited()) >= 30, _cited()


@pytest.mark.parametrize("probe", _cited())
def test_every_cited_probe_exists(probe):
    assert os.path.exists(os.path.join(PROBES, probe)), \
        f"docs cite probes/{probe} as evidence and the file is not in the repository"


#: Third-party modules a probe may legitimately need and a bare environment may legitimately lack. Read
#: from the declared extras, plus the scientific packages the analysis probes use. DECLARED, not inferred:
#: an unrecognised missing module is a defect, because `echo_attack_probe.py` -- a sibling that was never
#: committed -- fails with exactly the same ModuleNotFoundError as an absent pip package. Skipping on the
#: shape of the error would have quietly swallowed the one finding this file exists to surface.
def _optional_third_party():
    import re as _re

    names = {"numpy", "scipy", "pandas", "matplotlib", "sklearn", "yaml"}
    with open(os.path.join(ROOT, "pyproject.toml"), encoding="utf-8") as fh:
        block = fh.read().split("[project.optional-dependencies]", 1)
    if len(block) == 2:
        section = block[1].split("\n[", 1)[0]
        # COMMENTS ARE NOT DEPENDENCIES. This regexes a TOML section, and it used to regex the comments
        # too -- so a comment that merely QUOTED a package spec silently added it to the skip allowlist.
        # It happened: a note explaining the mcp bound mentioned `pip install "inspeximus[mcp]"`, and
        # `inspeximus` -- OUR OWN package -- landed in OPTIONAL_THIRD_PARTY, which is the exact set that
        # decides "may a probe be SKIPPED because this is absent?". A missing sibling of ours would then
        # have been skipped away instead of failing, which is the finding
        # test_a_missing_sibling_of_ours_is_not_skipped_away exists to prevent. That test caught it.
        # Prose near a dependency list must not be able to widen it.
        lines = []
        for ln in section.split("\n"):
            if ln.lstrip().startswith("#"):
                continue
            lines.append(ln.split(" #", 1)[0])
        for dep in _re.findall(r'"([A-Za-z0-9_.\[\]-]+)', "\n".join(lines)):
            names.add(dep.split("[")[0].split(">")[0].split("=")[0].replace("-", "_"))
    # distribution name -> import name, where they differ
    names |= {"langchain_core", "llama_index", "autogen_core", "autogen_agentchat",
              "google", "agents", "pydantic_ai", "crewai", "pydantic", "mcp", "langgraph"}
    # torch/transformers ARE installable and DO make these probes runnable, so a missing one is a
    # precondition, not a defect. They were left out at first on the reasoning that applied to `openai` --
    # where no install helps, because it also needs a live endpoint -- and that reasoning does not
    # transfer. CI caught it: three probes that run on this box (torch is installed) failed there.
    names |= {"torch", "transformers"}
    # 3.16.7. `mem0`: the concurrent-writer probe measures it with infer=False and a local embedder, and
    # skips its own arm when the embedder is absent, so installing mem0 is all it needs. It failed on a fresh
    # 3.9 and 3.10 venv as "a module of ours never committed". `haystack`: our own extra, declared as
    # `haystack-ai`, whose IMPORT name the extras parser above cannot derive.
    names |= {"mem0", "haystack"}
    return names


OPTIONAL_THIRD_PARTY = _optional_third_party()

#: Two different questions, which I collapsed into one and CI caught within the hour:
#:   OPTIONAL_THIRD_PARTY -- "may a probe be SKIPPED because this is absent?"  `openai` must NOT be here:
#:       the probe that needs it also needs a live endpoint, so `pip install openai` would not make it
#:       runnable, and listing it would say otherwise.
#:   KNOWN_THIRD_PARTY    -- "is this somebody else's package, or an uncommitted module of OURS?"  `openai`
#:       obviously belongs here.
#: The first version answered the second question with "can I import it?", which is a property of the
#: machine: green here, red in CI, for the third time today.
#: Environment-independent on 3.10+; the CI matrix still runs 3.9, where the attribute does not exist, so
#: the fallback lists what these probes actually import. Deliberately not `__import__`: that answers "is it
#: installed HERE", which is the question that produced the false failure.
def _stdlib_names():
    """The standard library, DERIVED, never hand-listed.

    3.10+ has `sys.stdlib_module_names`. Below it the first version of this carried a literal set of "what
    these probes actually import" -- and the 3.9 leg failed within the hour on `asyncio` and `concurrent`,
    reported as modules of OURS that were never committed. A hand-maintained list of the standard library
    is wrong the moment somebody imports a different part of it, and it fails in the direction that accuses
    the repository of a defect it does not have.

    So: read the interpreter's own stdlib directory. That is a property of the interpreter, not of this
    machine -- unlike `__import__`, which answers "is it INSTALLED here" and is what put a false failure in
    CI twice already.
    """
    names = set(getattr(sys, "stdlib_module_names", ()))
    if names:
        return names
    import sysconfig

    import importlib.machinery

    names = set(sys.builtin_module_names)
    paths = sysconfig.get_paths()
    roots = [paths.get("stdlib"), paths.get("platstdlib")]
    # POSIX keeps C extensions in lib-dynload; Windows keeps them in a DLLs directory beside Lib.
    # Missing the second is how `unicodedata` slipped through -- found by running this branch, not by
    # reasoning about it.
    roots += [os.path.join(r, "lib-dynload") for r in list(roots) if r]
    roots += [os.path.join(os.path.dirname(r), "DLLs") for r in list(roots) if r]
    # C extensions (unicodedata, _socket, ...) are .pyd/.so, not .py, and live in lib-dynload on POSIX.
    # A scan for *.py alone missed `unicodedata` -- caught by exercising this branch directly rather than
    # by shipping it and waiting for the 3.9 leg to complain again.
    suffixes = [".py"] + list(importlib.machinery.EXTENSION_SUFFIXES)
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        for entry in os.listdir(root):
            full = os.path.join(root, entry)
            if os.path.isdir(full) and entry not in ("site-packages", "__pycache__", "lib-dynload"):
                names.add(entry)
                continue
            for suf in suffixes:
                if entry.endswith(suf):
                    names.add(entry[:-len(suf)].split(".")[0])
                    break
    return names


_STDLIB = _stdlib_names()

KNOWN_THIRD_PARTY = OPTIONAL_THIRD_PARTY | {
    "openai", "torch", "transformers", "sentence_transformers", "datasets", "tiktoken",
    # Competitors' libraries. Our benchmark probes import them to measure AGAINST, so they are as
    # third-party as anything here -- and mistaking one for an uncommitted module of ours would send
    # somebody hunting for a file that was never meant to exist.
    "mem0", "graphiti_core", "zep_python", "letta", "chromadb", "qdrant_client", "faiss",
    # 3.16.7: two more that probes import and this set did not name. `hindsight` is a competitor's memory
    # server (integrity_bench_*), and `agmi` is the benchmark of a project we work with. Neither is in
    # OPTIONAL_THIRD_PARTY: nothing measured shows that installing it alone makes its probe runnable.
    "hindsight", "agmi",
    "requests", "httpx", "tqdm", "matplotlib", "seaborn", "sklearn", "scipy",
    # certifi: pip ships it and requests depends on it, so it is on nearly every machine, but it is
    # nobody's stdlib. The hosted-log acceptance probe uses its CA bundle because the Windows Store
    # Python's default trust store rejected a live Let's Encrypt chain that curl and schannel
    # accepted (2026-09-22). The probe falls back to the platform default when it is absent.
    "certifi",
    # Our own declared extra: pyproject.toml has haystack = ["haystack-ai>=2"], and the integration
    # adapter, its parity script and two test modules import it. A probe that executes the published
    # integration page has to import it too, and without this entry the guard reads somebody else's
    # package as a module of ours that was never committed.
    "haystack",
    # Hermes Agent's own modules. Two probes drive the Hermes install on this machine, one by running
    # a driver INSIDE the host's venv (so these never import here) and one by reading the bundled
    # providers' source. They are the host's, not ours, and a scanner that reads them as an
    # uncommitted module of ours sends somebody hunting for a file that lives in another project.
    "plugins", "agent", "hermes_cli",
    # tech4biz-yasha/agmi, the Agent Memory Integrity suite. One probe drives its attacks and its
    # inspeximus adapter from a checkout passed on the command line; the package is his, not ours.
    "agmi",
}


#: Seconds a probe gets before the runner calls it hung. DECLARED per probe, not inferred, because the
#: default is a HANG detector and a probe that legitimately takes minutes turns it into a performance
#: test that fails whenever the box is busy.
#:
#: Measured 2026-08-10: `reinforce_accuracy_ablation.py` takes 173.8s on an idle machine against a flat
#: 180s limit -- 3% of headroom. It passed alone and FAILED in the release run, where ten mutation
#: workers had the CPU. Nothing was broken; the guard was reporting the load average. Raising the flat
#: limit for everything would have been the wrong fix: it would blind the hang detector for the other
#: 150 probes to buy margin for one.
_SLOW_PROBES = {
    "reinforce_accuracy_ablation.py": 600,   # 173.8s idle; LoCoMo corpora x 2, bootstrap CIs
    # 2.10.1 made every store save durable (unique temp + fsync + inter-process lock), which is what
    # stops six concurrent writers blending one store into an unparseable file. These two probes each
    # perform ~14,000 full-store writes, so they pay the guarantee 14,000 times: measured on an idle
    # box, 46.2s -> 66.1s and 83.6s -> 91.7s, with 20.4s of that squarely in nt.fsync. Both passed
    # alone and both failed the release run at 24-way parallelism -- the load-average failure this
    # table already exists to prevent. The cost is the feature; the probes are outliers in how often
    # they trigger it.
    #
    # (A first pass blamed the lock and cached its file handle for 2.6 ms/save. The profile then
    # showed 19.3s in importlib: `import msvcrt` was inside the lock's __init__ and ran on every
    # save. Both are fixed, and the residue below is fsync alone.)
    # 123s idle on 3.0.0, against 70s on 2.26.1 measured back-to-back on the same idle machine. The
    # probe writes many times to a SMALL store, which is the workload the row format loses: the table
    # in README.md measures the whole-file write as the cheaper one below a few thousand records.
    # This is the cost of that choice showing up in our own suite, not a defect. It still fits the
    # budget alone; it exceeded 400 s under eight-way parallelism, which is what the budget is for.
    # (An earlier measurement said 153s vs 177s -- the other way round. It was taken while the
    # baseline suite was running. Measure one thing at a time.)
    "identity_gate_supersession_probe.py": 700,     # 123s idle
    # 253 s idle, and the split is the reason it is here rather than trimmed: 237 s of that is
    # BUILDING the 10,000-record store, one `remember` at a time, and 7 s is the measurement. Every
    # write persists the whole file, so the build grows faster than the record count. Cutting turns
    # would shrink the 7 s and leave the 237 s untouched, and cutting the 10,000 arm would remove
    # the only size where the claim it is cited for is visible at all.
    "what_a_turn_pays_for_recall_before_and_after_the_queue.py": 900,   # 253s idle, 237s of it build
    "recall_iterative_surface_multihop.py": 400,    # 91.7s idle
    # 120.4s idle. It performs 540 persisted writes on purpose: three independent trials of thirty
    # appends, at three store sizes, in both formats, because one run of ten writes is a number
    # rather than a result -- the direction it reports flipped between two of its own early runs at
    # the smallest size. The seeding is already amortised (one template store per format and size,
    # copied per trial); what is left is the measurement itself.
    "one_write_two_formats_across_store_sizes.py": 500,
    # 151 s idle against the flat 180 s (16% headroom), measured 2026-09-18 after it failed two release
    # runs the same day under the suite's 24-way parallelism; the probe is untouched since 1.26.0.
    "generative_agents_retrieval_stress.py": 600,
    # 40.6 s idle, and it still overran 180 s in a release run on 2026-09-18 while 24 workers shared
    # the box: a 4.5x load factor on a probe that persists every write. The budget is a hang
    # detector, and 400 s still catches one.
    "forget_verification_bench.py": 400,
}
_DEFAULT_PROBE_TIMEOUT = 180
# WINDOWS BUDGETS (2026-09-28). The first Windows CI trial (run 36464283180, 4 vCPU windows-latest) timed
# these seven out at 15-20x their Linux CI times. Run alone on PC1 (Windows, with another session's
# gates running) every one FINISHED, none hung: seconds and longest silence below. Windows pays for
# process start-up and for every durable save (fsync, the inter-process lock), and these probes do
# thousands of saves; the CI runner is slower again. Budget = about 3x the PC1 time, never below the
# Linux budget. A probe that goes silent past its budget on Windows is still a hang and still fails.
_WINDOWS_BUDGETS = {
    "infer_lineage_precision.py": 300,                                   # 85 s, gaps <= 6 s
    "reopen_interval_readpath.py": 400,                                  # 129 s, prints at the end
    "database_is_locked_under_many_readers.py": 400,                     # 27 s alone; > 180 s on CI
    "dogfood_cross_session.py": 300,                                     # 67 s, steady output
    "recall_iterative_surface_multihop.py": 500,                         # 156 s, steady output
    "identity_gate_supersession_probe.py": 1100,                         # 347 s, prints at the end
    "what_a_turn_pays_for_recall_before_and_after_the_queue.py": 1800,   # 576 s, 529 s of it the build
    "reinforce_accuracy_ablation.py": 1800,      # 684, 683 and 697 s with every core busy (2026-12-23), same on old code
    "lifetime_budget_bound.py": 600,             # 3,700 steps of 24 to 30 ms on a busy PC1 (2026-12-23), same on 3.27.0
}


def _budget(probe):
    base = _SLOW_PROBES.get(probe, _DEFAULT_PROBE_TIMEOUT)
    return max(base, _WINDOWS_BUDGETS.get(probe, 0)) if os.name == "nt" else base


def test_the_slow_probe_budget_names_real_probes():
    """A budget for a probe that no longer exists is a silent no-op, and the next slow probe inherits the
    flat limit with nobody noticing. Same shape as the exemption control above: a declared list has to be
    held against reality or it decays into decoration."""
    on_disk = {f for f in os.listdir(PROBES) if f.endswith(".py")}
    unknown = sorted(set(_SLOW_PROBES) - on_disk)
    assert not unknown, "the slow-probe budget names probes that are not on disk: %r" % unknown


def test_the_windows_budget_names_real_probes_and_only_raises():
    """The Windows table has the same decay risk as the one above, and it must never LOWER a budget."""
    on_disk = {f for f in os.listdir(PROBES) if f.endswith(".py")}
    assert not sorted(set(_WINDOWS_BUDGETS) - on_disk), sorted(set(_WINDOWS_BUDGETS) - on_disk)
    for probe, seconds in _WINDOWS_BUDGETS.items():
        assert seconds >= _SLOW_PROBES.get(probe, _DEFAULT_PROBE_TIMEOUT), probe


def _missing_module(stderr):
    # No `str | None` annotation: the CI matrix includes Python 3.9, where that is a runtime TypeError at
    # import unless the module opts into postponed evaluation. Local 3.13 can never show it.
    m = re.search(r"No module named '([\w.]+)'", stderr or "")
    return m.group(1).split(".")[0] if m else None


def _run_probe(probe, extra_env=None):
    """Run a probe as a subprocess, and tell a TIMEOUT apart from a FAILURE.

    The budget is wall clock, and wall clock is not a property of the probe alone: under pytest-xdist
    six of these run at once, each possibly parallel itself, so the box they are timed on is one the
    tests loaded. Three cited probes failed that way in a -n 6 run and all 182 passed serially.

    The module-level xdist_group keeps them on one worker, which is what makes the budget mean
    anything. This function exists for the case that remains: a timeout now says the budget was
    exceeded and names load as a cause, instead of surfacing as a bare exception that reads like a
    broken probe.
    """
    env = {**os.environ, "PYTHONIOENCODING": "utf-8",
           "PYTHONPATH": ROOT + os.pathsep + PROBES + os.pathsep + os.environ.get("PYTHONPATH", "")}
    # A cited probe reproduces a claim the docs make about the DEFAULT configuration, and three of them read the
    # receipt sidecar as the array. The snapshot-plus-tail switch is not part of that claim.
    tail_config(False)
    env.update(extra_env or {})
    try:
        return subprocess.run([sys.executable, os.path.join("probes", probe)],
                              cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=_budget(probe), env=env)
    except subprocess.TimeoutExpired:
        raise AssertionError(
            "probes/%s did not finish inside its %s s budget. That is a statement about this "
            "machine as much as about the probe: if the suite is running in parallel, the budget "
            "was measured on a quieter box. Re-run it alone before treating this as a defect in "
            "the probe." % (probe, _budget(probe)))


#: Seconds pytest-timeout waits beyond a probe's own budget. Without a per-test mark, a flat --timeout below
#: the budget (tools/full_suite.py step 2 passes 300) ends the WORKER first: measured 2026-10-21, three probes
#: with budgets of 600 to 1800 s crashed their workers at 300 s ("node down: Not properly terminated").
_PYTEST_TIMEOUT_MARGIN = 60


def _with_its_budget(probes):
    return [pytest.param(p, marks=pytest.mark.timeout(_budget(p) + _PYTEST_TIMEOUT_MARGIN)) for p in probes]


@pytest.mark.parametrize("probe", _with_its_budget(_standalone()))
def test_a_standalone_cited_probe_still_runs(probe):
    """Against THIS repository, not whatever pip installed -- the same mistake that made the examples
    suite pass while never exercising the working tree.

    Locally every one of these passed; in CI eight failed, because this box has langgraph, autogen,
    pydantic-ai and numpy installed and the CI base environment has none of them. Local green is not CI
    green whenever an optional dependency is in reach -- a lesson this repository had already written
    down and I repeated anyway. The skip below is therefore narrow and declared."""
    r = _run_probe(probe)

    missing = _missing_module(r.stderr) if r.returncode != 0 else None
    if missing and missing in OPTIONAL_THIRD_PARTY:
        pytest.skip(f"{probe} needs the optional third-party module {missing!r}, "
                    f"which this environment does not have")
    assert not (missing and missing not in OPTIONAL_THIRD_PARTY), (
        f"probes/{probe} cannot import {missing!r}, and that is not a declared optional dependency. If it "
        f"is one, add it to the extras; if it is a sibling module of ours that was never committed, that "
        f"is the defect -- do not skip it away.")
    assert r.returncode == 0, (
        f"probes/{probe} is cited as evidence and exits {r.returncode}. If it needs a dataset or a "
        f"prepared store, add it to NOT_STANDALONE with the reason instead of leaving the citation "
        f"resting on a script that does not run.\n--- stderr tail ---\n{r.stderr[-1200:]}")


def test_no_stale_entries_in_the_exclusion_list():
    """An exclusion for a probe that no longer EXISTS is dead weight that hides the next real one.

    This used to require every exclusion to be cited, which was right while the list only covered cited
    probes. It now covers uncited ones too -- they rot just as quietly -- so the anti-staleness property
    is existence on disk, not citation."""
    gone = sorted(f for f in NOT_STANDALONE if not os.path.exists(os.path.join(PROBES, f)))
    assert not gone, f"NOT_STANDALONE names probes that are not in the repository: {gone}"


def _top_level_imports(src):
    r"""Names this file imports, read from the syntax tree rather than from lines.

    The first version matched `^\s*(import|from)\s+(\w+)` across the raw text, which reported two
    modules that were never imported: a docstring line that happened to begin "from an argument",
    and `from plugins.memory import` inside a string that a probe hands to ANOTHER interpreter to run.
    Both are text, not imports. The tree cannot be fooled by either, and it also sees an import
    indented inside a function, which the old regex saw only by accident of the leading whitespace.
    """
    import ast
    names = []
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return names
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.append(node.module.split(".")[0])
    return names


def test_no_citation_rests_on_a_module_we_never_committed():
    """This test used to assert the OPPOSITE -- that three `MISSING DEPENDENCY` entries were present -- and
    it failed the moment they were fixed, which is what it was written to do.

    The two sibling modules (`echo_attack_probe.py`, `agentpoison_multiretriever_check.py`) had existed in
    the research tree the whole time and were simply never copied across. They are committed now. The rule
    they leave behind: a dependency of OURS that is not in the repository is a defect, and describing it in
    an exclusion list is not a fix. An exclusion may only ever name something outside our control -- a
    dataset we cannot redistribute, a model download, a live endpoint."""
    ours = []
    for name in sorted(NOT_STANDALONE):
        with open(os.path.join(PROBES, name), encoding="utf-8") as fh:
            src = fh.read()
        for sibling in _top_level_imports(src):
            if sibling in KNOWN_THIRD_PARTY or sibling == "inspeximus" or sibling in _STDLIB:
                continue
            if os.path.exists(os.path.join(PROBES, sibling + ".py")):
                continue
            ours.append(f"{name} imports {sibling!r}: not in probes/, not stdlib, and not a declared "
                        f"third-party package")
    assert not ours, ("a cited probe depends on something of ours that was never committed; commit it "
                      "rather than describing it: " + "; ".join(ours))
    assert not [v for v in NOT_STANDALONE.values() if v.startswith("MISSING DEPENDENCY")], \
        "MISSING DEPENDENCY is a defect wearing the costume of a precondition; fix it instead"


# ── the skip above must not become a way to not look ────────────────────────────────────────────────
def test_the_optional_list_is_declared_not_guessed():
    """It is built from pyproject's extras. If those are renamed and this silently empties, every probe
    failure would turn back into a hard failure -- noisy, but honest. The dangerous direction is the
    other one, so the assertion is on the content, not merely the size."""
    assert {"langgraph", "numpy", "pydantic_ai", "autogen_core"} <= OPTIONAL_THIRD_PARTY
    assert "echo_attack_probe" not in OPTIONAL_THIRD_PARTY


def test_a_missing_sibling_of_ours_is_not_skipped_away():
    """THE discriminator. A never-committed sibling module raises exactly the same ModuleNotFoundError as
    an absent pip package, so skipping on the shape of the error would have swallowed the finding this
    file exists to report -- three cited probes import `echo_attack_probe.py` /
    `agentpoison_multiretriever_check.py`, which are not in this repository at all."""
    for ours in ("echo_attack_probe", "agentpoison_multiretriever_check", "inspeximus"):
        stderr = f"ModuleNotFoundError: No module named '{ours}'"
        assert _missing_module(stderr) == ours
        assert _missing_module(stderr) not in OPTIONAL_THIRD_PARTY, \
            f"a missing {ours} must fail the suite, never skip it"


def test_a_missing_optional_dependency_is_recognised():
    assert _missing_module("ModuleNotFoundError: No module named 'langgraph.store.base'") == "langgraph"
    assert _missing_module("ModuleNotFoundError: No module named 'langgraph.store.base'") \
        in OPTIONAL_THIRD_PARTY


def test_a_probe_that_fails_for_any_other_reason_still_fails():
    """A crash, a bad assertion, a missing dataset -- none of those name a module, so none of them can
    reach the skip. If this ever returned a module name, every failure would become skippable."""
    assert _missing_module("ZeroDivisionError: division by zero") is None
    assert _missing_module("FileNotFoundError: agora_output/lab/data/locomo10.json") is None
    assert _missing_module("") is None


def test_the_ownership_discriminator_does_not_depend_on_this_machine():
    """It answered "is it installed here?", which is green on the maintainer's box and red in CI -- the
    third time in one day that a check measured the environment instead of the repository."""
    assert _STDLIB and "json" in _STDLIB and "os" in _STDLIB
    assert "openai" in KNOWN_THIRD_PARTY, "a real PyPI package is not an uncommitted module of ours"
    assert "openai" not in OPTIONAL_THIRD_PARTY, \
        "but it must NOT excuse a probe run: that probe needs a live endpoint, which no install provides"
    assert "echo_attack_probe" not in KNOWN_THIRD_PARTY and \
           "agentpoison_multiretriever_check" not in KNOWN_THIRD_PARTY, \
        "the two modules this whole check exists for must never be declared third-party"

# ── and the ones no doc cites: not evidence, but they still have to run ─────────────────────────────
def _uncited():
    """Every probe on disk that no doc points at. 48 of 101 when this was written, executed by nothing.

    A probe nobody runs rots silently, and the rot is not always in the probe: two of these were failing
    on correct assertions about `remember_decision`, which was leaving every decision on a topic ACTIVE
    at once -- a defect in a flagship API, exposed over MCP, found only because nothing had run its probe.
    """
    cited = set(_cited())
    return [f for f in sorted(os.listdir(PROBES))
            if f.endswith(".py") and not f.startswith("_")
            and f not in cited and f not in NOT_STANDALONE]


def test_every_probe_on_disk_is_covered_somehow():
    """The property that actually matters, and it cannot silently empty: every file under probes/ is
    either CITED (and run, or exempt with a reason), SWEPT as an uncited probe, or declared a shared
    MODULE. A count threshold could not express this -- bringing CHANGELOG.md into scope moved 18 probes
    from "uncited" to "cited" in one commit and tripped a floor of 30 that was measuring the wrong thing."""
    on_disk = {f for f in os.listdir(PROBES) if f.endswith(".py") and not f.startswith("_")}
    covered = set(_cited()) | set(_uncited()) | set(NOT_STANDALONE)
    assert not (on_disk - covered), f"probes covered by nothing: {sorted(on_disk - covered)}"
    assert len(_uncited()) + len(_cited()) >= 60, "the sweep must not collapse to a handful"


# SHARED ARTIFACT. This and tests/test_echo_policy_panel.py both execute
# probes/echo_policy_panel.py, which writes ONE probes/echo_policy_panel_result.json.
# Serial they queue; under xdist they raced and clobbered it (1 failed + 4 errors that
# do not occur serially). Same worker, so they cannot overlap.
@pytest.mark.xdist_group("echo_policy_panel")
@pytest.mark.parametrize("probe", _with_its_budget(_uncited()))
def test_an_uncited_probe_still_runs(probe):
    """Same standard as the cited half, same skip rule: a declared optional dependency excuses the run,
    anything else is a defect. An uncited probe that fails is either rot or -- as it turned out twice --
    a live product bug wearing a rotten probe's clothes."""
    r = _run_probe(probe)
    missing = _missing_module(r.stderr) if r.returncode != 0 else None
    if missing and missing in OPTIONAL_THIRD_PARTY:
        pytest.skip(f"{probe} needs the optional third-party module {missing!r}")
    assert r.returncode == 0, (
        f"probes/{probe} exits {r.returncode}. Nothing cites it, so nothing was checking it -- add it to "
        f"NOT_STANDALONE with the real reason, or fix what it found. "
        f"stderr tail: {r.stderr[-1200:]}")


def test_the_stdlib_fallback_used_on_39_is_itself_correct():
    """This box has `sys.stdlib_module_names`, so the <3.10 branch never runs here — and that is exactly
    how the hand-written list shipped with `asyncio` and `concurrent` missing and failed only on the 3.9
    matrix leg, accusing the repository of modules it had never committed.

    So the fallback is exercised directly, with the attribute hidden."""
    import sys as _sys

    real = getattr(_sys, "stdlib_module_names", None)
    try:
        if real is not None:
            del _sys.stdlib_module_names
        derived = _stdlib_names()
    finally:
        if real is not None:
            _sys.stdlib_module_names = real

    assert len(derived) > 100, len(derived)
    for name in ("asyncio", "concurrent", "json", "os", "re", "sqlite3", "unicodedata", "collections"):
        assert name in derived, f"{name} is standard library and the fallback missed it"
    for name in ("mem0", "torch", "echo_attack_probe", "agentpoison_multiretriever_check"):
        assert name not in derived, f"{name} is not standard library and the fallback claimed it was"


def test_the_installer_check_sees_the_probes_that_install():
    """CONTROL for the collection-time check above: it finds both probes that install a package today, so an empty
    result means none is unlisted, not that the pattern stopped matching."""
    for f in ("a_release_before_317_meets_float16_vectors.py", "time_to_first_success.py"):
        assert _INSTALLER.search(open(os.path.join(PROBES, f), encoding="utf-8").read()), f
        assert f in NOT_STANDALONE, f
    assert not _INSTALLER.search('raise SystemExit("--dense needs torch:  pip install torch transformers")')


def test_every_probe_run_outlives_its_own_budget():
    """pytest-timeout ends the whole worker, the subprocess budget ends only the probe with a readable message.
    So the pytest limit on every probe test sits above that probe's budget, whatever --timeout the run passes."""
    params = _with_its_budget(_standalone()) + _with_its_budget(_uncited())
    assert params, "no probe is collected, so the marks were never checked"
    for p in params:
        (probe,) = p.values
        limits = [m.args[0] for m in p.marks if m.name == "timeout"]
        assert limits and limits[0] > _budget(probe), (probe, limits, _budget(probe))
