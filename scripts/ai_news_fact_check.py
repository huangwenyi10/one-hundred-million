#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI热点新闻（资讯栏目 · 非训练营）· 事实形态门禁（确定性文本检查 · 仅标准库）

用途（见 references/ai-news.md §4）：
  AI热点新闻资讯栏目是编造风险最高的一类内容，写稿后、进入 Step 2 前跑本脚本，
  拦住「未证实话术 / 无来源台账 / L1 一手源不足 / 超时效 / 无动手验证」。

  ⚠️ 本脚本只管**形态**，不证明事实为真。每个数字、日期、版本、价格、
  性能声明仍须由技能联网核到 L1 一手原文（中英双语并行）；核不到就删掉或
  留白。不得把 PASS 当成事实正确（作者硬规则：正确性优先于完整性）。

用法：
  python3 scripts/ai_news_fact_check.py "<口播稿.txt>" \
      --sources "<标题>_<日期>-<NN>/build/ai_news_sources.md" \
      [--event-date YYYY-MM-DD] [--max-age 7]

台账 build/ai_news_sources.md 格式（纯文本，键值行 + 源行）：
  # AI热点新闻事实台账
  eventKey: 某厂|发布某模型|2026-12-10
  eventDate: 2026-12-10
  line: 模型发布
  handsOn: 用官方 API 跑同题对比，记录真实输出与耗时
  [S1] L1 https://example.com/official-announcement | 官方公告 | 2026-12-10 | 声明：...
  [S2] L1 https://example.com/model-card | 官方模型卡 | 2026-12-10 | 声明：...

