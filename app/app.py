"""磁带恢复台 Flask 页面。

路由：
  GET  /                              带卷列表 + 读量台账 + 下架入口
  GET  /volume/<vol>                  目录重建页（段表、待验项、核验入口）
  POST /volume/<vol>/rescan           重新扫描整卷（重建目录）
  POST /volume/<vol>/verify-all       整卷核验（读量计入"重建"）
  POST /volume/<vol>/verify/<seg>     单段按需核验（读量计入"重建"）
  GET  /volume/<vol>/lookup?no=N      按差异包编号查找（读量计入"查找"）
  GET  /volume/<vol>/download/<seg>    gated 下载（差异包须基线合格）
  POST /volume/<vol>/decommission     办理下架（副本核对读量计入"下架"）
  POST /reset-reads                   读量台账清零

下架：先按原规则核验该卷可用的差异恢复点，逐点核对其它在架卷是否有
已核验的同一差异包+配套全量（编号与清单摘要一致，且须在同一卷）；
缺副本或读带出错无法确认时带卷留在架上。下架状态仅本次运行有效，
带段保持只读；已下架卷的旧链接（查找/下载/重建）给出 410 提示页。
"""
from __future__ import annotations

import os
import re
import threading

from flask import (Flask, abort, flash, redirect, render_template, request,
                   send_file, url_for)

import tapelib
from tapelib import LEDGER, SHELF, ReadMeter

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "tape-recovery-dev-key")

TAPES_ROOT = os.environ.get(
    "TAPES_ROOT",
    os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "tapes")),
)

VOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_catalogs: dict[str, tapelib.Catalog] = {}
_catalogs_lock = threading.Lock()


def volume_path(vol: str) -> str:
    if not VOL_RE.match(vol):
        abort(404)
    path = os.path.join(TAPES_ROOT, vol)
    if not os.path.isdir(path):
        abort(404)
    return path


def get_catalog(vol: str, rescan: bool = False) -> tapelib.Catalog:
    path = volume_path(vol)
    with _catalogs_lock:
        if rescan or vol not in _catalogs:
            _catalogs[vol] = tapelib.scan_volume(vol, path)
        return _catalogs[vol]


def offline_notice(vol: str):
    """已下架卷的 GET 旧链接提示（410）。返回 None 表示在架。"""
    if SHELF.is_on_shelf(vol):
        return None
    return render_template("offline.html", vol=vol), 410


def offline_redirect(vol: str):
    """已下架卷的 POST 处理：提示并回列表。返回 None 表示在架。"""
    if SHELF.is_on_shelf(vol):
        return None
    flash(f"{vol} 已下架（本次运行内），操作未执行。")
    return redirect(url_for("index"))


def onshelf_catalogs(exclude: str) -> list[tapelib.Catalog]:
    """其它在架卷的目录（下架核对的副本候选）。"""
    off = SHELF.offline_snapshot()
    cats = []
    for v in tapelib.list_volumes(TAPES_ROOT):
        name = v["name"]
        if name == exclude or name in off:
            continue
        cats.append(get_catalog(name))
    return cats


@app.context_processor
def inject_reads():
    snap = LEDGER.snapshot()
    return {
        "reads": {p: tapelib.human_bytes(snap[p]) for p in tapelib.PHASES},
        "reads_raw": snap,
    }


@app.get("/")
def index():
    vols = tapelib.list_volumes(TAPES_ROOT)
    off = SHELF.offline_snapshot()
    for v in vols:
        v["on_shelf"] = v["name"] not in off
    return render_template("index.html",
                           volumes=vols,
                           tapes_root=TAPES_ROOT)


@app.get("/volume/<vol>")
def volume(vol: str):
    volume_path(vol)
    off = offline_notice(vol)
    if off is not None:
        return off
    cat = get_catalog(vol)
    return render_template("volume.html", cat=cat, vol=vol)


@app.post("/volume/<vol>/rescan")
def rescan(vol: str):
    volume_path(vol)
    off = offline_redirect(vol)
    if off is not None:
        return off
    get_catalog(vol, rescan=True)
    flash(f"已重新扫描 {vol}，各段核验状态重置为待核验。")
    return redirect(url_for("volume", vol=vol))


@app.post("/volume/<vol>/verify-all")
def verify_all(vol: str):
    volume_path(vol)
    off = offline_redirect(vol)
    if off is not None:
        return off
    cat = get_catalog(vol)
    meter = ReadMeter()
    n = 0
    for seg in cat.pending:
        tapelib.verify_segment(seg, meter)
        n += 1
    LEDGER.commit("rebuild", meter)
    ok = sum(1 for s in cat.segments if s.status == tapelib.OK)
    bad = sum(1 for s in cat.segments if s.status == tapelib.BAD)
    flash(f"整卷核验完成：本次新核验 {n} 段（正文读量 "
          f"{tapelib.human_bytes(meter.body_bytes)}，已计入重建读量）；"
          f"全卷可用 {ok} 段、不可用 {bad} 段。")
    return redirect(url_for("volume", vol=vol))


