"""Exact shortest-path solver, optimised for speed in pure Python.

Reads the single case in /input (or $MAKEFUN_INPUT_DIR) and writes one
exact distance (or -1) per query to /output (or $MAKEFUN_OUTPUT_DIR).

Design, driven by the shape of the tests (reach at most 160,000, but up
to 60,000 edges and 50,000 queries, so parsing and per-query overhead
matter as much as the search itself):

- Parsing: the fixed input format (decimal integers separated by one
  space, LF line endings) is turned into a JSON array by translating
  separators to commas and feeding it to the C JSON scanner.  This
  measured about 1.9x faster than list(map(int, data.split())) on the
  large inputs, without paying the full json import cost.  Any surprise
  falls back to the split/map path.
- Queries are grouped by source (deduplicated as (s, t) pairs first
  when there are very many of them, which is exactly when they repeat);
  each distinct source is searched once, and the answers are scattered
  back over all queries with a C-level map.  When queries repeat a lot,
  the answer strings are cached per distinct pair as well.
- Edges are stored as single integers (w << NODE_BITS) | v in per-node lists
  (node ids are < 2^15).  Building that measured faster than (v, w)
  tuples, and decoding is a mask and a shift.  Heap entries are single
  integers too, (distance << NODE_BITS) | node, so the C heap compares plain
  ints instead of tuples.  All arithmetic is exact integer arithmetic;
  distances past 2^53 stay exact.
- The search stops as soon as every target of the source is settled,
  but only when the target set is small: with thousands of random
  targets the search must explore essentially the whole reach anyway,
  and the per-pop target lookup then costs more than it saves.
- When the largest edge weight is tiny (<= 128), a Dial bucket queue
  (dict of distance -> node list, with a small heap over the distances
  present) replaces the binary heap: most relaxations then cost a dict
  lookup and a list append instead of a heap push.  This measured
  about 1.6x faster on the many-ties shape (weights 0/1/2) and is not
  used for larger weights, where it loses.
- With very many sources, a fresh distance list of length N per source
  would dominate, so distances live in shared arrays guarded by an
  epoch (generation) array instead; no per-source O(N) work at all.
"""

import gc
import os
from itertools import repeat

# No reference cycles are created (lists/dicts/sets of ints and tuples),
# so refcounting alone reclaims everything; the cyclic collector would
# only add pauses.  Disabling it measured 5-10% faster end to end.
gc.disable()

try:
    from _heapq import heappush, heappop
except ImportError:  # pragma: no cover
    from heapq import heappush, heappop

# --- fast integer parsing -------------------------------------------------
try:
    import _json

    class _ScanCtx:
        object_hook = None
        object_pairs_hook = None
        parse_int = int
        parse_float = float
        strict = True
        memo = {}

        @staticmethod
        def parse_constant(s):
            raise ValueError(s)

    _scan = _json.make_scanner(_ScanCtx())
    _table = bytes.maketrans(b" \n", b",,")
except Exception:  # pragma: no cover
    _scan = None


def parse_ints(data):
    if _scan is not None:
        try:
            text = "[" + data.translate(_table).strip(b",").decode() + "]"
            return _scan(text, 0)[0]
        except Exception:
            pass
    return list(map(int, data.split()))


INF = 1 << 62
# Node ids are < 2^15, so an edge packs as (w << NODE_BITS) | v and a
# heap entry as (distance << NODE_BITS) | node; NODE_MASK decodes the id.
NODE_BITS = 15
NODE_MASK = (1 << NODE_BITS) - 1
# Stop a search early once its targets are settled only when there are
# at most this many of them (see module docstring).
EARLY_MAX_TARGETS = 256
# Use the Dial bucket queue when every edge weight is at most this.
DIAL_MAX_WEIGHT = 128
# Use epoch-guarded shared distance arrays when sources * N exceeds this.
EPOCH_MIN_PRODUCT = 2_000_000


