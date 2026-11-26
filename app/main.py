"""丝印工坊 FastAPI 出片服务。

业务规则：
- 每单画布固定尺寸，每边最多 512 格。
- 整稿按从底到顶提交红黑矩形；重叠格归上层，空白不印；跨色遮挡按全局图层处理。
- 改稿只给“可印格集合”发生变化的色版换新编号并清签样；改回旧图样同样发新号。
- 签样只认该色当前编号；两色都签齐当前编号后才能打包下载两张色版。

性能与并发（本次优化）：
- 与开始重算时读到的上一稿相比，若只平移了一个矩形（层位/颜色/尺寸不变），
  只重算其旧处与新处实际覆盖格，其余格沿用旧位图；结果与整稿重算逐字节一致。
- 重算在数据库事务之外进行，不持写锁，重算期间同稿仍可改稿、签样。
- 交错提交时，后提交者仍写自己的完整图层与位图；换号/清签以写事务内
  “当前实际被替换的色版位图”为准比较。
- 输入校验/重算/写库任一环节失败都不会留下半成品；写库失败整体回滚，
  原已生效的稿、校样与签样照常可用。
"""
from __future__ import annotations

import io
import zipfile
from contextlib import asynccontextmanager, closing

from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.responses import RedirectResponse

from . import config, imaging
from .database import connect, init_db, read_transaction, transaction
from .schemas import (
    ManuscriptIn,
    ManuscriptOut,
    PlateOut,
    RevisionDetailOut,
    RevisionIn,
    RevisionOut,
    RevisionResultPlate,
    SignatureStatusOut,
    SignIn,
    StoredRectangleOut,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="丝印工坊出片服务",
    version="1.0.0",
    description=(
        "红黑两色丝网印刷出片：整稿提交、按可印格变化换号、签样校验、两色签齐打包。\n\n"
        "在本页（/docs）可直接演示全部接口。"
    ),
    lifespan=lifespan,
)


# ---------------------------------------------------------------- 工具函数

def _get_manuscript(conn, manuscript_id: int) -> dict:
    row = conn.execute(
        "SELECT id, name, width, height, created_at FROM manuscripts WHERE id = ?",
        (manuscript_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="稿件不存在")
    return dict(row)


def _get_plate(conn, manuscript_id: int, color: str) -> dict:
    row = conn.execute(
        "SELECT manuscript_id, color, version, bitmap FROM plates "
        "WHERE manuscript_id = ? AND color = ?",
        (manuscript_id, color),
    ).fetchone()
    if row is None or row["bitmap"] is None or row["version"] == 0:
        raise HTTPException(status_code=409, detail="该色版尚未出片，请先提交整稿")
    return dict(row)


def _validate_color(color: str) -> str:
    if color not in config.COLORS:
        raise HTTPException(status_code=422, detail="color 只能是 red 或 black")
    return color


def _plate_view(conn, manuscript_id: int, color: str) -> PlateOut:
    row = conn.execute(
        "SELECT p.color, p.version, p.bitmap, s.version AS signed_version, "
        "s.inspector, s.signed_at "
        "FROM plates p LEFT JOIN signatures s "
        "ON s.manuscript_id = p.manuscript_id AND s.color = p.color "
        "WHERE p.manuscript_id = ? AND p.color = ?",
        (manuscript_id, color),
    ).fetchone()
    if row is None:
        # 尚未出片时给出占位视图
        return PlateOut(
            color=color, version=0, printable_cells=0,
            signed=False, signed_version=None, inspector=None, signed_at=None,
        )
    d = dict(row)
    signed = d["signed_version"] is not None and d["signed_version"] == d["version"]
    return PlateOut(
        color=d["color"],
        version=d["version"],
        printable_cells=imaging.printable_count(d["bitmap"]) if d["bitmap"] else 0,
        signed=signed,
        signed_version=d["signed_version"] if signed else None,
        inspector=d["inspector"] if signed else None,
        signed_at=d["signed_at"] if signed else None,
    )


# ---------------------------------------------------------------- 基础端点

@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse(url="/docs")


@app.get("/health")
def health():
    return {"status": "ok"}


# ---------------------------------------------------------------- 稿件

@app.post("/manuscripts", status_code=201, tags=["稿件"])
def create_manuscript(body: ManuscriptIn):
    with closing(connect()) as conn, transaction(conn):
        cur = conn.execute(
            "INSERT INTO manuscripts (name, width, height) VALUES (?, ?, ?)",
            (body.name, body.width, body.height),
        )
        mid = cur.lastrowid
        for color in config.COLORS:
            conn.execute(
                "INSERT INTO plates (manuscript_id, color, version, bitmap) "
                "VALUES (?, ?, 0, NULL)",
                (mid, color),
            )
    return {"id": mid, "name": body.name, "width": body.width, "height": body.height}


@app.get("/manuscripts", tags=["稿件"])
def list_manuscripts():
    with closing(connect()) as conn:
        rows = conn.execute(
            "SELECT m.id, m.name, m.width, m.height, m.created_at, "
            "(SELECT COALESCE(MAX(seq), 0) FROM revisions r WHERE r.manuscript_id = m.id) AS current_revision_seq "
            "FROM manuscripts m ORDER BY m.id"
        ).fetchall()
        return [dict(r) for r in rows]


@app.get("/manuscripts/{manuscript_id}", response_model=ManuscriptOut, tags=["稿件"])
def get_manuscript(manuscript_id: int):
    with closing(connect()) as conn:
        m = _get_manuscript(conn, manuscript_id)
        seq = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS s FROM revisions WHERE manuscript_id = ?",
            (manuscript_id,),
        ).fetchone()["s"]
        plates = [_plate_view(conn, manuscript_id, c) for c in config.COLORS]
        return ManuscriptOut(
            id=m["id"], name=m["name"], width=m["width"], height=m["height"],
            created_at=m["created_at"], current_revision_seq=seq, plates=plates,
        )


