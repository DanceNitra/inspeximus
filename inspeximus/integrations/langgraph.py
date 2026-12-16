"""InspeximusStore — a LangGraph `BaseStore` backed by inspeximus (with queryable value history).

LangGraph agents persist long-term state through a `BaseStore` (`put`/`get`/`search`/`delete` over
`(namespace, key)`), and LangMem sits on top of any BaseStore — so one adapter reaches both. A custom store
implements `batch`/`abatch`; the high-level accessors delegate to them.

The honest differentiator vs the built-in `InMemoryStore`: LangGraph's own store is last-write-wins with NO
history — a second `put` on the same key silently overwrites the first, and the old value is gone.
`InspeximusStore` gives identical put/get/search/delete semantics BUT keeps the superseded values on inspeximus's
bi-temporal supersession ledger, so you additionally get `history(namespace, key)` (every value the key has
held, in order), point-in-time reads, tamper-evident receipts, and `forget_subject` erasure — governance a
plain KV store can't offer. (inspeximus's supersession itself is not the novelty here: BaseStore already overwrites
on same-key put; the novelty is that inspeximus *keeps and can prove* what the value used to be.)

    from inspeximus.integrations.langgraph import InspeximusStore
    store = InspeximusStore(path="lg.json")
    store.put(("user", "42"), "timezone", {"tz": "UTC"})
    store.put(("user", "42"), "timezone", {"tz": "PST"})   # overwrites, like InMemoryStore
    store.get(("user", "42"), "timezone").value            # -> {"tz": "PST"}
    store.history(("user", "42"), "timezone")              # -> [{"tz": "UTC"}, {"tz": "PST"}]  (inspeximus-only)

Importing this module imports LangGraph (it subclasses BaseStore) — it is an opt-in extra; `import inspeximus`
never pulls it in, so the core stays zero-dependency.
"""
from __future__ import annotations
import json
from datetime import datetime, timezone
from typing import Any

import base64
from langgraph.store.base import (
    BaseStore, Item, SearchItem, GetOp, PutOp, SearchOp, ListNamespacesOp,
)
from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple

try:                                        # added in langgraph-checkpoint 4.4; older versions lack it
    from langgraph.checkpoint.base import writes_sort_key
except ImportError:                         # same key the library documents: (task_path, task_id, idx)
    def writes_sort_key(task_path: str, task_id: str = "", idx: int = 0):
        return (task_path, task_id, idx)
from .._surface import open_store          # one surface posture; see _surface.py

_b = lambda x: base64.b64encode(x).decode()      # bytes -> ascii for JSON meta
_ub = lambda s: base64.b64decode(s.encode())     # back to bytes


def _dt(ts: float) -> datetime:
    return datetime.fromtimestamp(ts or 0, tz=timezone.utc)


from .governance import ComplianceMixin