def main():
    in_dir = os.environ.get("MAKEFUN_INPUT_DIR") or "/input"
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output"
    names = os.listdir(in_dir)
    name = names[0]
    for cand in names:
        if cand.endswith(".in"):
            name = cand
            break
    with open(in_dir.rstrip("/") + "/" + name, "rb") as fh:
        a = parse_ints(fh.read())

    n, m, q = a[0], a[1], a[2]
    base = 3 + 3 * m
    ss = a[base::2]
    ts = a[base + 1::2]

    if m == 0:
        text = "\n".join("0" if s == t else "-1" for s, t in zip(ss, ts))
    else:
        pairs = list(zip(ss, ts))
        groups = {}
        if q > 20000:
            # Very many queries: they must repeat heavily (the reach
            # bound leaves no room for that many distinct searches), so
            # deduplicate pairs before grouping.
            for s, t in set(pairs):
                groups.setdefault(s, set()).add(t)
        else:
            for s, t in pairs:
                groups.setdefault(s, set()).add(t)
        distinct_count = sum(map(len, groups.values()))

        answers = {}
        # Every query is s == t: no graph work at all.
        if all(len(tg) == 1 and s in tg for s, tg in groups.items()):
            for p in pairs:
                answers[p] = 0
        else:
            us = a[3:base:3]
            vs = a[4:base:3]
            ws = a[5:base:3]
            # map/list/repeat builds the empty adjacency lists in C.
            adj = list(map(list, repeat((), n)))
            for u, v, w in zip(us, vs, ws):
                adj[u].append((w << NODE_BITS) | v)
            del a, us, vs, ss, ts

            push = heappush
            pop = heappop
            if len(groups) * n > EPOCH_MIN_PRODUCT:
                # Many sources: shared distance array + epoch guard, so
                # no O(N) reset per source.
                dist = [0] * n
                epoch = [0] * n
                cur = 0
                for src, targets in groups.items():
                    if src in targets:
                        answers[(src, src)] = 0
                        targets.discard(src)
                        if not targets:
                            continue
                    if not adj[src]:
                        for t in targets:
                            answers[(src, t)] = -1
                        continue
                    cur += 1
                    epoch[src] = cur
                    dist[src] = 0
                    heap = [src]
                    rem = len(targets)
                    early = rem <= EARLY_MAX_TARGETS
                    while heap:
                        key = pop(heap)
                        d = key >> NODE_BITS
                        u = key & NODE_MASK
                        if d != dist[u]:
                            continue
                        if early and u in targets:
                            rem -= 1
                            if rem == 0:
                                break
                        for e in adj[u]:
                            v = e & NODE_MASK
                            nd = d + (e >> NODE_BITS)
                            if epoch[v] != cur:
                                epoch[v] = cur
                                dist[v] = nd
                                push(heap, (nd << NODE_BITS) | v)
                            elif nd < dist[v]:
                                dist[v] = nd
                                push(heap, (nd << NODE_BITS) | v)
                    for t in targets:
                        answers[(src, t)] = dist[t] if epoch[t] == cur else -1
            elif max(ws) <= DIAL_MAX_WEIGHT:
                # Tiny integer weights: Dial bucket queue.
                for src, targets in groups.items():
                    if src in targets:
                        answers[(src, src)] = 0
                        targets.discard(src)
                        if not targets:
                            continue
                    if not adj[src]:
                        for t in targets:
                            answers[(src, t)] = -1
                        continue
                    dist = [INF] * n
                    dist[src] = 0
                    buckets = {0: [src]}
                    # Bound once per source: the relaxation loop below
                    # does a bucket lookup per improved edge, and the
                    # attribute lookup on the dict would add up.
                    bget = buckets.get
                    heap = [0]
                    if len(targets) <= EARLY_MAX_TARGETS:
                        rem = len(targets)
                        while heap:
                            d = pop(heap)
                            bucket = bget(d)
                            if bucket is None:
                                continue
                            while bucket:
                                u = bucket.pop()
                                if d != dist[u]:
                                    continue
                                if u in targets:
                                    rem -= 1
                                    if rem == 0:
                                        break
                                for e in adj[u]:
                                    v = e & NODE_MASK
                                    nd = d + (e >> NODE_BITS)
                                    if nd < dist[v]:
                                        dist[v] = nd
                                        b = bget(nd)
                                        if b is None:
                                            buckets[nd] = [v]
                                            push(heap, nd)
                                        else:
                                            b.append(v)
                            if rem == 0:
                                break
                            del buckets[d]
                    else:
                        while heap:
                            d = pop(heap)
                            bucket = bget(d)
                            if bucket is None:
                                continue
                            while bucket:
                                u = bucket.pop()
                                if d != dist[u]:
                                    continue
                                for e in adj[u]:
                                    v = e & NODE_MASK
                                    nd = d + (e >> NODE_BITS)
                                    if nd < dist[v]:
                                        dist[v] = nd
                                        b = bget(nd)
                                        if b is None:
                                            buckets[nd] = [v]
                                            push(heap, nd)
                                        else:
                                            b.append(v)
                            del buckets[d]
                    for t in targets:
                        dt = dist[t]
                        answers[(src, t)] = dt if dt < INF else -1
            else:
                # General case: binary-heap Dijkstra per distinct source.
                for src, targets in groups.items():
                    if src in targets:
                        answers[(src, src)] = 0
                        targets.discard(src)
                        if not targets:
                            continue
                    if not adj[src]:
                        for t in targets:
                            answers[(src, t)] = -1
                        continue
                    dist = [INF] * n
                    dist[src] = 0
                    heap = [src]
                    settled = bytearray(n)
                    if len(targets) <= EARLY_MAX_TARGETS:
                        rem = len(targets)
                        while heap:
                            key = pop(heap)
                            d = key >> NODE_BITS
                            u = key & NODE_MASK
                            if settled[u]:
                                continue
                            settled[u] = 1
                            if u in targets:
                                rem -= 1
                                if rem == 0:
                                    break
                            for e in adj[u]:
                                v = e & NODE_MASK
                                if settled[v]:
                                    continue
                                nd = d + (e >> NODE_BITS)
                                if nd < dist[v]:
                                    dist[v] = nd
                                    push(heap, (nd << NODE_BITS) | v)
                    else:
                        while heap:
                            key = pop(heap)
                            d = key >> NODE_BITS
                            u = key & NODE_MASK
                            if settled[u]:
                                continue
                            settled[u] = 1
                            for e in adj[u]:
                                v = e & NODE_MASK
                                if settled[v]:
                                    continue
                                nd = d + (e >> NODE_BITS)
                                if nd < dist[v]:
                                    dist[v] = nd
                                    push(heap, (nd << NODE_BITS) | v)
                    for t in targets:
                        dt = dist[t]
                        answers[(src, t)] = dt if dt < INF else -1

        if q > 4 * distinct_count:
            # Heavy repetition: cache the rendered string per pair too.
            rendered = {p: str(v) for p, v in answers.items()}
            text = "\n".join(map(rendered.__getitem__, pairs))
        else:
            text = "\n".join(map(str, map(answers.__getitem__, pairs)))

    out_name = name[:-3] + ".out" if name.endswith(".in") else name + ".out"
    out_path = out_dir.rstrip("/") + "/" + out_name
    try:
        fh = open(out_path, "wb")
    except FileNotFoundError:
        os.makedirs(out_dir, exist_ok=True)
        fh = open(out_path, "wb")
    with fh:
        fh.write(text.encode())
        fh.write(b"\n")


if __name__ == "__main__":
    main()
