#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""热门生态对象选题 · 形态门禁（确定性文本检查 · 仅标准库）

用途（见 references/hot-ecosystem.md §5）：
  当本期选题属于「热门生态对象」（热门中间件 / 热门技术栈 / 热门 skill /
  热门网站 / 热门开源项目）时，写稿后、进入 Step 2 前跑本脚本，拦住
  「无对象台账 / 无一手源 / 超时效 / 盘点式罗列 / 未证实话术 / 无动手验证」。

  ⚠️ 本脚本只管**形态**，不证明热度为真、不证明事实正确。具体对象的名称、
  版本、star 数、发布日期仍须联网核到 L1 一手原文；核不到就删掉或留白
  （作者硬规则：正确性优先于完整性）。

用法：
  python3 scripts/hot_object_check.py "<口播稿.txt>" \
      --ledger "<工作区>/<标题>_<日期>-<NN>/build/hot_object_sources.md" \
      [--as-of YYYY-MM-DD] [--max-age 30] [--title "<视频标题>"]

台账 build/hot_object_sources.md 格式（纯文本，键值行 + 源行）：
  # 热门生态对象事实台账
  objectName: <具体对象名，按一手源实际名称写>
  category: 中间件|技术栈|skill|网站|开源项目
  firstSeen: 2026-12-10
  camp: 架构师训练营
  handsOn: 本机部署 + 官方 benchmark 跑一项，记录真实输出与耗时
  [S1] L1 https://example.com/official-repo | 官方仓库 README | 2026-12-10 | 声明：版本号与安装方式

