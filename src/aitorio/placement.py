"""Placement: naive grid, sequence-pair + simulated annealing, Pareto (W4)."""
from __future__ import annotations

import math
import random
from dataclasses import dataclass

from .config import Config
from .model import BlockInstance, Placement, PlacementBlock, Plan


@dataclass
class EdgeSpec:
    item: str
    src_node: str
    sink_node: str
    rate: float
    weight: float


@dataclass
class PlacementContext:
    blocks: list[BlockInstance]
    dims: list[tuple[int, int]]  # inflated w,h
    real_dims: list[tuple[int, int]]
    nodes: dict[str, list[int]]
    edges: list[EdgeSpec]
    inp_local: list[dict[str, tuple[int, int]]]
    out_local: list[dict[str, tuple[int, int]]]


def build_context(blocks: list[BlockInstance], plan: Plan, cfg: Config) -> PlacementContext:
    gap = cfg.place.gap
    dims = [(b.width + gap, b.height + gap) for b in blocks]
    real = [(b.width, b.height) for b in blocks]
    nodes: dict[str, list[int]] = {}
    for i, b in enumerate(blocks):
        nodes.setdefault(f"node:{b.recipe}", []).append(i)
    inp_local: list[dict[str, tuple[int, int]]] = []
    out_local: list[dict[str, tuple[int, int]]] = []
    for b in blocks:
        im, om = {}, {}
        for p in b.ports:
            if p.role == "input":
                im[p.item] = (p.x, p.y)
            else:
                om[p.item] = (p.x, p.y)
        inp_local.append(im)
        out_local.append(om)
    edges: list[EdgeSpec] = []
    for e in plan.edges:
        if e.sink.startswith("backpressure:"):
            # Dead-end surplus does not pull the producing block toward the edge.
            continue
        if e.source.startswith("supplied:") or e.sink.startswith("product:") or e.sink.startswith("sink:"):
            # terminals are peripheral; approximate with a fixed anchor later
            src_node = e.source
            sink_node = e.sink
        else:
            src_node, sink_node = e.source, e.sink
        w = plan.values.get(e.item, 1.0) * e.rate
        edges.append(EdgeSpec(e.item, src_node, sink_node, e.rate, w))
    return PlacementContext(blocks, dims, real, nodes, edges, inp_local, out_local)


def _coords_from_sequence_pair(order_plus: list[int], order_minus: list[int],
                               dims: list[tuple[int, int]]):
    n = len(order_plus)
    pos_minus = {b: i for i, b in enumerate(order_minus)}
    x = [0] * n
    y = [0] * n
    # process in plus order: all constraints go from earlier to later in plus
    for bi, b in enumerate(order_plus):
        # incoming constraints from earlier a
        for ai in range(bi):
            a = order_plus[ai]
            if pos_minus[a] < pos_minus[b]:
                # a left of b
                x[b] = max(x[b], x[a] + dims[a][0])
            else:
                y[b] = max(y[b], y[a] + dims[a][1])
    return x, y


def _bbox(x, y, dims, real=False):
    if not x:
        return 0, 0, 0, 0
    minx = min(x)
    miny = min(y)
    maxx = max(x[i] + dims[i][0] for i in range(len(x)))
    maxy = max(y[i] + dims[i][1] for i in range(len(x)))
    return minx, miny, maxx, maxy


