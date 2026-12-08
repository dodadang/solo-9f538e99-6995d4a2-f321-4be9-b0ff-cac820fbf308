#!/usr/bin/env python3
"""端到端实测：在临时目录生成模拟带卷，用 Flask 测试客户端走真实路由。

覆盖：
  1. 断尾段（结束块不全）在扫描期即标不可用，且正文其实完好
  2. 缺件、摘要不符在核验期标不可用
  3. 先列待验项 → 按需核验；整卷核验与查找核验的读量分桶精确到账
  4. 差异包 + 全量基线都验过且编号、摘要匹配才开放下载；闸门返回 403
  5. 同号基线：两个 10 号全量段，差异包凭登记摘要各归其主；
     登记了不存在摘要的差异包得到明确原因
  6. 下架：副本齐全可办成，旧链接 410 提示；缺副本/无法确认留架并列出
     受影响恢复点；分散两卷不能凑；并发争用最后副本只有一卷办成
"""
from __future__ import annotations

import os
import sys
import tarfile
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import make_fixtures  # noqa: E402
import tapelib  # noqa: E402

TMP = tempfile.mkdtemp(prefix="tape-selfcheck-")
make_fixtures.build_all(TMP)
os.environ["TAPES_ROOT"] = TMP

import app as web  # noqa: E402

CLIENT = web.app.test_client()
FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))
    if not cond:
        FAILS.append(name)


def body_bytes(seg_path: str) -> int:
    """段内全部成员正文字节（meta+manifest+payload），即核验一次的应读量。"""
    total = 0
    with tarfile.open(seg_path, "r:") as tf:
        for m in tf.getmembers():
            if m.isfile():
                total += m.size
    return total


def seg(vol: str, seq: int) -> str:
    return os.path.join(TMP, vol, f"seg-{seq:04d}.tar")


def snap() -> dict:
    return tapelib.LEDGER.snapshot()


print(f"== 带段库: {TMP} ==\n-- 0. 断尾段的结构断言 --")
p3 = seg("vol-b", 3)
size3 = os.path.getsize(p3)
with open(p3, "rb") as fh:
    fh.seek(-1024, os.SEEK_END)
    tail = fh.read(1024)
check("断尾段长度仍是 512 整数倍", size3 % 512 == 0, f"size={size3}")
check("断尾段末尾 1024 字节非全零，但最后一个块是零块（只剩一个结束块）",
      tail != b"\0" * 1024 and tail[512:] == b"\0" * 512)
with tarfile.open(p3, "r:") as tf:
    names = tf.getnames()
check("断尾段正文其实完好（meta/manifest/payload 均可列出）",
      {"meta.json", "manifest.json", "payload/db/base.sql"} <= set(names))
check("check_end_blocks 能报出原因", tapelib.check_end_blocks(p3) is not None)

print("\n-- 1. 扫描重建目录：结构坏的即标不可用，其余列待验项，零校验读量 --")
r = CLIENT.get("/volume/vol-b")
check("GET /volume/vol-b 200", r.status_code == 200)
html = r.get_data(as_text=True)
check("页面列出待验项", "待核验" in html)
check("页面标出结束块不全", "结束块不全" in html)
cat_b = web.get_catalog("vol-b")
by_name = {s.name: s for s in cat_b.segments}
check("seg-0003 扫描期即不可用", by_name["seg-0003.tar"].status == tapelib.BAD)
check("seg-0003 原因=结束块不全", by_name["seg-0003.tar"].reason.startswith("结束块不全"))
check("断尾段的备份号仍可从 meta 读出（便于定位同号基线）",
      by_name["seg-0003.tar"].backup_no == 3)
check("其余段均为待核验",
      all(s.status == tapelib.PENDING for n, s in by_name.items() if n != "seg-0003.tar"))
check("扫描不产生校验读量", snap() == {"rebuild": 0, "lookup": 0, "decommission": 0}, str(snap()))

print("\n-- 2. 先列待验项后按需核验：查找 2 号差异包（读量应计入查找桶） --")
before = snap()
r = CLIENT.get("/volume/vol-b/lookup?no=2")
html = r.get_data(as_text=True)
check("查找 2 号差异包 200", r.status_code == 200)
check("基线合格并开放下载", "下载差异包段" in html and "下载基线全量段" in html)
check("命中的基线是 seg-0001.tar", "seg-0001.tar" in html)
after = snap()
expect = body_bytes(seg("vol-b", 1)) + body_bytes(seg("vol-b", 2))
check("查找桶读量 == 差异包+基线两段正文", after["lookup"] - before["lookup"] == expect,
      f"实际 {after['lookup'] - before['lookup']}，应为 {expect}")