class InspeximusStore(BaseStore, ComplianceMixin):
    """LangGraph BaseStore over a inspeximus store; keeps queryable value history the built-in store discards.

    Mixes in `ComplianceMixin`, so the same object the graph writes memory to also produces the EU AI Act
    agent-memory evidence: `store.compliance_report()`, `store.compliance_check()`, `store.audit_bundle()`,
    `store.retention(...)`. Pass `receipts=True` for the tamper-evident record-keeping chain those reports need."""

    def __init__(self, path: str | None = None, store: Any = None,
                 prune_empty_namespaces: bool = False, receipts: bool = False):
        """`prune_empty_namespaces` decides one behaviour where the reference and an erasure-first
        store genuinely disagree.

        `InMemoryStore` keeps listing a namespace after its last key is deleted. Defaulting to that
        (False) is what makes "works anywhere InMemoryStore does" true without a footnote, and it is
        the default here for exactly that reason.

        Set it True and a namespace disappears once it is empty. That matters because a namespace is
        not neutral metadata: `("user", "42")` names a person. Retaining it after every value it held
        has been erased leaves an identifier behind, which is the one thing this library's erasure
        story says it does not do. So the stricter behaviour is available, but it is opt-in rather
        than imposed, because silently diverging from a contract you claim to implement is worse.
        """
        if store is None:
            from inspeximus import Inspeximus
            store = open_store(path, receipts=receipts, resolve=False)
        self.store = store
        self.prune_empty_namespaces = prune_empty_namespaces

    @staticmethod
    def _esc(part: str) -> str:
        """Percent-escape the separators `_mkey` joins on, so the joined string is a FAITHFUL encoding.

        Without this, "/" and ":" are legal inside a namespace element and inside a key while also being
        the delimiters, so distinct addresses collapsed onto one id. MEASURED against LangGraph's own
        InMemoryStore, which keeps both pairs apart:

            put(("a","b"), "k", A) then put(("a/b",), "k", B)   -> ours returned B for BOTH
            put(("u1",), "b::k", A) then put(("u1::b",), "k", B) -> ours returned B for BOTH

        The namespace is LangGraph's per-user boundary, so where element 0 is a user id that is one user
        reading and overwriting another's record through a drop-in replacement.

        Escaping is a no-op for any component containing none of `% / :` -- "notes" encodes to "notes" --
        so every store written before this change keeps resolving. Only the components that were already
        ambiguous move, and those were reading the wrong record anyway.
        """
        return str(part).replace("%", "%25").replace("/", "%2F").replace(":", "%3A")

    @staticmethod
    def _mkey(namespace: tuple[str, ...], key: str) -> str:
        e = InspeximusStore._esc
        return "lg::" + "/".join(e(p) for p in namespace) + "::" + e(key)

    @staticmethod
    def _addr(rec) -> tuple:
        """The address a record actually holds, read from the structured fields every put writes.

        NOT the joined `mkey`. That string is lossy, and -- decisively -- it CHANGED when escaping was
        introduced, while the records already on disk did not. Matching on it made every legacy record
        whose namespace or key contained "/" or ":" invisible: measured, get() returned None and
        forget_subject reported erased:0 while the record stayed active and a certificate was still
        issued. Rewriting those records to the new string is not available either -- it breaks their
        write receipts (verify_writes: "stored content no longer matches its write receipt"), which is
        the one thing a tamper-evident store must never do to its own data.

        `lg_ns` and `lg_key` are exact, were always written, and are identical on both sides of the
        boundary. Reading identity from them makes the encoding change invisible to existing stores.
        """
        m = rec.get("meta") or {}
        return (tuple(m.get("lg_ns") or ()), m.get("lg_key"))

    def _rows_for(self, namespace, key):
        want = (tuple(namespace), key)
        return [r for r in self.store.items if InspeximusStore._addr(r) == want]

    def _active(self, namespace, key):
        rows = [r for r in self._rows_for(namespace, key) if r.get("status") == "active"]
        return rows[-1] if rows else None

    def _to_item(self, rec) -> Item:
        m = rec.get("meta") or {}
        return Item(value=m.get("value", {}), key=m.get("lg_key", ""),
                    namespace=tuple(m.get("lg_ns", ())), created_at=_dt(rec.get("ts", 0)),
                    updated_at=_dt(rec.get("ts", 0)))

    def batch(self, ops) -> list:
        results: list = []
        for op in ops:
            if isinstance(op, GetOp):
                rec = self._active(op.namespace, op.key)
                results.append(self._to_item(rec) if rec else None)
            elif isinstance(op, PutOp):
                mk = self._mkey(op.namespace, op.key)
                if op.value is None:                                   # LangGraph convention: value=None deletes
                    ids = [r["id"] for r in self._rows_for(op.namespace, op.key)
                           if r.get("status") == "active"]
                    if ids:
                        self.store.forget(ids=ids)
                    if not self.prune_empty_namespaces:
                        # The value is erased; only the namespace name survives, as a marker carrying
                        # no value at all. That is what lets list_namespaces match the reference after
                        # a delete without keeping any of the deleted content.
                        nsk = "lgns::" + "/".join(InspeximusStore._esc(p) for p in op.namespace)
                        if not any((r.get("meta") or {}).get("nskey") == nsk for r in self.store.items):
                            self.store.remember("lg namespace " + "/".join(op.namespace), key=nsk,
                                                tags=["_langgraph"],
                                                source={"doc": "lg::" + "::".join(op.namespace)},
                                                meta={"nskey": nsk, "lg_ns": list(op.namespace)})
                else:
                    # The NAMESPACE is LangGraph's per-user boundary — ("users", "u1") — so it is the
                    # subject an erasure request names. Without it a DSAR for u1 matched zero records.
                    # "::" not "/": _canon_source keeps only the host of a path-shaped id, so "users/u1" and
                    # "users/u2" both resolve to "users" and every per-user erasure is refused as ambiguous.
                    # A path-shaped subject is a collision by construction; this separator survives.
                    self.store.remember((op.key + " " + json.dumps(op.value, ensure_ascii=False, sort_keys=True))[:2000],
                                        key=mk, object=json.dumps(op.value, sort_keys=True),
                                        source={"doc": "lg::" + "::".join(op.namespace)},
                                        meta={"mkey": mk, "lg_ns": list(op.namespace), "lg_key": op.key,
                                              "value": op.value})
                results.append(None)
            elif isinstance(op, SearchOp):
                # Prefix on the SEGMENTS, not on the joined string. A string prefix does not respect the
                # delimiter: "lg::user1" is a prefix of "lg::user10::notes", so a search scoped to user1
                # returned user10's records. MEASURED -- the reference InMemoryStore returns ['user1'],
                # ours returned ['user1', 'user10'] -- and namespace element 0 is routinely the tenant.
                pref = list(op.namespace_prefix)
                pool = [r for r in self.store.items if r.get("status") == "active"
                        and not (r.get("meta") or {}).get("nskey")
                        and (r.get("meta") or {}).get("lg_key") is not None
                        and list((r.get("meta") or {}).get("lg_ns") or ())[:len(pref)] == pref]
                if op.query:
                    self.store.refresh()                      # see what a peer process wrote (2.28.0)
                    ranked = self.store.recall(op.query, k=op.limit + op.offset + 10)
                    order = {h["id"]: i for i, h in enumerate(ranked)}
                    pool = [r for r in pool if r["id"] in order]
                    pool.sort(key=lambda r: order[r["id"]])
                    scored = [(r, 1.0 / (1 + order[r["id"]])) for r in pool]
                else:
                    scored = [(r, None) for r in pool]
                page = scored[op.offset: op.offset + op.limit]
                results.append([SearchItem(namespace=tuple((r.get("meta") or {}).get("lg_ns", ())),
                                           key=(r.get("meta") or {}).get("lg_key", ""),
                                           value=(r.get("meta") or {}).get("value", {}),
                                           created_at=_dt(r.get("ts", 0)), updated_at=_dt(r.get("ts", 0)),
                                           score=score) for r, score in page])
            elif isinstance(op, ListNamespacesOp):
                # This used to apply only offset/limit and ignore the op's match_conditions and
                # max_depth, so `list_namespaces(prefix=("org",))` returned every namespace in the
                # store. The parity audit never scripted this operation, so "drop-in BaseStore"
                # passed while a real caller filtering by prefix would silently get the wrong set.
                seen = []
                for r in self.store.items:
                    if r.get("status") != "active":
                        continue
                    m = r.get("meta") or {}
                    if self.prune_empty_namespaces and m.get("nskey"):
                        continue                       # marker-only namespace: pruned mode hides it
                    ns = tuple(m.get("lg_ns", ()))
                    if ns and ns not in seen:
                        seen.append(ns)

                def _matches(ns, cond):
                    path = tuple(cond.path)
                    part = ns[:len(path)] if cond.match_type == "prefix" else ns[-len(path):]
                    if len(part) != len(path):
                        return False
                    # "*" is a single-segment wildcard in a NameSpacePath.
                    return all(p == "*" or p == n for p, n in zip(path, part))

                for cond in (op.match_conditions or ()):
                    seen = [ns for ns in seen if _matches(ns, cond)]

                if op.max_depth is not None:
                    truncated = []
                    for ns in seen:                       # truncate, then dedupe: two deep namespaces
                        t = ns[:op.max_depth]              # sharing a prefix collapse into one entry
                        if t not in truncated:
                            truncated.append(t)
                    seen = truncated

                # Sorted before slicing: the reference returns namespaces in sorted order, so with a
                # limit an unsorted list hands back a different subset for the same query.
                seen.sort()
                results.append(seen[op.offset: op.offset + op.limit])
            else:
                results.append(None)
        return results

    async def abatch(self, ops) -> list:
        return self.batch(ops)

    def erase_namespace(self, namespace: tuple[str, ...], request_id: str | None = None,
                        include_children: bool = False) -> dict:
        """Erase exactly the records at this namespace, resolved STRUCTURALLY. Use this for a DSAR.

        WHY THIS EXISTS, stated plainly because the alternative looks like it works. The per-record
        `source.doc` is `"lg::" + "::".join(namespace)`, and that join is lossy: `("a","b")` and
        `("a::b",)` produce the SAME subject string, so `store.forget_subject("lg::a::b")` hard-deletes
        both -- measured, 2 of 2. Erasure is irreversible, so that is the worst direction to be loose in.

        The obvious fix -- escape the components in `source.doc` too -- is NOT available, and this is the
        finding that shaped this method. It would change the subject string for every record already on
        disk, so a DSAR for a namespace containing "/" or ":" would match nothing: measured, erased:0
        with the record left active and an erasure certificate still issued. Rewriting those records to
        the new string is worse again: it breaks their write receipts (`verify_writes` -> "stored content
        no longer matches its write receipt"), i.e. a tamper-evident store forging its own evidence.

        So the subject string stays legacy-compatible and coarse, and THIS is the precise path: it
        resolves ids from the structured `lg_ns` every record carries, which is exact, has no delimiter,
        and reads the same on both sides of the encoding change. `include_children=True` also takes
        deeper namespaces under this one (`("users","u1","notes")` under `("users","u1")`).

        Returns forget()'s result: {forgotten, ids, tombstones, ...}.
        """
        want = tuple(namespace)
        n = len(want)
        ids = [r["id"] for r in self.store.items
               if r.get("status") == "active"
               and (tuple((r.get("meta") or {}).get("lg_ns") or ())[:n] == want
                    if include_children else
                    tuple((r.get("meta") or {}).get("lg_ns") or ()) == want)]
        if not ids:
            return {"forgotten": 0, "ids": [], "tombstones": 0}
        return self.store.forget(ids=ids, request_id=request_id, basis="erase_namespace")

    # ── inspeximus-only bonus: the history a plain KV store discards ──
    def history(self, namespace: tuple[str, ...], key: str) -> list[dict]:
        """Every value this (namespace, key) has held, oldest-first — including superseded ones the built-in
        InMemoryStore would have overwritten and lost. Backed by inspeximus's bi-temporal supersession ledger."""
        rows = list(self._rows_for(namespace, key))
        rows.sort(key=lambda r: r.get("valid_from", r.get("ts", 0)))
        return [(r.get("meta") or {}).get("value") for r in rows]


