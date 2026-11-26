"""栅格化、增量重算、位图与黑白校样 PNG。

图层语义（关键）：
- 一次整稿提交的红黑矩形共享一条从底到顶的图层序列，layer 小者在底。
- 同一格被多个矩形覆盖时，只归最上层矩形的色版所有。
  因此红色图块压住黑版时，被压格不属于黑版；红块移开后，原处露出的下层
  图层要按原图层顺序重新取色，黑版可印格会恢复。
- 没有任何矩形覆盖的格为空白，任何色版都不印。

性能（单矩形平移增量重算）：
- 与“开始重算时读到的上一稿”相比，若恰好只有一个矩形发生平移，且层位
  （数组下标）、颜色、宽高都没变，则无需整张色版重算：
  只重算该矩形“原处 ∪ 新处”实际覆盖的格子，其余格子直接沿用上一稿位图。
- 脏格逐个按新图层序列从顶到底解析归属，等价于整稿栅格化，两色位图逐字节
  与 :func:`rasterize` 的结果一致（有大量属性测试兜底）。

位图采用行优先、每格 1 bit、MSB-first，末尾补 0，便于直接逐字节比较。
"""
from __future__ import annotations

import io
import time
from array import array
from dataclasses import dataclass
from typing import Optional

from PIL import Image

from . import config
from .config import COLORS

# 增量重算的三种路径
MODE_UNCHANGED = "unchanged"  # 与上一稿图层完全相同，直接沿用位图
MODE_MOVE = "move"            # 恰好一个矩形平移：只重算旧/新覆盖格
MODE_FULL = "full"            # 其他结构变化：整稿重算


def rasterize(width: int, height: int, rectangles: list[dict]) -> dict[str, bytes]:
    """把整稿矩形栅格化为 {color: bitmap}。

    rectangles: 已按从底到顶排序的矩形 dict，含 color/x/y/w/h。
    """
    n = width * height
    # 每格当前最上层的 layer 序号，-1 表示空白
    owner = array("i", [-1] * n)
    color_of = bytearray(n)  # 0=red, 1=black（仅 owner>=0 时有意义）
    color_index = {c: i for i, c in enumerate(COLORS)}

    for layer, rect in enumerate(rectangles):
        ci = color_index[rect["color"]]
        x0, y0 = rect["x"], rect["y"]
        x1, y1 = x0 + rect["w"], y0 + rect["h"]
        # 行级切片填充：后画的 layer 更大，直接覆盖同列格
        owner_span = array("i", [layer]) * rect["w"]
        color_span = bytearray([ci]) * rect["w"]
        for y in range(y0, y1):
            start = y * width + x0
            owner[start:start + rect["w"]] = owner_span
            color_of[start:start + rect["w"]] = color_span

    return _bitmaps_from_owner(n, owner, color_of)


def _bitmaps_from_owner(n: int, owner, color_of) -> dict[str, bytes]:
    byte_len = (n + 7) // 8
    out: dict[str, bytes] = {}
    for ci, color in enumerate(COLORS):
        buf = bytearray(byte_len)
        for idx in range(n):
            if owner[idx] >= 0 and color_of[idx] == ci:
                buf[idx >> 3] |= 0x80 >> (idx & 7)
        out[color] = bytes(buf)
    return out


# ---------------------------------------------------------------- 增量重算

def normalize_rectangles(rectangles: list) -> list[dict]:
    """把 pydantic 模型 / sqlite Row / dict 统一成带 layer 的普通 dict 列表。"""
    out: list[dict] = []
    for layer, r in enumerate(rectangles):
        if hasattr(r, "model_dump"):
            d = r.model_dump()
        elif isinstance(r, dict):
            d = dict(r)
        else:
            d = {k: r[k] for k in ("color", "x", "y", "w", "h")}
        out.append({
            "layer": layer,
            "color": d["color"],
            "x": int(d["x"]),
            "y": int(d["y"]),
            "w": int(d["w"]),
            "h": int(d["h"]),
        })
    return out


def same_rectangle(a: dict, b: dict) -> bool:
    """两个矩形的图层属性（颜色/位置/尺寸）是否完全一致。"""
    return (
        a["color"] == b["color"]
        and a["x"] == b["x"] and a["y"] == b["y"]
        and a["w"] == b["w"] and a["h"] == b["h"]
    )


