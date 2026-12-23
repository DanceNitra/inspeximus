"""inspeximus CLI — script the memory layer from the shell, no Python or MCP server needed.

    inspeximus remember "the deploy channel is BLUE-9" --key deploy-channel
    inspeximus remember "the deploy channel is RED-2"  --key deploy-channel   # supersedes
    inspeximus recall  "what is the deploy channel?"                          # -> RED-2 (current-truth)
    inspeximus revert  deploy-channel                                         # roll back to BLUE-9
    inspeximus list -n 10                                                     # recent active memories
    inspeximus forget --key deploy-channel                                    # or --id <id> / --contains <substr>
    inspeximus stats

Store path: --path, else $INSPEXIMUS_PATH, else ./inspeximus_memory.json (same default as the MCP server, so the CLI
and `inspeximus-mcp` share one store). Recall is lexical by default; set $INSPEXIMUS_EMBED_URL (+ $INSPEXIMUS_EMBED_MODEL) to
any OpenAI-compatible /embeddings endpoint (e.g. local Ollama) for semantic recall. Zero dependencies."""
from __future__ import annotations
import argparse

from . import install as _install
from ._serve import count_at_least as _count_at_least
from .errors import UsageError
import json
import os
from pathlib import Path as _Path
import sys
import time


def _embedders():
    """`(embed_doc, embed_query, embed_id)` from the environment, built the way the MCP server builds them (3.17.0, AUDIT-A
    P-4): `inspeximus reembed` is the action the release asks of every user with an embedder, and it used to build its
    own embedder with no `embed_id`, so its vectors carried no recipe stamp, `<store>.embedid` was never written, nomic
    models got no task prefixes, and a plain run replaced nothing after a model change."""
    from ._embedders import make_embedders
    return make_embedders()


def _embedder():
    """The document embedder alone, or None. Kept for callers that want only that; the store gets all three."""
    return _embedders()[0]


def _receipt_key(key_file=None):
    """The Ed25519 secret key the tombstones are signed with, as hex, or None.

    Order: --receipt-key-file, then $INSPEXIMUS_RECEIPT_KEY_FILE, then $INSPEXIMUS_RECEIPT_KEY (hex).

    A FILE rather than a flag value on purpose: an argument is visible in `ps`, in shell history and in
    CI logs, and a signing key that leaks makes every tombstone it ever signed forgeable -- which is the
    one property the certificate sells. There is deliberately no `--receipt-key <hex>`.

    The key must be present when the ERASURE runs, not when the certificate is printed: tombstones are
    signed as they are created. Passing it only to `erasure-certificate` yields an unsigned chain, and
    `erasure-verify` then reports `signatures_valid: null` with an UNSIGNED limit rather than pretending.
    """
    p = key_file
    if not p:
        from . import _envpolicy                 # a file inside the user's key home only, from the environment (3.18)
        p, _src = _envpolicy.key_file("INSPEXIMUS_RECEIPT_KEY_FILE")   # F-13 incl. the cwd's project (EC-3)
    if p:
        with open(p, encoding="utf-8") as fh:
            return fh.read().strip()
    return _envpolicy.receipt_key_value()                # the user's config only, as a value (3.18, EC-7)


def _store(path, persist_vectors: bool = False, receipts: bool = False, receipt_key=None):
    # Opened through the SHARED SURFACE opener (inspeximus/_surface.py), which is where both of the rules
    # this function used to own now live:
    #   RECEIPTS: a store that ALREADY has a receipt chain keeps it. Without this, a plain
    #   `inspeximus remember` against a receipted store opened receipts OFF and the write silently did not
    #   extend the chain -- so the record ended up covered by no receipt, i.e. the CLI
    #   quietly punched a hole in the evidence it exists to produce. `verify_attribution` and
    #   `verify_bundle` report such a record; `verify_writes` does not, because it walks the
    #   receipts (measured 2026-08-15 -- this comment named verify_writes and was wrong).
    #   Detected from the sidecar rather than a
    #   flag, because the user who enabled receipts in Python should not have to re-declare them at every
    #   shell call.
    #   ECHO GUARD, matched to the MCP surface. The CLI and `inspeximus-mcp` are documented as sharing one
    #   store, and they disagreed: the MCP turned the guard ON, the CLI left the library's legacy default
    #   OFF. So one CLI write could resurrect a value the MCP had retired -- undoing the measured
    #   0.00 -> 1.00 echo-resistance on the very store that advertises it. Same env var, one posture.
    # Both rules were written HERE and copied nowhere, which is how nine adapters, the MCP server and the
    # editor hook each ended up with a different one.
    # persist_vectors stays OFF by default (vectors are a re-derivable cache; writing them balloons the store
    # file on every command). `reembed` opts in — persisting is the entire point of that command.
    # receipts (OPT-IN): builds the tamper-evident write/erasure chain (persisted to <path>.receipts.json) that
    # `audit-build` exports; reload needs it on too, so audit-build/governance force it regardless of the flag.
    from ._surface import open_store
    # A signing key implies receipts: signing an erasure into a chain that is not being kept writes a
    # signature nothing will ever read. Inspeximus() already treats receipt_key as turning receipts on;
    # passing it here too keeps the sidecar-detection branch in open_store from deciding otherwise.
    extra = {"receipt_key": receipt_key} if receipt_key else {}
    doc, query, recipe = _embedders()
    return open_store(path, embed=doc, embed_query=query, embed_id=recipe, persist_vectors=persist_vectors,
                      receipts=receipts or bool(receipt_key), **extra)


def _positive_k(raw: str) -> int:
    """`-k` must be >= 1. argparse's type=int caught `abc` but not 0 or -5, and those returned an empty
    result with exit 0 — a bad request reported as 'you have no memories'."""
    try:
        v = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{raw!r} is not an integer")
    if v < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1, got {v}")
    return v


def _nonnegative(raw: str) -> int:
    """`--max-followups` must be >= 0. It was a bare `type=int`, so a negative was accepted, clamped to 0 by
    the core, and then REPORTED back as though it were the cap in force -- an invalid request answered with a
    coherent-looking message, which is the same shape as `-k 0` returning "nothing in memory"."""
    try:
        v = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{raw!r} is not an integer")
    if v < 0:
        raise argparse.ArgumentTypeError(f"must be >= 0, got {v}")
    return v


def _need_ed25519() -> int:
    """0 if Ed25519 is available, else print how to get it and return the exit code.

    inspeximus itself stays zero-dependency; only the SIGNING half of the witness surface needs
    `cryptography`. It names the package directly rather than an extra, because no `[witness]` extra is
    declared in pyproject -- pointing a stuck user at one that does not exist is worse than the raw
    ImportError this replaces."""
    from .core import _HAVE_ED
    if _HAVE_ED:
        return 0
    print("  FAIL this command needs Ed25519 signatures: pip install cryptography\n"
          "       (inspeximus has no required dependencies; only witness signing/verifying uses this one)",
          file=sys.stderr)
    return 4


def _read_arg(path, encoding="utf-8") -> str:
    """The text of a file the caller named on the command line (3.21, AUDIT-A A-3). A file that is not text in
    `encoding` is the caller's mistake, so it is a UsageError and one line, not a UnicodeDecodeError traceback. The
    store's own files never come through here: a corrupt store is a fault, and it keeps its traceback."""
    try:
        with open(path, encoding=encoding) as f:
            return f.read()
    except UnicodeDecodeError as e:
        raise UsageError("%s is not %s text (byte %d: %s)" % (path, encoding, e.start, e.reason)) from None


def _load_arg_json(path, shape=dict, encoding="utf-8"):
    """JSON from a file the caller named, of the shape the command reads: `shape` is a type or a tuple of types, or
    None for any. JSON of another shape is a UsageError naming both, not an AttributeError three calls later."""
    try:
        v = json.loads(_read_arg(path, encoding=encoding))
    except RecursionError:                                # a file nested thousands deep (3.21, AUDIT-A R-3)
        raise UsageError("%s nests its JSON deeper than Python can read" % path) from None
    except ValueError as e:
        if isinstance(e, json.JSONDecodeError):          # not JSON at all: main() names it
            raise
        raise UsageError("%s holds JSON this command cannot read: %s" % (path, e)) from None   # 4,300+ digits
    if shape is not None and not isinstance(v, shape):
        names = {dict: "an object", list: "an array", str: "a string"}
        want = " or ".join(names.get(t, t.__name__) for t in (shape if isinstance(shape, tuple) else (shape,)))
        got = "null" if v is None else names.get(type(v), type(v).__name__)
        raise UsageError("%s holds JSON %s, and this command reads %s" % (path, got, want))
    return v


def _read_json_file(path):
    return _load_arg_json(path)


def _witness_allowlist(csv_value, file_value) -> list:
    """The client's allowlist of witness pubkeys, from --witnesses and/or --witnesses-file (one per line).
    De-duplicated, order preserved. Blank lines and `#` comments are ignored so the file can be annotated
    with which party each key belongs to -- the allowlist is a trust decision and deserves notes."""
    out = []
    if csv_value:
        out += [w.strip() for w in csv_value.split(",") if w.strip()]
    if file_value:
        out += [ln.strip() for ln in _read_arg(file_value).split("\n") if ln.strip() and not ln.lstrip().startswith("#")]
    return list(dict.fromkeys(out))


def _load_cosigs(paths) -> list:
    """Load (pubkey, sig) pairs from `witness cosign` output files. Each file is one {pubkey,sig} object or
    a list of them."""
    pairs = []
    for p in paths or []:
        d = _load_arg_json(p, shape=(dict, list))
        for item in (d if isinstance(d, list) else [d]):
            if isinstance(item, dict) and item.get("pubkey") and item.get("sig"):
                pairs.append((item["pubkey"], item["sig"]))
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                pairs.append((item[0], item[1]))
    return pairs


def _resolve_store_path(path):
    """The file the CLI will actually use, resolved the same way open_store() resolves it."""
    from ._surface import resolve_path
    return resolve_path(path)


def _out(obj, as_json):
    """Print JSON and return True (handled) when as_json; else return False so a caller's
    `_out(...) or print(human_line)` prints the human line."""
    if as_json:
        print(json.dumps(obj, ensure_ascii=False, indent=2))
        return True
    return False


def _flush_or_fail(m, required: bool = True) -> int:
    """Persist and report. Without this the CLI printed `remembered <id>` and exited 0 on a store that never
    reached disk — a typo'd --path or INSPEXIMUS_PATH silently discarded every write for the whole session,
    while the library had recorded the failure all along.

    `required=False` for READ commands. A recall bumps `last_access`, which marks the store dirty, so on a
    read-only file `inspeximus recall` exited 3 "NOT PERSISTED" after printing the right answer — a reader
    should not need write access. The warning still goes to stderr; only the exit code differs."""
    try:
        m.flush()
        return 0
    except OSError as e:
        if required:
            print(f"NOT PERSISTED: {e}", file=sys.stderr)
            return 3
        print(f"warning: could not update access bookkeeping ({e})", file=sys.stderr)
        return 0


def _shown(text) -> str:
    """`text` with every non-printable character escaped (3.20, F12): what the ots commands print comes partly from a
    proof somebody else made, and a terminal must not execute it."""
    s = str(text)
    return "".join(c if (c.isprintable() or c == " ") else c.encode("unicode_escape").decode("ascii") for c in s)


def _ots_cmd(a) -> int:
    """`inspeximus ots ...` - the Bitcoin anchor, checked without python-bitcoinlib or a node.

    Reads files and, only with --upgrade, public calendar endpoints. It never opens a store and
    never needs a key.

    Exit codes: 0 ANCHORED, 1 MISMATCH or a proof that could not be read, 3 PENDING or INCOMPLETE.
    PENDING is NOT an error and NOT a pass, so it gets its own code rather than being folded into
    either.
    """
    import json as _json

    from .opentimestamps import DEFAULT_CALENDARS, Malformed, upgrade, verify
    # F2 (3.20): only https calendars on this list are asked, whatever the proof names.
    calendars = tuple(DEFAULT_CALENDARS) + tuple(getattr(a, "calendar", None) or ())

    if a.ots_cmd == "upgrade":
        try:
            out = upgrade(_Path(a.proof).read_bytes(), calendars=calendars)
        except Malformed as exc:
            print("could not read %s: %s" % (a.proof, exc))
            return 1
        for row in out["calendars"]:
            if row.get("error", "").startswith("not asked"):
                print("%-48s %s" % (_shown(row["calendar"]), _shown(row["error"])))
            elif row.get("error"):
                print("%-48s could not be reached: %s" % (_shown(row["calendar"]), _shown(row["error"])))
            elif row.get("bitcoin"):
                print("%-48s block %s" % (_shown(row["calendar"]),
                                          ", ".join(str(b["height"]) for b in row["bitcoin"])))
            else:
                print("%-48s still pending" % _shown(row["calendar"]))
        if out["heights"]:
            print("")
            print("To finish the check offline, fetch one of those block headers and run:")
            print("  inspeximus ots verify <file> --upgrade --block-header <80 bytes of hex>")
        return 0 if out["heights"] else 3

    proof_path = a.proof or (a.file + ".ots")
    try:
        data = _Path(a.file).read_bytes()
        ots = _Path(proof_path).read_bytes()
    except OSError as exc:
        print("could not read: %s" % exc)
        return 1

    extra = []
    if a.upgrade:
        try:
            up = upgrade(ots, calendars=calendars)
            extra = [b for r in up["calendars"] for b in r.get("bitcoin", [])]
        except Exception as exc:                                 # noqa: BLE001
            print("the calendars could not be asked: %s" % str(exc)[:160])

    try:
        out = verify(data, ots,
                     block_header=bytes.fromhex(a.block_header) if a.block_header else None,
                     merkle_root=a.merkle_root, extra_attestations=extra)
    except Malformed as exc:
        print("could not read %s: %s" % (proof_path, exc))
        return 1

    if a.json:
        print(_json.dumps(out, indent=2, sort_keys=True))
    else:
        print("file     : %s" % a.file)
        print("proof    : %s" % proof_path)
        print("digest   : %s" % out["file_digest_of_your_data"])
        print("verdict  : %s" % _shown(out["verdict"]))
        print("           %s" % _shown(out["why"]))
        if out.get("block_hash"):
            print("block    : %s" % out["block_hash"])
        if out.get("line_endings"):
            print("")
            print(out["line_endings"])
        print("")
        print("scope    : %s" % out["scope"])
    return {"ANCHORED": 0, "MISMATCH": 1}.get(out["verdict"], 3)


