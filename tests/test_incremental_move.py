"""单矩形平移增量重算 + 并发/交错提交专项自测。

这些用例对应任务中的硬要求：
- 只挪一个矩形（层位/颜色/尺寸不变）时，只重算旧处与新处覆盖格；
- 露出的图层按原顺序取色，两色位图与整稿重算逐字节一致（随机属性校验）；
- 重算不持锁，期间同稿仍可签样、可改稿；
- 交错整稿先提交时，后提交者按自己的完整图层出片，换号/清签以提交时
  实际被替换的色版位图为准。
"""
from __future__ import annotations

import random
import threading
import time

import pytest

from app import imaging


# ------------------------------------------------------------ 纯函数：等价性

def _random_rect(rng, w, h):
    rw = rng.randint(1, w)
    rh = rng.randint(1, h)
    return {
        "color": rng.choice(["red", "black"]),
        "x": rng.randint(0, w - rw),
        "y": rng.randint(0, h - rh),
        "w": rw,
        "h": rh,
    }


def test_random_single_moves_match_full_rasterize():
    rng = random.Random(20261126)
    scenarios = 3000
    checked = 0
    for _ in range(scenarios):
        w = rng.randint(2, 14)
        h = rng.randint(2, 14)
        n_rects = rng.randint(1, 7)
        rects = [_random_rect(rng, w, h) for _ in range(n_rects)]

        movable = [
            i for i, r in enumerate(rects)
            if r["w"] < w or r["h"] < h
        ]
        if not movable:
            continue
        i = rng.choice(movable)
        old = rects[i]
        # 在画布内给它一个不同的位置；30% 概率直接甩到对角（远移）
        if rng.random() < 0.3:
            nx = 0 if old["x"] > 0 else max(0, w - old["w"])
            ny = 0 if old["y"] > 0 else max(0, h - old["h"])
            if nx == old["x"] and ny == old["y"]:
                nx = max(0, w - old["w"]) - nx
        else:
            nx = rng.randint(0, w - old["w"])
            ny = rng.randint(0, h - old["h"])
        if nx == old["x"] and ny == old["y"]:
            nx = 0 if old["x"] != 0 else max(0, w - old["w"])
            if nx == old["x"]:
                continue

        new_rects = [dict(r) for r in rects]
        new_rects[i] = {**old, "x": nx, "y": ny}

        old_bms = imaging.rasterize(w, h, rects)
        plan = imaging.find_single_move(rects, new_rects, w)
        assert plan is not None
        expected_dirty = set(imaging.rect_cell_indices(w, old))
        expected_dirty.update(imaging.rect_cell_indices(w, new_rects[i]))
        assert set(plan.dirty_cells) == expected_dirty

        inc, mode, ncells = imaging.rasterize_incremental(
            w, h, new_rects, rects, old_bms
        )
        assert mode == imaging.MODE_MOVE
        assert ncells == len(expected_dirty)
        full = imaging.rasterize(w, h, new_rects)
        assert inc == full, f"w={w} h={h} old={rects} new={new_rects}"
        checked += 1

    assert checked > 500  # 确实跑了足够多的有效平移


def test_far_move_reveals_layers_in_original_order():
    """远移露底：原处露出的多个图层按从底到顶顺序取最上层。"""
    w = h = 12
    rects = [
        {"color": "red", "x": 0, "y": 0, "w": 12, "h": 12},      # 底：红满版
        {"color": "black", "x": 1, "y": 1, "w": 6, "h": 6},      # 中：黑台
        {"color": "red", "x": 2, "y": 2, "w": 2, "h": 2},        # 顶：待挪红块
    ]
    old_bms = imaging.rasterize(w, h, rects)
    moved = {**rects[2], "x": 9, "y": 9}  # 远移到对角，露出 (2,2)-(3,3)
    new_rects = [rects[0], rects[1], moved]

    plan = imaging.find_single_move(rects, new_rects, w)
    assert plan is not None
    # 2x2 原处 + 2x2 新处，相距很远 -> 8 个脏格
    assert len(plan.dirty_cells) == 8
    inc = imaging.rasterize_move(w, h, old_bms, new_rects, plan)
    assert inc == imaging.rasterize(w, h, new_rects)

    # 原处四格落在黑色中台 (1..6) 内 -> 露黑
    for x, y in ((2, 2), (3, 2), (2, 3), (3, 3)):
        idx = y * w + x
        assert imaging.resolve_cell_color(w, new_rects, idx) == "black"
        assert inc["black"][idx >> 3] & (0x80 >> (idx & 7))
    # 新处 (9,9)-(10,10) 只被红满版底 + 顶层红块覆盖 -> 红
    for x, y in ((9, 9), (10, 10)):
        idx = y * w + x
        assert imaging.resolve_cell_color(w, new_rects, idx) == "red"