@app.post("/volume/<vol>/verify/<segname>")
def verify_one(vol: str, segname: str):
    volume_path(vol)
    off = offline_redirect(vol)
    if off is not None:
        return off
    cat = get_catalog(vol)
    seg = cat.by_name(segname)
    if seg is None:
        abort(404)
    meter = ReadMeter()
    tapelib.verify_segment(seg, meter)
    LEDGER.commit("rebuild", meter)
    if seg.status == tapelib.OK:
        flash(f"{segname} 核验通过（正文读量 "
              f"{tapelib.human_bytes(meter.body_bytes)}，已计入重建读量）。")
    else:
        flash(f"{segname} 不可用：{seg.reason}")
    return redirect(url_for("volume", vol=vol))


@app.get("/volume/<vol>/lookup")
def lookup(vol: str):
    volume_path(vol)
    off = offline_notice(vol)
    if off is not None:
        return off
    cat = get_catalog(vol)
    q = request.args.get("no", "").strip()
    results = None
    top_notes: list[str] = []
    if q:
        try:
            no = int(q)
        except ValueError:
            abort(400, "备份号必须是整数")
        meter = ReadMeter()
        matches = cat.by_backup_no(no)
        diffs = [s for s in matches if s.kind == "diff"]
        if not matches:
            top_notes.append(f"卷内没有 {no} 号段。")
        elif not diffs:
            kinds = "、".join(f"{s.name}（{s.kind_label}）" for s in matches)
            top_notes.append(f"{no} 号段是全量备份而非差异包（{kinds}），"
                             f"可在目录重建页核验后直接下载。")
        results = [tapelib.evaluate_diff(cat, s, meter) for s in diffs]
        LEDGER.commit("lookup", meter)
    return render_template("lookup.html", cat=cat, vol=vol, q=q,
                           results=results, top_notes=top_notes)


def _gate(vol: str, segname: str):
    """下载闸门：段须核验通过；差异包另须基线合格。返回 (seg, notes, ok)。"""
    cat = get_catalog(vol)
    seg = cat.by_name(segname)
    if seg is None:
        abort(404)
    meter = ReadMeter()
    notes: list[str] = []
    ok = True
    if seg.status == tapelib.PENDING:
        tapelib.verify_segment(seg, meter)
    if seg.status != tapelib.OK:
        ok = False
        notes.append(f"段未通过核验：{seg.reason}")
    elif seg.kind == "diff":
        baseline, bnotes = tapelib.baseline_assessment(cat, seg, meter)
        notes.extend(bnotes)
        if baseline is None:
            ok = False
            notes.append("缺少合格基线，差异包下载未开放。")
    LEDGER.commit("lookup", meter)
    return seg, notes, ok


@app.get("/volume/<vol>/download/<segname>")
def download(vol: str, segname: str):
    volume_path(vol)
    off = offline_notice(vol)
    if off is not None:
        return off
    seg, notes, ok = _gate(vol, segname)
    if not ok:
        return render_template("denied.html", vol=vol, seg=seg,
                               notes=notes), 403
    return send_file(seg.path, as_attachment=True, download_name=seg.name)


@app.post("/volume/<vol>/decommission")
def decommission(vol: str):
    """办理下架：两段式——先不持锁核对（其他卷照常查找下载，两次下架可
    并行核对），再持在架锁以当时仍在架的卷为准复核并提交。"""
    volume_path(vol)
    off = offline_redirect(vol)
    if off is not None:
        return off
    meter = ReadMeter()
    cat = get_catalog(vol)
    points, rejected = tapelib.diff_restore_points(cat, meter)
    # 第一段：不持在架锁核对（读带耗时，副本候选的核验状态留在目录缓存里）
    tapelib.assess_restore_points(points, onshelf_catalogs(vol), meter)
    # 第二段：持锁复核并提交，办成与否以当时仍在架的卷为准
    with SHELF.locked():
        if not SHELF.is_on_shelf(vol):
            LEDGER.commit("decommission", meter)
            flash(f"{vol} 已被并发的下架办理先行下架。")
            return redirect(url_for("index"))
        results = tapelib.assess_restore_points(
            points, onshelf_catalogs(vol), meter)
        blockers = {k: r for k, r in results.items() if r["status"] != "ok"}
        if not blockers:
            SHELF.mark_offline(vol)
    LEDGER.commit("decommission", meter)
    return render_template("decommission.html", vol=vol, points=points,
                           results=results, rejected=rejected,
                           success=not blockers, meter=meter)


@app.post("/reset-reads")
def reset_reads():
    LEDGER.reset()
    flash("校验读量台账已清零。")
    return redirect(request.referrer or url_for("index"))


if __name__ == "__main__":
    # threaded=True：下架核对期间其他卷照常查找下载，两次下架可并行核对
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")),
            threaded=True)