check("重建桶不受影响", after["rebuild"] == before["rebuild"])

print("\n-- 3. 下载闸门 --")
before = snap()
r = CLIENT.get("/volume/vol-b/download/seg-0002.tar")
check("合格差异包可下载", r.status_code == 200 and len(r.get_data()) == os.path.getsize(seg("vol-b", 2)))
r = CLIENT.get("/volume/vol-b/download/seg-0001.tar")
check("合格全量可下载", r.status_code == 200)
check("已验段重复下载零新增读量", snap() == before, str(snap()))
r = CLIENT.get("/volume/vol-b/download/seg-0003.tar")
check("断尾段下载被拒 403", r.status_code == 403)
check("拒绝页说明结束块不全", "结束块不全" in r.get_data(as_text=True))
check("拒绝断尾段不产生读量", snap() == before)

print("\n-- 4. 整卷核验（读量计入重建桶） --")
before = snap()
r = CLIENT.post("/volume/vol-b/verify-all")
check("POST verify-all 302 回跳", r.status_code == 302)
after = snap()
verified_now = [4, 5, 6, 7, 8, 9]  # 1、2 已在查找时验过，3 扫描期已判坏
expect = sum(body_bytes(seg("vol-b", i)) for i in verified_now)
check("重建桶读量 == 本次新核验 6 段正文", after["rebuild"] - before["rebuild"] == expect,
      f"实际 {after['rebuild'] - before['rebuild']}，应为 {expect}")
check("seg-0005 缺件", by_name["seg-0005.tar"].reason.startswith("缺件"),
      by_name["seg-0005.tar"].reason)
check("seg-0006 摘要不符", by_name["seg-0006.tar"].reason.startswith("摘要不符"),
      by_name["seg-0006.tar"].reason)
check("seg-0004 自身核验通过（基线问题不影响本段结论）",
      by_name["seg-0004.tar"].status == tapelib.OK)

print("\n-- 5. 基线问题的原因说明（其余恢复点照常） --")
r = CLIENT.get("/volume/vol-b/lookup?no=4")
html = r.get_data(as_text=True)
check("4 号差异包：基线断尾未过核验", "未通过核验：结束块不全" in html)
check("4 号差异包不开放下载", "下载未开放" in html)
r = CLIENT.get("/volume/vol-b/download/seg-0004.tar")
check("4 号差异包下载被拒 403", r.status_code == 403)
r = CLIENT.get("/volume/vol-b/lookup?no=7")
check("7 号差异包：基线 42 号不存在", "不存在" in r.get_data(as_text=True))
r = CLIENT.get("/volume/vol-b/lookup?no=8")
html = r.get_data(as_text=True)
check("8 号差异包：基线 2 号是差异包，不能互为基线", "不能互为基线" in html)
r = CLIENT.get("/volume/vol-b/lookup?no=9")
html = r.get_data(as_text=True)
check("9 号差异包：同号（自身）基线被拒", "seg-0009.tar（差异）" in html and "不能互为基线" in html)

print("\n-- 6. 同号基线卷 vol-c：凭摘要各归其主 --")
cat_c = web.get_catalog("vol-c")
fulls10 = [s for s in cat_c.segments if s.backup_no == 10]
check("vol-c 有两个 10 号全量段", len([s for s in fulls10 if s.kind == "full"]) == 2)
before = snap()
r = CLIENT.get("/volume/vol-c/lookup?no=11")
html = r.get_data(as_text=True)
check("11 号差异包命中同号中的 seg-0002.tar", "合格基线" in html and "seg-0002.tar" in html)
check("页面提示存在 2 个 10 号段", "2 个 10 号段" in html)
r = CLIENT.get("/volume/vol-c/lookup?no=13")
html = r.get_data(as_text=True)
check("13 号差异包命中同号中的 seg-0001.tar", "合格基线" in html and "seg-0001.tar" in html)
r = CLIENT.get("/volume/vol-c/lookup?no=12")
html = r.get_data(as_text=True)
check("12 号差异包：摘要谁都不符，无合格基线", "摘要与差异包登记不符" in html and "下载未开放" in html)
r = CLIENT.get("/volume/vol-c/download/seg-0004.tar")
check("12 号差异包下载被拒 403", r.status_code == 403)
after = snap()
expect = sum(body_bytes(seg("vol-c", i)) for i in range(1, 6))
check("vol-c 三次查找的读量 == 5 段正文（基线候选只验一次）",
      after["lookup"] - before["lookup"] == expect,
      f"实际 {after['lookup'] - before['lookup']}，应为 {expect}")