def test_dirty_cells_are_exactly_recomputed(monkeypatch):
    """间谍验证：增量路径对每个脏格恰好调用一次取色，且不碰其他格。"""
    w = 8
    old_rects = [
        {"color": "black", "x": 0, "y": 0, "w": 4, "h": 4},
        {"color": "red", "x": 1, "y": 1, "w": 2, "h": 2},
    ]
    new_rects = [old_rects[0], {**old_rects[1], "x": 6, "y": 6}]
    old_bms = imaging.rasterize(w, 8, old_rects)
    plan = imaging.find_single_move(old_rects, new_rects, w)
    assert plan is not None

    calls: list[int] = []
    orig = imaging.resolve_cell_color

    def spy(width, rectangles, index):
        calls.append(index)
        return orig(width, rectangles, index)

    monkeypatch.setattr(imaging, "resolve_cell_color", spy)
    imaging.rasterize_move(w, 8, old_bms, new_rects, plan)

    assert sorted(calls) == sorted(plan.dirty_cells)
    assert len(calls) == len(set(calls)) == 8


def test_classification_of_non_move_changes():
    w = 10
    base = [
        {"color": "black", "x": 0, "y": 0, "w": 4, "h": 4},
        {"color": "red", "x": 1, "y": 1, "w": 2, "h": 2},
    ]
    # 完全相同
    assert imaging.plan_recompute(base, [dict(r) for r in base], w, 10)[0] == "unchanged"
    # 改尺寸 -> full
    changed = [base[0], {**base[1], "w": 3}]
    assert imaging.plan_recompute(base, changed, w, 10)[0] == "full"
    # 改颜色 -> full
    changed = [base[0], {**base[1], "color": "black"}]
    assert imaging.plan_recompute(base, changed, w, 10)[0] == "full"
    # 增删矩形 -> full
    assert imaging.plan_recompute(base, base[:1], w, 10)[0] == "full"
    assert imaging.plan_recompute(base + [{"color": "red", "x": 8, "y": 8, "w": 1, "h": 1}],
                                  base, w, 10)[0] == "full"
    # 两个矩形都动 -> full
    changed = [{**base[0], "x": 1}, {**base[1], "x": 4}]
    assert imaging.plan_recompute(base, changed, w, 10)[0] == "full"
    # 交换层位（两个层位都变）-> full
    swapped = [dict(base[1]), dict(base[0])]
    assert imaging.plan_recompute(base, swapped, w, 10)[0] == "full"


# ------------------------------------------------------------ HTTP 端到端等价

def _create(client, w=12, h=12):
    r = client.post("/manuscripts", json={"name": "增量稿", "width": w, "height": h})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _rev(client, mid, rects):
    return client.post(f"/manuscripts/{mid}/revisions", json={"rectangles": rects})


def _proof_bits(client, mid, color, w, h):
    r = client.get(f"/manuscripts/{mid}/plates/{color}/proof")
    assert r.status_code == 200
    # 从 PNG 像素还原可印格下标
    import io
    from PIL import Image
    img = Image.open(io.BytesIO(r.content))
    assert img.size == (w, h)
    return {i for i, px in enumerate(img.getdata()) if px == 0}


def test_http_far_move_proof_matches_full_rasterize(client):
    w = h = 12
    mid = _create(client, w, h)
    base = [
        {"color": "red", "x": 0, "y": 0, "w": 12, "h": 12},
        {"color": "black", "x": 1, "y": 1, "w": 6, "h": 6},
        {"color": "red", "x": 2, "y": 2, "w": 2, "h": 2},
    ]
    assert _rev(client, mid, base).status_code == 201
    moved = [base[0], base[1], {**base[2], "x": 9, "y": 9}]
    r = _rev(client, mid, moved)
    assert r.status_code == 201
    assert r.headers["x-recompute-mode"] == "move"
    assert r.headers["x-recomputed-cells"] == "8"

    expected = imaging.rasterize(w, h, moved)
    for color in ("red", "black"):
        bits = _proof_bits(client, mid, color, w, h)
        exp_bits = {
            i for i in range(w * h)
            if expected[color][i >> 3] & (0x80 >> (i & 7))
        }
        assert bits == exp_bits