def rect_cell_indices(width: int, rect: dict) -> tuple[int, ...]:
    """矩形实际覆盖的全部格子的行优先下标（含被上层压住的格）。"""
    x0, y0 = rect["x"], rect["y"]
    x1, y1 = x0 + rect["w"], y0 + rect["h"]
    cells: list[int] = []
    for y in range(y0, y1):
        start = y * width + x0
        cells.extend(range(start, start + (x1 - x0)))
    return tuple(cells)


@dataclass(frozen=True)
class MovePlan:
    """“恰好一个矩形平移”的判定结果。"""

    layer: int
    old: dict
    new: dict
    dirty_cells: tuple[int, ...]  # 原处 ∪ 新处实际覆盖格，去重、升序

    @property
    def moved(self) -> dict:
        return self.new


def find_single_move(
    old_rectangles: list[dict],
    new_rectangles: list[dict],
    width: Optional[int] = None,
) -> Optional[MovePlan]:
    """判断新稿相对旧稿是否“只平移了一个矩形”。

    必要条件（全部满足才返回 :class:`MovePlan`，否则 None）：
    - 矩形数量相同，且按同一从底到顶层位一一对齐；
    - 只有一个层位的矩形发生变化；
    - 该矩形颜色、宽、高均未变，只有 x/y 改变。

    完全相同（一个变化都没有）也返回 None，由 :func:`plan_recompute`
    区分成 ``unchanged``。
    """
    if len(old_rectangles) != len(new_rectangles) or not old_rectangles:
        return None

    changed_index: Optional[int] = None
    for i, (a, b) in enumerate(zip(old_rectangles, new_rectangles)):
        if same_rectangle(a, b):
            continue
        # 同一层位上只允许 x/y 变化：颜色与尺寸必须保持
        if a["color"] != b["color"] or a["w"] != b["w"] or a["h"] != b["h"]:
            return None
        if a["x"] == b["x"] and a["y"] == b["y"]:
            return None  # 理论上 same_rectangle 已覆盖，防御性处理
        if changed_index is not None:
            return None  # 第二个发生变化的层位 -> 不是“只挪一个”
        changed_index = i

    if changed_index is None:
        return None  # 两稿完全一致

    i = changed_index
    old, new = old_rectangles[i], new_rectangles[i]
    if width is None:
        # 未给宽度时用新旧矩形右边界无法反推行宽；调用方一般会传 width。
        # 这里退化为不可用下标集合的计划（rasterize_move 会拒绝）。
        dirty: tuple[int, ...] = ()
    else:
        dirty_set = set(rect_cell_indices(width, old))
        dirty_set.update(rect_cell_indices(width, new))
        dirty = tuple(sorted(dirty_set))
    return MovePlan(layer=i, old=old, new=new, dirty_cells=dirty)


# 语义化别名，便于按不同命名习惯调用/排查
detect_single_move = find_single_move
diff_single_move = find_single_move


def layers_equal(old_rectangles: list[dict], new_rectangles: list[dict]) -> bool:
    if len(old_rectangles) != len(new_rectangles):
        return False
    return all(same_rectangle(a, b) for a, b in zip(old_rectangles, new_rectangles))


def plan_recompute(
    old_rectangles: Optional[list[dict]],
    new_rectangles: list[dict],
    width: int,
    height: int,
) -> tuple[str, Optional[MovePlan]]:
    """决定重算路径：``unchanged`` / ``move`` / ``full``。"""
    if not old_rectangles:
        return MODE_FULL, None
    if layers_equal(old_rectangles, new_rectangles):
        return MODE_UNCHANGED, None
    plan = find_single_move(old_rectangles, new_rectangles, width)
    if plan is not None and plan.dirty_cells:
        return MODE_MOVE, plan
    if plan is not None and not plan.dirty_cells:  # pragma: no cover - 防御
        return MODE_FULL, None
    return MODE_FULL, None