class InspeximusSaver(BaseCheckpointSaver):
    """LangGraph `BaseCheckpointSaver` backed by inspeximus — the THREAD-STATE half of LangGraph memory (InspeximusStore is
    the long-term half). Persists checkpoints + pending writes so a graph can resume, with the SAME contract as
    SqliteSaver/PostgresSaver, but in a single zero-dependency inspeximus JSON file (no DB, no server). Checkpoints and
    writes are stored as inspeximus records (payloads serialized via LangGraph's own serde, base64 in meta), tagged
    `_langgraph` so they never pollute normal recall.

        from inspeximus.integrations.langgraph import InspeximusSaver
        graph = builder.compile(checkpointer=InspeximusSaver(path="threads.json"))

    Async methods delegate to the sync ones (a local file store has no real I/O concurrency to exploit); fine for
    single-process agents. Importing this module imports LangGraph — opt-in; `import inspeximus` never pulls it in."""

    def __init__(self, path: str | None = None, store: Any = None, serde: Any = None):
        super().__init__(serde=serde)
        if store is None:
            from inspeximus import Inspeximus
            store = open_store(path, resolve=False)
        self.store = store

    @staticmethod
    def _cfg(config):
        c = (config or {}).get("configurable", {}) or {}
        return c.get("thread_id", ""), c.get("checkpoint_ns", ""), c.get("checkpoint_id")

    def _ckpts(self, thread=None, ns=None):
        rows = [r for r in self.store.items if r.get("status") == "active"
                and (r.get("meta") or {}).get("kind") == "lg_checkpoint"]
        if thread is not None:
            rows = [r for r in rows if r["meta"]["thread"] == thread and r["meta"]["ns"] == (ns or "")]
        rows.sort(key=lambda r: r.get("ts", 0))
        return rows

    def _tuple(self, rec) -> CheckpointTuple:
        m = rec["meta"]
        checkpoint = self.serde.loads_typed((m["ctype"], _ub(m["cblob"])))
        metadata = self.serde.loads_typed((m["mtype"], _ub(m["mblob"])))
        cid, thread, ns = m["cid"], m["thread"], m["ns"]
        writes = []
        for w in self.store.items:
            # ACTIVE only. A superseded row is a write that was replaced -- returning it as a pending
            # write is how re-putting the same write produced two. LangGraph's own conformance suite
            # caught it: test_put_writes_idempotent, "Expected exactly 1 write total, got 2".
            if w.get("status") != "active":
                continue
            wm = w.get("meta") or {}
            if (wm.get("kind") == "lg_write" and wm.get("thread") == thread
                    and wm.get("ns") == ns and wm.get("cid") == cid):
                writes.append((writes_sort_key(wm.get("task_path") or "", wm["task_id"], wm.get("idx") or 0),
                               (wm["task_id"], wm["channel"],
                                self.serde.loads_typed((wm["wtype"], _ub(wm["wblob"]))))))
        # get_tuple must return pending writes in writes_sort_key order, not the order they were put.
        # Live execution applies a super-step's task writes in that order, so an order-sensitive
        # reducer replaying ours would rebuild a different value than the run produced. Writes with
        # no task_path (graph input, update_state, Command updates) sort first, by task_id.
        # LangGraph's own conformance suite caught it: test_get_tuple_pending_writes_in_writes_sort_key_order.
        writes = [w for _, w in sorted(writes, key=lambda pair: pair[0])]
        cur = {"configurable": {"thread_id": thread, "checkpoint_ns": ns, "checkpoint_id": cid}}
        parent = m.get("parent")
        parent_cfg = ({"configurable": {"thread_id": thread, "checkpoint_ns": ns, "checkpoint_id": parent}}
                      if parent else None)
        return CheckpointTuple(cur, checkpoint, metadata, parent_cfg, writes or None)

    def put(self, config, checkpoint, metadata, new_versions):
        thread, ns, _ = self._cfg(config)
        cid = checkpoint["id"]
        parent = (config or {}).get("configurable", {}).get("checkpoint_id")
        ctype, cblob = self.serde.dumps_typed(checkpoint)
        mtype, mblob = self.serde.dumps_typed(dict(metadata))
        self.store.remember(
            f"lg checkpoint {thread}/{ns}/{cid}", key=f"lgckpt::{thread}::{ns}::{cid}", tags=["_langgraph"],
            source={"doc": f"lg::thread::{thread}"},
            meta={"kind": "lg_checkpoint", "thread": thread, "ns": ns, "cid": cid, "parent": parent,
                  "ctype": ctype, "cblob": _b(cblob), "mtype": mtype, "mblob": _b(mblob)})
        self.store._save()
        return {"configurable": {"thread_id": thread, "checkpoint_ns": ns, "checkpoint_id": cid}}

    def put_writes(self, config, writes, task_id, task_path=""):
        thread, ns, cid = self._cfg(config)
        for idx, (channel, value) in enumerate(writes):
            wtype, wblob = self.serde.dumps_typed(value)
            self.store.remember(
                f"lg write {thread}/{ns}/{cid}/{task_id}/{idx}",
                key=f"lgwrite::{thread}::{ns}::{cid}::{task_id}::{idx}", tags=["_langgraph"],
                source={"doc": f"lg::thread::{thread}"},
                meta={"kind": "lg_write", "thread": thread, "ns": ns, "cid": cid, "task_id": task_id,
                      "task_path": task_path, "idx": idx, "channel": channel, "wtype": wtype, "wblob": _b(wblob)})
        self.store._save()

    def get_tuple(self, config):
        thread, ns, cid = self._cfg(config)
        rows = self._ckpts(thread, ns)
        if not rows:
            return None
        rec = next((r for r in rows if r["meta"]["cid"] == cid), None) if cid else rows[-1]
        return self._tuple(rec) if rec else None

    def list(self, config, *, filter=None, before=None, limit=None):
        thread = (config or {}).get("configurable", {}).get("thread_id")
        ns = (config or {}).get("configurable", {}).get("checkpoint_ns", "") if config else None
        rows = self._ckpts(thread, ns) if thread is not None else self._ckpts()
        rows = list(reversed(rows))                                  # newest-first
        before_id = before["configurable"]["checkpoint_id"] if before else None
        seen_before = before_id is None
        n = 0
        for rec in rows:
            if before_id and not seen_before:
                if rec["meta"]["cid"] == before_id:
                    seen_before = True
                continue
            t = self._tuple(rec)
            if filter and not all((t.metadata or {}).get(k) == v for k, v in filter.items()):
                continue
            yield t
            n += 1
            if limit and n >= limit:
                break

    def delete_thread(self, thread_id):
        ids = [r["id"] for r in self.store.items
               if (r.get("meta") or {}).get("kind") in ("lg_checkpoint", "lg_write")
               and (r.get("meta") or {}).get("thread") == thread_id]
        if ids:
            self.store.forget(ids=ids)
            self.store._save()

    # async delegates (local file store: no real concurrency to exploit)
    async def aput(self, *a, **k):
        return self.put(*a, **k)

    async def aput_writes(self, *a, **k):
        return self.put_writes(*a, **k)

    async def aget_tuple(self, *a, **k):
        return self.get_tuple(*a, **k)

    async def alist(self, config, **k):
        for t in self.list(config, **k):
            yield t

    async def adelete_thread(self, thread_id):
        return self.delete_thread(thread_id)