# ---------------------------------------------------------------- 整稿 / 改稿

def _validate_rectangles(body: RevisionIn, width: int, height: int) -> list[dict]:
    """几何校验 + 规范化为带 layer 的 dict；任一越界整体拒绝（尚未写库）。"""
    rects: list[dict] = []
    for i, r in enumerate(body.rectangles):
        if r.x + r.w > width or r.y + r.h > height:
            raise HTTPException(
                status_code=422,
                detail=(f"第 {i} 个矩形越界：画布 {width}x{height}，"
                        f"矩形 ({r.x},{r.y}) {r.w}x{r.h}"),
            )
        d = r.model_dump()
        d["layer"] = i
        rects.append(d)
    return rects


def _load_base_snapshot(conn, manuscript_id: int) -> dict | None:
    """读取“开始重算时读到的上一稿”：完整图层 + 两色当前位图。

    调用方应在 read_transaction 内调用，保证图层与位图来自同一快照。
    从未提交过整稿时返回 None。
    """
    rev = conn.execute(
        "SELECT id, seq FROM revisions WHERE manuscript_id = ? "
        "ORDER BY seq DESC LIMIT 1",
        (manuscript_id,),
    ).fetchone()
    if rev is None:
        return None
    rows = conn.execute(
        "SELECT color, layer, x, y, w, h FROM rectangles "
        "WHERE revision_id = ? ORDER BY layer",
        (rev["id"],),
    ).fetchall()
    rects = [dict(r) for r in rows]
    plates: dict[str, dict] = {}
    for r in conn.execute(
        "SELECT color, version, bitmap FROM plates WHERE manuscript_id = ?",
        (manuscript_id,),
    ).fetchall():
        plates[r["color"]] = {"version": r["version"], "bitmap": r["bitmap"]}
    return {"revision_id": rev["id"], "seq": rev["seq"],
            "rects": rects, "plates": plates}


def _compute_bitmaps(
    width: int, height: int, rects: list[dict], base: dict | None
) -> tuple[dict[str, bytes], str, int]:
    """在数据库事务/写锁之外完成重算。

    返回 (bitmaps, mode, recomputed_cells)。单矩形平移走增量，其余走整稿。
    这里不持有任何 SQLite 事务，因此重算再慢也不会阻塞同稿的改稿与签样。
    """
    old_rects = base["rects"] if base is not None else None
    old_plates = base["plates"] if base is not None else {}
    old_bitmaps: dict[str, bytes] | None = {
        c: old_plates[c]["bitmap"] for c in config.COLORS
    } if base is not None else None

    # 旧位图缺失属于不应出现的防御性情况：放弃增量，整稿重算
    if old_bitmaps is not None and any(b is None for b in old_bitmaps.values()):
        old_rects = None
        old_bitmaps = None

    # 统一入口内部只规划一次：unchanged 沿用 / move 增量 / 其余整稿重算
    return imaging.rasterize_incremental(
        width, height, rects, old_rects, old_bitmaps
    )


@app.post("/manuscripts/{manuscript_id}/revisions", response_model=RevisionOut,
          status_code=201, tags=["整稿/改稿"])
