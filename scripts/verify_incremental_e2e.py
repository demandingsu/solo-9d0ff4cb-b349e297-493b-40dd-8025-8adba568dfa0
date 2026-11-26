"""增量重算 / 远移露底 / 交错改稿的真实 HTTP 实测脚本。

用法：
  # 交错改稿部分需要放大整稿重算窗口：
  SCREENSHOP_FULL_RECOMPUTE_DELAY_MS=1500 \
    uvicorn app.main:app --host 127.0.0.1 --port 8125
  python scripts/verify_incremental_e2e.py http://127.0.0.1:8125

脚本末尾另含一个 512x512 的本地微基准（整稿重算 vs 单格平移增量）。
"""
from __future__ import annotations

import io
import os
import sys
import threading
import time

import httpx
from PIL import Image

# 让 “import app” 在任意 cwd 下都可用（脚本位于 <repo>/scripts/）
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
from app import imaging  # noqa: E402

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
PASS = 0


def check(cond, msg):
    global PASS
    print(("  OK  " if cond else " FAIL ") + msg)
    if not cond:
        raise SystemExit(1)
    PASS += 1


def plate(res, color):
    return next(p for p in res.json()["plates"] if p["color"] == color)


def proof_black_set(c, mid, color):
    r = c.get(f"/manuscripts/{mid}/plates/{color}/proof")
    assert r.status_code == 200, r.text
    img = Image.open(io.BytesIO(r.content))
    return {i for i, px in enumerate(img.getdata()) if px == 0}, r.headers


def expected_set(width, bm):
    return {
        i for i in range(len(bm) * 8)
        if i < width * width and bm[i >> 3] & (0x80 >> (i & 7))
    }