# ------------------------------------------------------------ 并发 / 交错提交

class _Barrier:
    def __init__(self, monkeypatch, imaging_mod, block_first_only=True):
        self.imaging = imaging_mod
        self.orig = imaging_mod.rasterize
        self.entered = threading.Event()
        self.release = threading.Event()
        self._lock = threading.Lock()
        self._first_taken = False
        self.block_first_only = block_first_only
        orig = self.orig

        def wrapper(width, height, rectangles):
            block = True
            with self._lock:
                if self.block_first_only:
                    block = not self._first_taken
                    self._first_taken = True
            if block:
                self.entered.set()
                if not self.release.wait(10):
                    raise RuntimeError("barrier release timeout")
            return orig(width, height, rectangles)

        monkeypatch.setattr(imaging_mod, "rasterize", wrapper)

    def cleanup(self):
        self.release.set()


def _post_async(client, fn):
    box: dict = {}

    def target():
        try:
            box["resp"] = fn()
        except Exception as exc:  # noqa: BLE001
            box["exc"] = exc

    t = threading.Thread(target=target)
    t.start()
    return t, box


def test_recompute_does_not_block_sign_or_fast_revision(client, monkeypatch):
    mid = _create(client)
    base = [
        {"color": "black", "x": 0, "y": 0, "w": 6, "h": 6},
        {"color": "red", "x": 1, "y": 1, "w": 2, "h": 2},
    ]
    assert _rev(client, mid, base).status_code == 201

    # A：改尺寸 -> 必走整稿 rasterize，用栅栏把它卡在“重算中”
    a_rects = [base[0], {"color": "red", "x": 8, "y": 8, "w": 3, "h": 3}]
    barrier = _Barrier(monkeypatch, imaging)
    t_a = None
    try:
        t_a, box_a = _post_async(client, lambda: _rev(client, mid, a_rects))
        assert barrier.entered.wait(2), "慢提交 A 没有进入 rasterize"

        # 重算期间：签样必须立即受理（A 不应持有写事务/写锁）
        s1 = client.post(f"/manuscripts/{mid}/plates/red/sign",
                         json={"version": 1, "inspector": "甲"})
        s2 = client.post(f"/manuscripts/{mid}/plates/black/sign",
                         json={"version": 1, "inspector": "乙"})
        sign_codes = (s1.status_code, s2.status_code)

        # 重算期间：另一份“只挪红块远移露底”的整稿 B 可快速增量提交并先落地
        b_rects = [base[0], {"color": "red", "x": 6, "y": 6, "w": 2, "h": 2}]
        t0 = time.time()
        rb = _rev(client, mid, b_rects)
        b_elapsed = time.time() - t0

        barrier.release.set()
        t_a.join(10)

        assert sign_codes == (201, 201), sign_codes
        assert rb.status_code == 201, rb.text
        assert b_elapsed < 3.0, f"B 被慢重算阻塞了 {b_elapsed:.2f}s"
        bj = rb.json()
        assert bj["seq"] == 2
        bp = {p["color"]: p for p in bj["plates"]}
        assert bp["red"]["new_version"] == 2 and bp["red"]["signed_cleared"]
        assert bp["black"]["new_version"] == 2 and bp["black"]["signed_cleared"]
        assert bp["black"]["printable_cells"] == 36

        assert not t_a.is_alive()
        assert "exc" not in box_a, box_a.get("exc")
        ra = box_a["resp"]
        assert ra.status_code == 201, ra.text
        aj = ra.json()
        assert aj["seq"] == 3  # B 先拿 seq2，A 提交为 seq3

        # 以实际被替换的 B 色版比较：红不同 -> 2->3；黑位图恰好相同 -> 不换号
        ap = {p["color"]: p for p in aj["plates"]}
        assert (ap["red"]["old_version"], ap["red"]["new_version"]) == (2, 3)
        assert ap["red"]["changed"] is True
        assert (ap["black"]["old_version"], ap["black"]["new_version"]) == (2, 2)
        assert ap["black"]["changed"] is False

        # A 仍按自己的完整图层出片
        expected = imaging.rasterize(12, 12, a_rects)
        for color in ("red", "black"):
            bits = _proof_bits(client, mid, color, 12, 12)
            exp_bits = {
                i for i in range(144)
                if expected[color][i >> 3] & (0x80 >> (i & 7))
            }
            assert bits == exp_bits

        # 留痕里 A(seq3) 是自己的 3x3 完整图层，没有被 B 合并/覆盖丢失
        revs = client.get(f"/manuscripts/{mid}/revisions").json()
        assert [r["seq"] for r in revs] == [1, 2, 3]
        last = revs[-1]["rectangles"]
        assert last[1]["w"] == 3 and last[1]["x"] == 8
    finally:
        barrier.cleanup()
        if t_a is not None:
            t_a.join(10)