def _evaluate_placement(x, y, ctx: PlacementContext, lam: float, refs: tuple[float, float]):
    area_ref, transport_ref = refs
    minx, miny, maxx, maxy = _bbox(x, y, ctx.real_dims)
    area = max(1, (maxx - minx) * (maxy - miny))
    # HPWL over edges using real port positions
    transport = 0.0
    for e in ctx.edges:
        pts = []
        if e.src_node in ctx.nodes:
            for bi in ctx.nodes[e.src_node]:
                if e.item in ctx.out_local[bi]:
                    lx, ly = ctx.out_local[bi][e.item]
                    pts.append((x[bi] + lx, y[bi] + ly))
        else:
            pts.append((minx, (miny + maxy) // 2))
        if e.sink_node in ctx.nodes:
            for bi in ctx.nodes[e.sink_node]:
                if e.item in ctx.inp_local[bi]:
                    lx, ly = ctx.inp_local[bi][e.item]
                    pts.append((x[bi] + lx, y[bi] + ly))
        else:
            pts.append((maxx, (miny + maxy) // 2))
        if len(pts) >= 2:
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            transport += e.weight * ((max(xs) - min(xs)) + (max(ys) - min(ys)))
    w = maxx - minx
    h = maxy - miny
    aspect = abs(w - h) / max(w, h, 1)
    j = area / max(area_ref, 1) + lam * transport / max(transport_ref, 1e-9) + 0.05 * aspect
    breakdown = {
        "area": area,
        "area_norm": area / max(area_ref, 1),
        "transport": transport,
        "transport_norm": transport / max(transport_ref, 1e-9),
        "aspect": aspect,
        "J": j,
    }
    return j, breakdown


def _initial_orders(n: int):
    plus = list(range(n))
    minus = list(range(n))
    return plus, minus


def naive_placement(blocks: list[BlockInstance], plan: Plan, cfg: Config) -> Placement:
    """PLC-00 topological placement v0: one block per row (a single column).

    Deliberately unoptimised — the plan explicitly allows the baseline to be large;
    simulated annealing then folds it into a compact 2D packing.
    """
    ctx = build_context(blocks, plan, cfg)
    n = len(blocks)
    order = _topo_block_order(blocks, plan)
    ch = max((d[1] for d in ctx.dims), default=1)
    x, y = [0] * n, [0] * n
    for rank, i in enumerate(order):
        x[i] = 0
        y[i] = rank * ch
    minx, miny, maxx, maxy = _bbox(x, y, ctx.real_dims)
    area = max(1, (maxx - minx) * (maxy - miny))
    _, br = _evaluate_placement(x, y, ctx, 1.0, (area, 1.0))
    transport = br["transport"]
    j, br = _evaluate_placement(x, y, ctx, cfg.lam, (area, max(transport, 1e-9)))
    p = Placement(blocks=[], bbox={"min_x": minx, "min_y": miny, "max_x": maxx, "max_y": maxy,
                                  "width": maxx - minx, "height": maxy - miny, "area": area},
                  seed=cfg.seed, lambda_=cfg.lam, cost=round(j, 6),
                  cost_breakdown={k: round(v, 6) for k, v in br.items()}, method="naive")
    for i, b in enumerate(blocks):
        p.blocks.append(PlacementBlock(block_id=b.block_id, x=x[i], y=y[i], width=b.width, height=b.height))
    p.blocks.sort(key=lambda z: z.block_id)
    p._refs = (area, max(transport, 1e-9))  # type: ignore[attr-defined]
    return p


def _topo_block_order(blocks: list[BlockInstance], plan: Plan) -> list[int]:
    """Order blocks so producers come before consumers (then by block id)."""
    recipes = sorted({b.recipe for b in blocks})
    adj: dict[str, set[str]] = {r: set() for r in recipes}
    indeg: dict[str, int] = {r: 0 for r in recipes}
    for e in plan.edges:
        if e.source.startswith("node:") and e.sink.startswith("node:"):
            a = e.source[len("node:"):]
            b = e.sink[len("node:"):]
            if a in adj and b in adj and b not in adj[a]:
                adj[a].add(b)
                indeg[b] += 1
    import heapq as _hq

    ready = [r for r in recipes if indeg[r] == 0]
    _hq.heapify(ready)
    order: list[str] = []
    while ready:
        r = _hq.heappop(ready)
        order.append(r)
        for m in sorted(adj[r]):
            indeg[m] -= 1
            if indeg[m] == 0:
                _hq.heappush(ready, m)
    rank = {r: i for i, r in enumerate(order)}
    idx = list(range(len(blocks)))
    idx.sort(key=lambda i: (rank.get(blocks[i].recipe, 10**6), blocks[i].block_id))
    return idx


def _grid_sequence_pair(blocks: list[BlockInstance], n: int) -> tuple[list[int], list[int]]:
    order = sorted(range(n), key=lambda i: blocks[i].block_id)
    return _order_to_sequence_pair(order, n)


def _order_to_sequence_pair(order: list[int], n: int, cols: int | None = None) -> tuple[list[int], list[int]]:
    if cols is None:
        cols = max(1, math.ceil(math.sqrt(n)))
    rows: list[list[int]] = [order[r * cols:(r + 1) * cols] for r in range((n + cols - 1) // cols)]
    plus = [i for row in rows for i in row]
    minus = [i for row in reversed(rows) for i in row]
    return plus, minus


def _weight_matrix(blocks: list[BlockInstance], plan: Plan, ctx: PlacementContext):
    import numpy as np

    n = len(blocks)
    W = np.zeros((n, n), dtype=float)
    maxw = 1.0
    for spec in ctx.edges:
        if spec.src_node.startswith("node:") and spec.sink_node.startswith("node:"):
            a = spec.src_node[len("node:"):]
            bnode = spec.sink_node[len("node:"):]
            for i in ctx.nodes.get(a, []):
                for j in ctx.nodes.get(bnode, []):
                    W[i, j] += spec.weight
                    W[j, i] += spec.weight
                    maxw = max(maxw, spec.weight)
    by_recipe: dict[str, list[int]] = {}
    for i, blk in enumerate(blocks):
        by_recipe.setdefault(blk.recipe, []).append(i)
    for idxs in by_recipe.values():
        for p in range(len(idxs)):
            for q in range(p + 1, len(idxs)):
                W[idxs[p], idxs[q]] += 0.1 * maxw
                W[idxs[q], idxs[p]] += 0.1 * maxw
    return W


def _connectivity_order(blocks: list[BlockInstance], plan: Plan, ctx: PlacementContext) -> list[int]:
    import numpy as np

    n = len(blocks)
    W = _weight_matrix(blocks, plan, ctx)
    deg = W.sum(axis=1)
    L = np.diag(deg) - W
    try:
        vals, vecs = np.linalg.eigh(L)
        fiedler = vecs[:, 1] if len(vals) > 1 else vecs[:, 0]
        order = list(np.argsort(fiedler))
    except Exception:
        order = sorted(range(n), key=lambda i: blocks[i].block_id)
    return [int(i) for i in order]


def _qap_order(blocks: list[BlockInstance], plan: Plan, ctx: PlacementContext, cols: int) -> list[int]:
    """Greedy quadratic assignment: most-connected blocks first, cells chosen to minimise distance."""
    n = len(blocks)
    if n == 0:
        return []
    W = _weight_matrix(blocks, plan, ctx)
    rows = (n + cols - 1) // cols
    cells = [(r, c) for r in range(rows) for c in range(cols)]
    deg = W.sum(axis=1)
    start = int(max(range(n), key=lambda i: (deg[i], -i)))
    occupied: dict[int, tuple[int, int]] = {start: cells[0]}
    free = set(range(1, n))
    remaining = set(range(n)) - {start}
    while remaining:
        best = None
        for cand in sorted(remaining):
            for ci in sorted(free):
                cx, cy = cells[ci]
                cost = 0.0
                for nb, (px, py) in occupied.items():
                    w = W[cand, nb]
                    if w > 0:
                        cost += w * (abs(cx - px) + abs(cy - py))
                key = (cost, blocks[cand].block_id, ci)
                if best is None or key < best[0]:
                    best = (key, cand, ci)
        assert best is not None
        _, cand, ci = best
        occupied[cand] = cells[ci]
        free.discard(ci)
        remaining.discard(cand)
    cell_index = {b: cells.index(pos) for b, pos in occupied.items()}
    return sorted(occupied.keys(), key=lambda b: cell_index[b])


def _best_initial(blocks, plan, ctx, lam, refs, coordinates):
    n = len(blocks)
    cols_base = max(3, int(math.ceil(math.sqrt(n))))
    cols_range = sorted({max(2, cols_base + d) for d in (-3, -2, -1, 0, 1, 2, 3, 4)})
    orders = [sorted(range(n), key=lambda i: blocks[i].block_id),
              _topo_block_order(blocks, plan),
              _connectivity_order(blocks, plan, ctx)]
    for cols in cols_range:
        orders.append(_qap_order(blocks, plan, ctx, cols))
        orders.append(list(reversed(_qap_order(blocks, plan, ctx, cols))))
    candidates = []
    for order in orders:
        for cols in cols_range:
            plus, minus = _order_to_sequence_pair(order, n, cols)
            x, y = coordinates(plus, minus, ctx.dims)
            j, br = _evaluate_placement(x, y, ctx, lam, refs)
            candidates.append((j, plus, minus, br))
    candidates.sort(key=lambda c: c[0])
    j, plus, minus, br = candidates[0]
    return plus, minus, j, br


def anneal(blocks: list[BlockInstance], plan: Plan, cfg: Config, lam: float,
           refs: tuple[float, float], seed: int) -> tuple[Placement, float]:
    ctx = build_context(blocks, plan, cfg)
    n = len(blocks)
    if n == 0:
        return Placement(method="sa"), 0.0
    rng = random.Random(seed)
    coordinates = _coords_from_sequence_pair
    if cfg.place.production_corridor:
        from .production_zones import zoned_coordinates

        coordinates = zoned_coordinates(blocks, ctx.dims, cfg.place.production_corridor)
    plus, minus, cur_j, cur_br = _best_initial(blocks, plan, ctx, lam, refs, coordinates)
    x, y = coordinates(plus, minus, ctx.dims)
    best = (list(plus), list(minus), cur_j, cur_br)
    # budget scales inversely with n^2 (sequence pair evaluation is O(n^2))
    budget = max(400, min(cfg.place.sa_iterations, 6_000_000 // max(1, n * n)))
    t0 = max(0.05, cur_j)
    t_end = 0.005
    for it in range(budget):
        frac = it / max(1, budget - 1)
        temp = t0 * (t_end / t0) ** frac
        new_plus, new_minus = list(plus), list(minus)
        r = rng.random()
        if r < 0.4:
            i, j = rng.randrange(n), rng.randrange(n)
            if i == j:
                continue
            new_plus[i], new_plus[j] = new_plus[j], new_plus[i]
        elif r < 0.8:
            i, j = rng.randrange(n), rng.randrange(n)
            if i == j:
                continue
            new_minus[i], new_minus[j] = new_minus[j], new_minus[i]
        else:
            seq = new_plus if rng.random() < 0.5 else new_minus
            src = rng.randrange(n)
            dst = rng.randrange(n)
            if src == dst:
                continue
            val = seq.pop(src)
            seq.insert(dst, val)
        nx, ny = coordinates(new_plus, new_minus, ctx.dims)
        nj, nbr = _evaluate_placement(nx, ny, ctx, lam, refs)
        if nj <= cur_j or rng.random() < math.exp(-(nj - cur_j) / max(temp, 1e-9)):
            plus, minus, cur_j, cur_br = new_plus, new_minus, nj, nbr
            x, y = nx, ny
            if nj < best[2]:
                best = (list(plus), list(minus), nj, nbr)
    bp, bm, bj, bbr = best
    x, y = coordinates(bp, bm, ctx.dims)
    minx, miny, maxx, maxy = _bbox(x, y, ctx.real_dims)
    p = Placement(
        blocks=[], bbox={"min_x": minx, "min_y": miny, "max_x": maxx, "max_y": maxy,
                         "width": maxx - minx, "height": maxy - miny,
                         "area": max(0, (maxx - minx) * (maxy - miny))},
        seed=seed, lambda_=lam, cost=round(bj, 6),
        cost_breakdown={k: round(v, 6) for k, v in bbr.items()}, method="sa")
    for i, b in enumerate(blocks):
        p.blocks.append(PlacementBlock(block_id=b.block_id, x=x[i], y=y[i], width=b.width, height=b.height))
    p.blocks.sort(key=lambda z: z.block_id)
    return p, bj


def pareto(blocks: list[BlockInstance], plan: Plan, cfg: Config, refs: tuple[float, float]):
    points: list[dict] = []
    for lam in cfg.place.pareto_lambdas:
        p, j = anneal(blocks, plan, cfg, lam, refs, cfg.seed + int(lam * 1000))
        if cfg.place.compact and not cfg.place.production_corridor:
            p = compact_placement(blocks, p, cfg, refs)
            j = p.cost
        br = p.cost_breakdown
        area = int(br.get("area") or 0)
        transport = round(float(br.get("transport") or 0.0), 6)
        points.append({"lambda": lam, "J": round(j, 6), "area": area,
                       "transport": transport, "seed": p.seed, "method": p.method})
    # dedup + nondominated (minimize area, transport)
    uniq: list[dict] = []
    for pt in sorted(points, key=lambda z: (z["area"], z["transport"], z["lambda"])):
        if not any(abs(pt["area"] - u["area"]) <= 1 and abs(pt["transport"] - u["transport"]) <= 1e-6
                   for u in uniq):
            uniq.append(pt)
    front: list[dict] = []
    for a in uniq:
        dominated = False
        for b in uniq:
            if b is a:
                continue
            if (b["area"] <= a["area"] and b["transport"] <= a["transport"]
                    and (b["area"] < a["area"] or b["transport"] < a["transport"])):
                dominated = True
                break
        if not dominated:
            front.append(a)
    return {"schema_version": "aitorio/1.0", "points": points, "front": front}


def compact_placement(blocks: list[BlockInstance], placement: Placement, cfg: Config,
                      refs: tuple[float, float] | None = None) -> Placement:
    """Slide blocks left/up and collapse empty rows/columns (deterministic).

    Blocks keep ``place.gap`` tiles of routing channel between them; no ports
    move relative to their block, so routing sees a valid, overlap-free layout.
    """
    if not blocks:
        return placement
    by_id = {b.block_id: b for b in blocks}
    pos = {pb.block_id: [pb.x, pb.y] for pb in placement.blocks}
    dims = {b.block_id: (b.width, b.height) for b in blocks}
    ids = sorted(by_id)
    base_spacing = max(0, int(cfg.place.gap))
    rowbus_ids = {b.block_id for b in blocks
                  if str(b.template).startswith("parallel|rowbus|")}
    compact_ids = {b.block_id for b in blocks
                   if str(b.template).startswith(("parallel|rowbus|", "parallel|sides|"))}

    def spacing_between(a: str, b: str) -> int:
        # Row-bus blocks only need one routing lane between their facing
        # stubs; keep the configured gap for every other pair.
        if a in rowbus_ids and b in rowbus_ids:
            return 0
        if a in compact_ids and b in compact_ids:
            return min(base_spacing, 1)
        return base_spacing

    for _ in range(8):
        changed = False
        # left: the block with the smallest current x moves first.  The nearest
        # left neighbour that shares a row sets the lower bound.
        for a in sorted(ids, key=lambda z: (pos[z][0], pos[z][1], z)):
            nx = 0
            for b in ids:
                if b == a:
                    continue
                if pos[b][0] + dims[b][0] <= pos[a][0]:
                    spacing = spacing_between(a, b)
                    ay, ah = pos[a][1], dims[a][1]
                    by, bh = pos[b][1], dims[b][1]
                    if not (ay + ah + spacing <= by or by + bh + spacing <= ay):
                        nx = max(nx, pos[b][0] + dims[b][0] + spacing)
            if nx < pos[a][0]:
                pos[a][0] = nx
                changed = True
        # up
        for a in sorted(ids, key=lambda z: (pos[z][1], pos[z][0], z)):
            ny = 0
            for b in ids:
                if b == a:
                    continue
                if pos[b][1] + dims[b][1] <= pos[a][1]:
                    spacing = spacing_between(a, b)
                    ax, aw = pos[a][0], dims[a][0]
                    bx, bw = pos[b][0], dims[b][0]
                    if not (ax + aw + spacing <= bx or bx + bw + spacing <= ax):
                        ny = max(ny, pos[b][1] + dims[b][1] + spacing)
            if ny < pos[a][1]:
                pos[a][1] = ny
                changed = True
        if not changed:
            break
    # normalise origin to zero
    minx = min(pos[i][0] for i in ids)
    miny = min(pos[i][1] for i in ids)
    for i in ids:
        pos[i][0] -= minx
        pos[i][1] -= miny
    # recompute bbox + cost from real dimensions
    xs = [(pos[i][0], dims[i][0]) for i in ids]
    ys = [(pos[i][1], dims[i][1]) for i in ids]
    minx = min(x for x, _ in xs)
    miny = min(y for y, _ in ys)
    maxx = max(x + w for x, w in xs)
    maxy = max(y + h for y, h in ys)
    area = max(0, (maxx - minx) * (maxy - miny))
    area_ref: float
    transport_ref: float
    if refs is None:
        area_ref, transport_ref = float(max(area, 1)), 1.0
    else:
        area_ref, transport_ref = refs
    breakdown = dict(placement.cost_breakdown)
    breakdown.update({
        "area": area,
        "area_norm": area / max(area_ref, 1),
        "transport_norm": float(breakdown.get("transport", 0.0)) / max(transport_ref, 1e-9),
        "J": area / max(area_ref, 1)
        + placement.lambda_ * float(breakdown.get("transport", 0.0)) / max(transport_ref, 1e-9),
        "compacted": 1.0,
    })
    out = placement.model_copy(update={
        "blocks": [PlacementBlock(block_id=i, x=pos[i][0], y=pos[i][1],
                                  width=dims[i][0], height=dims[i][1]) for i in ids],
        "bbox": {"min_x": minx, "min_y": miny, "max_x": maxx, "max_y": maxy,
                 "width": maxx - minx, "height": maxy - miny, "area": area},
        "cost": round(breakdown["J"], 6),
        "cost_breakdown": {k: round(v, 6) for k, v in breakdown.items()},
    })
    return out


def layout_stacked_sides_chain(blocks: list[BlockInstance], placement: Placement,
                               plan: Plan, cfg: Config,
                               refs: tuple[float, float] | None = None) -> Placement:
    """Stack side-bus producer blocks left and place the consumer row right."""
    side = sorted([b for b in blocks if str(b.template).startswith("parallel|sides|")],
                  key=lambda b: b.block_id)
    others = [b for b in blocks if not str(b.template).startswith("parallel|sides|")]
    if len(side) >= 2 and len(others) == 1:
        by_recipe = {b.recipe: b for b in side}
        node_recipes = {n.recipe for n in plan.nodes}
        consumer = others[0]
        feeds_consumer = True
        if consumer.recipe in node_recipes:
            for edge in plan.edges:
                if edge.sink == f"node:{consumer.recipe}" and edge.source.startswith("node:"):
                    src_recipe = edge.source[len("node:"):]
                    if src_recipe in node_recipes and src_recipe not in by_recipe:
                        feeds_consumer = False
        if feeds_consumer:
            pos: dict[str, tuple[int, int]] = {}
            y = 0
            for b in side:
                pos[b.block_id] = (0, y)
                y += b.height
            cx = max(b.width for b in side) + 2
            pos[consumer.block_id] = (cx, 0)
            dims = {b.block_id: (b.width, b.height) for b in blocks}
            maxx = max(pos[i][0] + dims[i][0] for i in pos)
            maxy = max(pos[i][1] + dims[i][1] for i in pos)
            area = maxx * maxy
            breakdown = dict(placement.cost_breakdown)
            if refs is not None:
                area_ref, transport_ref = refs
                breakdown.update({
                    "area": area,
                    "area_norm": area / max(area_ref, 1),
                    "transport_norm": float(breakdown.get("transport", 0.0)) / max(transport_ref, 1e-9),
                    "J": area / max(area_ref, 1)
                    + placement.lambda_ * float(breakdown.get("transport", 0.0)) / max(transport_ref, 1e-9),
                })
            return placement.model_copy(update={
                "blocks": [PlacementBlock(block_id=b.block_id, x=pos[b.block_id][0],
                                          y=pos[b.block_id][1], width=b.width, height=b.height)
                           for b in sorted(blocks, key=lambda b: b.block_id)],
                "bbox": {"min_x": 0, "min_y": 0, "max_x": maxx, "max_y": maxy,
                         "width": maxx, "height": maxy, "area": area},
                "cost": round(breakdown.get("J", placement.cost), 6),
                "cost_breakdown": {k: round(v, 6) for k, v in breakdown.items()},
            })
    return placement


def tune_side_row_offsets(blocks: list[BlockInstance], placement: Placement, cfg: Config,
                         refs: tuple[float, float] | None = None) -> Placement:
    """Choose vertical offsets for side-bus blocks to avoid left-port row clashes.

    For a row of ``parallel|sides|`` blocks, aligning west input ports of the
    same item across blocks lets the row share clean supply rows; collisions
    with different items on the same row are penalised.
    """
    side_ids = sorted(b.block_id for b in blocks
                      if str(b.template).startswith("parallel|sides|"))
    if len(side_ids) < 2:
        return placement
    by_id = {b.block_id: b for b in blocks}
    pos = {pb.block_id: [pb.x, pb.y] for pb in placement.blocks}
    dims = {b.block_id: (b.width, b.height) for b in blocks}
    order = sorted(side_ids, key=lambda bid: (pos[bid][0], bid))
    ports: dict[str, list[tuple[int, str]]] = {}
    for bid in order:
        ports[bid] = [(p.y, p.item) for p in by_id[bid].ports
                      if p.kind == "item" and p.role == "input" and p.side == "W"]
    spacing = min(max(0, int(cfg.place.gap)), 1)

    def ok(bid: str, ny: int) -> bool:
        x = pos[bid][0]
        w, h = dims[bid]
        for other in pos:
            if other == bid:
                continue
            ox, oy = pos[other]
            ow, oh = dims[other]
            h_sep = (x + w + spacing <= ox) or (ox + ow + spacing <= x)
            v_sep = (ny + h + spacing <= oy) or (oy + oh + spacing <= ny)
            if not (h_sep or v_sep):
                return False
        return True

    def score() -> tuple[int, int]:
        rows: dict[int, list[str]] = {}
        for bid in order:
            for py, item in ports[bid]:
                rows.setdefault(pos[bid][1] + py, []).append(item)
        clashes = 0
        aligned = 0
        for items in rows.values():
            counts: dict[str, int] = {}
            for it in items:
                counts[it] = counts.get(it, 0) + 1
            if len(counts) > 1:
                clashes += len(items) - 1
            elif len(items) > 1:
                aligned += len(items) - 1
        return clashes, -aligned

    for bid in order:
        cur_y = pos[bid][1]
        candidates = {cur_y}
        for other in order:
            if other == bid or pos[other][0] >= pos[bid][0]:
                continue
            for oy, item in ports[other]:
                for py, my_item in ports[bid]:
                    if my_item == item:
                        candidates.add(pos[other][1] + oy - py)
        best = None
        for ny in sorted(candidates, key=lambda v: (abs(v - cur_y), v)):
            if ny != cur_y and not ok(bid, ny):
                continue
            old = pos[bid][1]
            pos[bid][1] = ny
            sc = score()
            pos[bid][1] = old
            cand = (sc, abs(ny - cur_y), 1 if ny < 0 else 0, ny)
            if best is None or cand < best[0]:
                best = (cand, ny)
        if best is not None:
            pos[bid][1] = best[1]
    xs = [pos[i][0] for i in sorted(pos)]
    ys = [pos[i][1] for i in sorted(pos)]
    minx = min(xs)
    miny = min(ys)
    for i in pos:
        pos[i][0] -= minx
        pos[i][1] -= miny
    maxx = max(pos[i][0] + dims[i][0] for i in pos)
    maxy = max(pos[i][1] + dims[i][1] for i in pos)
    area = max(0, (maxx) * (maxy))
    return placement.model_copy(update={
        "blocks": [PlacementBlock(block_id=i, x=pos[i][0], y=pos[i][1],
                                  width=dims[i][0], height=dims[i][1]) for i in sorted(pos)],
        "bbox": {"min_x": 0, "min_y": 0, "max_x": maxx, "max_y": maxy,
                 "width": maxx, "height": maxy, "area": area},
    })


def resolve_row_port_blocking(blocks: list[BlockInstance], placement: Placement, cfg: Config,
                              refs: tuple[float, float] | None = None) -> Placement:
    """Shift row blocks so no neighbour covers another block's external ports.

    A compact bus-row block exposes item stubs on its west (inputs) and east
    (outputs) edges.  If a neighbouring block sits on the same rows to the left
    of west stubs (or to the right of east stubs), routing is forced into
    detours/tunnels.  Move the blocker by the smallest vertical shift that
    clears all affected stub rows while keeping the gap between blocks.
    """
    row_ids = {b.block_id for b in blocks
               if str(b.template).startswith("parallel|rowbus|")}
    if not row_ids or len(blocks) < 2:
        return placement
    pos = {pb.block_id: [pb.x, pb.y] for pb in placement.blocks}
    dims = {b.block_id: (b.width, b.height) for b in blocks}
    west: dict[str, list[tuple[int, str]]] = {}
    east: dict[str, list[tuple[int, str]]] = {}
    for b in blocks:
        if b.block_id not in row_ids:
            continue
        for p in b.ports:
            if p.kind != "item":
                continue
            if p.role == "input" and p.side == "W":
                west.setdefault(b.block_id, []).append((p.y, p.item))
            elif p.role == "output" and p.side == "E":
                east.setdefault(b.block_id, []).append((p.y, p.item))
    base_spacing = max(0, int(cfg.place.gap))
    ids = sorted(pos)

    def spacing_between(a: str, b: str) -> int:
        both_rowbus = all(
            str(b_block.template).startswith("parallel|rowbus|")
            for b_block in blocks if b_block.block_id in (a, b))
        if both_rowbus:
            return 0
        if a in row_ids and b in row_ids:
            return min(base_spacing, 1)
        return base_spacing

    def placement_ok(moved: str, nx: int, ny: int) -> bool:
        x, y = nx, ny
        w, h = dims[moved]
        for other in ids:
            if other == moved:
                continue
            spacing = spacing_between(moved, other)
            ox, oy = pos[other]
            ow, oh = dims[other]
            h_sep = (x + w + spacing <= ox) or (ox + ow + spacing <= x)
            v_sep = (y + h + spacing <= oy) or (oy + oh + spacing <= y)
            if not (h_sep or v_sep):
                return False
        return True

    def shift_clear(blocker: str, blocked_ys: list[int]) -> bool:
        if not blocked_ys:
            return False
        bx, by = pos[blocker]
        _bw, bh = dims[blocker]
        min_gy = min(blocked_ys)
        max_gy = max(blocked_ys)
        options = sorted(
            [(abs(max_gy + 1 - by), max_gy + 1),
             (abs(by - (min_gy - bh)), min_gy - bh)],
            key=lambda pair: (pair[0], pair[1]))
        for _dist, ny in options:
            if ny == by:
                continue
            if placement_ok(blocker, bx, ny):
                pos[blocker][1] = ny
                return True
        return False

    def west_blocked(blocker: str, owner: str) -> list[int]:
        ax, ay = pos[blocker]
        _aw, ah = dims[blocker]
        bx, by = pos[owner]
        east_rows = [(ay + py, item) for py, item in east.get(blocker, [])]
        out: list[int] = []
        for py, item in west.get(owner, []):
            gy = by + py
            if not (ay <= gy < ay + ah):
                continue
            if any(ey == gy and e_item == item for ey, e_item in east_rows):
                continue  # blocker directly feeds this stub on the same row
            out.append(gy)
        return out

    def east_blocked(owner: str, blocker: str) -> list[int]:
        ax, ay = pos[owner]
        _aw, _ah = dims[owner]
        cx, cy = pos[blocker]
        _cw, ch = dims[blocker]
        west_rows = [(cy + py, item) for py, item in west.get(blocker, [])]
        out: list[int] = []
        for py, item in east.get(owner, []):
            gy = ay + py
            if not (cy <= gy < cy + ch):
                continue
            if any(wy == gy and w_item == item for wy, w_item in west_rows):
                continue  # blocker consumes this stub on the same row
            out.append(gy)
        return out

    # First prefer exact row alignment: a left block's east output stub and a
    # right block's west input stub carrying the same item should share a row.
    for a_id in sorted(east):
        ax, ay = pos[a_id]
        aw, _ah = dims[a_id]
        moved = False
        for b_id in sorted(west):
            if b_id == a_id or b_id not in row_ids:
                continue
            bx, by = pos[b_id]
            if ax + aw > bx:
                continue
            for out_y, out_item in sorted(east[a_id]):
                for in_y, in_item in sorted(west[b_id]):
                    if out_item != in_item:
                        continue
                    desired = by + in_y - out_y
                    if desired != ay and placement_ok(a_id, ax, desired):
                        pos[a_id][1] = desired
                        moved = True
                        break
                if moved:
                    break
            if moved:
                break

    for _ in range(4 * len(ids) + 4):
        changed = False
        # Left neighbours blocking west input stubs.
        for b_id in sorted(west):
            bx, _by = pos[b_id]
            _bw, _bh = dims[b_id]
            for a_id in sorted(ids):
                if a_id == b_id or a_id not in row_ids:
                    continue
                ax, _ay = pos[a_id]
                aw, _ah = dims[a_id]
                if ax + aw <= bx:
                    blocked = west_blocked(a_id, b_id)
                    if blocked and shift_clear(a_id, blocked):
                        changed = True
                        break
        # Right neighbours blocking east output stubs.
        for a_id in sorted(east):
            ax, _ay = pos[a_id]
            aw, _ah = dims[a_id]
            for c_id in sorted(ids):
                if c_id == a_id or c_id not in row_ids:
                    continue
                cx, _cy = pos[c_id]
                if cx >= ax + aw:
                    blocked = east_blocked(a_id, c_id)
                    if blocked and shift_clear(c_id, blocked):
                        changed = True
                        break
        if not changed:
            break

    # normalise origin and refresh placement box
    minx = min(pos[i][0] for i in ids)
    miny = min(pos[i][1] for i in ids)
    for i in ids:
        pos[i][0] -= minx
        pos[i][1] -= miny
    xs = [(pos[i][0], dims[i][0]) for i in ids]
    ys = [(pos[i][1], dims[i][1]) for i in ids]
    minx = min(x for x, _ in xs)
    miny = min(y for y, _ in ys)
    maxx = max(x + w for x, w in xs)
    maxy = max(y + h for y, h in ys)
    area = max(0, (maxx - minx) * (maxy - miny))
    area_ref, transport_ref = refs if refs is not None else (float(max(area, 1)), 1.0)
    breakdown = dict(placement.cost_breakdown)
    breakdown.update({
        "area": area,
        "area_norm": area / max(area_ref, 1),
        "transport_norm": float(breakdown.get("transport", 0.0)) / max(transport_ref, 1e-9),
        "J": area / max(area_ref, 1)
        + placement.lambda_ * float(breakdown.get("transport", 0.0)) / max(transport_ref, 1e-9),
        "compacted": 1.0,
    })
    return placement.model_copy(update={
        "blocks": [PlacementBlock(block_id=i, x=pos[i][0], y=pos[i][1],
                                  width=dims[i][0], height=dims[i][1]) for i in ids],
        "bbox": {"min_x": minx, "min_y": miny, "max_x": maxx, "max_y": maxy,
                 "width": maxx - minx, "height": maxy - miny, "area": area},
        "cost": round(breakdown["J"], 6),
        "cost_breakdown": {k: round(v, 6) for k, v in breakdown.items()},
    })


def _lane_line_positions(blocks: list[BlockInstance]) -> dict[str, tuple[int, int]] | None:
    """Topologically order multi-stage line blocks left to right.

    The preferred level order is tried first.  If its two row buses would
    exceed two lanes at some x, deterministic alternative topological orders
    are tried; the block arm sides already encode the chosen item rows, so a
    candidate is feasible only when no side carries more than two items at any
    x.  An item routed from one side to another gets one free vertical gap
    column before its first consumer block.
    """
    by_id = {b.block_id: b for b in blocks}
    produced: dict[str, set[str]] = {}
    for b in blocks:
        for p in b.ports:
            if p.kind == "item" and p.role == "output":
                produced.setdefault(p.item, set()).add(b.block_id)
    deps: dict[str, set[str]] = {b.block_id: set() for b in blocks}
    for b in blocks:
        for p in b.ports:
            if p.kind == "item" and p.role == "input":
                deps[b.block_id].update(x for x in produced.get(p.item, set())
                                        if x != b.block_id)
    consumers = [b for b in blocks if str(b.template).startswith("lane|row|")]
    if len(consumers) != 1:
        return None
    consumer_id = consumers[0].block_id
    item_side_blocks: dict[tuple[str, str], set[str]] = {}
    out_sides: dict[str, set[str]] = {}
    in_sides: dict[str, set[str]] = {}
    for b in blocks:
        for p in b.ports:
            if p.kind != "item" or p.item is None:
                continue
            side = "top" if p.side == "N" else "bottom" if p.side == "S" else None
            if side is None:
                return None
            item_side_blocks.setdefault((p.item, side), set()).add(b.block_id)
            if p.role == "output":
                out_sides.setdefault(p.item, set()).add(side)
            else:
                in_sides.setdefault(p.item, set()).add(side)
    crossing_items = sorted(
        item for item in produced
        if out_sides.get(item) and in_sides.get(item)
        and any(side not in in_sides[item] for side in out_sides[item])
    )
    crossing_producers: dict[str, set[str]] = {
        item: set(produced[item]) for item in crossing_items
    }
    crossing_consumers: set[str] = {
        bid for item in crossing_items
        for side in in_sides[item]
        for bid in item_side_blocks.get((item, side), set())
        if bid not in crossing_producers[item]
    }

    preferred: list[str] = []
    remaining = set(by_id)
    while remaining:
        ready = sorted([bid for bid in remaining if not (deps[bid] & remaining)],
                       key=lambda bid: (0 if bid in crossing_consumers else 1,
                                        by_id[bid].recipe))
        if not ready:
            return None
        for bid in ready:
            preferred.append(bid)
            remaining.discard(bid)
    if preferred[-1] != consumer_id:
        preferred = [bid for bid in preferred if bid != consumer_id] + [consumer_id]

    def positions_for(order: list[str]) -> dict[str, tuple[int, int]] | None:
        pos: dict[str, tuple[int, int]] = {}
        cx = 0
        placed: set[str] = set()
        gap_done: set[str] = set()
        for bid in order:
            b = by_id[bid]
            for item in crossing_items:
                if item in gap_done:
                    continue
                consumes = any(p.kind == "item" and p.role == "input" and p.item == item
                               for p in b.ports)
                if consumes and crossing_producers[item] <= placed:
                    cx += 1
                    gap_done.add(item)
            pos[bid] = (cx, 0)
            cx += b.width
            placed.add(bid)
        counts = {"top": [0] * max(1, cx), "bottom": [0] * max(1, cx)}
        for (_item, side), bid_set in item_side_blocks.items():
            lo = min(pos[bid][0] for bid in bid_set)
            hi = max(pos[bid][0] + by_id[bid].width - 1 for bid in bid_set)
            row = counts[side]
            if hi >= len(row):
                return None
            for x in range(lo, hi + 1):
                row[x] += 1
                if row[x] > 2:
                    return None
        return pos

    candidates = [preferred]
    non_consumer = [bid for bid in by_id if bid != consumer_id]
    seen = {tuple(preferred)}

    def dfs(seq: list[str], placed: set[str]) -> None:
        if len(seq) == len(non_consumer):
            cand = [*seq, consumer_id]
            key = tuple(cand)
            if key not in seen:
                seen.add(key)
                candidates.append(cand)
            return
        ready = sorted(
            [bid for bid in non_consumer
             if bid not in placed and deps[bid] <= placed],
            key=lambda bid: by_id[bid].recipe)
        for bid in ready:
            placed.add(bid)
            seq.append(bid)
            dfs(seq, placed)
            seq.pop()
            placed.remove(bid)

    dfs([], set())
    for cand in candidates:
        pos = positions_for(cand)
        if pos is not None:
            return pos
    return None

def _lane_general_positions(blocks: list[BlockInstance]) -> dict[str, tuple[int, int]] | None:
    """Topologically lay generalized lane-chain blocks in one horizontal row."""
    by_id = {b.block_id: b for b in blocks}
    produced: dict[str, str] = {}
    for b in blocks:
        for p in b.ports:
            if p.kind == "item" and p.role == "output":
                if p.item in produced:
                    return None
                produced[p.item] = b.block_id
    deps: dict[str, set[str]] = {b.block_id: set() for b in blocks}
    for b in blocks:
        for p in b.ports:
            if p.kind == "item" and p.role == "input" and p.item in produced:
                src = produced[p.item]
                if src != b.block_id:
                    deps[b.block_id].add(src)
    levels: dict[str, int] = {}

    def level_of(bid: str, visiting: set[str]) -> int | None:
        if bid in levels:
            return levels[bid]
        if bid in visiting:
            return None
        lv = 0
        for dep in deps[bid]:
            dl = level_of(dep, visiting | {bid})
            if dl is None:
                return None
            lv = max(lv, dl + 1)
        levels[bid] = lv
        return lv

    for bid in by_id:
        if level_of(bid, set()) is None:
            return None
    order = sorted(by_id, key=lambda bid: (levels[bid], by_id[bid].recipe, bid))
    pos: dict[str, tuple[int, int]] = {}
    cx = 0
    for bid in order:
        pos[bid] = (cx, 0)
        cx += by_id[bid].width
    return pos


def _lane_grid_positions(blocks: list[BlockInstance]) -> dict[str, tuple[int, int]] | None:
    """Lay grid compact blocks into encoded rows and place fluid annex blocks."""
    grid_blocks = [b for b in blocks if str(b.template).split("|")[1].startswith("grid")]
    fluid_blocks = [b for b in blocks
                    if len(str(b.template).split("|")) > 1
                    and str(b.template).split("|")[1] == "fluid"]
    if not grid_blocks:
        return None
    produced: dict[str, str] = {}
    for b in grid_blocks:
        for p in b.ports:
            if p.kind == "item" and p.role == "output":
                if p.item in produced:
                    return None
                produced[p.item] = b.block_id
    deps: dict[str, set[str]] = {b.block_id: set() for b in grid_blocks}
    for b in grid_blocks:
        for p in b.ports:
            if p.kind == "item" and p.role == "input" and p.item in produced:
                src = produced[p.item]
                if src != b.block_id:
                    deps[b.block_id].add(src)
    levels: dict[str, int] = {}

    def level_of(bid: str, visiting: set[str]) -> int | None:
        if bid in levels:
            return levels[bid]
        if bid in visiting:
            return None
        lv = 0
        for dep in deps[bid]:
            dl = level_of(dep, visiting | {bid})
            if dl is None:
                return None
            lv = max(lv, dl + 1)
        levels[bid] = lv
        return lv

    for b in grid_blocks:
        if level_of(b.block_id, set()) is None:
            return None
    row_y: dict[str, int] = {}
    row_idx: dict[str, int] = {}
    row_xabs: dict[str, int | None] = {}
    for b in grid_blocks:
        parts = str(b.template).split("|")
        if len(parts) < 2 or not parts[1].startswith("grid"):
            return None
        body = parts[1][4:]
        try:
            fields = body.split("_")
            if len(fields) not in (2, 3):
                return None
            row_idx[b.block_id] = int(fields[0])
            row_y[b.block_id] = int(fields[1])
            row_xabs[b.block_id] = int(fields[2]) if len(fields) == 3 else None
        except ValueError:
            return None
    pos: dict[str, tuple[int, int]] = {}
    for row in sorted(set(row_idx.values())):
        row_blocks = sorted(
            [b for b in grid_blocks if row_idx[b.block_id] == row],
            key=lambda b: (levels[b.block_id], b.recipe, b.block_id))
        use_abs = all(row_xabs[b.block_id] is not None for b in row_blocks)
        cx = 0
        for b in row_blocks:
            abs_x = row_xabs[b.block_id]
            if use_abs and abs_x is not None:
                pos[b.block_id] = (abs_x, row_y[b.block_id])
            else:
                pos[b.block_id] = (cx, row_y[b.block_id])
                cx += b.width
    # Place fluid annex blocks just outside the compact grid, aligned so a
    # matching fluid port shares the partner row when possible.
    max_x = max(pos[b.block_id][0] + b.width for b in grid_blocks)
    for fb in sorted(fluid_blocks, key=lambda b: b.block_id):
        partner: BlockInstance | None = None
        fb_port = None
        partner_port = None
        for fp in fb.ports:
            if fp.kind != "fluid":
                continue
            want_role = "input" if fp.role == "output" else "output"
            candidates = sorted(
                [(b, p) for b in grid_blocks for p in b.ports
                 if p.kind == "fluid" and p.item == fp.item and p.role == want_role],
                key=lambda pair: (pair[0].block_id, pair[1].port_id))
            if candidates:
                partner, partner_port = candidates[0]
                fb_port = fp
                break
        if partner is not None and fb_port is not None and partner_port is not None:
            py = pos[partner.block_id][1] + partner_port.y - fb_port.y
        else:
            py = pos[sorted(pos, key=lambda bid: (pos[bid][1], bid))[0]][1]
        pos[fb.block_id] = (max_x, py)
    return pos


def _lane_row_positions(blocks: list[BlockInstance]) -> dict[str, tuple[int, int]] | None:
    """Lay producers left and the consumer row right for a two-producer chain."""
    def line_key(b: BlockInstance) -> tuple[int, str]:
        has_unique = any(p.kind == "item" and p.role == "input" and p.x < 0
                         for p in b.ports)
        return (0 if has_unique else 1, b.recipe)

    producers = sorted([b for b in blocks
                        if str(b.template).startswith("lane|producer|")],
                       key=line_key)
    consumers = [b for b in blocks if str(b.template).startswith("lane|row|")]
    if len(producers) < 1 or len(consumers) != 1:
        return None
    pos: dict[str, tuple[int, int]] = {}
    cx = 0
    for b in producers:
        pos[b.block_id] = (cx, 0)
        cx += b.width
    consumer = consumers[0]
    pos[consumer.block_id] = (cx, 0)
    return pos


def layout_lane_chain(blocks: list[BlockInstance], cfg: Config) -> Placement:
    """Lay producer machines and the consumer row in one horizontal line."""
    if any(str(b.template).startswith("lane|line|") for b in blocks):
        pos = _lane_line_positions(blocks)
    elif any(str(b.template).startswith("lane|grid") for b in blocks):
        pos = _lane_grid_positions(blocks)
    elif any(str(b.template).startswith("lane|gen|") for b in blocks):
        pos = _lane_general_positions(blocks)
    else:
        pos = _lane_row_positions(blocks)
    if pos is None:
        return naive_placement(blocks, Plan(), cfg)
    dims = {b.block_id: (b.width, b.height) for b in blocks}
    maxx = max(pos[i][0] + dims[i][0] for i in pos)
    maxy = max(pos[i][1] + dims[i][1] for i in pos)
    area = maxx * maxy
    return Placement(
        blocks=[PlacementBlock(block_id=b.block_id, x=pos[b.block_id][0],
                               y=pos[b.block_id][1], width=b.width, height=b.height)
                for b in sorted(blocks, key=lambda z: z.block_id)],
        bbox={"min_x": 0, "min_y": 0, "max_x": maxx, "max_y": maxy,
              "width": maxx, "height": maxy, "area": area},
        seed=cfg.seed, lambda_=cfg.lam, cost=round(float(area), 6),
        cost_breakdown={"area": area, "area_norm": 1.0, "transport": 0.0,
                        "transport_norm": 0.0, "J": float(area)},
        method="lane_chain",
    )


def apply_placement(blocks: list[BlockInstance], placement: Placement) -> list[BlockInstance]:
    pos = {pb.block_id: (pb.x, pb.y) for pb in placement.blocks}
    out = []
    for b in blocks:
        x, y = pos.get(b.block_id, (b.x, b.y))
        out.append(b.model_copy(update={"x": x, "y": y}))
    return out
