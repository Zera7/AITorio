from __future__ import annotations

import random

from aitorio.placement import _coords_from_sequence_pair


def _overlaps(coords, dims):
    n = len(coords)
    for i in range(n):
        xi, yi = coords[i]
        wi, hi = dims[i]
        for j in range(i + 1, n):
            xj, yj = coords[j]
            wj, hj = dims[j]
            if xi < xj + wj and xj < xi + wi and yi < yj + hj and yj < yi + hi:
                return (i, j)
    return None


def test_sequence_pair_no_overlap_random():
    rng = random.Random(7)
    for _ in range(200):
        n = rng.randint(1, 25)
        dims = [(rng.randint(1, 6), rng.randint(1, 6)) for _ in range(n)]
        plus = list(range(n))
        minus = list(range(n))
        rng.shuffle(plus)
        rng.shuffle(minus)
        x, y = _coords_from_sequence_pair(plus, minus, dims)
        coords = list(zip(x, y, strict=False))
        assert _overlaps(coords, dims) is None


def test_sequence_pair_finite_bbox():
    dims = [(3, 3)] * 10
    plus = list(range(10))
    minus = list(reversed(range(10)))
    x, y = _coords_from_sequence_pair(plus, minus, dims)
    assert max(x) < 1000 and max(y) < 1000


def test_compaction_removes_empty_rows_and_columns():
    from aitorio.config import Config
    from aitorio.model import BlockInstance, Placement, PlacementBlock
    from aitorio.placement import compact_placement

    cfg = Config(targets={"x": 1.0}, place={"gap": 1})
    blocks = [
        BlockInstance(block_id=f"b{i}", recipe="r", machine="m", template="t",
                      x=0, y=0, width=2, height=2)
        for i in range(4)
    ]
    placement = Placement(blocks=[
        PlacementBlock(block_id="b0", x=0, y=0, width=2, height=2),
        PlacementBlock(block_id="b1", x=10, y=0, width=2, height=2),
        PlacementBlock(block_id="b2", x=0, y=10, width=2, height=2),
        PlacementBlock(block_id="b3", x=10, y=10, width=2, height=2),
    ])
    out = compact_placement(blocks, placement, cfg)
    # 2x2 blocks with a 1-tile channel fit into 5x5 instead of 12x12
    assert out.bbox["width"] == 5 and out.bbox["height"] == 5
    assert out.bbox["area"] < 12 * 12
    # overlap-free
    occ = set()
    for pb in out.blocks:
        for i in range(pb.width):
            for j in range(pb.height):
                cell = (pb.x + i, pb.y + j)
                assert cell not in occ
                occ.add(cell)