退出码：0 = BLOCK 清零（可进 Step 2）；1 = 有 BLOCK（返工）；2 = 参数/文件错误。
"""
import argparse
import os
import re
import sys
from datetime import date, datetime

NEWS_LINES = ["模型发布", "产品与工具", "开源生态", "政策与合规",
              "产业与资本", "安全与事故", "论文与基准"]

UNVERIFIED = [
    (r"据传|传闻|据悉|据内部|内部消息|消息人士|业内透露|知情人士|网友爆料|网传|疑似",
     "未证实消息源话术"),
    (r"有望|或将|预计将|可能会在|据推测|不难推测|大概率会",
     "推断性预测话术"),
    (r"据说|听说|有消息称|消息显示(?!：)", "模糊归属话术"),
]
HYPE = [
    (r"史无前例|颠覆|碾压|彻底改变|一统|封神|炸了|暴涨|史上最|完爆",
     "夸张宣传词"),
]
URL_RE = re.compile(r"https?://|www\.[a-zA-Z0-9-]+\.", re.I)
DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
SOURCE_RE = re.compile(r"^\[S\d+\]\s*(L[1-5])\s+(.+?)\s*\|\s*(.+?)\s*\|\s*(20\d{2}-\d{2}-\d{2})\s*\|\s*(.+)$")


def add(out, level, tag, detail):
    out.append((level, tag, detail))


def parse_ledger(path, out):
    kv, sources = {}, []
    with open(path, "r", encoding="utf-8") as f:
        for lineno, raw in enumerate(f, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            m = SOURCE_RE.match(line)
            if m:
                lvl, where, _, checked, claim = m.groups()
                sources.append({"level": lvl.upper(), "where": where.strip(),
                                "checked": checked, "claim": claim.strip(), "line": lineno})
                continue
            m = re.match(r"^(eventKey|eventDate|line|handsOn)\s*[:：]\s*(.+)$", line)
            if m:
                kv[m.group(1)] = m.group(2).strip()
            elif line.startswith("[S"):
                add(out, "BLOCK", "台账源行格式",
                    f"第 {lineno} 行不符合 `[S1] L1 <出处> | <来源名> | YYYY-MM-DD | 声明：...`")
    return kv, sources


def main(argv=None):
    ap = argparse.ArgumentParser(description="AI热点新闻（资讯栏目）事实形态门禁")
    ap.add_argument("script", help="口播稿 .txt 路径")
    ap.add_argument("--sources", required=True, help="build/ai_news_sources.md 事实台账")
    ap.add_argument("--event-date", default=None, help="事件日期 YYYY-MM-DD（缺省取台账 eventDate）")
    ap.add_argument("--max-age", type=int, default=7, help="时间窗天数（默认 7，上限 14）")
    args = ap.parse_args(argv)

    out = []
    if not os.path.isfile(args.script):
        print(f"[ERROR] 口播稿不存在：{args.script}")
        return 2
    if not os.path.isfile(args.sources):
        print(f"[ERROR] 事实台账不存在：{args.sources}（必产，格式见本脚本头部）")
        return 2

    with open(args.script, "r", encoding="utf-8") as f:
        lines = f.read().splitlines()
    body = "\n".join(lines)

    # 1. 口播稿话术扫描
    for pattern, tag in UNVERIFIED:
        for i, line in enumerate(lines, 1):
            for m in re.finditer(pattern, line):
                add(out, "BLOCK", tag, f"稿第 {i} 行命中「{m.group(0)}」→ 删除或改为 L1 原文表述")
    for pattern, tag in HYPE:
        for i, line in enumerate(lines, 1):
            for m in re.finditer(pattern, line):
                add(out, "WARN", tag, f"稿第 {i} 行「{m.group(0)}」→ 确认能否替换为可核数字")
    if URL_RE.search(body):
        add(out, "BLOCK", "口播稿含站外链接",
            "URL 只能放画面页脚来源标注，不得出现在口播稿（抖音合规红线）")

    # 2. 台账键值
    kv, sources = parse_ledger(args.sources, out)
    for key in ("eventKey", "eventDate", "line", "handsOn"):
        if not kv.get(key):
            add(out, "BLOCK", "台账缺项", f"缺少 {key}: 行")
    if kv.get("line") and kv["line"] not in NEWS_LINES:
        add(out, "BLOCK", "新闻线非法", f"line={kv['line']}，须为 7 条新闻线之一：{' / '.join(NEWS_LINES)}")
    if kv.get("handsOn") and len(kv["handsOn"]) < 10:
        add(out, "BLOCK", "动手验证描述过短",
            "handsOn 须写清跑什么/怎么跑/看什么输出（≥10 字），不许只写「实测一下」")

    # 3. 源数量与级别
    l1 = [s for s in sources if s["level"] == "L1"]
    l2 = [s for s in sources if s["level"] == "L2"]
    if not (len(l1) >= 2 or (len(l1) >= 1 and len(l2) >= 1)):
        add(out, "BLOCK", "一手源不足",
            f"L1={len(l1)} L2={len(l2)}；须 ≥2 个 L1，或 1 个 L1 + 1 个 L2 交叉")
    for s in sources:
        if s["level"] in ("L3", "L4", "L5"):
            add(out, "WARN", "低级别来源", f"台账第 {s['line']} 行 {s['level']} 只能作热度信号，不得作事实依据")
        if not (URL_RE.search(s["where"]) or re.search(r"官方|官网|公告|文档|论文|arXiv|Release|监管", s["where"], re.I)):
            add(out, "BLOCK", "出处不可定位", f"台账第 {s['line']} 行出处「{s['where']}」无法定位到一手源")

    # 4. 时效
    ev = args.event_date or kv.get("eventDate") or ""
    m = DATE_RE.search(ev)
    if not m:
        add(out, "BLOCK", "事件日期缺失或格式错", "须 YYYY-MM-DD（--event-date 或台账 eventDate）")
    else:
        try:
            d = datetime.strptime(m.group(1), "%Y-%m-%d").date()
            age = (date.today() - d).days
            if age < 0:
                add(out, "BLOCK", "事件日期在未来", f"{d} 尚未发生，禁编写")
            elif age > 14:
                add(out, "BLOCK", "超出时效上限", f"事发 {age} 天前 >14 天，候选应 drop")
            elif age > args.max_age:
                add(out, "WARN", "超出时间窗", f"事发 {age} 天前 >{args.max_age} 天，仅深度复现可放宽到 14 天")
            else:
                print(f"[OK] 时效：{d}（{age} 天前，窗口 {args.max_age} 天）")
        except ValueError:
            add(out, "BLOCK", "事件日期非法", ev)

    # 5. 汇总
    blocks = [x for x in out if x[0] == "BLOCK"]
    warns = [x for x in out if x[0] == "WARN"]
    print(f"\nAI热点新闻事实形态门禁：{os.path.basename(args.script)} / {os.path.basename(args.sources)}")
    print(f"  L1={len(l1)} L2={len(l2)} 源行={len(sources)}  新闻线={kv.get('line', '—')}")
    for level, tag, detail in out:
        print(f"  [{level}] {tag}：{detail}")
    if blocks:
        print(f"\nBLOCK={len(blocks)} WARN={len(warns)} → FAIL：改写口播稿 / 补台账后重跑，不得进入 Step 2")
        return 1
    print(f"\nBLOCK=0 WARN={len(warns)} → PASS（形态门禁；事实真伪仍须联网核到 L1 原文）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