def main():
    c = httpx.Client(base_url=BASE, timeout=20)

    print("== 0. /docs 与健康检查、签样查询端点 ==")
    check(c.get("/health").status_code == 200, "/health 200")
    r = c.get("/docs")
    check(r.status_code == 200 and "Swagger UI" in r.text, "/docs 可打开 Swagger UI")

    print("== 1. 远移露底：满版红底 + 黑台 + 顶层红块，红块甩到对角 ==")
    w = h = 12
    mid = c.post("/manuscripts", json={"name": "远移露底", "width": w, "height": h}).json()["id"]
    base = [
        {"color": "red", "x": 0, "y": 0, "w": 12, "h": 12},
        {"color": "black", "x": 1, "y": 1, "w": 6, "h": 6},
        {"color": "red", "x": 2, "y": 2, "w": 2, "h": 2},
    ]
    r = c.post(f"/manuscripts/{mid}/revisions", json={"rectangles": base})
    check(r.status_code == 201, "首稿 201")
    moved = [base[0], base[1], {**base[2], "x": 9, "y": 9}]
    r = c.post(f"/manuscripts/{mid}/revisions", json={"rectangles": moved})
    check(r.status_code == 201, "远移改稿 201")
    check(r.headers.get("x-recompute-mode") == "move",
          f"响应头标记 move（实际 {r.headers.get('x-recompute-mode')}）")
    check(r.headers.get("x-recomputed-cells") == "8",
          f"只重算旧 4+新 4=8 格（实际 {r.headers.get('x-recomputed-cells')}）")

    full = imaging.rasterize(w, h, moved)
    for color in ("red", "black"):
        bits, headers = proof_black_set(c, mid, color)
        check(bits == expected_set(w, full[color]),
              f"{color} 版校样与整稿重算逐格一致（{len(bits)} 黑格, v{headers['x-plate-version']}）")
    # 原处四格露黑
    black_bits, _ = proof_black_set(c, mid, "black")
    check(all((y * w + x) in black_bits for x, y in ((2, 2), (3, 2), (2, 3), (3, 3))),
          "原处 (2,2)-(3,3) 露出中层黑台 -> 黑版可印")
    # GET 签样查询端点（未签时 signed=false）
    g = c.get(f"/manuscripts/{mid}/plates/red/sign")
    check(g.status_code == 200 and g.json()["signed"] is False,
          "GET .../sign 返回未签状态，/docs 可查")

    print("== 2. 交错改稿：A 整稿重算中，B 先提交，A 仍按自己图层出片 ==")
    mid2 = c.post("/manuscripts", json={"name": "交错稿", "width": 12, "height": 12}).json()["id"]
    r1_layers = [
        {"color": "black", "x": 0, "y": 0, "w": 6, "h": 6},
        {"color": "red", "x": 1, "y": 1, "w": 2, "h": 2},
    ]
    r = c.post(f"/manuscripts/{mid2}/revisions", json={"rectangles": r1_layers})
    check(r.status_code == 201 and r.json()["seq"] == 1, "基底稿 seq=1")
    check(c.post(f"/manuscripts/{mid2}/plates/red/sign",
                 json={"version": 1, "inspector": "甲"}).status_code == 201, "红版签 v1")
    check(c.post(f"/manuscripts/{mid2}/plates/black/sign",
                 json={"version": 1, "inspector": "乙"}).status_code == 201, "黑版签 v1")

    # A：改尺寸 -> 整稿重算（服务端用 SCREENSHOP_FULL_RECOMPUTE_DELAY_MS 放大窗口）
    a_layers = [r1_layers[0], {"color": "red", "x": 8, "y": 8, "w": 3, "h": 3}]
    box = {}

    def submit_a():
        with httpx.Client(base_url=BASE, timeout=20) as cc:
            box["r"] = cc.post(f"/manuscripts/{mid2}/revisions",
                               json={"rectangles": a_layers})

    t = threading.Thread(target=submit_a)
    t.start()
    time.sleep(0.5)  # 让 A 进入锁外的（被延迟的）整稿重算

    t0 = time.time()
    sr = c.post(f"/manuscripts/{mid2}/plates/red/sign",
                json={"version": 1, "inspector": "甲-改"})
    sign_dt = time.time() - t0
    check(sr.status_code == 201 and sign_dt < 2.0,
          f"A 重算期间红版仍可立即重签 v1（{sign_dt*1000:.0f}ms, {sr.status_code}）")

    # B：只挪红块远移露底 -> 增量，应当抢先提交为 seq=2
    b_layers = [r1_layers[0], {"color": "red", "x": 6, "y": 6, "w": 2, "h": 2}]
    t0 = time.time()
    rb = c.post(f"/manuscripts/{mid2}/revisions", json={"rectangles": b_layers})
    b_dt = time.time() - t0
    check(rb.status_code == 201 and b_dt < 2.0,
          f"B 改稿未被 A 阻塞（{b_dt*1000:.0f}ms）")
    bj = rb.json()
    check(bj["seq"] == 2, f"B 先提交拿到 seq=2（实际 seq={bj['seq']}）")
    bp = {p["color"]: p for p in bj["plates"]}
    check(bp["red"]["new_version"] == 2 and bp["red"]["signed_cleared"],
          "B：红版 v2 并清掉 v1 签样")
    check(bp["black"]["new_version"] == 2 and bp["black"]["signed_cleared"]
          and bp["black"]["printable_cells"] == 36,
          "B：远移露底使黑版恢复 36 格，v2 并清签")

    t.join(20)
    check(not t.is_alive(), "A 提交线程已结束")
    ra = box.get("r")
    check(ra is not None and ra.status_code == 201,
          f"A 最终 201（实际 {None if ra is None else ra.status_code}）")
    aj = ra.json()
    check(aj["seq"] == 3, f"A 后提交为 seq=3（实际 seq={aj['seq']}）")
    ap = {p["color"]: p for p in aj["plates"]}
    check((ap["red"]["old_version"], ap["red"]["new_version"]) == (2, 3)
          and ap["red"]["changed"],
          "A 红版位图不同于实际当前(B)红版：按实际替换色版 2->3 换号")
    check((ap["black"]["old_version"], ap["black"]["new_version"]) == (2, 2)
          and not ap["black"]["changed"],
          "A 黑版(36 格整 6x6)与 B 已落地黑版逐字节相同：不换号、不清签")

    # A 仍按自己的完整 3x3 图层出片
    full_a = imaging.rasterize(12, 12, a_layers)
    for color in ("red", "black"):
        bits, hdr = proof_black_set(c, mid2, color)
        check(bits == expected_set(12, full_a[color]),
              f"最终{color}版是 A 自己提交的完整图层（当前 v{hdr['x-plate-version']}）")

    revs = c.get(f"/manuscripts/{mid2}/revisions").json()
    check([x["seq"] for x in revs] == [1, 2, 3], "留痕 seq=1,2,3 完整")
    check(revs[-1]["rectangles"][1]["w"] == 3 and revs[-1]["rectangles"][1]["x"] == 8,
          "seq3 留痕确为 A 的 3x3@(8,8)，未被 B 合并")

    detail = c.get(f"/manuscripts/{mid2}").json()
    plates = {p["color"]: p for p in detail["plates"]}
    check(plates["red"]["version"] == 3 and not plates["red"]["signed"],
          "红版当前 v3 且签样已因换号清空")
    check(plates["black"]["version"] == 2 and not plates["black"]["signed"],
          "黑版停在 v2；B 换号时已清签，A 未换号故不再产生/恢复签样")

    print("== 3. 失败保留：越界整稿 422，seq/校样不变 ==")
    bad = c.post(f"/manuscripts/{mid2}/revisions",
                 json={"rectangles": [{"color": "red", "x": 11, "y": 11, "w": 4, "h": 4}]})
    check(bad.status_code == 422, f"越界稿 422（实际 {bad.status_code}）")
    detail = c.get(f"/manuscripts/{mid2}").json()
    check(detail["current_revision_seq"] == 3, "失败后 seq 仍为 3")

    print("== 4. 512x512 微基准：200 层中挪一个 24x24 小块 ==")
    w = h = 512
    rects = []
    for i in range(200):
        # 确定性伪分布，保证都在画布内且互不完全相同
        rw = 20 + (i * 37) % 120
        rh = 20 + (i * 53) % 120
        x = (i * 61) % (w - rw)
        y = (i * 97) % (h - rh)
        rects.append({"color": "red" if i % 2 else "black",
                      "x": x, "y": y, "w": rw, "h": rh})
    # 追加一个明确的顶层小块作为待挪矩形
    small = {"color": "red", "x": 10, "y": 10, "w": 24, "h": 24}
    rects.append(small)
    t0 = time.perf_counter()
    bm_full = imaging.rasterize(w, h, rects)
    t_full = (time.perf_counter() - t0) * 1000

    moved_rects = [dict(r) for r in rects]
    moved_rects[-1] = {**small, "x": 400, "y": 420}  # 远移，不越界
    t0 = time.perf_counter()
    plan = imaging.find_single_move(rects, moved_rects, w)
    bm_inc = imaging.rasterize_move(w, h, bm_full, moved_rects, plan)
    t_inc = (time.perf_counter() - t0) * 1000
    check(bm_inc == imaging.rasterize(w, h, moved_rects), "基准：增量位图与整稿重算一致")
    print(f"       整稿重算 {t_full:8.1f} ms（{w*h} 格）")
    print(f"       增量重算 {t_inc:8.2f} ms（仅 {len(plan.dirty_cells)} 脏格）"
          f"  加速约 {t_full / max(t_inc, 1e-9):.0f}x")

    print(f"\n全部实测检查通过 ✅ （{PASS} 项断言）")


if __name__ == "__main__":
    main()