def submit_revision(
    manuscript_id: int, body: RevisionIn, response: Response = None
):
    # 1) 先取画布尺寸（短读），做不触碰写锁的完整输入校验
    with closing(connect()) as conn:
        m = _get_manuscript(conn, manuscript_id)
        width, height = m["width"], m["height"]
    rects = _validate_rectangles(body, width, height)

    # 2) 一致性快照：开始重算时读到的上一稿（图层 + 位图），读完立即释放锁
    with closing(connect()) as conn, read_transaction(conn):
        base = _load_base_snapshot(conn, manuscript_id)

    # 3) 锁外重算：单矩形平移只算旧/新覆盖格；其他情况整稿重算。
    #    期间其他请求可以正常改稿、签样并先于本次提交。
    bitmaps, recompute_mode, recomputed_cells = _compute_bitmaps(
        width, height, rects, base
    )
    if response is not None:
        response.headers["X-Recompute-Mode"] = recompute_mode
        response.headers["X-Recomputed-Cells"] = str(recomputed_cells)

    printable = {c: imaging.printable_count(bitmaps[c]) for c in config.COLORS}

    # 4) 短写事务落库。若另一份整稿已先提交，这里以“当前实际被替换的色版”
    #    （最新 plate 行）为准比较，决定换号与清签；本次仍写入自己的完整图层
    #    与按自己图层算出的两色位图，不与先到者合并。
    results: list[RevisionResultPlate] = []
    with closing(connect()) as conn, transaction(conn):
        _get_manuscript(conn, manuscript_id)  # 提交前再次确认稿件存在

        seq_row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM revisions "
            "WHERE manuscript_id = ?",
            (manuscript_id,),
        ).fetchone()
        next_seq = seq_row["next_seq"]

        rev_cur = conn.execute(
            "INSERT INTO revisions (manuscript_id, seq, note) VALUES (?, ?, ?)",
            (manuscript_id, next_seq, body.note),
        )
        revision_id = rev_cur.lastrowid
        for layer, r in enumerate(rects):
            conn.execute(
                "INSERT INTO rectangles (revision_id, color, layer, x, y, w, h) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (revision_id, r["color"], layer, r["x"], r["y"], r["w"], r["h"]),
            )

        for color in config.COLORS:
            new_bitmap = bitmaps[color]
            old = conn.execute(
                "SELECT version, bitmap FROM plates "
                "WHERE manuscript_id = ? AND color = ?",
                (manuscript_id, color),
            ).fetchone()
            old_version, current_bitmap = old["version"], old["bitmap"]
            # 与“此刻实际要替换掉的 plate 位图”比较，而不是与开始时的快照比较：
            # 交错提交下先到稿可能已经换过号/清过签。
            changed = current_bitmap != new_bitmap
            new_version = old_version + 1 if changed else old_version
            conn.execute(
                "UPDATE plates SET version = ?, bitmap = ?, "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now') "
                "WHERE manuscript_id = ? AND color = ?",
                (new_version, new_bitmap, manuscript_id, color),
            )
            signed_cleared = False
            if changed:
                cur = conn.execute(
                    "DELETE FROM signatures WHERE manuscript_id = ? AND color = ?",
                    (manuscript_id, color),
                )
                signed_cleared = cur.rowcount > 0
            results.append(RevisionResultPlate(
                color=color,
                old_version=old_version,
                new_version=new_version,
                changed=changed,
                signed_cleared=signed_cleared,
                printable_cells=printable[color],
            ))

    return RevisionOut(
        manuscript_id=manuscript_id,
        revision_id=revision_id,
        seq=next_seq,
        plates=results,
    )


@app.get("/manuscripts/{manuscript_id}/revisions",
         response_model=list[RevisionDetailOut], tags=["整稿/改稿"])
def list_revisions(manuscript_id: int):
    """该稿件全部整稿提交（按 seq），每次都带从底到顶的完整矩形图层。"""
    with closing(connect()) as conn:
        _get_manuscript(conn, manuscript_id)
        revs = conn.execute(
            "SELECT id, seq, note, created_at FROM revisions "
            "WHERE manuscript_id = ? ORDER BY seq",
            (manuscript_id,),
        ).fetchall()
        out: list[RevisionDetailOut] = []
        for r in revs:
            rows = conn.execute(
                "SELECT layer, color, x, y, w, h FROM rectangles "
                "WHERE revision_id = ? ORDER BY layer",
                (r["id"],),
            ).fetchall()
            out.append(RevisionDetailOut(
                revision_id=r["id"], seq=r["seq"], note=r["note"],
                created_at=r["created_at"],
                rectangles=[StoredRectangleOut(**dict(x)) for x in rows],
            ))
        return out


# ---------------------------------------------------------------- 校样