check("vol-c 查找期间重建桶零增长", after["rebuild"] == before["rebuild"])
r = CLIENT.get("/volume/vol-c/lookup?no=10")
check("查找全量备份号给出提示", "全量备份而非差异包" in r.get_data(as_text=True))

print("\n-- 7. 规范卷 vol-a 全流程 --")
CLIENT.post("/volume/vol-a/verify-all")
r = CLIENT.get("/volume/vol-a/lookup?no=5")
html = r.get_data(as_text=True)
check("5 号差异包合格基线 seg-0003.tar", "合格基线" in html and "seg-0003.tar" in html)
r = CLIENT.get("/volume/vol-a/download/seg-0005.tar")
check("5 号差异包可下载", r.status_code == 200)

print("\n-- 9. 下架：副本齐全的 vol-d 办成，旧链接给出提示 --")
before = snap()
r = CLIENT.post("/volume/vol-d/decommission")
html = r.get_data(as_text=True)
check("下架 vol-d 200 且办成", r.status_code == 200 and "已下架" in html)
check("结果页列出副本所在卷 vol-a", "有副本：vol-a" in html)
expect = sum(body_bytes(seg("vol-d", i)) for i in range(1, 6))
check("下架桶读量 == vol-d 五段正文（副本候选在 vol-a 均已验过，零新增）",
      snap()["decommission"] - before["decommission"] == expect,
      f"实际 {snap()['decommission'] - before['decommission']}，应为 {expect}")
check("下架核对不动重建/查找两桶",
      snap()["rebuild"] == before["rebuild"] and snap()["lookup"] == before["lookup"])
r = CLIENT.get("/")
check("卷列表标出 vol-d 已下架", "已下架" in r.get_data(as_text=True))
r = CLIENT.get("/volume/vol-d")
check("已下架卷目录重建页 410 提示", r.status_code == 410 and "已下架" in r.get_data(as_text=True))
r = CLIENT.get("/volume/vol-d/lookup?no=2")
check("已下架卷旧查找链接 410 提示", r.status_code == 410 and "已下架" in r.get_data(as_text=True))
r = CLIENT.get("/volume/vol-d/download/seg-0001.tar")
check("已下架卷旧下载链接 410 提示", r.status_code == 410 and "已下架" in r.get_data(as_text=True))
r = CLIENT.post("/volume/vol-d/verify-all", follow_redirects=False)
check("已下架卷核验 POST 回跳列表", r.status_code == 302)
r = CLIENT.get("/volume/vol-a/lookup?no=2")
check("下架后其他卷照常查找", r.status_code == 200 and "下载差异包段" in r.get_data(as_text=True))

print("\n-- 10. 下架被拒：缺副本列出受影响恢复点，分散两卷不能凑 --")
# vol-d 已下架：vol-a 的 2 号点副本在 vol-e；4 号点无副本；5 号点的差异在
# vol-e、全量在 vol-f，分散两卷不能凑成一份
before = snap()
r = CLIENT.post("/volume/vol-a/decommission")
html = r.get_data(as_text=True)
check("vol-a 下架被拒，留在架上", r.status_code == 200 and "留在架上" in html)
check("2 号点核到 vol-e 的副本", "有副本：vol-e" in html)
check("4、5 号点列为缺副本", html.count("缺副本") >= 2)
check("5 号点说明无配套全量（差异在 vol-e、全量在 vol-f，不能凑）", "配套全量" in html)
expect = sum(body_bytes(seg("vol-e", i)) for i in range(1, 4))
check("下架桶读量 == vol-e 三段正文（vol-f 的全量不构成候选，未被读取）",
      snap()["decommission"] - before["decommission"] == expect,
      f"实际 {snap()['decommission'] - before['decommission']}，应为 {expect}")
r = CLIENT.get("/volume/vol-a")
check("vol-a 仍在架（目录页 200）", r.status_code == 200)
before = snap()
r = CLIENT.post("/volume/vol-b/decommission")
html = r.get_data(as_text=True)
check("vol-b 下架被拒（2 号点缺副本）", "留在架上" in html and "缺副本" in html)
check("本已不可用的差异包列为不参与核对", "不参与副本核对" in html and "seg-0007.tar" in html)
check("vol-b 各段与候选均已验过，本次零新增读量", snap() == before, str(snap()))