def resolve_cell_color(
    width: int, rectangles: list[dict], index: int
) -> Optional[str]:
    """按原图层顺序解析单个格子最终归属的颜色；无覆盖返回 None（空白）。

    从顶到底找第一个覆盖该格的矩形，等价于从底到顶依次覆盖后取最上层颜色。
    矩形移走后“露出”的格子由此重新取色。
    """
    x = index % width
    y = index // width
    for rect in reversed(rectangles):
        if (
            rect["x"] <= x < rect["x"] + rect["w"]
            and rect["y"] <= y < rect["y"] + rect["h"]
        ):
            return rect["color"]
    return None


# 语义化别名
cell_color_at = resolve_cell_color
recompute_cell = resolve_cell_color


def rasterize_move(
    width: int,
    height: int,
    old_bitmaps: dict[str, bytes],
    new_rectangles: list[dict],
    plan: MovePlan,
) -> dict[str, bytes]:
    """单矩形平移的增量栅格化：只重算 ``plan.dirty_cells``。

    - 先复制两色旧位图，因此非脏格逐 bit 沿用；
    - 每个脏格先从两色位图中清除，再按新图层顺序解析出的归属色置 bit；
    - 返回结构与 :func:`rasterize` 完全相同。
    """
    n = width * height
    byte_len = (n + 7) // 8
    red = bytearray(old_bitmaps.get("red") or bytes(byte_len))
    black = bytearray(old_bitmaps.get("black") or bytes(byte_len))
    if len(red) < byte_len:
        red.extend(bytes(byte_len - len(red)))
    if len(black) < byte_len:
        black.extend(bytes(byte_len - len(black)))

    for idx in plan.dirty_cells:
        byte_i = idx >> 3
        mask = 0x80 >> (idx & 7)
        # 该格在旧稿里可能属于红版或黑版，两版都先清，保证不残留
        red[byte_i] &= ~mask
        black[byte_i] &= ~mask
        color = resolve_cell_color(width, new_rectangles, idx)
        if color == "red":
            red[byte_i] |= mask
        elif color == "black":
            black[byte_i] |= mask
        # color is None -> 保持清除（空白格，两版都不印）

    return {"red": bytes(red), "black": bytes(black)}


def rasterize_incremental(
    width: int,
    height: int,
    new_rectangles: list[dict],
    old_rectangles: Optional[list[dict]] = None,
    old_bitmaps: Optional[dict[str, bytes]] = None,
) -> tuple[dict[str, bytes], str, int]:
    """便捷入口：自动选择 unchanged/move/full 路径。

    返回 ``(bitmaps, mode, recomputed_cells)``；``recomputed_cells`` 表示
    实际逐格重算的格子数（full 路径为整稿格数 width*height，unchanged 为 0）。
    """
    mode, plan = plan_recompute(old_rectangles, new_rectangles, width, height)
    if mode == MODE_UNCHANGED and old_bitmaps is not None:
        return (
            {c: bytes(old_bitmaps[c]) for c in COLORS},
            MODE_UNCHANGED,
            0,
        )
    if mode == MODE_MOVE and old_bitmaps is not None:
        bitmaps = rasterize_move(width, height, old_bitmaps, new_rectangles, plan)
        return bitmaps, MODE_MOVE, len(plan.dirty_cells)
    delay_ms = getattr(config, "FULL_RECOMPUTE_DELAY_MS", 0)
    if delay_ms > 0:  # 诊断钩子：在锁外放大整稿重算窗口，便于实测交错提交
        time.sleep(delay_ms / 1000.0)
    return rasterize(width, height, new_rectangles), MODE_FULL, width * height


# ---------------------------------------------------------------- PNG 渲染

def render_png(bitmap: bytes, width: int, height: int, scale: int = 1) -> bytes:
    """把色部位图渲染为黑白 PNG：可印格黑、空白格白。"""
    n = width * height
    pixels = bytearray(b"\xff") * n  # 默认白
    for idx in range(n):
        if bitmap[idx >> 3] & (0x80 >> (idx & 7)):
            pixels[idx] = 0  # 可印 -> 黑
    img = Image.frombytes("L", (width, height), bytes(pixels))
    if scale > 1:
        img = img.resize((width * scale, height * scale), Image.NEAREST)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def printable_count(bitmap: bytes) -> int:
    """可印格数量，供接口展示与测试断言。"""
    return sum(bin(b).count("1") for b in bitmap)