退出码：0 = BLOCK 清零（可进 Step 2）；1 = 有 BLOCK（返工）；2 = 参数/文件错误。
"""
import argparse
import os
import re
import sys
from datetime import date, datetime

CATEGORIES = ["中间件", "技术栈", "skill", "网站", "开源项目"]
CAMPS = ["架构师训练营", "大数据训练营", "AI 训练营", "产品经理训练营", "前端训练营",
         "测试训练营", "管理训练营", "软技能训练营", "读书训练营"]

# 一条视频一个对象的反模式：盘点 / 排行榜 / 合集式
ROUNDUP_RE = re.compile(r"十大|盘点|排行榜|排行|最火的?\s*\d+\s*个|Top\s*\d+|TOP\s*\d+|\d+\s*个(最)?热门|一文看懂\s*\d+\s*个")

UNVERIFIED = [
    (r"据传|传闻|据悉|据内部|内部消息|消息人士|业内透露|知情人士|网友爆料|网传|疑似", "未证实消息源话术"),
    (r"有望|或将|预计将|可能会在|据推测|大概率会", "推断性预测话术"),
    (r"据说|听说|有消息称", "模糊归属话术"),
]
HYPE = re.compile(r"史无前例|颠覆|碾压|彻底改变|一统|封神|炸了|暴涨|史上最|完爆")
URL_RE = re.compile(r"https?://|www\.[a-zA-Z0-9-]+\.", re.I)
SOURCE_RE = re.compile(
    r"^\[S\d+\]\s*(L[1-5])\s+(.+?)\s*\|\s*(.+?)\s*\|\s*(20\d{2}-\d{2}-\d{2})\s*\|\s*(.+)$")
KV_KEYS = ("objectName", "category", "firstSeen", "camp", "handsOn")
HANDS_ON_RE = re.compile(
    r"本机实跑|实跑|部署|跑通|复现|benchmark|压测|对比|命令行|终端|控制台|配置|实测|上手|演示|执行|安装|调用")


def add(out, level, tag, detail):
    out.append((level, tag, detail))


def parse_date(value):
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def parse_ledger(path, out):
    kv, sources = {}, []
    with open(path, "r", encoding="utf-8") as f:
        for lineno, raw in enumerate(f, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            m = SOURCE_RE.match(line)
            if m:
                lvl, where, _name, checked, claim = m.groups()
                sources.append({"level": lvl.upper(), "where": where.strip(),
                                "checked": checked, "claim": claim.strip(), "line": lineno})
                continue
            m = re.match(r"^(objectName|category|firstSeen|camp|handsOn)\s*[:：]\s*(.+)$", line)
            if m:
                kv[m.group(1)] = m.group(2).strip()
            elif line.startswith("[S"):
                add(out, "BLOCK", "台账源行格式",
                    "第 %d 行不符合 `[S1] L1 <出处> | <来源名> | YYYY-MM-DD | 声明：...`" % lineno)
    return kv, sources


def main(argv=None):
    ap = argparse.ArgumentParser(description="热门生态对象选题形态门禁")
    ap.add_argument("script", help="口播稿 .txt 路径")
    ap.add_argument("--ledger", required=True, help="build/hot_object_sources.md 事实台账")
    ap.add_argument("--as-of", default=None, help="基准日期 YYYY-MM-DD（缺省取今天）")
    ap.add_argument("--max-age", type=int, default=30, help="热度时间窗天数（默认 30，上限 30）")
    ap.add_argument("--title", default=None, help="视频标题（可选，参与盘点式罗列检查）")
    args = ap.parse_args(argv)

    if args.max_age < 1 or args.max_age > 30:
        print("[ERROR] --max-age 必须在 1~30 之间（本线时间窗上限 30 天）")
        return 2
    as_of = parse_date(args.as_of) if args.as_of else date.today()
    if as_of is None:
        print("[ERROR] --as-of 格式须为 YYYY-MM-DD")
        return 2
    if not os.path.isfile(args.script):
        print("[ERROR] 口播稿不存在：%s" % args.script)
        return 2
    if not os.path.isfile(args.ledger):
        print("[ERROR] 事实台账不存在：%s（必产，格式见本脚本头部）" % args.ledger)
        return 2

    out = []
    kv, sources = parse_ledger(args.ledger, out)

    # 1. 台账键值
    for key in KV_KEYS:
        if not kv.get(key):
            add(out, "BLOCK", "台账缺项", "缺 `%s:`（必填）" % key)
    if kv.get("category") and kv["category"] not in CATEGORIES:
        add(out, "BLOCK", "对象类别非法",
            "category=%s，须为 %s" % (kv["category"], "/".join(CATEGORIES)))
    if kv.get("camp") and kv["camp"] not in CAMPS:
        add(out, "BLOCK", "归属训练营非法",
            "camp=%s，热门生态对象必须归入 9 大训练营之一（不是独立栏目）" % kv["camp"])
    elif kv.get("camp") == "读书训练营":
        add(out, "WARN", "读书营例外", "读书训练营选题锁书本章节，若非书中自然带出的对象请改归对应技术营")

    first = parse_date(kv.get("firstSeen"))
    if kv.get("firstSeen") and first is None:
        add(out, "BLOCK", "首见日期格式", "firstSeen 须为 YYYY-MM-DD")
    elif first is not None:
        age = (as_of - first).days
        if age < 0:
            add(out, "BLOCK", "首见日期超前", "firstSeen 晚于基准日 %s" % as_of)
        elif age > args.max_age:
            add(out, "BLOCK", "超出时间窗",
                "首见 %s，距基准日 %d 天 > %d 天；查不到近 30 天热度信号就弃用该对象"
                % (first, age, args.max_age))

    l1 = [s for s in sources if s["level"] == "L1"]
    if not l1:
        add(out, "BLOCK", "一手源不足", "台账至少 1 条 `[S1] L1 ...`（官方仓库 / 官网 / 官方文档 / Release）")
    for s in sources:
        if s["level"] in ("L1", "L2") and not re.search(r"https?://|github\.com|官方|官网|docs", s["where"], re.I):
            add(out, "WARN", "出处不可定位", "第 %d 行的出处不足以定位一手原文" % s["line"])

    # 2. 口播稿形态
    with open(args.script, "r", encoding="utf-8") as f:
        body = f.read()
    for pattern, tag in UNVERIFIED:
        for m in re.finditer(pattern, body):
            add(out, "BLOCK", tag, "命中「%s」，删掉或改成已核到的一手事实" % m.group(0))
    if ROUNDUP_RE.search(body) or (args.title and ROUNDUP_RE.search(args.title)):
        add(out, "BLOCK", "盘点式罗列", "标题或口播命中清单/盘点式表述，违反「一条视频一个对象」与禁罗列式")
    if not HANDS_ON_RE.search(body):
        add(out, "BLOCK", "无动手验证", "口播稿未出现任何上手/实跑/复现/对比等可照着做的形态")
    if HYPE.search(body):
        add(out, "WARN", "夸张宣传词", "命中夸张词，需有可核数据支撑或删掉")
    if URL_RE.search(body):
        add(out, "WARN", "口播含 URL", "口播稿正文不得出现网址（站外引流红线）")

    blocks = [x for x in out if x[0] == "BLOCK"]
    warns = [x for x in out if x[0] == "WARN"]
    print("\n热门生态对象选题形态门禁：%s / %s" %
          (os.path.basename(args.script), os.path.basename(args.ledger)))
    if args.title:
        print("  标题=%s" % args.title)
    print("  对象=%s 类别=%s 首见=%s 归属=%s 动手=%s" %
          (kv.get("objectName", "—"), kv.get("category", "—"), kv.get("firstSeen", "—"),
           kv.get("camp", "—"), "有" if kv.get("handsOn") else "无"))
    print("  L1=%d 源行=%d" % (len(l1), len(sources)))
    for level, tag, detail in out:
        print("  [%s][%s] %s" % (level, tag, detail))
    print("\nBLOCK=%d WARN=%d → %s（形态门禁；热度与事实真伪仍须联网核到 L1 原文）" %
          (len(blocks), len(warns), "PASS" if not blocks else "FAIL 返工"))
    return 1 if blocks else 0


if __name__ == "__main__":
    sys.exit(main())