print("\n-- 11. 读带出错无法确认：说明原因并保留原状态 --")
# vol-h：20 全量 + 21 差异（合格）；vol-i：20 全量副本合格、21 差异副本摘要不符
vh = os.path.join(TMP, "vol-h")
os.makedirs(vh)
h20 = make_fixtures.build_segment(os.path.join(vh, "seg-0001.tar"), 20, "full",
                                  {"db/base.sql": make_fixtures.content("h20-base", 2048)})
make_fixtures.build_segment(os.path.join(vh, "seg-0002.tar"), 21, "diff",
                            {"db/delta-0021.sql": make_fixtures.content("h21-delta", 1024)},
                            baseline_no=20, baseline_sha256=h20)
vi = os.path.join(TMP, "vol-i")
os.makedirs(vi)
make_fixtures.build_segment(os.path.join(vi, "seg-0001.tar"), 20, "full",
                            {"db/base.sql": make_fixtures.content("h20-base", 2048)})
make_fixtures.build_segment(os.path.join(vi, "seg-0002.tar"), 21, "diff",
                            {"db/delta-0021.sql": make_fixtures.content("h21-delta", 1024)},
                            baseline_no=20, baseline_sha256=h20, corrupt="digest")
before = snap()
r = CLIENT.post("/volume/vol-h/decommission")
html = r.get_data(as_text=True)
check("vol-h 下架被拒，留在架上", "留在架上" in html)
check("21 号点标为无法确认", "无法确认" in html)
check("说明原因：vol-i 的 seg-0002.tar 摘要不符", "seg-0002.tar" in html and "摘要不符" in html)
expect = (body_bytes(seg("vol-h", 1)) + body_bytes(seg("vol-h", 2))
          + body_bytes(seg("vol-i", 2)))
check("下架桶读量 == vol-h 两段 + vol-i 故障差异段正文",
      snap()["decommission"] - before["decommission"] == expect,
      f"实际 {snap()['decommission'] - before['decommission']}，应为 {expect}")
r = CLIENT.get("/volume/vol-h")
check("vol-h 仍在架", r.status_code == 200)
r = CLIENT.get("/volume/vol-h/lookup?no=21")
check("vol-h 的 21 号恢复点照常可办", "下载差异包段" in r.get_data(as_text=True))

print("\n-- 12. 并发争用最后副本：互为唯一副本的两卷同时下架 --")
# vol-j 与 vol-k 内容逐字节一致（30 全量 + 31 差异），是彼此唯一的副本
for v in ("vol-j", "vol-k"):
    vd = os.path.join(TMP, v)
    os.makedirs(vd)
    j30 = make_fixtures.build_segment(os.path.join(vd, "seg-0001.tar"), 30, "full",
                                      {"db/base.sql": make_fixtures.content("j30-base", 2048)})
    make_fixtures.build_segment(os.path.join(vd, "seg-0002.tar"), 31, "diff",
                                {"db/delta-0031.sql": make_fixtures.content("j31-delta", 1024)},
                                baseline_no=30, baseline_sha256=j30)
barrier = threading.Barrier(2)
race: dict[str, str] = {}


def decommission_worker(vol: str) -> None:
    c = web.app.test_client()
    barrier.wait(timeout=10)
    race[vol] = c.post(f"/volume/{vol}/decommission").get_data(as_text=True)


threads = [threading.Thread(target=decommission_worker, args=(v,)) for v in ("vol-j", "vol-k")]
for t in threads:
    t.start()
for t in threads:
    t.join(timeout=60)
check("两个并发下架都返回结果", len(race) == 2)
offline = [v for v in ("vol-j", "vol-k") if not web.SHELF.is_on_shelf(v)]
check("并发争用最后副本：恰好一卷办成下架", len(offline) == 1, f"下架={offline}")
if len(offline) == 1:
    winner, loser = offline[0], ("vol-j" if offline[0] == "vol-k" else "vol-k")
    check("办成的一卷结果显示已下架", "已下架" in race[winner])
    check("未办成的一卷留在架上并列出缺副本",
          "留在架上" in race[loser] and "缺副本" in race[loser])
    r = CLIENT.get(f"/volume/{loser}")
    check("未办成的一卷仍在架可访问", r.status_code == 200)
    r = CLIENT.get(f"/volume/{winner}")
    check("办成的一卷旧链接 410 提示", r.status_code == 410)

print("\n-- 13. 台账清零（含下架桶） --")
CLIENT.post("/reset-reads")
check("清零后三桶归零", snap() == {"rebuild": 0, "lookup": 0, "decommission": 0})

print(f"\n== 结果: {'全部通过' if not FAILS else f'{len(FAILS)} 项失败: {FAILS}'} ==")
sys.exit(1 if FAILS else 0)