def _witness_cmd(a) -> int:
    """`inspeximus witness ...` — the transparency/witness surface. Touches only files, never a store.

    Exit codes are the contract a CI job or a cron auditor reads:
      0 = the check passed (co-signed, or verified at threshold, or no split view)
      1 = the check FAILED (below threshold, or a split view was proven)
      2 = the witness REFUSED to co-sign (a fork/rollback — the defence firing, not an error), or argparse usage
          (an option missing or misspelled). A file it cannot read or parse is exit 1 (3.21, A-2).
      3 = undetermined (heads of different sizes: not decidable from head commitments alone)
      4 = Ed25519 unavailable
    """
    if a.witness_cmd == "watch":
        # Dispatched BEFORE the Ed25519 check, because watching a published log needs no key. The
        # half that catches a rewrite is the state file, not the signature: an unsigned run still
        # remembers the head it saw and still refuses the next run if the history moved under it.
        # Requiring a key here would turn a zero-dependency invitation into an install problem.
        from .witness_log import watch
        return watch(a)

    rc = _need_ed25519()
    if rc:
        return rc
    from .core import Inspeximus

    if a.witness_cmd == "keygen":
        from .core import new_ed25519_keypair
        if os.path.exists(a.out):
            print(f"  FAIL {a.out} already exists - refusing to overwrite a witness secret. Replacing the "
                  f"key silently invalidates every co-signature it ever made, and the old ones would then "
                  f"read as forgeries rather than as history.", file=sys.stderr)
            return 2
        sk, pk = new_ed25519_keypair()
        fd = os.open(a.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(sk + "\n")
        if a.allowlist:
            with open(a.allowlist, "a", encoding="utf-8") as f:
                f.write(pk + "\n")
        if a.json:
            _out({"secret_file": a.out, "pubkey": pk, "allowlist": a.allowlist}, True)
            return 0
        print(f"witness secret -> {a.out}   (never share or commit this file)")
        print(f"witness pubkey: {pk}")
        if a.allowlist:
            print(f"pubkey appended -> {a.allowlist}")
        return 0

    if a.witness_cmd == "cosign":
        from .witness_pool import Witness
        anchor = _read_json_file(a.anchor)
        sk = _read_arg(a.key).strip()
        state = a.state or (a.key + ".state.json")
        w = Witness(secret_hex=sk, state_path=state, strict=a.strict,
                    require_authenticated_state=a.require_authenticated_state)
        from .witness_pool import Unauthenticated
        try:
            pk, sig = w.cosign(a.store_id, anchor)                     # a signed head carries store_pubkey/store_sig
        except Unauthenticated as e:
            # F1 (3.20): the head is not signed by this store's pinned key. Nothing was recorded.
            print(f"  NOT CONSIDERED {e}", file=sys.stderr)
            print("VERDICT: NOT CONSIDERED - this head is not authenticated for this store, and the witness "
                  "recorded nothing about it. Sign it with `inspeximus witness sign-head`.", file=sys.stderr)
            return 2
        except ValueError as e:
            # Do not restate a cause here: witness_cosign refuses for TWO reasons -- a fork/rollback of a
            # head this witness already signed, and a head whose sth_hash does not commit to its own
            # fields. Naming only the first would mislabel the second every time it fired.
            print(f"  REFUSED {e}", file=sys.stderr)
            print("VERDICT: REFUSED TO CO-SIGN - the reason is above. A refusal is this layer working, "
                  "not an error: an honest witness declines rather than signing something it cannot "
                  "stand behind.", file=sys.stderr)
            return 2
        rec = {"store_id": a.store_id, "pubkey": pk, "sig": sig, "sth_hash": anchor.get("sth_hash")}
        if a.out:
            with open(a.out, "w", encoding="utf-8") as f:
                json.dump(rec, f, ensure_ascii=False, indent=2)
        if a.json:
            _out(rec, True)
            return 0
        print(f"co-signed head sth={str(anchor.get('sth_hash'))[:16]}... for store {a.store_id!r}")
        print(f"  pubkey: {pk}")
        print(f"  state:  {state}")
        if a.out:
            print(f"  -> {a.out}")
        return 0

    if a.witness_cmd == "bootstrap":
        # WHY THIS COMMAND EXISTS. `--strict` refuses a store the witness has no memory of, which is
        # the amnesia defence -- and without a way to declare a genuine first contact it is not a
        # defence, it is a brick. The help text for --strict named this command before it existed.
        from .witness_pool import Witness
        sk = _read_arg(a.key).strip()
        w = Witness(secret_hex=sk, state_path=(a.state or (a.key + ".state.json")), strict=True)
        w.bootstrap(a.store_id)
        print(f"  bootstrapped {a.store_id} for witness {w.public[:16]}...")
        print(f"  persisted to {a.state or (a.key + '.state.json')}")
        return 0

    if a.witness_cmd == "serve":
        from .witness_server import serve
        sk = None
        if a.key:
            with open(a.key, encoding="utf-8") as f:
                sk = f.read().strip()
        from .witness_server import parse_pins
        serve(a.port, a.host, a.state, sk, strict=a.strict,
              require_authenticated_state=a.require_authenticated_state,
              bootstrap_token=a.bootstrap_token, pins=parse_pins(a.pin),
              require_signed_heads=a.require_signed_heads, max_connections=a.max_connections,
              max_per_address=a.max_per_address)
        return 0

    if a.witness_cmd == "pin":
        # OFFLINE PIN (3.20, F1), beside `witness bootstrap`: the operator names the head key a store's heads must be
        # signed by, in the witness's own state file, while its server is stopped.
        from .witness_pool import Witness
        sk = _read_arg(a.key).strip()
        w = Witness(secret_hex=sk, state_path=(a.state or (a.key + ".state.json")))
        w.pin(a.store_id, a.pubkey, basis=a.basis or "pinned offline with `inspeximus witness pin`")
        print(f"  pinned head key {a.pubkey[:16]}... for store {a.store_id} on witness {w.public[:16]}...")
        return 0

    if a.witness_cmd == "sign-head":
        # STORE SIDE (3.20, F1): sign an anchor with the store's head key, so a witness that pinned that key takes it.
        # The signature goes into the anchor file, where `witness cosign` and POST /cosign read it.
        import json as _json
        from .witness_pool import sign_head
        anc = _load_arg_json(a.anchor)
        hk = _read_arg(a.head_key).strip()
        anc.update(sign_head(a.store_id, anc, hk))
        out = _json.dumps(anc, indent=2)
        if a.out:
            with open(a.out, "w", encoding="utf-8") as f:
                f.write(out + "\n")
            print(f"  signed head for {a.store_id} written to {a.out} (store_pubkey {anc['store_pubkey'][:16]}...)")
        else:
            print(out)
        return 0

    # verify / split-view only: both are CLIENT-side trust decisions and both need the allowlist.
    allow = _witness_allowlist(getattr(a, "witnesses", None), getattr(a, "witnesses_file", None))
    if not allow:
        # An empty allowlist verifies every head, honest or forged, at count 0. Reporting that as a result
        # would make "no witnesses configured" indistinguishable from "the signatures are bad".
        print("  FAIL no witness allowlist given (--witnesses / --witnesses-file). Every head, honest or "
              "forged, scores 0 against an empty allowlist - refusing to report that as a verdict.",
              file=sys.stderr)
        return 2

    if a.witness_cmd == "verify":
        if a.threshold < 1:
            print(f"  FAIL --threshold must be >= 1 (got {a.threshold}); a threshold of 0 passes for any "
                  f"anchor with no signatures at all.", file=sys.stderr)
            return 2
        res = Inspeximus.verify_cosigned_anchor(_read_json_file(a.anchor), _load_cosigs(a.cosig),
                                                allow, threshold=a.threshold)
        if a.json:
            _out(res, True)
            return 0 if res["ok"] else 1
        if res.get("error"):
            print(f"  FAIL {res['error']}")
        print(f"  {'OK  ' if res['ok'] else 'FAIL'} {res['count']} of {len(allow)} allowlisted witnesses "
              f"co-signed this exact head (threshold {a.threshold})")
        for s in res["signers"]:
            print(f"    signer: {s}")
        for lim in res.get("limits") or []:
            # A PASS over an empty history is the one way this report can be true and still mislead, so it
            # is printed on the verdict itself rather than left in a field nobody reads.
            print(f"  NOTE {lim}")
        print(f"VERDICT: {'PASS' if res['ok'] else 'FAIL'}")
        return 0 if res["ok"] else 1

    if a.witness_cmd == "split-view":
        A, B = _read_json_file(a.anchor_a), _read_json_file(a.anchor_b)
        res = Inspeximus.detect_split_view(A, _load_cosigs(a.cosig_a), B, _load_cosigs(a.cosig_b), allow)
        code = 1 if (res["fork"] or res["inconsistent"]) else (3 if res["undetermined"] else 0)
        if a.json:
            _out(res, True)
            return code
        print(f"  head A: n_writes={A.get('n_writes')} tip={str(A.get('writes_tip'))[:16]}...")
        print(f"  head B: n_writes={B.get('n_writes')} tip={str(B.get('writes_tip'))[:16]}...")
        if res.get("malformed"):
            print(f"  MALFORMED anchor(s) {'/'.join(res['malformed'])}: {res['note']}")
        if res["inconsistent"]:
            print(f"  INCONSISTENT at {', '.join(res['at'])}: the same log size carries a different tip, "
                  f"so these two heads cannot both be the history of one store")
        if res["fork"]:
            for w in res["evidence"]:
                print(f"  EVIDENCE witness {w} validly co-signed BOTH heads")
            print("VERDICT: SPLIT VIEW PROVEN")
        elif res["inconsistent"]:
            print("VERDICT: HEADS INCONSISTENT - no witness co-signed both, so the divergence is shown "
                  "but not cryptographically attributable to a named witness")
        elif res["undetermined"]:
            print(f"  UNDETERMINED {res['note']}")
            print("VERDICT: UNDETERMINED")
        else:
            print("  no inconsistency: the heads agree at every shared log size")
            print("VERDICT: NO SPLIT VIEW")
        return code
    return 2


def _survive_a_narrow_console() -> None:
    """A console that cannot render a key must never turn a SUCCESSFUL write into a failure.

    Measured 2026-08-16 on a cp1250 console, which is the Windows default here:

        inspeximus remember "a value" --key "sedácia"     # the accented key in NFD form
        -> UnicodeEncodeError: 'charmap' codec can't encode character '\\u0301'
        -> rc 1 ... and the record IS on disk

    The write had already succeeded; the crash was in the line PRINTING the confirmation. So the
    user sees a traceback and a non-zero exit, concludes the write failed, and writes it again --
    producing exactly the duplicate that supersession exists to prevent. A successful write
    reported as a failure is worse than a refusal, because a refusal is honest.

    There are 153 print() calls in this file and `--json` uses ensure_ascii=False, so any of them
    can carry a character the console cannot encode. Guarding them one at a time is the shape that
    leaves the 153rd unguarded; this is the choke point.

    `backslashreplace`, not `replace`: `replace` substitutes `?` and destroys the very identifier
    the operator needs to see, silently. `backslashreplace` prints `sedaÌ\\u0301cia` -- ugly, lossless,
    and never a crash. The bytes on disk are UTF-8 either way; only the terminal echo changes.
    """
    # UTF-8 streams too: UTF-8 encodes every character except a lone surrogate, and a verifier that
    # QUOTES a tampered field prints exactly that. On Linux, erasure-verify on a certificate whose
    # "count" was a lone surrogate printed a traceback and no verdict (verifier-page review I1,
    # 2026-09-24).
    for stream in (sys.stdout, sys.stderr):
        try:
            if getattr(stream, "errors", None) != "backslashreplace":
                stream.reconfigure(errors="backslashreplace")
        except Exception:
            pass          # a redirected or exotic stream is not worth failing a command over


def _num(text: str):
    """A threshold or an observed value as the CLI receives it: a number when it parses, else the text."""
    try:
        return int(text)
    except ValueError:
        try:
            return float(text)
        except ValueError:
            return text


#: Commands that run until stopped: a failure inside them is a defect of a running service, so it keeps its traceback.
_LONG_RUNNING = {("mcp",), ("hookd",), ("witness", "serve"), ("witness", "watch")}
#: The commands whose exit 2 already means something else (3.21, AUDIT-A A-2): every `witness` check, where 2 is a
#: REFUSED co-signature, a fork or a rollback. A handled input mistake there exits 1, "the check failed", so a script
#: that raises a fork alarm on 2 does not raise it for a missing file. `timestamp qualified` keeps 2: its 1 is a
#: verdict ("not qualified"), and its 2, "undetermined, stop", is the honest answer to an input it could not read.
_INPUT_MISTAKE_EXIT = {("witness",): 1}


def main(argv=None):
    """`inspeximus`: a command's ordinary input mistake is one line and exit code 2, never a traceback (3.21, F-2).

    A UsageError (a value or a name the caller passed cannot be used), an OSError (a path that does not exist, a
    directory where a file belongs, a file it may not write) or a json.JSONDecodeError (a file that is not JSON) prints
    `inspeximus <command>: error: <message>` and returns 2, as argparse does for its own usage errors, or 1 in a command
    whose 2 already has a meaning (_INPUT_MISTAKE_EXIT). Every other
    exception keeps its traceback: it is a defect to report, not a mistake to correct. INSPEXIMUS_TRACEBACK=1 keeps the
    traceback for the handled ones too, and the commands that run until stopped are never handled."""
    seen = {}
    try:
        return _main(argv, seen)
    except (UsageError, OSError, json.JSONDecodeError) as exc:
        cmd = seen.get("cmd") or ()
        from . import _envpolicy
        if _envpolicy.raw("INSPEXIMUS_TRACEBACK") == "1" or any(cmd[:len(k)] == k for k in _LONG_RUNNING):
            raise
        msg = str(exc) or type(exc).__name__
        if isinstance(exc, json.JSONDecodeError):
            msg = "a file is not valid JSON (%s)" % msg
        print("inspeximus%s: error: %s" % ("".join(" " + c for c in cmd), msg), file=sys.stderr)
        return next((code for k, code in _INPUT_MISTAKE_EXIT.items() if cmd[:len(k)] == k), 2)


def _main(argv, seen):
    _survive_a_narrow_console()
    ap = argparse.ArgumentParser(prog="inspeximus", description="inspeximus — the self-correcting memory layer (CLI).")
    # 3.14.4: `inspeximus --version` exited 2 ("the following arguments are required: cmd"), and it is the
    # first command an agent or a person tries after an install.
    from inspeximus import __version__ as _v
    ap.add_argument("--version", action="version", version=f"inspeximus {_v}")
    ap.add_argument("--path", help="store file (default: $INSPEXIMUS_PATH or ./inspeximus_memory.json)")
    ap.add_argument("--json", action="store_true", help="emit JSON")
    ap.add_argument("--receipts", action="store_true",
                    help="enable the tamper-evident write/erasure chain (needed to later `audit-build`)")
    ap.add_argument("--receipt-key-file", dest="receipt_key_file", default=None,
                    help="file holding the hex Ed25519 SECRET key that signs tombstones (or "
                         "$INSPEXIMUS_RECEIPT_KEY_FILE). A file, not a flag value: an argument is visible "
                         "in ps and in shell history. Needed at ERASURE time, not certificate time.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("remember", help="store a memory (a --key makes it correctable/supersedable)")
    r.add_argument("text")
    r.add_argument("--key", help="supersession key (e.g. subject::relation) — a new value retires the old")
    r.add_argument("--object", dest="object", help="the value/object for this key")
    r.add_argument("--tags", help="comma-separated tags")
    r.add_argument("--source", help="the origin id this fact is attributable to — REQUIRED for the record "
                                    "to be erasable by subject later (see forget-subject)")
    r.add_argument("--derived-from", dest="derived_from", action="append", default=[],
                   help="an id this memory was BUILT FROM (repeatable). Erasing the source then erases "
                        "what was derived from it, and erasure-audit walks these edges — with none "
                        "declared it reports 'unaudited', never a pass")
    r.add_argument("--type", dest="mtype", choices=["episodic", "semantic", "procedural"], help="memory type")

    q = sub.add_parser("recall", help="retrieve current-truth memories (superseded values hidden)")
    q.add_argument("query")
    # RANGE, not just type. argparse already rejected `-k abc` (exit 2), but `-k 0` and `-k -5` were
    # accepted and printed "(nothing in memory for that query)" with exit 0 — a caller that computes k
    # and lands on 0 or negative got an answer indistinguishable from an empty store. An invalid
    # request must not be reported as an empty result.
    q.add_argument("-k", type=_positive_k, default=6, help="how many to return (>= 1)")
    q.add_argument("--as-agent", dest="as_agent", metavar="AGENT",
                   help="read AS this agent: only what it owns or has been granted (fail-closed)")

    # ── agent-to-agent read grants ────────────────────────────────────────────────────────────────
    def _selector_args(p):
        """One selector per grant, matched EXACTLY on a stored field. No query selector: a grant whose
        membership came from a similarity score would cover a different set after a re-embed."""
        p.add_argument("--scope", help="grant records whose meta scope equals this")
        p.add_argument("--tag", help="grant records carrying this tag")
        p.add_argument("--key", help="grant records under this supersession key")
        p.add_argument("--ids", help="grant these record ids (comma-separated)")
        p.add_argument("--by", help="the granting AGENT (its grant covers only records it owns); "
                                    "omit for an operator-wide grant")
        p.add_argument("--note", help="free-text note recorded with the act")

    gr = sub.add_parser("grant", help="give an agent READ access to a subset of memories (scoped, revocable)")
    gr.add_argument("agent", help="the agent being granted access")
    _selector_args(gr)

    rv = sub.add_parser("revoke", help="end a grant (effective on the next read; deletes nothing)")
    rv.add_argument("agent", help="the agent whose access ends")
    _selector_args(rv)

    gl = sub.add_parser("grants", help="what access is in force — or, with --log, every grant and revocation")
    gl.add_argument("--agent", help="restrict to one agent")
    gl.add_argument("--log", action="store_true",
                    help="show EVERY act incl. revoked/retired ones, not just what is in force")

    ri = sub.add_parser("recall-iterative",
                        help="MULTI-HOP recall: round-1 plus the follow-up queries YOUR model writes "
                             "(the one retrieval lever measured to move multi-hop; no LLM here)")
    ri.add_argument("query")
    ri.add_argument("-k", type=_positive_k, default=6, help="how many per retrieval (>= 1)")
    ri.add_argument("--followup", action="append", default=[],
                    help="a follow-up query your model wrote after reading round-1 (repeatable). "
                         "Omit to get round-1 plus the instruction to hand your model.")
    ri.add_argument("--max-followups", dest="max_followups", type=_nonnegative, default=3,
                    help="cap on follow-ups honoured (hard ceiling 8) - this IS the cost bound")
    ri.add_argument("--prior-id", dest="prior_ids", action="append", default=[],
                    help="an id you already hold (repeatable). Given, round 1 is SKIPPED and this runs "
                         "phase 2 only - the stateless shape the MCP surface uses. Omitted with "
                         "--followup, round 1 runs here and both phases happen in this one call.")

    v = sub.add_parser("revert", help="roll a key back to the value it superseded")
    v.add_argument("key")
    v.add_argument("--project", help="whose value to revert, when several projects use the key")

    f = sub.add_parser("forget", help="hard-delete memories (by --key, --id, or --contains)")
    f.add_argument("--key")
    f.add_argument("--id")
    f.add_argument("--contains", help="delete every memory whose text contains this substring")
    f.add_argument("--dry-run", action="store_true",
                   help="preview what would be deleted (with a text sample) — deletes nothing")

    im = sub.add_parser("import-mem0",
                        help="import a mem0 export (the dict Memory.get_all() returns, dumped to JSON) into "
                             "this store: one record per memory, user_id as the subject, created_at as the "
                             "event time, one receipt each; safe to run twice")
    im.add_argument("export", help="JSON file: {\"results\": [...]}, a list of items, or one item per line")
    im.add_argument("--include-expired", action="store_true",
                    help="import memories mem0 had already expired (skipped by default)")
    im.add_argument("--dry-run", action="store_true", help="count what would be written; write nothing")

    fs = sub.add_parser("forget-subject",
                        help="right-to-erasure by SUBJECT: delete everything attributable to a source, "
                             "including records that inherited it through lineage")
    fs.add_argument("subject", help="the canonical source string you wrote with (remember --source)")
    fs.add_argument("--request-id", help="the DSAR/ticket id, recorded in the tombstone")
    fs.add_argument("--basis", default="gdpr-art17", help="legal/operational basis for the erasure")
    fs.add_argument("--dry-run", action="store_true",
                    help="preview the blast radius: direct vs inherited, and which OTHER subjects go with it")
    fs.add_argument("--allow-ambiguous", action="store_true",
                    help="proceed when the subject shares a canonical form with a DIFFERENT source "
                         "(read the refusal first — it names the other subject)")

    ls = sub.add_parser("list", help="list recent active memories")
    ls.add_argument("-n", type=int, default=10)

    sub.add_parser("stats", help="store summary")

    wk = sub.add_parser("writer-key",
                        help="mint a writer identity so this store signs its own writes (attested_key)")
    wk.add_argument("--new", action="store_true", help="mint a fresh Ed25519 keypair")
    wk.add_argument("--out", default=None,
                    help="write the SECRET to this file (referenced by INSPEXIMUS_WRITER_KEY_FILE); "
                         "printed to stdout if omitted")

    lk = sub.add_parser("link", help="tell the hooks and the MCP server that a store reached through a link, or through "
                                     "INSPEXIMUS_CODING_STORE, is yours: records the target in your own config")
    lk.add_argument("target", help="the store directory (or the store file) the link or the variable names")
    lk.add_argument("--json", action="store_true")
    lk.add_argument("--yes", action="store_true",
                    help="record the target without asking; needed when there is no terminal (an agent's shell has none)")

    rc = sub.add_parser("receipts", help="write receipts on an EXISTING store: turn them on and cover every "
                                         "record the chain does not name with a genesis checkpoint")
    rcsub = rc.add_subparsers(dest="receipts_cmd", required=True)
    rce = rcsub.add_parser("enable", help="switch receipts on; with --backfill, one receipt per uncovered "
                                          "record, all carrying the batch's Merkle root inside the hash")
    rce.add_argument("--backfill", action="store_true",
                     help="cover the records the chain does not name (without it: only switch on)")
    rce.add_argument("--reason", default="", help="why the backfill is happening, committed in each receipt")
    rce.add_argument("--json", action="store_true")
    rcc = rcsub.add_parser("compact", help="rewrite the receipt snapshot to hold the whole chain and empty the tail "
                                           "(a store in the snapshot-plus-tail format)")
    rcc.add_argument("--json", action="store_true")
    rcl = rcsub.add_parser("to-legacy", help="write the receipt chain back as the array that every released "
                                             "version reads, and remove the tail. A downgrade needs it. Stop every "
                                             "server whose user config sets receipts.tail first")
    rcl.add_argument("--json", action="store_true")
    rct = rcsub.add_parser("to-tail", help="convert an array receipt sidecar to the snapshot-plus-tail format and "
                                           "remove the marker `to-legacy` leaves")
    rct.add_argument("--json", action="store_true")

    rt = sub.add_parser("retire", help="end a key with NO replacement: every active value becomes superseded "
                                       "with the reason on the record and in the receipt chain")
    rt.add_argument("--key", required=True)
    rt.add_argument("--reason", required=True)
    rt.add_argument("--source", default=None, help="who or what ended it (recorded as {\"doc\": ...})")
    rt.add_argument("--json", action="store_true")

    rcm = sub.add_parser(
        "recommit", help="bind UNSCOPED records with a fresh receipt over their CURRENT value, context and "
                         "partition; only for records checked against a copy you trust",
        description="The remedy verify_writes() names for UNSCOPED records. It binds each record's state AS "
                    "IT IS NOW and does not validate the past: a record edited out of band is committed as "
                    "edited and verifies clean afterwards. Run it only on records you have checked against "
                    "a copy you trust. Name the ids, or pass --all for every active record; with neither, "
                    "nothing is written. On a signed store, pass its key with --receipt-key-file.")
    rcm.add_argument("ids", nargs="*", help="the record ids the UNSCOPED line lists")
    rcm.add_argument("--all", action="store_true",
                     help="every active record instead of named ids (only for a store checked in full)")
    rcm.add_argument("--json", action="store_true")

    br = sub.add_parser("browse",help="render a self-contained offline HTML memory browser")
    br.add_argument("--out", default="inspeximus_browser.html", help="output HTML file")
    br.add_argument("--open", action="store_true", help="open it in the default browser after writing")

    dc = sub.add_parser("decision", help="store a DECISION (what you chose + why), topic-keyed + supersedable")
    dc.add_argument("decision")
    dc.add_argument("--because", help="rationale")
    dc.add_argument("--topic", help="topic slug -> a new decision on it supersedes the old")
    dc.add_argument("--source", help="who or what this decision is ABOUT or came from ('crm/alice') — "
                                     "without it the decision is attributable to nothing but its own id, "
                                     "so forget-subject cannot reach it and it survives a DSAR that "
                                     "erased everything else about that person")
    dc.add_argument("--derived-from", dest="derived_from", action="append", default=[],
                    help="an id this decision was built from (repeatable); erasing the source then "
                         "erases the decision drawn from it")

    sub.add_parser("contradictions", help="list mutually-incompatible memories (flagged, not auto-resolved)")
    sub.add_parser("governance", help="governance/erasure/tamper-evidence snapshot")
    cv = sub.add_parser("coverage", help="every obligation of an AI-agent operator under the EU AI Act and the "
                                         "GDPR, and whether THIS store holds evidence for it, the library could "
                                         "produce it, nothing produces it, or it does not apply")
    cv.add_argument("--markdown", action="store_true", help="the table the plan and the site carry")
    # THE ONE COMMAND THAT CAN COME BACK BAD ABOUT US, run on the caller's own data. Every other
    # number this project publishes is ours, about our store, which is the reason a curator gave for
    # declining it in Snseam/awesome-agent-memory#19: "vendor/self-claimed benchmark signals". This
    # corrupts a COPY of the caller's records and reports which surfaces actually noticed.
    sub.add_parser("audit", help="can these checks actually FAIL? corrupts a copy of YOUR store and "
                                 "reports which surfaces noticed (no key, no network, no our data)")
    gr = sub.add_parser("guards", help="what the read-path guards hold back: quarantined instruction-shaped "
                        "records and keyword-stuffed records")
    gr.add_argument("--release", default=None, metavar="ID", help="return the quarantined record ID to recall")
    gr.add_argument("--actor", default=None, help="who decided the release")
    gr.add_argument("--reason", default=None)
    rz = sub.add_parser("residue", help="did the bytes actually go? scan ANY directory for values that "
                                        "should be erased (works on other vendors' stores too)")
    rz.add_argument("--root", required=True, help="directory to search")
    rz.add_argument("--value", action="append", default=[], help="a value that should be gone (repeatable)")
    rz.add_argument("--value-file", help="file with one value per line")
    rz.add_argument("--max-file-mb", type=float, default=512.0)
    rz.add_argument("--cert-out", help="write an independently verifiable residue CERTIFICATE to this path: "
                                       "the scan plus a SHA-256 per file read, so a third party can re-walk "
                                       "the directory and confirm both the coverage and that the bytes have "
                                       "not changed")
    rz.add_argument("--sign-key-file", help="file holding an Ed25519 secret (hex) to sign the certificate "
                                            "with; see `inspeximus writer-key`. Without it the certificate "
                                            "names no scanner")
    rz.add_argument("--label", help="what to call the scanned store in the certificate (default: the "
                                    "directory name). The absolute path is deliberately not recorded")

    rzv = sub.add_parser("residue-verify",
                         help="verify a residue certificate OFFLINE, without the scanner's key and without "
                              "trusting the scanner (give --root to also re-check the bytes)")
    rzv.add_argument("certificate", help="the certificate json written by `residue --cert-out`")
    rzv.add_argument("--root", help="the directory to re-walk and compare against the certificate manifest")
    rzv.add_argument("--expected-pubkey", help="the scanner key you INDEPENDENTLY expect. Checking a "
                                               "signature only against the key the document itself names "
                                               "proves internal consistency and nothing more")

    co = sub.add_parser("consolidate", help="run the dedup/consolidation pass (optionally prune to --keep)")
    co.add_argument("--keep", type=int, default=None)

    wy = sub.add_parser("why", help="explain why memories were recalled for a query (per-channel breakdown)")
    wy.add_argument("query")

    ea = sub.add_parser("erasure-audit", help="after an erasure: is it actually gone, INCLUDING through "
                                              "everything derived from it? (exit 1 if residue is found)")
    ea.add_argument("--subject", help="the canonical source that was erased (as passed to forget-subject)")
    ea.add_argument("--value", action="append", default=[],
                    help="an erased string to also scan for (heuristic; repeatable)")

    epc = sub.add_parser("erase-past-copies",
                         help="find what an erasure made before 3.15.2 left behind (old session digests, "
                              "save temps, merge and conversion backups); --apply removes it")
    epc.add_argument("--apply", action="store_true", help="remove what the dry run lists")
    epc.add_argument("--request-id", default=None, help="carried into the tombstones of erased digests")

    ec = sub.add_parser("erasure-certificate",
                        help="write the portable, independently-verifiable erasure certificate for a "
                             "request (the receipt you hand an auditor)")
    ec.add_argument("--out", default="erasure_certificate.json", help="output json path")
    ec.add_argument("--request-id", help="scope the certificate to ONE request id (omit for the whole "
                                         "erasure history)")
    ec.add_argument("--expected-pubkey", default=None,
                    help="pin the certificate's own self-check to this public key")

    ev = sub.add_parser("erasure-verify",
                        help="verify an erasure certificate WITHOUT the operator's private key (exit 1 if "
                             "it does not verify) -- the auditor's side of the receipt")
    ev.add_argument("certificate", help="the certificate json to verify")
    ev.add_argument("--store", default=None,
                    help="the store the certificate came from; without it the erased ids are NOT checked "
                         "for absence, which is the strongest proof in the document")
    ev.add_argument("--expected-pubkey", default=None, help="the public key you expect it signed by (hex)")
    ev.add_argument("--expected-anchor", default=None,
                    help="a JSON anchor you obtained OUTSIDE the operator's control (a witness co-signature, "
                         "a timestamped copy, your own earlier copy). The certificate's chain must be at "
                         "least that long and hold the witnessed tip at the witnessed position; a chain "
                         "trimmed after it was witnessed fails whoever holds the key.")
    ev.add_argument("--expected-pubkey-file", default=None,
                    help="read that public key from a file instead")
    ev.add_argument("--require-signed", action="store_true",
                    help="fail a certificate that carries no signature. Without it an unsigned certificate "
                         "can PASS with an UNSIGNED note, because its chain proves integrity; it cannot "
                         "show who issued it. It does not check WHOSE signature it is: a certificate "
                         "signed with anybody's key passes it. Only --expected-pubkey checks the issuer")

    pv = sub.add_parser("provenance", help="where a fact came from: source, lineage, trust grade, what it "
                                           "superseded, and whether it still matches its write receipt")
    pv.add_argument("key", nargs="?", help="the supersession key of the fact (omit when using --id)")
    pv.add_argument("--id", help="look up one record by id instead of by key")

    di = sub.add_parser("distill", help="LLM-distill a transcript into memories (needs INSPEXIMUS_LLM_URL)")
    di.add_argument("--file", help="read text from a file (else stdin)")
    di.add_argument("--source", help="who or what the transcript came from ('crm/alice') — a distilled "
                                     "transcript is usually ABOUT someone, and without this the memories "
                                     "it produces are attributable to nothing, so forget-subject cannot "
                                     "reach them")

    hk = sub.add_parser("hookd", help="the prompt daemon: `inspeximus hookd stop` asks every daemon of this key home to "
                                      "exit and waits up to 5 s for them")
    hk.add_argument("action", choices=["stop"])
    sub.add_parser("vacuum", help="give a row store's free pages back to the file system (after compact or "
                                  "erasure); waits at most 2 s for the store lock and readers, then reports")

    re_ = sub.add_parser("reembed", help="embed the records that have no vector, and replace vectors made under another "
                                         "embed recipe; always stores the vectors it makes, whatever "
                                         "INSPEXIMUS_PERSIST_VECTORS says; needs an embedder configured")
    re_.add_argument("--all", action="store_true", help="re-embed EVERY record, not just the ones missing a vector")
    re_.add_argument("--batch", type=int, default=None, help="cap how many records this run re-embeds")
    re_.add_argument("--replace-recipe", action="store_true",
                     help="also replace the vectors made under another embed recipe; without it a store that holds "
                          "such vectors is refused, because the recipe can come from a project's environment or "
                          "config (3.18)")
    re_.add_argument("--compact-only", action="store_true",
                     help="re-encode vectors stored as JSON lists into float16 (3.17); no embedder needed")

    dep = sub.add_parser("deprecate", help="record a refactor: code symbol OLD was replaced by NEW "
                                           "(coding-agent guard; keyed supersession)")
    dep.add_argument("old", help="the removed/renamed symbol as it appears in code (e.g. db.query)")
    dep.add_argument("new", help="what to use instead (e.g. db.execute)")
    dep.add_argument("--reason", help="one-line why (shown when the old symbol is flagged)")

    ck = sub.add_parser("check-code", help="scan files for any deprecated symbol they RESURRECT and exit "
                                           "non-zero if any (drop into CI / pre-commit)")
    ck.add_argument("paths", nargs="+", help="source files to scan")

    cp_ = sub.add_parser("compliance", help="article-labelled agent-memory compliance EVIDENCE report "
                                            "(EU AI Act Art.12/15/19 + GDPR Art.17/30) — HTML or JSON")
    cp_.add_argument("--out", default=None, help="write a self-contained HTML report here")
    cp_.add_argument("--expected-pubkey", default=None, help="pin the integrity check to this key")
    cp_.add_argument("--check", action="store_true",
                     help="CI GATE: exit non-zero if a compliance invariant is violated (posture regressed)")
    cp_.add_argument("--max-pii-age-days", type=float, default=None,
                     help="with --check: fail if any active PII record is older than this (storage limitation)")
    cp_.add_argument("--prior-anchor", default=None,
                     help="with --check: json anchor to verify the history is an append-only extension of")
    cp_.add_argument("--allow-no-receipts", action="store_true",
                     help="with --check: do not fail when receipts are disabled")

    rt = sub.add_parser("retention", help="storage-limitation enforcement: erase records past a retention age "
                                          "(GDPR Art.5(1)(e)) — DRY-RUN unless --apply")
    rt.add_argument("--max-age-days", type=float, required=True, help="records older than this are eligible")
    rt.add_argument("--all", action="store_true", help="apply to EVERY record (default: PII-tagged only)")
    rt.add_argument("--apply", action="store_true", help="actually erase (default: dry-run, list only)")

    ab = sub.add_parser("audit-build", help="export a portable, content-free audit bundle "
                                            "(EU AI Act Art.12 / GDPR record-keeping) — hand it to an auditor")
    ab.add_argument("--out", default="inspeximus_audit_bundle.json", help="output json path")
    ab.add_argument("--expected-pubkey", default=None, help="pin the signature-authenticity check to this key")

    dm = sub.add_parser("demo", help="check three claims on a throwaway store in about a second: a correction holds, an erasure can be checked, a tamper is caught (offline, touches nothing of yours; needs inspeximus[crypto] to sign)")
    dm.add_argument("--keep", metavar="DIR", default=None,
                    help="copy the stores, the erasure certificate and the edited copy to DIR")
    av = sub.add_parser("audit-verify", help="verify an audit bundle OFFLINE (needs only the file, no store)")
    av.add_argument("bundle", help="the bundle json to verify")
    av.add_argument("--witnesses", default=None, help="comma-separated allowlisted witness pubkeys (hex)")
    av.add_argument("--threshold", type=int, default=1, help="k-of-n witness threshold")
    av.add_argument("--store", default=None,
                    help="the store file the bundle came from; binds the receipts to the CONTENT it "
                         "serves today. Without it a clean chain over substituted text still reads PASS.")
    # PINNING BELONGS HERE, AND ONLY HERE. `audit-build --expected-pubkey` has existed since 2.10.2
    # and is nearly useless: the operator builds the bundle, so an operator checking their own key
    # against their own artifact learns nothing. The auditor is the party who holds a key from out of
    # band, and the auditor runs THIS command -- which had no way to supply it. So over the shell,
    # the strongest attribution check in the package was reachable only from the side that does not
    # need it.
    av.add_argument("--expected-pubkey", default=None,
                    help="pin the chain signatures to a key you got OUT OF BAND. Without it they can "
                         "only be checked against a key carried inside the bundle itself, which "
                         "proves the writer owned a keypair -- not which one.")
    av.add_argument("--require-signed", action="store_true",
                    help="refuse a bundle whose chain is unsigned or only present-but-unverified")

    # ── tamper-evident / transparency-log surface: anchor + the witness network ──────────────────────────
    # These existed as Python + an HTTP server since 1.34.0 and were reachable from no shell command at all,
    # so the strongest operator-adversarial property in the package was invisible to anyone who did not read
    # the source. See docs/TRANSPARENCY.md.
    an = sub.add_parser("anchor", help="emit the SIGNED HEAD COMMITMENT over the whole write+erasure history "
                                       "- publish it where the operator cannot alter it (CT witnessing model, "
                                       "hash chain not a Merkle tree: no inclusion proofs)")
    an.add_argument("--out", default=None, help="write the anchor json here (default: stdout)")

    ts = sub.add_parser("timestamp", help="third-party proof of WHEN, and whether that third party was "
                                          "a QUALIFIED EU authority at the moment it signed")
    tsub = ts.add_subparsers(dest="timestamp_cmd", required=True)

    tsl = tsub.add_parser("trusted-lists",
                          help="build the offline cache of EU qualified timestamp services from the "
                               "Commission's list of trusted lists (about 1.2 MB, a few seconds)")
    tsl.add_argument("--out", default="inspeximus_trusted_lists.json")
    tsl.add_argument("--timeout", type=float, default=45.0)

    tsq = tsub.add_parser("qualified",
                          help="was the authority that signed this RFC 3161 token a QUALIFIED EU "
                               "timestamp service AT THE TIME? Exit 0 yes, 1 no, 2 undetermined (also when a file cannot "
                               "be read)")
    tsq.add_argument("token", help="the .tsr token file")
    tsq.add_argument("--trusted-list", required=True, help="the cache from `timestamp trusted-lists`")
    tsq.add_argument("--when", default=None,
                     help="the moment to judge, ISO-8601 (default: now, which is the wrong question "
                          "for a stored token: pass the date it was made)")

    ot = sub.add_parser("ots", help="check an OpenTimestamps anchor receipt offline, with no "
                                    "third-party package and no node")
    otsub = ot.add_subparsers(dest="ots_cmd", required=True)

    otv = otsub.add_parser("verify", help="does this .ots proof cover these bytes, and is it in a block?")
    otv.add_argument("file", help="the file the proof is about (the exact bytes that were stamped)")
    otv.add_argument("--proof", default=None, help="the .ots file (default: <file>.ots)")
    otv.add_argument("--block-header", default=None,
                     help="the 80-byte Bitcoin block header as hex, from your own node or any source "
                          "you trust. Without it the verdict is INCOMPLETE, never OK")
    otv.add_argument("--merkle-root", default=None, help="that block's merkle root, instead of the header")
    otv.add_argument("--upgrade", action="store_true",
                     help="ask the calendars named in the proof what has been mined since. This is the "
                          "only part that uses the network, and it sends a digest they already hold")
    otv.add_argument("--json", action="store_true", help="print the whole verdict as json")
    _cal_help = ("an https calendar to ask besides the four public OpenTimestamps calendars; repeatable. A calendar "
                 "a proof names that is not on the list is not asked (3.20)")
    otv.add_argument("--calendar", action="append", default=[], help=_cal_help)

    otu = otsub.add_parser("upgrade", help="ask the calendars which block covers a pending proof")
    otu.add_argument("proof", help="the .ots file")
    otu.add_argument("--calendar", action="append", default=[], help=_cal_help)

    wt = sub.add_parser("witness", help="witness network: independent co-signers that make a SPLIT VIEW "
                                        "(one history shown to one reader, another to another) detectable")
    wsub = wt.add_subparsers(dest="witness_cmd", required=True)

    wkg = wsub.add_parser("keygen", help="mint an Ed25519 witness keypair (the independent co-signer)")
    wkg.add_argument("--out", required=True, help="file for the SECRET key hex - keep it on the witness host")
    wkg.add_argument("--allowlist", default=None,
                     help="append the PUBLIC key to this allowlist file (what `witness verify` reads)")

    wcs = wsub.add_parser("cosign", help="WITNESS side: co-sign a store's anchor. REFUSES (exit 2) a fork or "
                                         "rollback of the last head this witness signed for that store")
    wcs.add_argument("anchor", help="the anchor json to co-sign")
    wcs.add_argument("--store-id", required=True, help="which store this head belongs to (one memory per store)")
    wcs.add_argument("--key", required=True, help="the witness SECRET key file (from `witness keygen`)")
    wcs.add_argument("--state", default=None,
                     help="json file persisting the last head signed per store. Defaults to <key>.state.json "
                          "and is never optional: each CLI call is a fresh process, so a witness with no "
                          "state file has no memory and can never refuse anything")
    wcs.add_argument("--out", default=None, help="write {pubkey,sig} here (default: stdout)")
    wcs.add_argument("--strict", action="store_true",
                     help="refuse a store this witness has no memory of. Record a genuine first "
                          "contact with `inspeximus witness bootstrap` first -- the declaration is "
                          "persisted in the same state file")
    wcs.add_argument("--require-authenticated-state", action="store_true",
                     help="refuse a state file carrying no MAC")

    wvf = wsub.add_parser("verify", help="CLIENT side: k-of-n check that allowlisted INDEPENDENT witnesses "
                                         "co-signed this exact head (exit 1 below threshold)")
    wvf.add_argument("anchor")
    wvf.add_argument("--cosig", action="append", default=[],
                     help="a {pubkey,sig} json from `witness cosign` (repeatable)")
    wvf.add_argument("--witnesses", default=None, help="comma-separated allowlisted witness pubkeys (hex)")
    wvf.add_argument("--witnesses-file", default=None,
                     help="allowlist file, one pubkey hex per line (`witness keygen --allowlist` writes it)")
    wvf.add_argument("--threshold", type=int, default=1, help="how many DISTINCT witnesses must have signed")

    wsv = wsub.add_parser("split-view", help="AUDITOR side: given the two heads a store showed two readers, "
                                             "prove a FORK - a witness that validly co-signed both "
                                             "inconsistent heads (exit 1 = split view)")
    wsv.add_argument("--anchor-a", required=True); wsv.add_argument("--cosig-a", action="append", default=[])
    wsv.add_argument("--anchor-b", required=True); wsv.add_argument("--cosig-b", action="append", default=[])
    wsv.add_argument("--witnesses", default=None, help="comma-separated allowlisted witness pubkeys (hex)")
    wsv.add_argument("--witnesses-file", default=None, help="allowlist file, one pubkey hex per line")

    wsr = wsub.add_parser("serve", help="run the reference witness HTTP server (stdlib only) on this host")
    wsr.add_argument("--port", type=int, default=9700); wsr.add_argument("--host", default="127.0.0.1")
    wsr.add_argument("--state", default=None, help="json file persisting the per-store last-signed head")
    wsr.add_argument("--key", default=None, help="witness SECRET key file (omit to mint an ephemeral key)")
    wsr.add_argument("--strict", action="store_true",
                     help="refuse a store this witness has no memory of. Deleting the state file is "
                          "otherwise a way to launder a rollback: an amnesiac witness co-signs one")
    wsr.add_argument("--require-authenticated-state", action="store_true",
                     help="refuse a fork-memory file carrying no MAC. Turn this on once the witness "
                          "has started (and so re-persisted) at least once on 2.10.6+")
    wsr.add_argument("--bootstrap-token", default=None,
                     help="shared secret enabling POST /bootstrap (needs --strict). Callers send it "
                          "as X-Bootstrap-Token. Without this the route is 403: an unauthenticated "
                          "bootstrap would defeat --strict, since anyone could declare any store id")
    wsr.add_argument("--pin", action="append", default=[], metavar="STORE=PUBKEY",
                     help="pin a store's Ed25519 head key; that store's heads must then be signed by it, and "
                          "an unsigned or wrongly signed head gets 403 and changes nothing (repeatable)")
    wsr.add_argument("--max-connections", type=_count_at_least(1), default=None, metavar="N",
                     help="at most N requests handled at once (default 64); a connection beyond it is answered 503")
    wsr.add_argument("--max-per-address", type=_count_at_least(0), default=None, metavar="N",
                     help="at most N requests at once from one client address (default 16); 0 turns this cap off, which a server "
                          "behind a reverse proxy needs, because every request then has the proxy's address. "
                          "X-Forwarded-For is not read: a client can write it")
    wsr.add_argument("--require-signed-heads", action="store_true",
                     help="refuse (403) every head that is not signed by its store's pinned key, unpinned stores "
                          "included. Off by default in 3.20; every attestation says unauthenticated_heads "
                          "while it is off")

    wpn = wsub.add_parser("pin", help="pin a store's head key in a witness's state file (offline, server stopped)")
    wpn.add_argument("--store-id", required=True)
    wpn.add_argument("--pubkey", required=True, help="the store's Ed25519 head public key (hex)")
    wpn.add_argument("--key", required=True, help="the witness SECRET key file (from `witness keygen`)")
    wpn.add_argument("--state", default=None, help="the witness's state file; defaults to <key>.state.json")
    wpn.add_argument("--basis", default=None, help="why, recorded when this replaces another pin (a rebound)")

    wsh = wsub.add_parser("sign-head", help="STORE side: sign an anchor with the store's head key, for a witness "
                                            "that pinned it")
    wsh.add_argument("anchor", help="the anchor json (from `inspeximus anchor`)")
    wsh.add_argument("--store-id", required=True)
    wsh.add_argument("--head-key", required=True, help="the store's head SECRET key file (from `witness keygen`)")
    wsh.add_argument("--out", default=None, help="write the signed anchor here (default: stdout)")

    # `watch` is the one witness command aimed at a stranger: the whole setup is `pip install
    # inspeximus`, and the log it reads belongs to somebody else. Its arguments live beside the code
    # that uses them (witness_log.add_arguments) so the CLI and `python -m inspeximus.witness_log`
    # cannot drift apart.
    from .witness_log import add_arguments as _watch_arguments
    _watch_arguments(wsub.add_parser(
        "watch", help="watch a published transparency log over HTTPS and refuse to co-sign it if "
                      "the history it showed you before changed (exit 2 = refused)"))

    wbs = wsub.add_parser("bootstrap", help="declare a legitimate FIRST CONTACT with a store, for a "
                                            "strict witness. Persisted in the state file")
    wbs.add_argument("--store-id", required=True, help="the store id this witness may see for the "
                                                       "first time (the bundle's store_id_derived)")
    wbs.add_argument("--key", required=True, help="the witness SECRET key file (from `witness keygen`)")
    wbs.add_argument("--state", default=None,
                     help="the state file this witness persists to; defaults to <key>.state.json, "
                          "and must be the SAME file the witness serves from")

    # `inspeximus mcp` starts the MCP server, so a directory can run it as `uvx --from
    # "inspeximus[mcp]" inspeximus mcp`. The MCP registry composes a client's command from
    # server.json as `<runtime> <runtimeArguments> <identifier> <packageArguments>`, and the
    # identifier has to stay the REAL PyPI package because the registry verifies ownership against
    # a `mcp-name:` marker in that package's description. Measured 2026-09-05: without this
    # subcommand the only composable command was `uvx inspeximus`, which starts the CLI and exits 2
    # asking for a subcommand, and `pip install inspeximus` then `inspeximus-mcp` dies with
    # ModuleNotFoundError because the SDK lives in the optional [mcp] extra. Glama's build failed on
    # exactly that. Arguments after `mcp` are handed to the server's own parser unchanged.
    ac = sub.add_parser("actions", help="the action ledger: what the agent DID, bound to what it KNEW "
                        "(memory state digest + the ids recall returned before each action)")
    acsub = ac.add_subparsers(dest="actions_cmd", required=True)
    acl = acsub.add_parser("list", help="print the ledger beside this store")
    acl.add_argument("-n", type=int, default=20, help="last N entries (default 20)")
    acl.add_argument("--json", dest="as_json", action="store_true", help="emit the raw entries")
    acr = acsub.add_parser("record", help="append one action from the shell (for scripts and hooks)")
    acr.add_argument("action", help="an action name, for example tool:refund or api:openai:chat")
    acr.add_argument("--input", default=None, help="input as a string or JSON (digested, not stored)")
    acr.add_argument("--output", default=None, help="output as a string or JSON (digested, not stored)")
    acr.add_argument("--status", default="ok", help="ok or error (default ok)")
    acr.add_argument("--actor", default=None, help="who acted: an agent name or a role")
    acr.add_argument("--keep-content", action="store_true", help="store the input and output in the clear")
    acv = acsub.add_parser("verify", help="recompute every hash, link and signature; with a store, bind each "
                           "entry to the store's receipt chain. Exit 1 on any problem.")
    acv.add_argument("file", nargs="?", default=None,
                     help="a ledger file to verify OFFLINE (no store opened). Omit to verify the ledger "
                          "beside the store at --path, bound to that store.")
    acv.add_argument("--expected-pubkey", default=None, help="hex Ed25519 key the chain must be signed by")
    ack = acsub.add_parser("knew", help="what the agent knew when it performed action SEQ")
    ack.add_argument("seq", type=int)
    acm = acsub.add_parser("matches", help="check a retained transcript against action SEQ: recompute the salted "
                           "digest of the given inputs/output JSON and compare with the entry")
    acm.add_argument("seq", type=int)
    acm.add_argument("--inputs", default=None, help="path to a JSON file holding what the model or tool was given")
    acm.add_argument("--output", default=None, help="path to a JSON file holding what came back")
    aco = acsub.add_parser("oversight", help="record a HUMAN decision about the agent's work (Art. 14, GDPR Art. 22): "
                           "approve | refuse | override | stop | review, with who decided and which action")
    aco.add_argument("event", choices=["approve", "refuse", "override", "stop", "review"])
    aco.add_argument("--actor", required=True, help="the person or role who decided (required)")
    aco.add_argument("--refers", type=int, default=None, help="seq of the action this concerns")
    aco.add_argument("--reason", default=None)
    aco.add_argument("--decision", default=None, help="what the human substituted, as text or JSON (digested)")
    acd = acsub.add_parser("disclose", help="record an Art. 50 disclosure: what the user was shown, where, in which session")
    acd.add_argument("--session", required=True)
    acd.add_argument("--shown", required=True, help="the exact text shown to the user (digested, not stored)")
    acd.add_argument("--channel", default="ui")
    acd.add_argument("--kind", default="interaction",
                     choices=["interaction", "generated_content", "emotion_recognition", "biometric_categorisation",
                              "deepfake", "public_interest_text"])
    acd.add_argument("--locale", default=None)
    acsub.add_parser("report", help="oversight and disclosure counts an auditor asks for, from the ledger")
    aci = acsub.add_parser("incident", help="record a serious incident (Art. 73) with its reporting clock")
    aci.add_argument("title")
    aci.add_argument("--severity", default="serious", choices=["serious", "widespread", "death", "other"])
    aci.add_argument("--actor", required=True, help="who opened the record")
    aci.add_argument("--description", default=None)
    aci.add_argument("--evidence", type=int, action="append", default=[], help="seq of a ledger entry; repeatable")
    aci.add_argument("--aware", type=float, default=None, help="unix time the provider became aware (default now)")
    aci.add_argument("--subject", default=None)
    acir = acsub.add_parser("incident-report", help="the Art. 73 report skeleton for incident SEQ")
    acir.add_argument("seq", type=int)
    acrk = acsub.add_parser("risk", help="append one risk-register entry (Art. 9); the same id again is a review")
    acrk.add_argument("risk_id", help="the risk's id; every later entry under it is its history")
    acrk.add_argument("hazard", help="what can go wrong, in one line")
    acrk.add_argument("--harm", required=True, choices=["health", "safety", "fundamental_rights"])
    acrk.add_argument("--source", required=True, choices=["intended_use", "foreseeable_misuse", "post_market"],
                      help="Art. 9(2)(a), (b) or (c): where the risk was found")
    acrk.add_argument("--actor", required=True)
    acrk.add_argument("--likelihood", default="medium", choices=["low", "medium", "high"])
    acrk.add_argument("--severity", default="medium", choices=["low", "medium", "high"])
    acrk.add_argument("--measure", default=None, help="the Art. 9(2)(d) measure taken")
    acrk.add_argument("--measure-kind", dest="measure_kind", default=None, choices=["eliminate", "mitigate", "inform"])
    acrk.add_argument("--residual", default=None, choices=["low", "medium", "high"])
    acrk.add_argument("--acceptable", dest="residual_acceptable", action="store_true", default=None,
                      help="the Art. 9(5) judgement that the residual risk is acceptable")
    acrk.add_argument("--not-acceptable", dest="residual_acceptable", action="store_false")
    acrk.add_argument("--evidence", action="append", default=[], help="a probe path, receipt hash or test name; repeatable")
    acrk.add_argument("--refers-to", dest="refers_to", type=int, action="append", default=[], help="seq of a ledger entry; repeatable")
    acrk.add_argument("--test", action="append", default=[],
                      help="METRIC=THRESHOLD[:OBSERVED[:pass|fail]] tested against a prior defined threshold (Art. 9(8)); repeatable")
    acrk.add_argument("--vulnerable-groups", dest="vulnerable", action="store_true",
                      help="Art. 9(9): affects persons under 18 or other vulnerable groups")
    acrk.add_argument("--status", default="open", choices=["open", "closed"])
    acsub.add_parser("risk-register", help="the Art. 9 register: the latest state per risk id, with the counts an assessor asks for")
    acpm = acsub.add_parser("post-market-report", help="the Art. 72 monitoring report for a period, signed into the ledger with --actor")
    acpm.add_argument("--since", type=float, required=True, help="unix time the period starts")
    acpm.add_argument("--until", type=float, default=None, help="unix time the period ends (default now)")
    acpm.add_argument("--actor", default=None,
                      help="sign the report into the ledger as this person or role; without it the report is read-only")
    acpm.add_argument("--plan", default=None,
                      help="path to the operator's monitoring plan (JSON with name and version); carried by name, version and hash")
    acpm.add_argument("--note", default=None)
    acca = acsub.add_parser("corrective", help="record a corrective action (Art. 20) and who was informed")
    acca.add_argument("kind", choices=["conformity", "withdraw", "disable", "recall"])
    acca.add_argument("non_conformity", help="what was not in conformity, in one line")
    acca.add_argument("--actor", required=True)
    acca.add_argument("--refers-to", dest="refers_to", type=int, action="append", default=[], help="seq of an incident, risk or report; repeatable")
    acca.add_argument("--informed", action="append", default=[],
                      help="PARTY[:HOW] among distributor, deployer, authorised_representative, importer, market_surveillance_authority, notified_body; repeatable")
    acca.add_argument("--causes", default=None, help="the Art. 20(2) investigation, in one line")
    acca.add_argument("--presents-risk", dest="presents_risk", action="store_true", help="the system presents a risk under Art. 79(1)")
    accr = acsub.add_parser("corrective-report", help="the Art. 20 record for corrective action SEQ")
    accr.add_argument("seq", type=int)
    acau = acsub.add_parser("authority-request", help="record a reasoned request from an authority (Art. 21) and what was provided")
    acau.add_argument("authority")
    acau.add_argument("reference", help="the authority's reference for the request")
    acau.add_argument("--scope", required=True, choices=["documentation", "logs", "both"])
    acau.add_argument("--actor", required=True)
    acau.add_argument("--received", dest="received_ts", type=float, default=None, help="unix time (default now)")
    acau.add_argument("--provided", action="append", default=[], help="ITEM[:SHA256] handed over, by reference; repeatable")
    acau.add_argument("--provided-at", dest="provided_ts", type=float, default=None)
    acau.add_argument("--language", default=None)
    acau.add_argument("--note", default=None)
    acex = acsub.add_parser("explanation", help="the Art. 86 explanation material for action SEQ; --actor logs that it was produced")
    acex.add_argument("seq", type=int)
    acex.add_argument("--actor", default=None)
    acex.add_argument("--subject", default=None, help="the affected person's reference, never their name")
    acex.add_argument("--request-id", dest="request_id", default=None)
    acbr = acsub.add_parser("breach", help="record a personal data breach (GDPR Art. 33) with its 72-hour clock")
    acbr.add_argument("title")
    acbr.add_argument("--nature", required=True, help="the nature of the breach (Art. 33(3)(a))")
    acbr.add_argument("--actor", required=True)
    acbr.add_argument("--aware", dest="aware_ts", type=float, default=None, help="unix time the controller became aware (default now)")
    acbr.add_argument("--subjects", dest="subjects_approx", type=int, default=None, help="approximate number of data subjects")
    acbr.add_argument("--records", dest="records_approx", type=int, default=None, help="approximate number of records")
    acbr.add_argument("--category", dest="categories", action="append", default=[], help="a category of data or subjects; repeatable")
    acbr.add_argument("--consequences", default=None)
    acbr.add_argument("--measures", default=None)
    acbr.add_argument("--high-risk", dest="high_risk", action="store_true", default=None, help="Art. 34(1): likely a high risk to the subjects")
    acbr.add_argument("--contact", default=None, help="the DPO or contact point (Art. 33(3)(b))")
    acbr.add_argument("--refers-to", dest="refers_to", type=int, action="append", default=[])
    acbn = acsub.add_parser("breach-notified", help="record that breach SEQ was notified, to whom and when")
    acbn.add_argument("seq", type=int)
    acbn.add_argument("--actor", required=True)
    acbn.add_argument("--to", required=True, choices=["supervisory_authority", "data_subjects", "public"])
    acbn.add_argument("--at", dest="ts", type=float, default=None, help="unix time (default now)")
    acbn.add_argument("--reasons-for-delay", dest="reasons_for_delay", default=None)
    acbn.add_argument("--exemption", default=None, choices=["protected", "mitigated", "disproportionate"],
                      help="Art. 34(3): why the subjects were not told directly")
    acbn.add_argument("--note", default=None)
    acbp = acsub.add_parser("breach-report", help="the Art. 33 and 34 record for breach SEQ")
    acbp.add_argument("seq", type=int)
    acli = acsub.add_parser("literacy", help="record an AI-literacy measure (EU AI Act Art. 4)")
    acli.add_argument("measure", choices=["training", "guidance", "documentation", "briefing", "assessment"])
    acli.add_argument("--audience", required=True,
                      choices=["staff", "contractor", "operator_of_the_system", "other_person_on_behalf"])
    acli.add_argument("--description", required=True, help="what the measure was")
    acli.add_argument("--actor", required=True)
    acli.add_argument("--at", dest="ts", type=float, default=None, help="unix time delivered (default now)")
    acli.add_argument("--system", default=None)
    acli.add_argument("--context", default=None, help="the context of use the measure covered")
    acli.add_argument("--considered", action="append", default=[],
                      choices=["technical_knowledge", "experience", "education", "training", "context_of_use", "persons_affected"],
                      help="an Art. 4 consideration taken into account; repeatable")
    acli.add_argument("--refers-to", dest="refers_to", type=int, action="append", default=[], help="a ledger seq of the material; repeatable")
    acsub.add_parser("literacy-register", help="every Art. 4 measure, by audience and by kind")
    acat = acsub.add_parser("attest-practice", help="attest for one Art. 5(1) prohibited-practice class")
    acat.add_argument("practice", choices=["a", "b", "ba", "bb", "c", "d", "e", "f", "g", "h"])
    acat.add_argument("--statement", required=True, choices=["not_used", "not_applicable"])
    acat.add_argument("--basis", default=None, help="for not_applicable: what about the system rules the class out")
    acat.add_argument("--actor", required=True)
    acat.add_argument("--at", dest="ts", type=float, default=None)
    acat.add_argument("--system", default=None)
    acsub.add_parser("attestation-register", help="the latest Art. 5 attestation per class, and the classes with none")
    acrs = acsub.add_parser("responsibilities", help="record who carries which obligations along the value chain (Art. 25)")
    acrs.add_argument("agreement_ref", help="the written agreement (Art. 25(4))")
    acrs.add_argument("--party", action="append", default=[], required=True,
                      help="NAME:ROLE[:obligation,obligation]; repeatable; one party must carry the provider's obligations")
    acrs.add_argument("--actor", required=True)
    acrs.add_argument("--sha256", dest="agreement_sha256", default=None, help="sha256 of the agreement's bytes")
    acrs.add_argument("--trigger", default=None, choices=["name_or_trademark", "substantial_modification", "changed_intended_purpose"])
    acrs.add_argument("--cooperation", action="append", default=[], help="ITEM=REF for an Art. 25(2) item; repeatable")
    acrs.add_argument("--not-high-risk", dest="not_to_be_changed_into_high_risk", action="store_true",
                      help="the Art. 25(2) opt-out: specified not to be changed into a high-risk system")
    acrs.add_argument("--at", dest="ts", type=float, default=None)
    acrs.add_argument("--system", default=None)
    acsub.add_parser("responsibilities-register", help="every Art. 25 record")
    acdc = acsub.add_parser("declaration", help="record an EU declaration of conformity (Art. 47, Annex V)")
    acdc.add_argument("--system-name", dest="system_name", required=True)
    acdc.add_argument("--system-type", dest="system_type", required=True)
    acdc.add_argument("--system-reference", dest="system_reference", required=True, help="an unambiguous reference (Annex V item 1)")
    acdc.add_argument("--provider", dest="provider_name", required=True)
    acdc.add_argument("--address", dest="provider_address", required=True)
    acdc.add_argument("--procedure", dest="conformity_procedure", required=True,
                      choices=["annex_vi_internal_control", "annex_vii_notified_body"])
    acdc.add_argument("--place", required=True)
    acdc.add_argument("--signer", dest="signer_name", required=True)
    acdc.add_argument("--function", dest="signer_function", required=True)
    acdc.add_argument("--for", dest="signed_for", required=True, help="on whose behalf the signer signs")
    acdc.add_argument("--actor", required=True)
    acdc.add_argument("--issued", dest="issue_ts", type=float, default=None)
    acdc.add_argument("--annex-iv", dest="annex_iv_sha256", default=None, help="sha256 of the technical documentation")
    acdc.add_argument("--personal-data", dest="personal_data", action="store_true", help="Annex V item 5 applies")
    acdc.add_argument("--standard", dest="harmonised_standards", action="append", default=[], help="a harmonised standard used; repeatable")
    acdc.add_argument("--spec", dest="common_specifications", action="append", default=[], help="a common specification used; repeatable")
    acdc.add_argument("--notified-body", dest="notified_body", default=None, help="NAME:ID[:CERTIFICATE] for an Annex VII assessment")
    acdc.add_argument("--union-law", dest="other_union_law", action="append", default=[], help="other Union law the declaration also covers (Art. 47(3)); repeatable")
    acdc.add_argument("--ce-digital", dest="ce_digital", default=None, help="where the digital CE marking is accessible (Art. 48(2))")
    acdd = acsub.add_parser("declaration-document", help="the declaration SEQ as one machine-readable document")
    acdd.add_argument("seq", type=int)
    acdr = acsub.add_parser("attest-documentation", help="attest which Art. 18(1) documents are kept, ten years from placing on the market")
    acdr.add_argument("--placed", dest="placed_on_market_ts", type=float, required=True, help="unix time placed on the market or put into service")
    acdr.add_argument("--document", action="append", default=[], required=True,
                      help="KIND=SHA256|ref:REF|na:REASON; kinds technical_documentation, quality_management_system, "
                           "notified_body_changes, notified_body_decisions, eu_declaration_of_conformity; repeatable")
    acdr.add_argument("--actor", required=True)
    acdr.add_argument("--declaration", dest="declaration_seq", type=int, default=None)
    acdr.add_argument("--note", default=None)
    acno = acsub.add_parser("notice", help="record that a subject was given the GDPR Art. 13 or 14 information")
    acno.add_argument("subject")
    acno.add_argument("--article", type=int, default=13, choices=[13, 14])
    acno.add_argument("--channel", required=True, choices=["ui", "email", "letter", "api", "voice", "document"])
    acno.add_argument("--item", dest="items", action="append", default=[], help="an item the notice carried; repeatable")
    acno.add_argument("--actor", required=True)
    acno.add_argument("--at", dest="ts", type=float, default=None)
    acno.add_argument("--text-sha256", dest="text_sha256", default=None)
    acno.add_argument("--source", default=None, help="Art. 14: where the data came from")
    acno.add_argument("--timing", default=None,
                      choices=["at_collection", "within_one_month", "at_first_communication", "at_first_disclosure"])
    acno.add_argument("--request-id", dest="request_id", default=None)
    acsub.add_parser("notice-register", help="the latest notice per subject and the items each left out")
    acpr = acsub.add_parser("processing-role", help="record the operator's GDPR Art. 28 role for this store")
    acpr.add_argument("role", choices=["controller", "joint_controller", "processor", "sub_processor"])
    acpr.add_argument("--actor", required=True)
    acpr.add_argument("--controller", default=None, help="for a processor: the controller it acts for")
    acpr.add_argument("--instructions", dest="instructions_ref", default=None, help="the Art. 28(3) written instructions")
    acpr.add_argument("--instructions-sha256", dest="instructions_sha256", default=None)
    acpr.add_argument("--sub-processor", dest="sub_processors", action="append", default=[],
                      help="NAME:AUTHORISED_BY; repeatable (Art. 28(2))")
    acpr.add_argument("--purpose", dest="purposes", action="append", default=[])
    acpr.add_argument("--category", dest="categories", action="append", default=[])
    acpr.add_argument("--store-ref", dest="store_ref", default=None)
    acsub.add_parser("processing-roles", help="every Art. 28 role declaration, the current one named")
    acq = acsub.add_parser("qms", help="record one procedure of the quality management system (AI Act Art. 17)")
    acq.add_argument("procedure")
    acq.add_argument("--actor", required=True)
    acq.add_argument("--version", required=True, dest="qms_version")
    acq.add_argument("--owner", required=True)
    acq.add_argument("--review-due", required=True, dest="review_due", help="ISO date (YYYY-MM-DD) or epoch seconds")
    acq.add_argument("--aspect", default=None, help="the Art. 17(1) letter, a to m")
    acq.add_argument("--ref", default=None)
    acq.add_argument("--sha256", default=None)
    acsub.add_parser("qms-register", help="the current QMS procedures, the overdue ones, the Art. 17(1) aspects covered")
    acrp = acsub.add_parser("incident-reported", help="record that incident SEQ was reported, to whom and when")
    acrp.add_argument("seq", type=int)
    acrp.add_argument("--actor", required=True)
    acrp.add_argument("--to", dest="reported_to", required=True, help="the authority or provider informed")
    acrp.add_argument("--at", dest="reported_ts", type=float, default=None, help="unix time (default now)")
    acrp.add_argument("--note", default=None)
    aca = acsub.add_parser("archive", help="rotate the ledger: move entries older than --keep-days into a signed "
                           "archive beside it and start the live file with a checkpoint; nothing is deleted "
                           "and the chain verifies across the files")
    aca.add_argument("--keep-days", dest="keep_days", type=float, required=True)
    aca.add_argument("--actor", default=None)
    aclc = acsub.add_parser("lifecycle", help="record a lifecycle event: start, stop, pause, resume, "
                            "configuration_change, key_rotation, substantial_modification (Art. 3(23), ends Art. 111(2) "
                            "grandfathering) or decommission (with --disposition of the memory)")
    aclc.add_argument("event")
    aclc.add_argument("--actor", required=True)
    aclc.add_argument("--note", default=None)
    aclc.add_argument("--disposition", default=None, help="erased, archived, transferred or retained")
    acex = acsub.add_parser("export-trail", help="write the ledger as an IETF draft-sharif-agent-audit-trail-04 "
                            "JSONL file (hash-chained per RFC 8785), or --verify one")
    acex.add_argument("--out", default=None, help="the trail file to write")
    acex.add_argument("--agent-id", dest="agent_id", default=None, help="a URI, for example urn:agent:support.acme.example")
    acex.add_argument("--agent-version", dest="agent_version", default=None, help="semver of the agent software")
    acex.add_argument("--session-id", dest="session_id", default=None)
    acex.add_argument("--verify", default=None, help="verify this trail file instead of exporting")
    actl = acsub.add_parser("timeline", help="one workflow from the ledger: entries in order, content-free, "
                            "filtered to --session or --principal, each with the memory digest it held")
    actl.add_argument("--session", default=None)
    actl.add_argument("--principal", default=None)
    actl.add_argument("--json", dest="as_json", action="store_true")
    acts = acsub.add_parser("timestamp", help="ask an RFC 3161 authority to stamp the ledger's tail and append the "
                            "token as a chained entry; verify it later with openssl ts -verify")
    acts.add_argument("--url", required=True, help="the TSA endpoint, for example https://freetsa.org/tsr")
    acts.add_argument("--actor", default=None)
    act = acsub.add_parser("attest", help="append a signed retention statement: oldest entry, counts, whether "
                           "the six-month floor has been observed (Art. 19, Art. 26(6))")
    act.add_argument("--policy-days", dest="policy_days", type=float, required=True)
    act.add_argument("--actor", required=True)
    act.add_argument("--note", default=None)

    sj = sub.add_parser("subject", help="data-subject rights over this store: export (GDPR Art. 15) and "
                        "rectify (Art. 16); erasure is `forget-subject`")
    sjsub = sj.add_subparsers(dest="subject_cmd", required=True)
    sje = sjsub.add_parser("export", help="everything the store holds about SUBJECT, with provenance and history")
    sje.add_argument("subject", help="the subject identifier, as written in source={'doc': ...}")
    sje.add_argument("--out", default=None, help="write the export JSON here (default: print)")
    sje.add_argument("--request-id", dest="request_id", default=None)
    sje.add_argument("--actor", default=None, help="who served the request")
    sje.add_argument("--no-text", dest="no_text", action="store_true", help="omit record text (ids and provenance only)")
    sje.add_argument("--allow-ambiguous", dest="allow_ambiguous", action="store_true",
                     help="include records of subjects that merely canonicalize the same way")
    sje.add_argument("--portability", action="store_true",
                     help="label the export as the Art. 20 response, with the versioned format and portable flags")
    sjo = sjsub.add_parser("object", help="record an Art. 21 objection: the subject's records are withheld from recall")
    sjo.add_argument("subject")
    sjo.add_argument("--actor", required=True)
    sjo.add_argument("--ground", required=True, choices=["own_situation", "direct_marketing"])
    sjo.add_argument("--scope", default="all", choices=["all", "profiling"])
    sjo.add_argument("--request-id", dest="request_id", default=None)
    sjo.add_argument("--allow-ambiguous", dest="allow_ambiguous", action="store_true")
    sjv = sjsub.add_parser("resolve-objection", help="close the standing objection: upheld, or overridden with compelling grounds")
    sjv.add_argument("subject")
    sjv.add_argument("--actor", required=True)
    sjv.add_argument("--outcome", required=True, choices=["upheld", "overridden"])
    sjv.add_argument("--grounds", default=None, help="Art. 21(1): the compelling legitimate grounds, for overridden")
    sjv.add_argument("--request-id", dest="request_id", default=None)
    sjsub.add_parser("objections", help="every objection this store has recorded")
    sjr = sjsub.add_parser("rectify", help="correct the value under --key and record who asked and why")
    sjr.add_argument("--key", required=True)
    sjr.add_argument("--text", required=True, help="the corrected value")
    sjr.add_argument("--actor", required=True)
    sjr.add_argument("--reason", required=True)
    sjr.add_argument("--subject", default=None, help="the subject this record belongs to (source doc)")
    sjr.add_argument("--request-id", dest="request_id", default=None)

    td = sub.add_parser("technical-documentation", help="the Annex IV technical-documentation skeleton (Art. 11) "
                        "with the evidence sections filled from this store and its action ledger, and the "
                        "Art. 13 instructions-for-use section on how to read and verify the logs")
    td.add_argument("--out", default=None, help="write Markdown here (default: print JSON)")
    td.add_argument("--json", dest="as_json", default=None, help="also write the JSON skeleton here")
    td.add_argument("--operator", default=None,
                    help="a JSON file with the provider's own fields (system_name, intended_purpose, provider, ...)")
    td.add_argument("--expected-pubkey", dest="expected_pubkey", default=None)

    pt = sub.add_parser("partitions", help="memory partitions per agent or per process, with a size cap and an "
                        "expiry, closed when the process ends (CNIL note on agentic AI, 2026-07)")
    ptsub = pt.add_subparsers(dest="partitions_cmd", required=True)
    pto = ptsub.add_parser("open", help="open a partition")
    pto.add_argument("name")
    pto.add_argument("--kind", default="process", choices=["context", "process", "agent"])
    pto.add_argument("--max-age-days", dest="max_age_days", type=float, default=None)
    pto.add_argument("--max-records", dest="max_records", type=int, default=None)
    pto.add_argument("--agent", default=None)
    pto.add_argument("--on-cap", dest="on_cap", default="evict_oldest", choices=["evict_oldest", "refuse"])
    pts = ptsub.add_parser("sweep", help="apply every open partition's expiry and cap, tombstoned")
    pts.add_argument("--actor", default=None)
    ptc = ptsub.add_parser("close", help="close a partition when its process ends")
    ptc.add_argument("name")
    ptc.add_argument("--actor", required=True)
    ptc.add_argument("--disposition", default=None, choices=["erased", "retained", "archived"])
    ptr = ptsub.add_parser("report", help="per partition: rules, live count, oldest age, sweep due, closed state")
    ptr.add_argument("--json", dest="as_json", action="store_true")

    rg = sub.add_parser("registration-export", help="the Annex VIII fields for registration in the EU database "
                        "(Art. 49): --section A (provider), B (Art. 6(3) provider) or C (deployer); evidence "
                        "fills the traceability reference, the information-used description, the instructions "
                        "for use and, for C, the FRIA and DPIA summaries")
    rg.add_argument("--section", default="A", choices=["A", "B", "C", "a", "b", "c"])
    rg.add_argument("--out", default=None, help="write JSON here (default: print)")
    rg.add_argument("--operator", default=None, help="a JSON file with the provider's or deployer's fields")
    rg.add_argument("--expected-pubkey", dest="expected_pubkey", default=None)

    dr = sub.add_parser("deployer-report", help="the Art. 26 deployer duties with the evidence this store and its "
                        "action ledger supply, plus the GDPR Art. 35(7) DPIA and Art. 27(1) FRIA appendices; every "
                        "field only the deployer can write is marked OPERATOR INPUT REQUIRED")
    dr.add_argument("--out", default=None, help="write Markdown here (default: print JSON)")
    dr.add_argument("--json", dest="as_json", default=None, help="also write the JSON report here")
    dr.add_argument("--operator", default=None,
                    help="a JSON file with the deployer's own fields (deployer, system_name, oversight_persons, ...)")
    dr.add_argument("--expected-pubkey", dest="expected_pubkey", default=None)

    mc = sub.add_parser("mcp", help="start the MCP server (needs the [mcp] extra)")
    mc.add_argument("mcp_args", nargs=argparse.REMAINDER,
                    help="arguments passed through to the MCP server")

    ins = sub.add_parser("install", help="register the MCP server in an editor's own config file")
    ins.add_argument("--ide", default=None,
                     help="host to configure: " + ", ".join(sorted(_install.HOSTS)))
    ins.add_argument("--all", dest="all_hosts", action="store_true",
                     help="every agent found on this machine, all on ONE shared memory store")
    ins.add_argument("--rules", choices=["ask", "yes", "no"], default="ask",
                     help="with --all: add a one-line recall rule where a host ignores MCP instructions")
    ins.add_argument("--hermes-provider", choices=["yes", "no"], default="no",
                     help="with --all: switch Hermes' memory.provider from another provider to inspeximus "
                          "(default no: another provider is kept; the installer never asks)")
    ins.add_argument("--saver-hook", dest="saver_hook", choices=["on", "off"], default=None,
                     help="switch the context saver's Bash capture in the Claude Code hook on or off (user config "
                          "saver.hook); alone, it changes nothing else")
    ins.add_argument("--scope", choices=["user", "project"], default=None,
                     help="user-level (default) or project-level config, where the host supports it")
    ins.add_argument("--project", default=None, help="project directory for project scope (default: cwd)")
    ins.add_argument("--store", default=None, help="value for INSPEXIMUS_PATH in the written config")
    ins.add_argument("--name", default=_install.SERVER_NAME, help="server name to write")
    ins.add_argument("--dry-run", action="store_true", help="print the exact diff, write nothing")
    ins.add_argument("--only", default=None,
                     help="with --all or --check: only these agents, comma-separated "
                          "(hermes, claude, gemini, codex, antigravity, cursor, devin, windsurf, cline)")
    ins.add_argument("--check", action="store_true",
                     help="read-only: report whether each agent's inspeximus entry still matches this "
                          "version and the shared store; exit 1 when one does not")
    ins.add_argument("--shared-store", action="store_true",
                     help="with --all --only: also record the shared store (~/.inspeximus/shared.json), which "
                          "moves every project's Claude Code hooks onto it; --all alone always records it")
    ins.add_argument("--allow-older", action="store_true",
                     help="with --all: run even though this installer is older than a version an agent is "
                          "already pinned to")

    a = ap.parse_args(argv)
    seen["cmd"] = tuple(v for v in (a.cmd,) + tuple(getattr(a, k, None) for k in sorted(vars(a)) if k.endswith("_cmd")) if isinstance(v, str))
    if a.cmd == "link":                       # before any store is opened: it is how a refused store becomes allowed
        from inspeximus._storelink import add_configured_link
        target = os.path.realpath(os.path.abspath(a.target))
        if not os.path.exists(target):
            print(f"inspeximus: {target} does not exist, so nothing was recorded", file=sys.stderr)
            return 2
        if not a.yes:
            # ONLY A PERSON ALLOWS A STORE (3.16.5, AUDIT-A F-34): with no terminal this refuses, so an agent has to add a flag
            # that the person sees in the tool prompt. The MCP server has no tool for it.
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                print("inspeximus: `link` asks you to confirm, and there is no terminal. Run it yourself in a terminal, or add "
                      "--yes if you mean it.", file=sys.stderr)
                return 2
            from inspeximus._storelink import clean
            if input("Record %s as a store you trust? [y/N] " % clean(target)).strip().lower() not in ("y", "yes"):
                print("nothing recorded")
                return 1
        cfg = add_configured_link(target)
        print(json.dumps({"linked": target, "config": cfg}) if a.json else f"linked {target}" + chr(10) + f"recorded in {cfg}")
        return 0

    # `install` edits an editor's config; it must never touch a memory store. Opening one here would
    # create inspeximus_memory.json in the working directory as a side effect of asking for help.
    if a.cmd == "mcp":
        from . import mcp_server
        return mcp_server.main(a.mcp_args)

    if a.cmd == "install" and a.saver_hook:
        from . import context_saver as _cs
        from .errors import UsageError as _UE
        try:
            _cs.set_saver_hook(a.saver_hook == "on")
        except _UE as exc:
            print("ERROR: %s" % exc)
            return 2
        if not (a.check or a.all_hosts or a.ide):
            return 0
    if a.cmd == "install" and a.check:
        from . import install_all as _all
        return _all.check(store=a.store, only=a.only or (a.ide if a.ide else None))
    if a.cmd == "install" and a.all_hosts:
        from . import install_all as _all
        return _all.run(store=a.store, dry_run=a.dry_run, rules=a.rules,
                        hermes_provider_change=a.hermes_provider, project=a.project, only=a.only,
                        shared_store=a.shared_store, allow_older=a.allow_older)
    if a.cmd == "install" and a.only:
        ap.error("--only goes with --all or --check")
    if a.cmd == "install" and not a.ide:
        ap.error("install needs --ide <host>, --all, or --check")
    if a.cmd == "install":
        p = _install.plan(a.ide, scope=a.scope, project=a.project, store_path=a.store, name=a.name)
        print(_install.render(p, dry_run=a.dry_run))
        if p.get("error"):
            return 2
        if a.dry_run:
            return 0
        ok, msg = _install.apply(p)
        print(f"  {msg}")
        return 0 if ok else 1

    if a.cmd == "actions" and a.actions_cmd == "verify" and a.file:
        from inspeximus.actions import verify_file
        ok, problems = verify_file(a.file, expected_pubkey=a.expected_pubkey)
        for pr in problems:
            print("  FAIL " + pr)
        print(("OK " if ok else "FAIL ") + f"action ledger {a.file}")
        return 0 if ok else 1

    # demo works in its own temporary directory — never open the user's store.
    if a.cmd == "demo":
        from inspeximus.demo import cannot_run, render, run_demo
        # Exit 2, not 1: nothing was checked, so no claim failed. Running unsigned instead would print
        # PASS for a certificate anyone can write without a key.
        why = cannot_run()
        if why:
            if a.json:
                print(json.dumps({"ok": False, "error": why}, indent=2))
            else:
                print(why, file=sys.stderr)
            return 2
        result = run_demo(keep=a.keep)
        if a.json:
            print(json.dumps(result, indent=2, default=str))
        else:
            print(render(result))
        return 0 if result["ok"] else 1

    # audit-verify needs only the bundle file — never open a store (that would create one as a side effect).
    if a.cmd == "audit-verify":
        from inspeximus.audit_bundle import verify_bundle
        bundle = _load_arg_json(a.bundle)
        wl = [w.strip() for w in a.witnesses.split(",")] if a.witnesses else None
        items = None
        receipts = None   # bound here too: without --store the verify call would NameError
        if a.store:
            # Opening a store CREATES it when the path does not exist, and an auditor who mistyped would
            # then be handed a clean verdict over the empty store they had just made -- the same shape as
            # the erasure certificate that reported valid while its absence proof pointed at a typo.
            from inspeximus.audit_bundle import load_store_items, load_store_receipts
            items = load_store_items(a.store)     # ONE implementation; see its docstring
            # The LIVE chain, which is what separates ordinary growth from an injected record
            # without trusting `ts` -- a field the writer controls.
            receipts = load_store_receipts(a.store)
            if items is None:
                print(f"  FAIL --store {a.store} does not exist; refusing to create a store while "
                      f"verifying, because an empty one verifies clean")
                return 1
        res = verify_bundle(bundle, witnesses=wl, threshold=a.threshold,
                            store_items=items, store_receipts=receipts,
                            expected_pubkey=a.expected_pubkey,
                            require_signed=a.require_signed)
        if a.json:
            _out(res, True)
        else:
            for c in res["checks"]:
                print(f"  OK   {c}")
            for pr in res["problems"]:
                print(f"  FAIL {pr}")
            for lim in res.get("limits") or []:
                print(f"  NOTE {lim}")
            s = res["summary"]
            print(f"\nVERDICT: {'PASS' if res['ok'] else 'FAIL'}  "
                  f"({s.get('writes')} writes, {s.get('erasures')} erasures"
                  f", content {'checked' if s.get('content_checked') else 'NOT checked'}"
                  f"{', operator-adversarial' if s.get('operator_adversarial') else ''})")
        return 0 if res["ok"] else 1

    # erasure-verify is the AUDITOR's command and must never open a store: Inspeximus() creates the path it
    # is given, so a mistyped --store would mint an empty store and every erased id would verify ABSENT from
    # it -- a clean bill of health produced by the typo itself. This is the defect load_store_items() was
    # written for in audit-verify, and the erasure certificate is where it was first measured.
    if a.cmd == "erasure-verify":
        from inspeximus.core import verify_erasure_certificate
        cert = _load_arg_json(a.certificate)
        pub = a.expected_pubkey
        if a.expected_pubkey_file:
            if pub:
                print("erasure-verify: pass --expected-pubkey OR --expected-pubkey-file, not both",
                      file=sys.stderr)
                return 2
            pub = _read_arg(a.expected_pubkey_file).strip()
        items = None
        receipts = None
        if a.store:
            from inspeximus.audit_bundle import load_store_items, load_store_receipts
            items = load_store_items(a.store)          # ONE implementation; see its docstring
            if items is None:
                print(f"  FAIL --store {a.store} does not exist; refusing to create a store while "
                      f"verifying, because every erased id is absent from an empty one")
                return 1
            # The handed store's own receipt chain, so "absent" is said of the store the certificate
            # names (anchor.writes_tip) and not of whichever file was passed. A store with no chain
            # cannot be bound, and the verdict says so as a NOTE rather than counting it passed.
            receipts = load_store_receipts(a.store) or None
        anchor = None
        if a.expected_anchor:
            anchor = _load_arg_json(a.expected_anchor, encoding="utf-8-sig")
        res = verify_erasure_certificate(cert, store_items=items, expected_pubkey=pub,
                                         expected_anchor=anchor, store_receipts=receipts,
                                         require_signed=a.require_signed)
        if a.store and receipts is None:
            res.setdefault("limits", []).append(
                "NOT BOUND: the store at --store has no receipt chain, so the certificate could not be "
                "tied to it; the absence check ran against the file named, whatever its origin")
        if a.json:
            _out(res, True)
        else:
            for name, val in res["checks"].items():
                print(f"  {'OK  ' if val is True else 'FAIL' if val is False else 'n/a '} {name}")
            for pr in res["problems"]:
                print(f"  FAIL {pr}")
            for lim in res.get("limits") or []:
                print(f"  NOTE {lim}")
            print(f"\nVERDICT: {'PASS' if res['valid'] else 'FAIL'}  "
                  f"({res['count']} erasure(s) attested, absence "
                  f"{'checked' if res['checks'].get('store_absent') is not None else 'NOT checked'})")
        return 0 if res["valid"] else 1

    # The witness commands operate on FILES (anchors, keys, signatures) and must never open a store —
    # opening one CREATES it, and an auditor who mistyped a path would be handed a verdict about a store
    # the verification itself had just made. Same rule as `audit-verify` and `erasure-verify` above.
    if a.cmd == "ots":
        return _ots_cmd(a)

    if a.cmd == "witness":
        return _witness_cmd(a)

    # audit-build/compliance/retention must have the receipt+tombstone chains, so force receipts on.
    # `provenance` REPORTS on the receipt chain, so it must load it — otherwise a receipted store would be
    # described as "receipts off at write time", which is not merely unhelpful but wrong.
    # Captured BEFORE the store is opened: Inspeximus() CREATES the parent directory, so any
    # "does this store exist?" question asked afterwards always answers yes. (A first version of the
    # check-code gate below tested the directory after this line and could therefore never fire.)
    _store_existed = os.path.exists(str(_resolve_store_path(a.path)))
    try:
        _rk = _receipt_key(a.receipt_key_file)
    except OSError as e:
        # A key file that cannot be read must NOT fall through to unsigned. The operator asked for signed
        # tombstones; producing unsigned ones and reporting success is how an erasure ends up with evidence
        # nobody can attribute, discovered only when the auditor pins a key months later.
        print(f"cannot read the receipt key: {e}", file=sys.stderr)
        return 2
    # residue and residue-verify are AUDITOR commands about a store we do NOT own, so neither may open
    # ours. This is the defect the erasure-verify comment records, and residue had it: the dispatch sat
    # after `m = _store(...)`, so scanning a client directory minted an empty store of our own at the
    # default path. Nothing in the output said so.
    if a.cmd == "residue":
        from .erasure_residue import residue_certificate, scan_residue
        values = list(a.value)
        if a.value_file:
            values += [ln.strip() for ln in _read_arg(a.value_file).split("\n") if ln.strip()]
        key = None
        if a.sign_key_file:
            try:
                key = _read_arg(a.sign_key_file).strip()
            except (OSError, UsageError) as e:
                # Falling through to unsigned would produce a document that LOOKS like the signed one and
                # names nobody. Same reasoning as the receipt key a few lines on.
                print(f"cannot read the signing key: {e}", file=sys.stderr)
                return 2
        if key and not a.cert_out:
            print("residue: --sign-key-file signs a certificate, so it needs --cert-out", file=sys.stderr)
            return 2
        if a.cert_out:
            cert = residue_certificate(a.root, values, key, root_label=a.label,
                                       max_file_mb=a.max_file_mb)
            with open(a.cert_out, "w", encoding="utf-8") as fh:
                json.dump(cert, fh, ensure_ascii=False, indent=2)
            rep = cert
        else:
            rep = scan_residue(a.root, values, max_file_mb=a.max_file_mb)
        if not _out(rep, a.json):
            print(f"checked {rep['checked_files']} file(s) under {a.root}")
            for f in rep["findings"]:
                where = (f" [{f.get('table')}.{f.get('column')} x{f.get('rows')}]"
                         if f["kind"] == "LIVE" else "")
                print(f"  {f['kind']:12s} {f['path']}{where}   value #{f['value_index'] + 1}   fp={f['fingerprint']}")
            for problem in rep["problems"]:
                print(f"  ! {problem}")
            if a.cert_out:
                print(f"wrote residue certificate -> {a.cert_out}  "
                      f"({len(rep['manifest'])} file(s) committed by SHA-256"
                      f"{', signed' if rep.get('signature') else ', UNSIGNED'})")
                print(f"  verify with: inspeximus residue-verify {a.cert_out} --root {a.root}")
            print("RESULT:", "clean - no residue found" if rep["ok"] else "residue found (listed earlier)")
        # a non-zero exit so this is usable as a gate in CI or a DSAR runbook
        raise SystemExit(0 if rep["ok"] else 1)

    if a.cmd == "residue-verify":
        from .erasure_residue import verify_residue_certificate
        cert = _load_arg_json(a.certificate)
        res = verify_residue_certificate(cert, root=a.root, expected_pubkey=a.expected_pubkey)
        if not _out(res, a.json):
            print(f"certificate for {cert.get('root_label')!r} issued {cert.get('issued_iso')}")
            for name, val in res["checks"].items():
                mark = {True: "ok  ", False: "FAIL", None: "??  "}.get(val, "??  ")
                print(f"  {mark} {name}")
            b = res.get("bytes")
            if b:
                print(f"  bytes: {len(b['unchanged'])} unchanged, {len(b['changed'])} changed, "
                      f"{len(b['missing'])} missing, {len(b['added'])} never read")
            for problem in res["problems"]:
                print(f"  ! {problem}")
            # Two verdicts, deliberately separate. The document can be sound about a store that is not.
            print("DOCUMENT:", "valid" if res["valid"] else "INVALID")
            print("STORE AT SCAN TIME:", "clean" if cert.get("ok") else "residue found")
        return 0 if res["valid"] else 1

    if a.cmd == "timestamp":
        return _timestamp_cmd(a)

    if a.cmd == "hookd":                       # opens no store: the daemons are found by their files in the key home
        from . import hookd
        from ._keyhome import key_home
        res = hookd.request_stop(key_home(a.path))
        _out(res, a.json) or print(
            "stopped %d prompt daemon(s) of %s" % (res["stopped"], res["key_home"])
            + ("; %d still running" % res["still_running"] if res["still_running"] else ""))
        return 1 if res["still_running"] else 0

    # `anchor` joins the forced-receipts list: the signed head commitment IS the receipt+tombstone chain's
    # commitment, so opening the store with receipts off would emit a head over an empty chain.
    # A REFUSED STORE PATH IS AN ERROR, NOT A TRACEBACK (3.15.3, AUDIT-A A-11): the message names the path,
    # the missing directory and the fix, and the exit code is non-zero.
    from inspeximus._surface import StoreLocationError
    try:
        m = _store(a.path, receipts=a.receipts or a.cmd in ("audit-build", "compliance", "retention",
                                                            "provenance", "erasure-certificate", "anchor", "actions", "subject", "coverage",
                                                            "technical-documentation", "deployer-report",
                                                            "registration-export", "partitions", "receipts", "retire"),
                   receipt_key=_rk)
    except StoreLocationError as e:
        print(f"inspeximus: {e}", file=sys.stderr)
        if a.cmd == "check-code":                   # a gate says in its own words that it gave no verdict
            print("check-code: no deprecation could be read and nothing was checked. Refusing to report clean.",
                  file=sys.stderr)
        return 2

    if a.cmd == "retire":
        res = m.retire(a.key, a.reason, source={"doc": a.source} if a.source else None)
        if a.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"retired {res['retired']} value(s) of {res['key']!r}: {res['reason']}")
        return 0

    if a.cmd == "recommit":
        # NOT in the forced-receipts list above: a store with no chain has nothing UNSCOPED, and starting
        # a chain here would be a backfill by another name (`receipts enable --backfill` is that command).
        # The rule itself is the MCP tool's, from one place: named ids or --all, and nothing written
        # when this handle cannot sign the way the chain is signed.
        from ._surface import recommit_named
        res = recommit_named(m, ids=a.ids, all_records=a.all)
        if a.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"recommitted {len(res['recommitted'])} record(s), skipped {len(res['skipped'])} "
                  f"already bound")
            for rid in res["recommitted"][:10]:
                print("  +", rid)
            if len(res["recommitted"]) > 10:
                print(f"  ... +{len(res['recommitted']) - 10} more (--json lists every id)")
            for pr in res["problems"]:
                print("  !", pr)
        return 1 if res["problems"] else 0

    if a.cmd == "receipts" and a.receipts_cmd in ("compact", "to-legacy", "to-tail"):
        from . import receipts_tail as _rtail
        try:
            res = {"compact": _rtail.compact, "to-legacy": _rtail.to_legacy, "to-tail": _rtail.to_tail}[a.receipts_cmd](a.path)   # an operator command: its own unbound handle
        except ValueError as exc:
            print(f"receipts {a.receipts_cmd}: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(res, ensure_ascii=False) if a.json else
              f"receipts {a.receipts_cmd}: " + ", ".join(f"{k}={v}" for k, v in res.items()))
        return 0

    if a.cmd == "receipts":
        # The store above was opened with receipts on (forced list), so an existing chain is adopted
        # and a missing one starts here. What this prints is what `verify_writes()` will say next.
        res = m.enable_receipts(receipt_key=_rk, backfill_genesis=a.backfill, reason=a.reason)
        if a.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"receipts: {res['status']}  covered now: {res['anchored_records']}  "
                  f"already covered: {res['already_covered']}  signed: {res['signed']}")
            if res["genesis_root"]:
                print(f"genesis root: {res['genesis_root']}")
                print(f"chain tip:    {res['chain_tip']}")
            elif not a.backfill and res["already_covered"] < len(m.items):
                print(f"{len(m.items) - res['already_covered']} record(s) still uncovered: "
                      f"re-run with --backfill to cover them")
        ok, problems = m.verify_writes()
        print("verify_writes:", "PASS" if ok else "FAIL")
        for pr in problems[:5]:
            print("  -", pr)
        return 0 if ok else 1

    if a.cmd == "anchor":
        anc = m.anchor()
        if a.out:
            with open(a.out, "w", encoding="utf-8") as f:
                json.dump(anc, f, ensure_ascii=False, indent=2)
        if a.json:
            _out(anc, True)
        else:
            print(f"anchor{' -> ' + a.out if a.out else ''}")
            print(f"  n_writes={anc['n_writes']} n_tombstones={anc['n_tombstones']} "
                  f"sth={anc['sth_hash'][:16]}...")
            if anc["n_writes"] == 0 and anc["n_tombstones"] == 0:
                # An anchor over an empty chain is a valid signed head of NOTHING. It co-signs and verifies
                # perfectly, so without this line the user gets every green tick in the quickstart while
                # committing to no history at all.
                print("  note: 0 writes and 0 erasures - this store has no receipt chain, so this head "
                      "commits to nothing. Write with `inspeximus --receipts remember ...` first.")
        return 0

    if a.cmd == "retention":
        from inspeximus.compliance import retention_sweep
        res = retention_sweep(m, a.max_age_days, pii_only=not a.all, apply=a.apply)
        if a.apply and res["applied"]:
            m._save(force=True)
        if a.json:
            _out(res, True)
        else:
            scope = "record(s)" if a.all else "PII record(s)"
            if a.apply:
                print(f"retention: erased {res['erased']} {scope} older than {a.max_age_days} days "
                      f"(request_id={res['request_id']})")
            else:
                print(f"retention (DRY-RUN): {res['eligible']} {scope} older than {a.max_age_days} days would be "
                      f"erased. Re-run with --apply to enforce.")
        return 0

    if a.cmd == "compliance" and a.check:
        from inspeximus.compliance import compliance_check
        prior = None
        if a.prior_anchor:
            prior = _load_arg_json(a.prior_anchor)
        res = compliance_check(m, require_receipts=not a.allow_no_receipts,
                               max_pii_age_days=a.max_pii_age_days, prior_anchor=prior,
                               expected_pubkey=a.expected_pubkey)
        if a.json:
            _out(res, True)
        else:
            for v in res["violations"]:
                print(f"  VIOLATION [{v['article']}] {v['code']}: {v['detail']}")
            print(f"compliance --check: {'PASS' if res['ok'] else str(len(res['violations'])) + ' violation(s)'} "
                  f"(checked: {', '.join(res['checked'])})", file=sys.stderr)
        return 0 if res["ok"] else 1

    if a.cmd == "compliance":
        from inspeximus.compliance import compliance_report, render_html
        rep = compliance_report(m, expected_pubkey=a.expected_pubkey)
        if a.json:
            _out(rep, True)
        elif a.out:
            with open(a.out, "w", encoding="utf-8") as f:
                f.write(render_html(rep))
            print(f"wrote compliance report -> {a.out}  "
                  f"({rep['summary']['controls_with_evidence']}/{len(rep['controls'])} controls with live evidence)")
        else:
            from inspeximus.compliance import _STATUS_LABEL
            for c in rep["controls"]:
                print(f"  [{_STATUS_LABEL.get(c['status'], c['status'])}] {c['article']} {c['title']}")
            print(f"\nscope: {rep['scope']}")
        return 0

    if a.cmd == "audit-build":
        from inspeximus.audit_bundle import build_bundle
        bundle = build_bundle(m, expected_pubkey=a.expected_pubkey)
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(bundle, f, ensure_ascii=False, indent=2)
        n = bundle["anchor"]["n_writes"]
        _out({"out": a.out, "writes": n, "erasures": bundle["anchor"]["n_tombstones"]}, a.json) or print(
            f"wrote audit bundle -> {a.out}  ({n} writes, {bundle['anchor']['n_tombstones']} erasures)"
            + ("\nnote: 0 writes — this store was not written with receipts enabled; write with "
               "`inspeximus --receipts remember ...` to build an auditable chain." if n == 0 else ""))
        return 0

    if a.cmd == "guards":
        if a.release:
            if not a.actor:
                raise SystemExit("--release needs --actor")
            r = m.release_quarantine(a.release, a.actor, reason=a.reason)
            print(f"released {r['id']} from quarantine ({', '.join(r['shapes'])}) by {a.actor}")
            return 0
        rep = m.read_guard_report()
        print(f"read guards {'on' if rep['enabled'] else 'OFF'}: {rep['quarantined_active']} quarantined, "
              f"{len(rep['stuffed'])} stuffed")
        for q in rep["quarantined"]:
            print(f"  quarantined {q['id']}  {', '.join(q['shapes'])}{'  (released)' if q['released'] else ''}")
        for st in rep["stuffed"]:
            print(f"  stuffed     {st['id']}  '{st['word']}' x{st['count']} ({st['share']:.0%})")
        return 0
    elif a.cmd == "remember":
        tags = [t.strip() for t in a.tags.split(",")] if a.tags else None
        mid = m.remember(a.text, key=a.key, object=a.object, tags=tags, mtype=a.mtype,
                         source={"doc": a.source} if a.source else None,
                         derived_from=a.derived_from or None)
        m._save(force=True)
        # The verdict, not only the id (3.5.1): a keyed write retired on arrival printed "remembered
        # <id>" and exited 0, which is what a landed write prints. Same signal as the library's
        # `last_write` and the MCP result; here it is also the exit code, because a script that
        # rewrites a key must not read a blocked write as done.
        _lw = getattr(m, "last_write", None) or {}
        _out({"id": mid, "key": a.key, "status": _lw.get("status", "active"),
              "blocked": bool(_lw.get("blocked")), "policy": _lw.get("policy"),
              "current_id": _lw.get("current_id"), "lineage_dropped": int(_lw.get("lineage_dropped") or 0),
              "persisted": bool(_lw.get("persisted", True)),
              **({"persist_error": _lw["persist_error"]} if _lw.get("persist_error") else {})},
             a.json) or print(f"remembered {mid}" + (f" [key={a.key}]" if a.key else ""))
        if _lw.get("blocked"):
            print(f"NOT LANDED: {_lw.get('policy')}: {_lw.get('note')} The current value is "
                  f"{_lw.get('current_id')}.", file=sys.stderr)
            _flush_or_fail(m)
            return 3
        if _lw.get("persisted") is False:
            print(f"NOT PERSISTED: {_lw.get('persist_error')} The record was not written; run the "
                  f"command again once the other client is done.", file=sys.stderr)
            return 4
        if _lw.get("lineage_dropped"):
            print(f"warning: the value this write followed had {_lw['lineage_dropped']} derived_from "
                  f"anchor(s) and this write carries none; lineage is declared, never inherited.",
                  file=sys.stderr)
        # A --derived-from id that does not resolve is the quietest way to lose a DSAR. The library keeps the
        # evidence (`derived_from_unresolved` + `orphan`), but THIS surface printed "remembered <id>" and
        # exited 0, so the operator has been told the write succeeded and nothing has been told about the
        # lineage. It has not: the record inherits no taint, forget_subject cannot reach it, and it survives
        # a DSAR that erased everything else about that person -- which is the exact opposite of what
        # --derived-from's own help text promises. Measured 2026-08-01 by mistyping one id in this file's
        # own quickstart. Warn, do not fail: the write itself is legitimate, and a parent erased by an
        # EARLIER DSAR is an honest reason for an id not to resolve.
        _rec = next((r for r in m.items if r["id"] == mid), None)
        _unres = (_rec or {}).get("derived_from_unresolved") or []
        if _unres:
            print(f"warning: {len(_unres)} --derived-from id(s) do not exist in this store and were NOT "
                  f"linked: {', '.join(_unres)}. This record inherits no lineage from them, so "
                  f"`forget-subject` will NOT reach it and it will survive their erasure. "
                  f"Check the id, or re-write the record once the parent exists.", file=sys.stderr)
        return _flush_or_fail(m)

    elif a.cmd == "recall":
        # --as-agent narrows the handle BEFORE the read, so there is no path where the scope is computed
        # and then not applied. An unknown/typo'd agent name is not an error: it owns nothing and has been
        # granted nothing, so it correctly reads an empty store. Fail-closed means a typo loses access,
        # never gains it.
        reader = m.as_agent(a.as_agent) if getattr(a, "as_agent", None) else m
        hits = reader.recall(a.query, k=a.k) or []
        if a.json:
            _out(hits, True)
        elif not hits:
            print("(nothing in memory for that query)")
        else:
            from ._sources import note
            for h in hits:
                print(f"- {h.get('text','')}{note(h.get('source_status'))}")

    elif a.cmd == "recall-iterative":
        # The two-phase loop, shaped for a shell. The library's recall_iterative() takes a CALLABLE, which a
        # terminal cannot supply -- so the phases are split exactly as they are over MCP, and which of them
        # runs is decided by the flags rather than by a mode switch:
        #   no --followup                -> phase 1 only: round-1 hits + the instruction to hand your model.
        #   --followup, no --prior-id    -> both phases here, one call. Equivalent to recall_iterative() with
        #                                   a callable returning those queries. Costs 1 + f retrievals.
        #   --followup with --prior-id   -> phase 2 only, stateless, the same shape the MCP client uses.
        # ASCII-only output: this prints to a Windows console that is not UTF-8 (cp1250 here), where a
        # non-ASCII character can raise UnicodeEncodeError and take down the command that produced it.
        start = None
        prior = list(a.prior_ids)
        if not prior:
            start = m.recall_iterative_start(a.query, k=a.k, max_followups=a.max_followups)
            prior = list(start["prior_ids"])
        if not a.followup:
            if start is None:                     # --prior-id with no --followup asks for nothing at all
                print("recall-iterative: --prior-id given with no --followup, so there is nothing to "
                      "retrieve. Pass --followup, or drop --prior-id to get round 1.", file=sys.stderr)
                return 2
            if a.json:
                _out({"mode": "phase1", "round_1": start, "followup": None}, True)
            else:
                if not start["hits"]:
                    print("(nothing in memory for that query)")
                for h in start["hits"]:
                    print(f"- {h.get('text','')}")
                print(f"\nask your model: {start['ask']}")
                print(f"then: inspeximus recall-iterative {a.query!r} --followup '<query>'"
                      + "".join(f" --prior-id {i}" for i in prior))
            return _flush_or_fail(m, required=False)
        res = m.recall_iterative_followup(a.query, followups=a.followup, prior_ids=prior,
                                          k=a.k, max_followups=a.max_followups)
        if a.json:
            # ONE envelope for all three modes. It used to be a flat dict for phase 1 and a two-key wrapper
            # otherwise, so a script consuming --json had to branch on which shape arrived and could not
            # tell "phase 2 only" (round_1 null) from a malformed payload.
            _out({"mode": "phase2" if start is None else "both", "round_1": start, "followup": res}, True)
        else:
            for h in (start or {}).get("hits", []):
                print(f"- {h.get('text','')}")
            if res["followups_dropped"]:
                # the EFFECTIVE cap, not the requested one: core clamps to Inspeximus.MAX_FOLLOWUPS, so
                # echoing the request would report a ceiling that was not the one applied.
                print(f"  ({res['followups_dropped']} follow-up(s) dropped: the effective cap is "
                      f"{res['bounds']['max_recall_calls']})", file=sys.stderr)
            if not res["new_hits"]:
                print("(the follow-up queries added nothing new)")
            for h in res["new_hits"]:
                print(f"+ {h.get('text','')}")
            print(f"\n{res['bridged']} new record(s) from {res['recall_calls']} follow-up retrieval(s)",
                  file=sys.stderr)

    elif a.cmd in ("grant", "revoke"):
        sel = {"scope": a.scope, "tag": a.tag, "key": a.key,
               "ids": [x.strip() for x in a.ids.split(",") if x.strip()] if a.ids else None}
        try:
            res = (m.grant if a.cmd == "grant" else m.revoke)(a.agent, by=a.by, note=a.note, **sel)
        except (ValueError, PermissionError) as e:
            # Exit 2, not 0 with an explanation. A refused access-control change that reports success is
            # the failure this whole feature exists to avoid: `inspeximus grant bob && echo shared` must
            # not print `shared` when nothing was granted.
            print(f"{a.cmd} refused: {e}", file=sys.stderr)
            return 2
        rc = _flush_or_fail(m)
        if rc:
            return rc
        if not _out(res, a.json):
            what = f"{res['kind']}={res['value']!r}"
            who = "the operator" if res["by"] == "*" else f"agent {res['by']!r}"
            if a.cmd == "grant":
                print(f"granted: agent {res['agent']!r} may now read {what} (by {who})")
            else:
                had = "" if res.get("was_granted") else " (nothing was in force; recorded anyway)"
                print(f"revoked: agent {res['agent']!r} can no longer read {what} (by {who}){had}")

    elif a.cmd == "grants":
        rows = m.grant_log(a.agent) if a.log else m.grants(a.agent)
        if not _out(rows, a.json):
            if not rows:
                print("(no grants in this store)" if not a.log else "(no access-control acts in this store)")
            for r in rows:
                who = "operator" if r["by"] == "*" else r["by"]
                state = f" [{r['state']}/{r['status']}]" if a.log else ""
                print(f"- {who} -> {r['agent']}: {r['kind']}={r['value']!r}{state}")

    elif a.cmd == "revert":
        res = m.revert(a.key, project=a.project or None)
        m._save(force=True)
        # A REFUSED revert used to print "reverted region: now -> {'ok': False, ...}" and exit 0, so
        # `inspeximus revert region && echo rolled-back` printed rolled-back after nothing had rolled back.
        # Every other refusal path in this CLI exits 1 or 2; this one is the operation we put on the front
        # page, and no test invoked it. --json exited 0 as well, so a script parsing the payload had to
        # know to look past the exit code.
        if not res.get("ok"):
            reason = res.get("reason") or "refused"
            if a.json:
                _out(res, True)
            else:
                print(f"revert refused for {a.key}: {reason}", file=sys.stderr)
            return 1
        _out(res, a.json) or print(f"reverted {a.key}: now -> {res.get('restored') or res.get('active') or res}")

    elif a.cmd == "import-mem0":
        from inspeximus.migrate import import_mem0, load_export
        items = load_export(a.export)
        if a.dry_run:
            users = {it.get("user_id") for it in items if it.get("user_id")}
            no_subject = sum(1 for it in items if it.get("memory") and not it.get("user_id"))
            print(f"would import {sum(1 for it in items if it.get('memory'))} memory item(s) from "
                  f"{len(users)} user(s); {no_subject} carry no user_id and would have no subject")
            return 0
        res = import_mem0(m, items, include_expired=a.include_expired)
        m._save(force=True)
        if a.json:
            _out(res, True)
        else:
            print(f"imported {len(res['written'])} record(s), skipped {len(res['skipped'])}"
                  + (f" ({', '.join(sorted({s['why'] for s in res['skipped']}))})" if res["skipped"] else ""))
            if res["without_subject"]:
                print(f"  NOTE {res['without_subject']} record(s) carry no user_id, so no subject erasure "
                      f"reaches them; re-remember them with --source when you know whose they are")
        return 0

    elif a.cmd == "forget-subject":
        # The library has had subject erasure since 1.0; the CLI never exposed it, so the one operation a
        # DSAR actually needs was unreachable from the terminal. Found by an audit of the guard's usability,
        # not of the guard.
        from .core import AmbiguousSubject
        try:
            res = m.forget_subject(a.subject, request_id=a.request_id, basis=a.basis,
                                   dry_run=a.dry_run, allow_ambiguous=a.allow_ambiguous)
        except AmbiguousSubject as e:
            print(f"refused: {e}", file=sys.stderr)
            return 2
        if res.get("dry_run"):
            print(f"would erase {res['would_erase']} record(s): "
                  f"{res['direct']} naming the subject, {res['inherited']} reached through lineage")
            if res.get("also_carrying"):
                print("  also carrying data from: "
                      + ", ".join(f"{k} ({v})" for k, v in res["also_carrying"].items()))
            for row in res.get("sample", []):
                print(f"  [{row['why']:<9}] {row['id']}  {row['text'][:70]}")
            if res.get("ambiguous_with"):
                print(f"  EXCLUDED as ambiguous: {res['ambiguous_with']} "
                      f"({res.get('excluded_by_ambiguity')} record(s)); --allow-ambiguous to include")
        else:
            print(f"erased {res['erased']} record(s), {res['tombstones']} tombstone(s)")
        return 0

    elif a.cmd == "forget":
        where = None
        if a.contains is not None:
            # A blank needle is not a narrow query, it is "everything": MEASURED, `--contains " "` deleted
            # 3 of 3 memories, because every multi-word text contains a space. `--contains ""` was already
            # refused, but only as an accident of falsiness -- and the message it printed ("pass --key,
            # --id, or --contains") told the user to pass the flag they had just passed. `is not None`
            # routes both to the same honest refusal.
            needle = a.contains.lower()
            if not needle.strip():
                print("forget: --contains needs a non-blank substring; every memory contains a blank one, "
                      "so this would delete the whole store and the delete is irreversible", file=sys.stderr)
                return 2
            where = lambda rec: needle in (rec.get("text") or "").lower()
        elif a.key:
            where = lambda rec: rec.get("key") == a.key
        ids = [a.id] if a.id else None
        if not ids and where is None:
            print("forget: pass --key, --id, or --contains", file=sys.stderr)
            return 2
        res = m.forget(ids=ids, where=where, dry_run=a.dry_run)
        if res.get("dry_run"):
            if a.json:
                _out(res, True)
            else:
                print(f"forget (DRY-RUN): {res['would_forget']} memory(ies) would be deleted. Sample:")
                for s in res["sample"]:
                    print(f"  - {s['text']}" + (f"  [key={s['key']}]" if s.get("key") else ""))
                print("Re-run without --dry-run to delete.")
            return 0
        m._save(force=True)
        _out(res, a.json) or print(f"forgot {res.get('forgotten', 0)} memory(ies)")

    elif a.cmd == "list":
        rows = [r for r in getattr(m, "items", []) if r.get("status") == "active"]
        rows.sort(key=lambda r: r.get("ts", 0), reverse=True)
        rows = rows[: a.n]
        if a.json:
            _out([{"id": r["id"], "key": r.get("key"), "text": r.get("text", "")} for r in rows], True)
        else:
            for r in rows:
                k = f" [key={r['key']}]" if r.get("key") else ""
                print(f"- {r.get('text','')}{k}")

    elif a.cmd == "writer-key":
        # A writer identity is how `attested_key` stops being 0.0000% (measured across 111,264 live
        # records on 2026-08-08). Minting it needs a command, not a paragraph telling someone to.
        import pathlib
        from .core import new_source_keypair
        if not a.new:
            print("nothing to do: pass --new to mint a keypair")
            return 2
        sk, pk = new_source_keypair()
        if a.out:
            p = pathlib.Path(a.out)
            # 0600 FROM ITS CREATION, AND NEVER AN EXISTING FILE (3.20, F13). The secret used to be written with the
            # default mode and chmod-ed after, so another account could open it in between; and an existing file, or a
            # link a repository shipped at that name, was overwritten. O_EXCL refuses both.
            try:
                fd = os.open(a.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            except FileExistsError:
                print(f"  FAIL {a.out} already exists - refusing to overwrite a writer secret. Replacing it silently "
                      f"orphans every record it attested.", file=sys.stderr)
                return 2
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(sk + "\n")
            # THE USER'S CONFIG, NOT AN ENVIRONMENT VARIABLE (3.18, AUDIT-A C-2). The hint printed
            # INSPEXIMUS_WRITER_KEY_FILE=<the --out path>, and `--out key.txt` puts the file in the folder the command runs
            # in, where a key file named by the environment is now ignored. The user's config names any file, and the
            # path is absolute so the line works from any folder.
            import json as _json
            from . import _userconfig
            from ._keyhome import refusal
            ap = os.path.abspath(str(p))
            why = refusal(os.path.dirname(ap))
            print(f"secret written to {p} (0600)\npublic key: {pk}\n\n"
                  f"point the server at it: in {_userconfig.path()}, set "
                  f"{_json.dumps({'writer': {'key_file': ap}})}\n"
                  + (f"(INSPEXIMUS_WRITER_KEY_FILE cannot name this file: {why})\n" if why else "")
                  + f"pin this writer as trusted with trust_seeds={{'key:{pk}'}} (the MCP server: recall.trust_seeds)\n"
                  f"KEEP THE SECRET OUT OF GIT. It attests AUTHORSHIP, not truth.")
        else:
            print(f"secret: {sk}\npublic: {pk}\n\n"
                  f"KEEP THE SECRET OUT OF GIT. It attests AUTHORSHIP, not truth.")
    elif a.cmd == "actions":
        from inspeximus.actions import ActionLedger, DOCUMENTATION_RETENTION_YEARS
        led = ActionLedger(m)
        if a.actions_cmd == "list":
            ents = led.entries()[-a.n:]
            if a.as_json:
                print(json.dumps(ents, indent=2, ensure_ascii=False))
            else:
                for e in ents:
                    ms = e.get("memory_state") or {}
                    print(f"  #{e['seq']:<4} {e.get('status','?'):<5} {e.get('action')}  "
                          f"actor={e.get('actor') or '-'}  memory={str(ms.get('digest') or '')[:12]}  "
                          f"recalled={len(ms.get('recalled') or [])}"
                          + ("  SIGNED" if e.get("sig") else ""))
                print(f"{len(led)} action(s) in {led.path}")
        elif a.actions_cmd == "record":
            def _val(v):
                if v is None:
                    return None
                try:
                    return json.loads(v)
                except ValueError:
                    return v
            led.keep_content = bool(a.keep_content)
            e = led.record(a.action, inputs=_val(a.input), output=_val(a.output), status=a.status,
                           actor=a.actor)
            print(f"recorded #{e['seq']} {e['action']}  hash {e['hash'][:12]}"
                  + ("  SIGNED" if e.get("sig") else "  (unsigned: pass --receipt-key-file to sign)"))
        elif a.actions_cmd == "verify":
            ok, problems = led.verify(expected_pubkey=a.expected_pubkey)
            for pr in problems:
                print("  FAIL " + pr)
            print(("OK " if ok else "FAIL ") + f"action ledger {led.path}  ({len(led)} entries, bound to {m.path})")
            # THE LEDGER BINDS TO THE RECEIPT CHAIN, NOT TO THE RECORDS. A record's text rewritten on
            # disk leaves the chain untouched, so `verify` printed OK on a store whose memory no longer
            # matched what the agent acted on; only `verify_writes()`, which re-hashes each record
            # against its receipt, sees it (red team, 2026-09-17, on the audit-trail page's own run).
            # The bound form of this command now runs both and says which one failed.
            if getattr(m, "_receipts", None):
                w_ok, w_problems = m.verify_writes(expected_pubkey=a.expected_pubkey)
                for pr in w_problems:
                    print("  FAIL " + pr)
                print(("OK " if w_ok else "FAIL ") + f"store records against their write receipts "
                      f"({len(m._receipts)} receipt(s))")
                ok = ok and w_ok
            else:
                print("NOTE store has no receipt chain; the records were not re-hashed against anything")
            return 0 if ok else 1
        elif a.actions_cmd == "knew":
            print(json.dumps(led.what_it_knew(a.seq), indent=2, ensure_ascii=False))
        elif a.actions_cmd == "matches":
            def _load(pth):
                if pth is None:
                    return None
                return _load_arg_json(pth, shape=None, encoding="utf-8-sig")   # a BOM is not a transcript edit
            try:
                res = led.matches(a.seq, inputs=_load(a.inputs), output=_load(a.output))
            except FileNotFoundError as e:
                print(f"  REFUSED {e}")
                sys.exit(2)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            if False in (res["inputs"], res["output"]):
                sys.exit(1)
        elif a.actions_cmd == "oversight":
            def _val(v):
                if v is None:
                    return None
                try:
                    return json.loads(v)
                except ValueError:
                    return v
            e = led.oversight(a.event, a.actor, reason=a.reason, refers_to=a.refers, decision=_val(a.decision))
            print(f"recorded #{e['seq']} {e['action']} by {e['actor']}"
                  + (f"  refers to #{e['refers_to']['seq']}" if e.get('refers_to') else "")
                  + ("  SIGNED" if e.get("sig") else ""))
        elif a.actions_cmd == "disclose":
            e = led.disclosure(a.session, a.shown, channel=a.channel, kind=a.kind, locale=a.locale)
            print(f"recorded #{e['seq']} {e['action']} session={e['session']} channel={e['channel']} "
                  f"chars={e['shown_chars']}" + ("  SIGNED" if e.get("sig") else ""))
        elif a.actions_cmd == "report":
            print(json.dumps(led.oversight_report(), indent=2, ensure_ascii=False))
        elif a.actions_cmd == "incident":
            e = led.incident(a.title, a.severity, a.actor, description=a.description, refers_to=a.evidence,
                             aware_ts=a.aware, subject=a.subject)
            dl = e.get("report_deadline_ts")
            print(f"recorded #{e['seq']} incident:{e['severity']} '{e['title']}' by {e['actor']}, evidence "
                  f"{[r['seq'] for r in e['evidence']]}"
                  + (f", report due in {e['report_deadline_days']} days" if dl else ""))
        elif a.actions_cmd == "incident-report":
            print(json.dumps(led.incident_report(a.seq), indent=2, ensure_ascii=False))
        elif a.actions_cmd == "risk":
            tests = []
            for spec in a.test:
                head, _, rest = spec.partition("=")
                parts = rest.split(":")
                if not head or not parts[0]:
                    raise SystemExit("--test needs METRIC=THRESHOLD[:OBSERVED[:pass|fail]]")
                t = {"metric": head, "threshold": _num(parts[0])}
                if len(parts) > 1 and parts[1] != "":
                    t["observed"] = _num(parts[1])
                if len(parts) > 2:
                    t["passed"] = parts[2] == "pass"
                tests.append(t)
            e = led.risk(a.risk_id, a.hazard, a.harm, a.source, a.actor, likelihood=a.likelihood,
                         severity=a.severity, measure=a.measure, measure_kind=a.measure_kind,
                         residual=a.residual, residual_acceptable=a.residual_acceptable, evidence=a.evidence,
                         refers_to=a.refers_to, tests=tests, affects_vulnerable_groups=a.vulnerable, status=a.status)
            print(f"recorded #{e['seq']} risk {e['risk_id']} ({e['source']}, {e['harm']}) by {e['actor']}"
                  + (f", residual {e['residual']}" if e.get("residual") else "")
                  + (", acceptable" if e.get("residual_acceptable") else "")
                  + (f", {len(e['tests'])} test(s)" if e.get("tests") else ""))
        elif a.actions_cmd == "risk-register":
            print(json.dumps(led.risk_register(), indent=2, ensure_ascii=False))
        elif a.actions_cmd == "post-market-report":
            plan = None
            if a.plan:
                plan = _load_arg_json(a.plan)
            print(json.dumps(led.post_market_report(a.since, until=a.until, actor=a.actor, plan=plan, note=a.note),
                             indent=2, ensure_ascii=False))
        elif a.actions_cmd == "corrective":
            informed = []
            for spec in a.informed:
                party, _, how = spec.partition(":")
                informed.append({"party": party, "how": how or None})
            e = led.corrective_action(a.kind, a.actor, a.non_conformity, refers_to=a.refers_to, informed=informed,
                                      causes=a.causes, presents_risk=a.presents_risk)
            print(f"recorded #{e['seq']} corrective:{e['corrective_kind']} by {e['actor']}, informed "
                  f"{[p['party'] for p in e['informed']]}, evidence {[r['seq'] for r in e['evidence']]}")
        elif a.actions_cmd == "corrective-report":
            print(json.dumps(led.corrective_action_report(a.seq), indent=2, ensure_ascii=False))
        elif a.actions_cmd == "authority-request":
            provided = []
            for spec in a.provided:
                item, _, sha = spec.partition(":")
                provided.append({"item": item, "sha256": sha or None})
            e = led.authority_request(a.authority, a.reference, a.actor, a.scope, received_ts=a.received_ts,
                                      provided=provided, provided_ts=a.provided_ts, language=a.language, note=a.note)
            print(f"recorded #{e['seq']} authority:{e['scope']} from {e['authority']} ({e['reference']}), "
                  f"{len(e['provided'])} item(s) provided")
        elif a.actions_cmd == "explanation":
            print(json.dumps(led.decision_explanation(a.seq, actor=a.actor, subject=a.subject, request_id=a.request_id),
                             indent=2, ensure_ascii=False))
        elif a.actions_cmd == "breach":
            e = led.breach(a.title, a.actor, a.nature, aware_ts=a.aware_ts, subjects_approx=a.subjects_approx,
                           records_approx=a.records_approx, categories=a.categories, consequences=a.consequences,
                           measures=a.measures, high_risk=a.high_risk, contact=a.contact, refers_to=a.refers_to)
            hours = (e["notify_deadline_ts"] - time.time()) / 3600
            print(f"recorded #{e['seq']} breach '{e['title']}' by {e['actor']}; the supervisory authority is due "
                  f"in {hours:.1f} h" + (", subjects must be told (Art. 34)" if e.get("high_risk") else ""))
        elif a.actions_cmd == "breach-notified":
            e = led.breach_notified(a.seq, a.actor, a.to, ts=a.ts, reasons_for_delay=a.reasons_for_delay,
                                    exemption=a.exemption, note=a.note)
            print(f"recorded seq {e['seq']}: breach {a.seq} {e['event']} ({a.to})" + (" LATE" if e.get("late") else ""))
        elif a.actions_cmd == "breach-report":
            print(json.dumps(led.breach_report(a.seq), indent=2, ensure_ascii=False))
        elif a.actions_cmd == "literacy":
            e = led.record_literacy(a.actor, a.measure, a.audience, a.description, ts=a.ts, system=a.system,
                                    context=a.context, considered=a.considered, refers_to=a.refers_to)
            print(f"recorded #{e['seq']} literacy {e['literacy_measure']} for {e['audience']} by {e['actor']}")
        elif a.actions_cmd == "literacy-register":
            print(json.dumps(led.literacy_register(), indent=2, ensure_ascii=False))
        elif a.actions_cmd == "attest-practice":
            e = led.record_attestation(a.actor, a.practice, a.statement, basis=a.basis, ts=a.ts, system=a.system)
            print(f"recorded #{e['seq']} attestation Art. 5(1)({e['practice']}) {e['statement']} by {e['actor']}")
        elif a.actions_cmd == "attestation-register":
            print(json.dumps(led.attestation_register(), indent=2, ensure_ascii=False))
        elif a.actions_cmd == "responsibilities":
            parties = []
            for spec in a.party:
                bits = spec.split(":", 2)
                if len(bits) < 2:
                    raise SystemExit(f"--party needs NAME:ROLE[:obligation,...], got {spec!r}")
                parties.append({"party": bits[0], "role": bits[1],
                                "obligations": [o for o in (bits[2].split(",") if len(bits) == 3 else []) if o]})
            coop = {}
            for spec in a.cooperation:
                if "=" not in spec:
                    raise SystemExit(f"--cooperation needs ITEM=REF, got {spec!r}")
                k, v = spec.split("=", 1)
                coop[k] = v
            e = led.record_responsibilities(a.actor, a.agreement_ref, parties, ts=a.ts, agreement_sha256=a.agreement_sha256,
                                            trigger=a.trigger, cooperation=coop or None,
                                            not_to_be_changed_into_high_risk=a.not_to_be_changed_into_high_risk,
                                            system=a.system)
            print(f"recorded #{e['seq']} responsibilities under {e['agreement_ref']}: "
                  + ", ".join(f"{r['party']} ({r['role']})" for r in e["parties"]))
        elif a.actions_cmd == "responsibilities-register":
            print(json.dumps(led.responsibilities_register(), indent=2, ensure_ascii=False))
        elif a.actions_cmd == "declaration":
            nb = None
            if a.notified_body:
                bits = a.notified_body.split(":", 2)
                if len(bits) < 2:
                    raise SystemExit(f"--notified-body needs NAME:ID[:CERTIFICATE], got {a.notified_body!r}")
                nb = {"name": bits[0], "id": bits[1], "certificate": bits[2] if len(bits) == 3 else None}
            ce = {"digital_access": a.ce_digital, "affixed_to": None, "notified_body_id": nb["id"] if nb else None} if (a.ce_digital or nb) else None
            e = led.record_declaration(a.actor, a.system_name, a.system_type, a.system_reference, a.provider_name,
                                       a.provider_address, a.conformity_procedure, a.place, a.signer_name,
                                       a.signer_function, a.signed_for, issue_ts=a.issue_ts,
                                       annex_iv_sha256=a.annex_iv_sha256, personal_data=a.personal_data,
                                       harmonised_standards=a.harmonised_standards,
                                       common_specifications=a.common_specifications, notified_body=nb,
                                       other_union_law=a.other_union_law, ce_marking=ce)
            print(f"recorded #{e['seq']} EU declaration of conformity for {e['system_reference']} "
                  f"({e['conformity_procedure']}) signed by {e['signer']['name']}")
        elif a.actions_cmd == "declaration-document":
            print(json.dumps(led.declaration_document(a.seq), indent=2, ensure_ascii=False))
        elif a.actions_cmd == "attest-documentation":
            docs = []
            for spec in a.document:
                if "=" not in spec:
                    raise SystemExit(f"--document needs KIND=SHA256|ref:REF|na:REASON, got {spec!r}")
                k, v = spec.split("=", 1)
                if v.startswith("na:"):
                    docs.append({"kind": k, "present": False, "not_applicable_reason": v[3:]})
                elif v.startswith("ref:"):
                    docs.append({"kind": k, "ref": v[4:]})
                else:
                    docs.append({"kind": k, "sha256": v})
            e = led.attest_documentation_retention(a.actor, a.placed_on_market_ts, docs,
                                                   declaration_seq=a.declaration_seq, note=a.note)
            years = DOCUMENTATION_RETENTION_YEARS
            print(f"recorded #{e['seq']} documentation attestation: {years} years to "
                  f"{time.strftime('%Y-%m-%d', time.gmtime(e['retention_end_ts']))}"
                  + (f", gaps: {', '.join(e['gaps'])}" if e["gaps"] else ", no gaps"))
        elif a.actions_cmd == "notice":
            e = led.record_notice(a.actor, a.subject, a.channel, a.items, article=a.article, ts=a.ts,
                                  text_sha256=a.text_sha256, source=a.source, timing=a.timing,
                                  request_id=a.request_id)
            print(f"recorded #{e['seq']} Art. {e['article']} notice to {e['subject']} via {e['channel']}"
                  + (f", missing: {', '.join(e['missing'])}" if e["missing"] else ", complete"))
        elif a.actions_cmd == "notice-register":
            print(json.dumps(led.notice_register(), indent=2, ensure_ascii=False))
        elif a.actions_cmd == "processing-role":
            subs = []
            for spec in a.sub_processors:
                if ":" not in spec:
                    raise SystemExit(f"--sub-processor needs NAME:AUTHORISED_BY, got {spec!r}")
                n_, by = spec.split(":", 1)
                subs.append({"name": n_, "authorised_by": by})
            e = led.record_processing_role(a.actor, a.role, controller=a.controller, instructions_ref=a.instructions_ref,
                                           instructions_sha256=a.instructions_sha256, sub_processors=subs,
                                           purposes=a.purposes, categories=a.categories, store_ref=a.store_ref)
            print(f"recorded #{e['seq']} processing role {e['role']}" + (f" for {e['controller']}" if e["controller"] else ""))
        elif a.actions_cmd == "processing-roles":
            print(json.dumps(led.processing_roles(), indent=2, ensure_ascii=False))
        elif a.actions_cmd == "qms":
            import datetime as _dt
            due = a.review_due
            try:
                due_ts = float(due)
            except ValueError:
                try:
                    due_ts = _dt.datetime.strptime(due, "%Y-%m-%d").replace(tzinfo=_dt.timezone.utc).timestamp()
                except ValueError:
                    raise UsageError("--review-due is a date (YYYY-MM-DD) or a Unix time, not %r" % (due,)) from None
            e = led.record_qms(a.actor, a.procedure, a.qms_version, a.owner, due_ts, aspect=a.aspect, ref=a.ref, sha256=a.sha256)
            print(f"recorded #{e['seq']} qms procedure {e['procedure']!r} v{e['version']}, owner {e['owner']}, review due "
                  + _dt.datetime.fromtimestamp(e["review_due_ts"], _dt.timezone.utc).strftime("%Y-%m-%d"))
        elif a.actions_cmd == "qms-register":
            reg = led.qms_register()
            if a.json:
                print(json.dumps(reg, indent=2, ensure_ascii=False))
            else:
                print(f"{reg['procedures']} procedure(s), {len(reg['overdue'])} overdue, aspects covered: "
                      f"{''.join(reg['aspects_covered']) or 'none'}, uncovered: {''.join(reg['aspects_uncovered']) or 'none'}")
                for r in reg["rows"]:
                    print(f"  {'OVERDUE ' if r['overdue'] else ''}{r['procedure']} v{r['version']} ({r['owner']}, aspect {r['aspect'] or '-'})")
        elif a.actions_cmd == "incident-reported":
            e = led.incident_reported(a.seq, actor=a.actor, reported_to=a.reported_to, reported_ts=a.reported_ts,
                                      note=a.note)
            print(f"recorded seq {e['seq']}: incident {a.seq} reported to {a.reported_to}")
        elif a.actions_cmd == "archive":
            res = led.archive(keep_days=a.keep_days, actor=a.actor)
            if res["archived"]:
                print(f"archived {res['archived']} entries through seq {res['archived_through']} into "
                      f"{res['archive_file']} (sha256 {res['archive_sha256'][:12]}); {res['live_entries']} live")
            else:
                print(f"nothing older than {a.keep_days} days; {res['live_entries']} live entries, nothing written")
        elif a.actions_cmd == "lifecycle":
            e = led.lifecycle(a.event, actor=a.actor, note=a.note, disposition=a.disposition)
            print(f"recorded seq {e['seq']}: lifecycle:{a.event}" + (f" ({a.disposition})" if a.disposition else ""))
        elif a.actions_cmd == "export-trail":
            from inspeximus.agent_audit_trail import export_jsonl, verify_jsonl, DRAFT
            if a.verify:
                ok, problems = verify_jsonl(a.verify)
                for pr in problems:
                    print("  FAIL " + pr)
                print(("OK " if ok else "FAIL ") + f"{a.verify} ({DRAFT})")
                return 0 if ok else 1
            if not (a.out and a.agent_id and a.agent_version):
                print("export-trail needs --out, --agent-id and --agent-version (or --verify FILE)", file=sys.stderr)
                return 2
            res = export_jsonl(led, a.out, agent_id=a.agent_id, agent_version=a.agent_version, session_id=a.session_id)
            print(f"wrote {res['path']}: {res['records']} records, {DRAFT}, session {res['session_id']}, "
                  f"tail {str(res['tail_hash'])[:12]}")
        elif a.actions_cmd == "timeline":
            rows = led.timeline(session=a.session, principal=a.principal)
            if a.as_json:
                print(json.dumps(rows, indent=2, ensure_ascii=False))
            else:
                for r in rows:
                    print(f"{r['seq']:>5}  {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(r['ts'] or 0))}  "
                          f"{r['kind']:<10} {r['action']:<32} {r['status'] or '':<6} actor={r['actor'] or '-'} "
                          f"model={r['model'] or '-'} digest={(r['memory_digest'] or '')[:10]}")
                if not rows:
                    print("no entries match")
        elif a.actions_cmd == "timestamp":
            e = led.timestamp_tail(a.url, actor=a.actor)
            print(f"timestamped seq {e['seq']}: tail {e['stamped_hash'][:12]} stamped by {a.url} "
                  f"({e['pki_status']}); verify with openssl ts -verify")
        elif a.actions_cmd == "attest":
            e = led.attest_retention(a.policy_days, actor=a.actor, note=a.note)
            print(f"attested seq {e['seq']}: oldest entry {e['oldest_age_days']} days, {e['live_entries']} live + "
                  f"{e['archived_entries']} archived, six-month floor "
                  f"{'observed' if e['floor_observed'] else 'not yet observable'}")
    elif a.cmd == "subject":
        from inspeximus.actions import ActionLedger
        from inspeximus.subject_rights import export_subject, rectify
        led = ActionLedger(m)
        if a.subject_cmd == "export":
            pkg = export_subject(m, a.subject, ledger=led, allow_ambiguous=a.allow_ambiguous,
                                 include_text=not a.no_text, actor=a.actor, request_id=a.request_id,
                                 basis="portability" if a.portability else "access")
            if a.out:
                with open(a.out, "w", encoding="utf-8") as f:
                    json.dump(pkg, f, indent=2, ensure_ascii=False, default=str)
                c = pkg["counts"]
                print(f"wrote {a.out}: {c['records']} record(s) ({c['direct']} direct, {c['inherited']} inherited), "
                      f"{c['actions']} action(s) recalled them, manifest {pkg['manifest_sha256'][:12]}, "
                      f"ledger #{pkg['ledger_entry']['seq']}")
            else:
                print(json.dumps(pkg, indent=2, ensure_ascii=False, default=str))
        elif a.subject_cmd == "object":
            from inspeximus.subject_rights import record_objection
            r = record_objection(m, a.subject, a.actor, a.ground, scope=a.scope, ledger=led,
                                 request_id=a.request_id, allow_ambiguous=a.allow_ambiguous)
            print(f"objection by {a.subject} recorded ({a.ground}): {r['withheld_at_objection']} record(s) withheld "
                  f"from recall, ledger #{r['ledger_entry']['seq']}")
        elif a.subject_cmd == "resolve-objection":
            from inspeximus.subject_rights import resolve_objection
            r = resolve_objection(m, a.subject, a.actor, a.outcome, grounds=a.grounds, ledger=led,
                                  request_id=a.request_id)
            print(f"objection by {a.subject} {r['status']}, ledger #{r['ledger_entry']['seq']}")
        elif a.subject_cmd == "objections":
            print(json.dumps(m.objections(), indent=2, ensure_ascii=False))
        elif a.subject_cmd == "rectify":
            r = rectify(m, key=a.key, text=a.text, actor=a.actor, reason=a.reason, ledger=led,
                        subject=a.subject, request_id=a.request_id)
            print(f"rectified {a.key}: {r['previous_id']} -> {r['new_id']}  (previous now {r['previous_status']}), "
                  f"ledger #{r['ledger_entry']['seq']}")
    elif a.cmd == "technical-documentation":
        from inspeximus.actions import ActionLedger
        from inspeximus.technical_documentation import annex_iv, render_markdown
        operator = {}
        if a.operator:
            operator = _load_arg_json(a.operator)
        doc = annex_iv(m, ledger=ActionLedger(m), operator=operator, expected_pubkey=a.expected_pubkey)
        if a.as_json:
            with open(a.as_json, "w", encoding="utf-8") as f:
                json.dump(doc, f, indent=2, ensure_ascii=False, default=str)
        if a.out:
            with open(a.out, "w", encoding="utf-8") as f:
                f.write(render_markdown(doc))
            print(f"wrote {a.out}: Annex IV skeleton, {len(doc['operator_fields_missing'])} of "
                  f"{doc['operator_fields_total']} operator fields still to fill, content {doc['content_sha256'][:12]}")
        elif not a.as_json:
            print(json.dumps(doc, indent=2, ensure_ascii=False, default=str))
    elif a.cmd == "partitions":
        from inspeximus.partitions import Partitions
        from inspeximus.actions import ActionLedger
        parts = Partitions(m)
        if a.partitions_cmd == "open":
            parts.open(a.name, kind=a.kind, max_age_days=a.max_age_days, max_records=a.max_records,
                       agent=a.agent, on_cap=a.on_cap)
            print(f"opened partition {a.name} ({a.kind}; max_age_days={a.max_age_days}, max_records={a.max_records})")
        elif a.partitions_cmd == "sweep":
            led = ActionLedger(m) if ActionLedger(m).path.exists() else None
            res = parts.sweep(ledger=led, actor=a.actor)
            for name, v in res["partitions"].items():
                print(f"  {name}: expired {v['expired']}, evicted {v['evicted']}, remaining {v['remaining']}")
            if not res["partitions"]:
                print("no open partitions")
        elif a.partitions_cmd == "close":
            led = ActionLedger(m) if ActionLedger(m).path.exists() else None
            res = parts.close(a.name, actor=a.actor, disposition=a.disposition, ledger=led)
            print(f"closed {a.name}: {res['disposition']}, {res['records']} records, {res['erased']} erased")
        elif a.partitions_cmd == "report":
            rep = parts.report()
            if a.as_json:
                print(json.dumps(rep, indent=2, ensure_ascii=False))
            else:
                for r in rep["partitions"]:
                    state = f"closed ({r['disposition']})" if r["closed_at"] else ("SWEEP DUE" if r["sweep_due"] else "open")
                    print(f"  {r['name']:<24} {r['kind']:<8} records={r['records']:<5} oldest={r['oldest_age_days']} "
                          f"max_age={r['max_age_days']} cap={r['max_records']}  {state}")
                print(f"  {rep['records_outside_any_partition']} active records outside any partition")
    elif a.cmd == "registration-export":
        from inspeximus.actions import ActionLedger
        from inspeximus.technical_documentation import registration_export
        operator = {}
        if a.operator:
            operator = _load_arg_json(a.operator)
        doc = registration_export(m, ledger=ActionLedger(m), operator=operator, section=a.section,
                                  expected_pubkey=a.expected_pubkey)
        if a.out:
            with open(a.out, "w", encoding="utf-8") as f:
                json.dump(doc, f, indent=2, ensure_ascii=False, default=str)
            print(f"wrote {a.out}: Annex VIII section {doc['section']}, {len(doc['operator_fields_missing'])} of "
                  f"{doc['operator_fields_total']} operator fields still to fill")
        else:
            print(json.dumps(doc, indent=2, ensure_ascii=False, default=str))
    elif a.cmd == "deployer-report":
        from inspeximus.actions import ActionLedger
        from inspeximus.deployer import deployer_report, render_markdown as _render_deployer
        operator = {}
        if a.operator:
            operator = _load_arg_json(a.operator)
        doc = deployer_report(m, ledger=ActionLedger(m), operator=operator, expected_pubkey=a.expected_pubkey)
        if a.as_json:
            with open(a.as_json, "w", encoding="utf-8") as f:
                json.dump(doc, f, indent=2, ensure_ascii=False, default=str)
        if a.out:
            with open(a.out, "w", encoding="utf-8") as f:
                f.write(_render_deployer(doc))
            print(f"wrote {a.out}: deployer report, {len(doc['operator_fields_missing'])} of "
                  f"{doc['operator_fields_total']} operator fields still to fill, content {doc['content_sha256'][:12]}")
        elif not a.as_json:
            print(json.dumps(doc, indent=2, ensure_ascii=False, default=str))
    elif a.cmd == "stats":
        items = getattr(m, "items", [])
        active = sum(1 for r in items if r.get("status") == "active")
        superseded = sum(1 for r in items if r.get("status") == "superseded")
        keyed = sum(1 for r in items if r.get("key"))
        st = {"path": str(m.path), "total": len(items), "active": active,
              "superseded": superseded, "keyed": keyed}
        _out(st, a.json) or print(
            f"{st['path']}: {st['total']} total ({active} active, {superseded} superseded, {keyed} keyed)")

    elif a.cmd == "vacuum":
        res = m.vacuum()
        _out(res, a.json) or print(
            ("freed %.1f MB; the store file is %.1f MB" % (res["freed_bytes"] / 1e6, res["file_bytes"] / 1e6))
            if res.get("vacuumed") else
            ("not vacuumed: %s" % res.get("reason"))
            + (" (%.1f MB of free pages remain)" % (res["slack_bytes"] / 1e6) if res.get("slack_bytes") else ""))
        if not res.get("vacuumed") and res.get("reason") != "not a row store":
            return 1

    elif a.cmd == "reembed" and a.compact_only:
        m = _store(a.path, persist_vectors=True)
        res = m.compact_vectors()
        _out(res, a.json) or print(res.get("error") or res.get("note") or
                                   f"re-encoded {res['compacted']} vector(s) as float16"
                                   + (f", {res['kept_as_list']} kept as a list" if res["kept_as_list"] else ""))
        if res.get("error"):
            return 2

    elif a.cmd == "reembed":
        if m.embed is None:
            print("reembed: no embedder configured (set INSPEXIMUS_EMBED_URL, or .inspeximus/config.json {\"embed\":{...}})",
                  file=sys.stderr)
            return 2
        m = _store(a.path, persist_vectors=True)      # re-open so the rebuilt vectors actually reach disk
        # THE RECIPE MAY BE A PROJECT'S CHOICE (3.18). INSPEXIMUS_EMBED_MODEL, INSPEXIMUS_NOMIC_PREFIX and the
        # repository's .inspeximus/config.json reach this command, and reembed replaces every vector made under another
        # recipe: run inside such a project, it moved the user's whole store to the project's model. Replacing them is
        # now the user's typed choice; filling vectors a record never had is not affected.
        foreign = [r for r in m.items if not r.get("vec") and (
            dict.get(r, "id") in getattr(m, "_foreign_vec_ids", ()) or
            dict.get(r, "id") in getattr(m, "_legacy_shelved", ()))]
        if (foreign or a.all) and not a.replace_recipe:
            print("reembed: %s; this run's recipe is %s. Pass --replace-recipe to replace them with it."
                  % ("%d record(s) hold a vector made under another embed recipe" % len(foreign) if foreign
                     else "--all re-embeds every record", m.embed_id or "unknown"), file=sys.stderr)
            return 2
        res = m.reembed(only_missing=not a.all, batch=a.batch)
        # The vectors this run did not touch are re-encoded too, so one command leaves the whole store
        # in the float16 form (3.17).
        res["compacted"] = m.compact_vectors().get("compacted", 0)
        _out(res, a.json) or print(
            f"re-embedded {res['reembedded']} ({res['failed']} failed, {res['remaining']} still without a vector)"
            + (f", re-encoded {res['compacted']} stored vector(s) as float16" if res["compacted"] else "")
            + (f"\n{res['warning']}" if res.get("warning") else ""))

    elif a.cmd == "browse":
        from inspeximus.browser import write_html
        path = write_html(m, a.out)
        opened = False
        if a.open:
            # Through _envpolicy with a fixed opener, not `webbrowser`, which runs the command in $BROWSER on POSIX
            # (3.18, AUDIT-B R-2).
            from inspeximus import _envpolicy
            opened = _envpolicy.open_in_browser(path)
        _out({"written": path, **({"opened": opened} if a.open else {})}, a.json) or print(
            f"wrote memory browser -> {path}" + (("  (opened)" if opened else "  (no opener found: open it yourself)")
                                                 if a.open else ""))

    elif a.cmd == "decision":
        mid = m.remember_decision(a.decision, because=a.because, topic=a.topic,
                                  source=a.source or None, derived_from=a.derived_from or None)
        m._save(force=True)
        _out({"id": mid, "topic": a.topic}, a.json) or print(f"decision stored {mid}" + (f" [topic={a.topic}]" if a.topic else ""))

    elif a.cmd == "contradictions":
        pairs = m.contradictions()
        if a.json:
            _out(pairs, True)
        elif not pairs:
            print("(no contradictions)")
        else:
            for p in pairs:
                print(f"- {p.get('a_text','')}  <>  {p.get('b_text','')}")

    elif a.cmd == "erasure-certificate":
        cert = m.erasure_certificate(request_id=a.request_id, expected_pubkey=a.expected_pubkey)
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(cert, f, ensure_ascii=False, indent=2)
        signed = sum(1 for t in cert["tombstones"] if t.get("sig"))
        _out({"out": a.out, "count": cert["count"], "scoped_to": cert["scoped_to"],
              "signed_tombstones": signed}, a.json) or print(
            f"wrote erasure certificate -> {a.out}  ({cert['count']} erasure(s) attested"
            + (f", scoped to {cert['scoped_to']}" if cert["scoped_to"] else ", whole history") + ")")
        # A certificate for zero erasures is a document that certifies nothing, and it is exactly what an
        # operator gets from a typo in --request-id. `erasure-verify` refuses it, so saying so HERE -- at
        # the moment it is produced, not when the auditor rejects it -- is the difference between a typo
        # and a compliance incident. Non-zero exit so a DSAR runbook cannot step past it.
        if cert["count"] == 0:
            print("REFUSED as evidence: this certificate attests to ZERO erasures"
                  + (f" for request {a.request_id!r}" if a.request_id else " (nothing was ever erased)")
                  + ". It was still written so you can inspect it, but `erasure-verify` will FAIL it.",
                  file=sys.stderr)
            return 1
        if not signed:
            print("NOTE: the tombstones are UNSIGNED, so the chain proves integrity but not authorship. "
                  "Sign at ERASURE time with --receipt-key-file (or $INSPEXIMUS_RECEIPT_KEY_FILE); "
                  "supplying it now cannot retro-sign what is already erased.", file=sys.stderr)

    elif a.cmd == "governance":
        _out(m.governance_report(), a.json) or print(json.dumps(m.governance_report(), indent=2, default=str))

    elif a.cmd == "coverage":
        from inspeximus.coverage import coverage, render_markdown, render_text
        rep = coverage(m)
        if a.json:
            _out(rep, True)
        elif a.markdown:
            print(render_markdown(rep))
        else:
            print(render_text(rep))
        return 0

    elif a.cmd == "audit":
        res = m.audit_the_audits()
        bad = bool(res["missed"] or res["blind_even_on_a_fixture"])
        if _out(res, a.json):
            return 1 if bad else 0
        surf = res["surfaces"]
        print("can these checks actually fail, on YOUR store?")
        print("")
        print("  %d verification surfaces, %d probed" % (surf["available"], surf["probed"]))
        print("  %3d demonstrated on your data" % len(surf["demonstrated_on_your_store"]))
        for label, key in (("proved on a fixture instead", "proved_on_a_fixture"),
                           ("work, but your store cannot exercise them",
                            "working_but_unreachable_here"),
                           ("unanswerable here", "unanswerable_here")):
            names = surf[key]
            if names:
                print("  %3d %s: %s" % (len(names), label, ", ".join(names)))
        # THE TWO THAT ARE ABOUT US, printed even at zero. A report that shows a row only when it
        # is non-zero lets a reader mistake silence for absence.
        missed = [r["surface"] for r in res["missed"]]
        blind = surf["blind_even_on_a_fixture"]
        print("  %3d MISSED a corruption, which is a defect in inspeximus%s"
              % (len(missed), (": " + ", ".join(missed)) if missed else ""))
        print("  %3d blind even on a fixture%s"
              % (len(blind), (": " + ", ".join(blind)) if blind else ""))
        for line in res.get("limits") or []:
            print("")
            print("  LIMIT: %s" % line)
        print("")
        print("The first number is a fact about YOUR data. A surface listed as unreachable works;")
        print("this store cannot exercise it. Only MISSED and blind are findings about inspeximus,")
        print("and they are the only two that make this command exit non-zero.")
        return 1 if bad else 0

    elif a.cmd == "consolidate":
        res = m.consolidate(keep=a.keep)
        m._save(force=True)
        _out(res, a.json) or print(f"consolidated: {res}")

    elif a.cmd == "why":
        exp = m.why_recalled(a.query)
        _out(exp, a.json) or print(json.dumps(exp, indent=2, default=str))

    elif a.cmd == "erase-past-copies":
        res = m.erase_past_copies(apply=a.apply, request_id=a.request_id)
        if a.json:
            _out(res, True)
        else:
            verb = "removed" if res["applied"] else "would remove (dry run; --apply to remove)"
            print(f"{res['erased_before']} record(s) erased before; {verb}: {len(res['digests'])} old "
                  f"session digest(s), {len(res['save_temps'])} save temp(s), {len(res['backups'])} backup(s)")
            for n in res["siblings_not_reached"]:
                print(f"  not touched, nothing here accounts for it: {n}")
            print("  check the result: inspeximus erasure-certificate")

    elif a.cmd == "erasure-audit":
        res = m.erasure_audit(subject=a.subject, values=a.value or None)
        if a.json:
            _out(res, True)
        else:
            cov = res["coverage"]
            print(f"scanned {cov['records']} record(s)"
                  + (f" for subject {a.subject!r}" if a.subject else ""))
            # coverage FIRST: a pass on a store with no declared lineage means nothing was inspected
            print(f"  coverage  {cov['with_declared_lineage']}/{cov['records']} record(s) declare lineage "
                  f"(ratio {cov['declared_ratio']})")
            if cov.get("undeclared_derived"):
                print(f"            {cov['undeclared_derived']} record(s) announced derivation and "
                      "resolved no parent -- the walk has a hole of known size")
            if a.subject and cov.get("subject_reachable_records") == 0:
                print(f"            0 surviving record(s) the walk could follow to {a.subject!r}: the "
                      "store-wide ratio above says nothing about THIS subject")
            if res["verdict"] == "residue_found":
                print(f"  RESIDUE  {len(res['residue'])} finding(s) tied to a deliberate erasure:")
                for f in res["residue"]:
                    print(f"    [{f['kind']}] {f['id']}")
                    print(f"      {f['detail']}")
            elif res["verdict"] == "unaudited":
                print("  UNAUDITED  no record declares lineage, so nothing structural was inspected. "
                      "This is NOT a pass -- declare derived_from on derived writes to make it mean something.")
            elif res["verdict"] == "partially_audited":
                print(f"  PARTIALLY AUDITED  {cov['undeclared_derived']} record(s) claim derivation the walk "
                      "could not resolve, so coverage is incomplete by a known amount. This is NOT a pass.")
            else:
                print("  NO DECLARED RESIDUE  nothing reachable from the erased material through declared "
                      "lineage survived")
            for f in res["advisory"]:
                print(f"    [advisory/{f['kind']}] {f['id']}: {f['detail']}")
                if f.get("cause"):
                    print(f"      cause: {f['cause']}")
            for lim in res["limits"]:
                print(f"  limit  {lim}")
        return 1 if res["verdict"] == "residue_found" else 0

    elif a.cmd == "provenance":
        if (a.key is None) == (a.id is None):
            print("provenance: give a KEY or --id (exactly one)", file=sys.stderr)
            return 2
        p = m.provenance(key=a.key, id=a.id)
        if a.json:
            _out(p, True)
        elif not p["found"]:
            print(f"no such fact: {a.key or a.id}")
            return 1
        else:
            cur, org, integ = p["current"], p["origin"], p["integrity"]
            src = org["source"]
            src = (src.get("doc") or src.get("name") or json.dumps(src)) if isinstance(src, dict) else (src or "-")
            print(f"fact      {p['key'] or '(unkeyed)'}")
            print(f"  now       {cur['object'] or cur['text']}  [{cur['status']}]")
            print(f"  source    {src}" + ("  (attested)" if org["attested"] else "  (not attested)"))
            if org["derived"]:
                print(f"  lineage   derived from {len(org['ancestors'])} ancestor(s); "
                      f"taint: {', '.join(org['inherited_taint']) or '-'}")
            elif org["orphan"]:
                print("  lineage   ORPHAN: no source and no resolvable parent -- earns no corroboration standing")
            else:
                print("  lineage   primary observation")
            if org["actor"]:
                print("  actor     " + ", ".join(f"{k}={v}" for k, v in org["actor"].items()))
            print(f"  trust     {p['trust']['grade']}")
            if p["timeline"]:
                print(f"  history   {len(p['timeline'])} value(s), {p['superseded_count']} retired")
                for h in p["timeline"]:
                    label = h["object"] or (h["text"] or "")[:48]
                    print(f"              {label}  ->  " +
                          (f"retired by {h['policy'] or 'unstamped'}" if h["status"] == "superseded"
                           else h["status"]))
            if not integ["receipted"]:
                print("  integrity no write receipt for this record (receipts off at write time)")
            else:
                bits = ["content " + ("matches" if integ["content_matches_receipt"] else "DIFFERS FROM"),
                        "attribution " + ({True: "matches", False: "DIFFERS FROM", None: "not committed in"}
                                          [integ["attribution_matches_receipt"]]),
                        "chain " + ("ok" if integ["chain_ok"] else "BROKEN"),
                        "signed" if integ["signed"] else "unsigned"]
                print("  integrity " + "; ".join(bits) + " the write receipt")
            for lim in p["limits"]:
                print(f"  limit     {lim}")

    elif a.cmd == "deprecate":
        from inspeximus.code_guard import deprecate_symbol
        try:
            res = deprecate_symbol(m, a.old, a.new, reason=a.reason or "")
        except ValueError as e:
            print(f"deprecate: {e}", file=sys.stderr)
            return 2
        m._save(force=True)
        _out(res, a.json) or print(f"deprecated `{res['symbol']}` -> `{res['replacement']}`"
                                   + (f"  ({res['reason']})" if res['reason'] else ""))

    elif a.cmd == "check-code":
        from inspeximus.code_guard import scan_lines, _deprecations
        # A GATE MUST NOT GO GREEN ON A STORE IT COULD NOT READ. check-code is run in CI and
        # pre-commit to FAIL a build, and it already fails closed on a source file it cannot open
        # (OSError -> exit 2). The store side was the opposite: a mistyped --path produced an empty
        # store, an empty store declares no deprecations, and scan_lines() then returns [] for every
        # file. Measured: the same violating file exits 1 against the real store and 0 with silent
        # output against a --path whose directory does not exist. A green build that checked nothing
        # is the worst outcome a guard can produce, because it is indistinguishable from a clean one.
        #
        # The two cases are NOT the same and are treated differently on purpose:
        #   unusable store path  -> exit 2. There is no honest verdict to give.
        #   zero deprecations    -> still exit 0, because a project that has declared none is a real
        #                           and correct state -- but SAY SO, so "clean" is never silent about
        #                           having had nothing to check against.
        # ASCII only: this prints to a Windows console that is not UTF-8 (cp1250 here), where a
        # non-ASCII character can raise UnicodeEncodeError and kill the command.
        if not _store_existed:
            print(f"check-code: no store at {str(_resolve_store_path(a.path))!r}, so no deprecation "
                  f"could be read and nothing was checked. Refusing to report clean.", file=sys.stderr)
            return 2
        _dep_count = len(_deprecations(m))
        violations = []
        for path in a.paths:
            try:
                code = _Path(path).read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                print(f"check-code: {e}", file=sys.stderr)
                return 2
            for h in scan_lines(m, code):
                h = dict(h, file=path)
                violations.append(h)
        if a.json:
            _out(violations, True)
        else:
            for h in violations:
                print(f"{h['file']}:{h['line']}: resurrected `{h['symbol']}` -> use `{h['replacement']}`"
                      + (f" ({h['reason']})" if h['reason'] else ""))
            # Name what was checked AGAINST. "clean" with zero deprecations declared means the gate
            # had nothing to compare to, which reads identically to a real pass unless it says so.
            _against = (f"0 deprecations declared in {_resolve_store_path(a.path)} - nothing to check against"
                        if not _dep_count else f"{_dep_count} deprecation(s) declared")
            print(f"check-code: {'clean' if not violations else str(len(violations)) + ' resurrected deprecated symbol(s)'}"
                  f" ({_against})", file=sys.stderr)
        return 1 if violations else 0

    elif a.cmd == "distill":
        from inspeximus import default_distiller
        try:
            text = _Path(a.file).read_text(encoding="utf-8") if a.file else sys.stdin.read()
        except OSError as e:                    # an unreadable --file deserves the same tidy exit as the
            print(f"distill: {e}", file=sys.stderr)   # missing-endpoint case below, not a raw traceback
            return 2
        try:
            distiller = default_distiller()
        except RuntimeError as e:
            print(f"distill: {e}", file=sys.stderr)
            return 2
        # core.distill_and_remember has taken a `source` all along; the CLI simply never offered one, so
        # a transcript distilled here produced records attributable to nothing. Same shape as the
        # `decision` gap, one subcommand over -- found by reading the branch, not by a scan, because the
        # scan that flagged it also flagged two subcommands that do not write at all.
        # `{"doc": ...}`, not the bare string. My first version passed the string straight through, and
        # remember() requires a dict -- every item would have raised and the command would have reported
        # "captured: 0" with no error at all. Caught by running it rather than reading it.
        res = m.distill_and_remember(text, distiller,
                                     source={"doc": a.source} if a.source else None)
        m._save(force=True)
        _out(res, a.json) or print(f"distilled: {res.get('captured',0)} kept "
                                   f"({res.get('decisions',0)} decisions, {res.get('facts',0)} facts, "
                                   f"{res.get('dropped',0)} dropped)")
    return _flush_or_fail(m, required=False)


def _timestamp_cmd(a):
    """`timestamp trusted-lists` and `timestamp qualified`.

    Kept out of the store dispatch because neither touches a store. A token and a published list are
    the whole input, which is the point: an auditor can run this against evidence you handed them
    without your database.
    """
    import json as _json

    if a.timestamp_cmd == "trusted-lists":
        from inspeximus.trusted_list import fetch                      # noqa: PLC0415
        trusted, provenance = fetch(timeout=a.timeout, progress=lambda *x: print(*x, flush=True))
        with open(a.out, "w", encoding="utf-8") as fh:
            _json.dump(trusted.to_cache(provenance), fh, separators=(",", ":"), sort_keys=True)
        changing = sum(1 for s in trusted.services if len({x.kind for x in s.statuses}) > 1)
        print("wrote %s: %d services from %d of %d lists, %d of them have held both a qualified and "
              "a non-qualified status" % (a.out, len(trusted), len(trusted.territories),
                                          len(provenance["territories"]), changing))
        if provenance["unreachable"]:
            print("NOT reached, so an absence here is not an EU-wide absence: %s"
                  % ", ".join(sorted(provenance["unreachable"])))
        return 0

    from inspeximus.timestamp import qualified_status, read_status     # noqa: PLC0415
    from inspeximus.trusted_list import TrustedList                    # noqa: PLC0415

    with open(a.token, "rb") as fh:
        token = fh.read()
    trusted = TrustedList.from_cache(_load_arg_json(a.trusted_list))

    status = read_status(token)
    got = qualified_status(token, trusted, when=a.when)
    if a.json:
        _out(dict(got, token_status=status["status_text"]), True)
    else:
        print("token      %s (PKIStatus %s)" % (a.token, status["status_text"]))
        print("judged at  %s" % got["when"])
        print("verdict    %s" % got["verdict"])
        for m in got["matched"]:
            print("           %s / %s -- %s, matched by %s, in force since %s"
                  % (m["territory"], m["service"], m["status_at_the_time"], m["matched_by"],
                     m["in_force_since"]))
        for problem in got["problems"]:
            print("note       %s" % problem)
        print("scope      %s" % got["scope"])
    # Three exit codes, because two would fold "I could not tell" into one of the answers, and a
    # script gating a release on this must be able to stop rather than guess.
    return 0 if got["qualified"] is True else (1 if got["qualified"] is False else 2)

if __name__ == "__main__":
    raise SystemExit(main())