@app.get("/manuscripts/{manuscript_id}/plates/{color}/proof", tags=["校样"])
def get_proof(manuscript_id: int, color: str,
              scale: int = Query(1, ge=1, le=16, description="每格放大倍数")):
    _validate_color(color)
    with closing(connect()) as conn:
        _get_manuscript(conn, manuscript_id)
        plate = _get_plate(conn, manuscript_id, color)
        m = conn.execute(
            "SELECT width, height FROM manuscripts WHERE id = ?",
            (manuscript_id,),
        ).fetchone()
        png = imaging.render_png(plate["bitmap"], m["width"], m["height"], scale)
        return Response(
            content=png,
            media_type="image/png",
            headers={
                "Content-Disposition": (
                    f'inline; filename="m{manuscript_id}_{color}_v{plate["version"]}.png"'
                ),
                "X-Plate-Color": color,
                "X-Plate-Version": str(plate["version"]),
            },
        )


# ---------------------------------------------------------------- 签样

@app.post("/manuscripts/{manuscript_id}/plates/{color}/sign",
          status_code=201, tags=["签样"])
def sign_plate(manuscript_id: int, color: str, body: SignIn):
    _validate_color(color)
    with closing(connect()) as conn, transaction(conn):
        _get_manuscript(conn, manuscript_id)
        plate = _get_plate(conn, manuscript_id, color)
        current_version = plate["version"]
        if body.version != current_version:
            raise HTTPException(
                status_code=409,
                detail=(f"编号不匹配：当前 {color} 版编号为 {current_version}，"
                        f"提交的是 {body.version}；迟到签样拒收，请核对最新校样"),
            )
        # 同色重复签当前编号视为更新签样人
        conn.execute(
            "INSERT INTO signatures (manuscript_id, color, version, inspector) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(manuscript_id, color) DO UPDATE SET "
            "version = excluded.version, inspector = excluded.inspector, "
            "signed_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')",
            (manuscript_id, color, current_version, body.inspector),
        )
        return {
            "manuscript_id": manuscript_id,
            "color": color,
            "version": current_version,
            "inspector": body.inspector,
            "status": "signed",
        }


@app.get("/manuscripts/{manuscript_id}/plates/{color}/sign",
         response_model=SignatureStatusOut, tags=["签样"])
def get_signature(manuscript_id: int, color: str):
    """查询某色当前签样状态（/docs 可直接查看签样人/所签编号/时间）。"""
    _validate_color(color)
    with closing(connect()) as conn:
        _get_manuscript(conn, manuscript_id)
        plate = _get_plate(conn, manuscript_id, color)
        row = conn.execute(
            "SELECT version, inspector, signed_at FROM signatures "
            "WHERE manuscript_id = ? AND color = ?",
            (manuscript_id, color),
        ).fetchone()
        current_version = plate["version"]
        if row is None:
            return SignatureStatusOut(
                manuscript_id=manuscript_id, color=color,
                current_version=current_version, signed=False,
            )
        # 正常不变量：签样行编号 == 色版当前编号（换号时旧签已删除）
        signed = row["version"] == current_version
        return SignatureStatusOut(
            manuscript_id=manuscript_id, color=color,
            current_version=current_version, signed=signed,
            version=row["version"] if signed else None,
            inspector=row["inspector"] if signed else None,
            signed_at=row["signed_at"] if signed else None,
        )


# ---------------------------------------------------------------- 打包

@app.get("/manuscripts/{manuscript_id}/package", tags=["打包下载"])
def download_package(manuscript_id: int):
    with closing(connect()) as conn:
        m = _get_manuscript(conn, manuscript_id)
        missing = []
        plate_data = []
        for color in config.COLORS:
            plate = _get_plate(conn, manuscript_id, color)
            sig = conn.execute(
                "SELECT version FROM signatures WHERE manuscript_id = ? AND color = ?",
                (manuscript_id, color),
            ).fetchone()
            if sig is None or sig["version"] != plate["version"]:
                missing.append(color)
                continue
            plate_data.append((color, plate))
        if missing:
            raise HTTPException(
                status_code=409,
                detail=f"以下色版未签齐当前编号，禁止打包：{', '.join(missing)}",
            )

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for color, plate in plate_data:
                png = imaging.render_png(
                    plate["bitmap"], m["width"], m["height"], scale=1
                )
                zf.writestr(
                    f"manuscript_{manuscript_id}/{color}_v{plate['version']}.png", png
                )
            manifest = (
                f"manuscript_id={manuscript_id}\nname={m['name']}\n"
                f"canvas={m['width']}x{m['height']}\n"
                + "\n".join(
                    f"{c}_version={p['version']}" for c, p in plate_data
                )
                + "\n"
            )
            zf.writestr(f"manuscript_{manuscript_id}/manifest.txt", manifest)
        payload = buf.getvalue()
        return Response(
            content=payload,
            media_type="application/zip",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="manuscript_{manuscript_id}_package.zip"'
                )
            },
        )