def test_interleaved_convergent_commit_keeps_actual_plate_version_and_sign(
    client, monkeypatch
):
    """A 与先提交的 B 最终色版相同：A 不换号、不清签，B 期间所签样保留。"""
    mid = _create(client)
    base = [
        {"color": "black", "x": 0, "y": 0, "w": 6, "h": 6},
        {"color": "red", "x": 1, "y": 1, "w": 2, "h": 2},
    ]
    assert _rev(client, mid, base).status_code == 201

    # S 是结构性变化（黑块缩到 5x5），确保走整稿 rasterize 栅栏
    same = [
        {"color": "black", "x": 0, "y": 0, "w": 5, "h": 5},
        {"color": "red", "x": 9, "y": 9, "w": 2, "h": 2},
    ]
    barrier = _Barrier(monkeypatch, imaging, block_first_only=True)
    t_a = None
    try:
        t_a, box_a = _post_async(client, lambda: _rev(client, mid, same))
        assert barrier.entered.wait(2)

        # 另一份完全相同的整稿 B 先提交（第二次 rasterize 直接放行）
        rb = _rev(client, mid, same)
        assert rb.status_code == 201, rb.text
        bj = rb.json()
        assert bj["seq"] == 2
        b_versions = {p["color"]: p["new_version"] for p in bj["plates"]}
        assert b_versions == {"red": 2, "black": 2}

        # 重算期间/交错后按 B 的当前编号签样
        assert client.post(f"/manuscripts/{mid}/plates/red/sign",
                           json={"version": 2, "inspector": "丙"}).status_code == 201
        assert client.post(f"/manuscripts/{mid}/plates/black/sign",
                           json={"version": 2, "inspector": "丁"}).status_code == 201

        barrier.release.set()
        t_a.join(10)
        assert not t_a.is_alive()
        ra = box_a["resp"]
        assert ra.status_code == 201, ra.text
        aj = ra.json()
        assert aj["seq"] == 3
        for p in aj["plates"]:
            # A 的位图与此刻实际替换掉的 B 色版逐字节相同 -> 不换号、不清签
            assert p["changed"] is False, p
            assert p["old_version"] == 2 and p["new_version"] == 2, p
            assert p["signed_cleared"] is False, p

        detail = client.get(f"/manuscripts/{mid}").json()
        plates = {p["color"]: p for p in detail["plates"]}
        assert plates["red"]["version"] == 2 and plates["red"]["signed"] is True
        assert plates["red"]["inspector"] == "丙"
        assert plates["black"]["version"] == 2 and plates["black"]["signed"] is True

        gs = client.get(f"/manuscripts/{mid}/plates/red/sign").json()
        assert gs["signed"] is True and gs["inspector"] == "丙"
    finally:
        barrier.cleanup()
        if t_a is not None:
            t_a.join(10)


def test_compute_failure_keeps_effective_revision_proof_and_signature(
    client, monkeypatch
):
    """重算函数抛错（提交失败的一种）时，已生效稿/校样/签样原样保留。"""
    mid = _create(client)
    base = [{"color": "red", "x": 0, "y": 0, "w": 2, "h": 2}]
    assert _rev(client, mid, base).status_code == 201
    assert client.post(f"/manuscripts/{mid}/plates/red/sign",
                       json={"version": 1, "inspector": "甲"}).status_code == 201

    def boom(*a, **k):
        raise RuntimeError("simulated recompute failure")

    monkeypatch.setattr(imaging, "rasterize", boom)
    # 结构变化 -> 走整稿 rasterize 并抛错；TestClient 默认把服务端异常抛出
    with pytest.raises(RuntimeError):
        client.post(f"/manuscripts/{mid}/revisions", json={"rectangles": [
            {"color": "red", "x": 4, "y": 4, "w": 3, "h": 3},
        ]})

    detail = client.get(f"/manuscripts/{mid}").json()
    assert detail["current_revision_seq"] == 1
    red = next(p for p in detail["plates"] if p["color"] == "red")
    assert red["version"] == 1 and red["signed"] is True
    r = client.get(f"/manuscripts/{mid}/plates/red/proof")
    assert r.headers["x-plate-version"] == "1"
    assert client.get(f"/manuscripts/{mid}/package").status_code == 409  # 黑未签
    assert client.post(f"/manuscripts/{mid}/plates/black/sign",
                       json={"version": 1, "inspector": "乙"}).status_code == 201
    assert client.get(f"/manuscripts/{mid}/package").status_code == 200


def test_commit_failure_rolls_back_via_trigger_keeps_state(client):
    """写事务内真正出错时整体回滚：seq、色版、签样都停留在上一稿。"""
    from app import database

    mid = _create(client)
    base = [{"color": "black", "x": 0, "y": 0, "w": 3, "h": 3}]
    assert _rev(client, mid, base).status_code == 201
    assert client.post(f"/manuscripts/{mid}/plates/black/sign",
                       json={"version": 1, "inspector": "甲"}).status_code == 201

    conn = database.connect()
    try:
        conn.execute(
            "CREATE TRIGGER zz_inject_abort BEFORE INSERT ON revisions "
            "FOR EACH ROW WHEN NEW.note = '__boom__' "
            "BEGIN SELECT RAISE(ABORT, 'injected commit failure'); END"
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(Exception):  # TestClient 会重抛 sqlite 错误
        client.post(f"/manuscripts/{mid}/revisions", json={
            "note": "__boom__",
            "rectangles": [{"color": "black", "x": 1, "y": 1, "w": 3, "h": 3}],
        })

    detail = client.get(f"/manuscripts/{mid}").json()
    assert detail["current_revision_seq"] == 1
    black = next(p for p in detail["plates"] if p["color"] == "black")
    assert black["version"] == 1 and black["signed"] is True
    proof = client.get(f"/manuscripts/{mid}/plates/black/proof")
    assert proof.headers["x-plate-version"] == "1"
    # 回滚后普通改稿仍可正常提交（触发器只拦 __boom__）
    assert _rev(client, mid, [
        {"color": "black", "x": 2, "y": 2, "w": 2, "h": 2}
    ]).status_code == 201


def test_many_interleaved_moves_final_plates_match_last_commit(client):
    """8 个线程交错提交各自的完整图层：全部成功，最终色版=最后落库那一份。"""
    w = h = 16
    mid = _create(client, w, h)
    base_black = {"color": "black", "x": 0, "y": 0, "w": 8, "h": 8}
    r0 = _rev(client, mid, [base_black,
                            {"color": "red", "x": 1, "y": 1, "w": 2, "h": 2}])
    assert r0.status_code == 201

    positions = [
        (0, 14), (14, 0), (14, 14), (8, 8),
        (3, 12), (12, 3), (5, 9), (9, 5),
    ]
    start = threading.Event()
    results: list = []
    errors: list = []

    def worker(pos):
        start.wait(5)
        try:
            r = _rev(client, mid, [
                base_black,
                {"color": "red", "x": pos[0], "y": pos[1], "w": 2, "h": 2},
            ])
            results.append((pos, r.status_code, r.json()))
        except Exception as exc:  # noqa: BLE001
            errors.append((pos, exc))

    threads = [threading.Thread(target=worker, args=(p,)) for p in positions]
    for t in threads:
        t.start()
    start.set()
    for t in threads:
        t.join(30)
        assert not t.is_alive(), "交错提交线程超时"

    assert not errors, errors
    assert len(results) == 8
    assert all(code == 201 for _, code, _ in results), [
        (p, c) for p, c, _ in results if c != 201
    ]

    revs = client.get(f"/manuscripts/{mid}/revisions").json()
    assert [r["seq"] for r in revs] == list(range(1, 10))
    winner = revs[-1]["rectangles"]  # 真正最后提交（最高 seq）的完整图层

    expected = imaging.rasterize(w, h, winner)
    for color in ("red", "black"):
        bits = _proof_bits(client, mid, color, w, h)
        exp_bits = {
            i for i in range(w * h)
            if expected[color][i >> 3] & (0x80 >> (i & 7))
        }
        assert bits == exp_bits

    detail = client.get(f"/manuscripts/{mid}").json()
    versions = {p["color"]: p["version"] for p in detail["plates"]}
    # 8 个互不相同的红位置，逐次相对“实际当前红版”都有变 -> 1+8=9
    assert versions["red"] == 9
    # 黑版在第一次远移后即恢复为完整 8x8=64 格，之后各份算出来都相同 -> 停在 2
    assert versions["black"] == 2
    black = next(p for p in detail["plates"] if p["color"] == "black")
    assert black["printable_cells"] == 64
