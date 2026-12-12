#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
evolution.py — one-hundred-million 技能「双环自我进化」确定性门禁
（固定规范第 43 / 44 条配套 · 完整规范见 references/self-evolution.md）

运行模式：AUTO（第 44 条，2026-12-07 作者决策「全自动进化，不用确认」）
  * 提议生成即 auto_approved，不再有 pending_author 等待作者拍板。
  * 本脚本负责机器可判定的部分：台账、状态机、固化队列、回归登记、留痕。
  * 语义固化（把提议写成 SKILL.md 条款 / 改脚本常量）由每轮执行本技能的 AI 自动完成，
    不需作者确认；固化结果用 `auto applied` 登记，由 auto_evolve.py 自动回归 + 回滚 + 推送。
  * 保留 approve / reject 仅为兼容历史台账，全自动流程不再调用它们。

职责边界（重要）：
  * 本脚本只负责「可确定的事实」：台账读写、到期计算、统计、状态机、收尾校验。
  * 本脚本不直接改写自然语言规则（语义判断不交给正则），但也不再阻塞等待人工批准。
  * 本脚本 **不臆造任何结论**：评分、证据、复发判定、根因归类全部由调用方显式传入；
    没有数据就明确输出「暂无数据」，不生成占位数字。
  * git 提交 / 推送 / 回滚由 scripts/auto_evolve.py 负责（本脚本不执行外部命令、不联网）。

两个数据层：
  * 技能内 assets/state/ —— 跨客户端共享的长期事实（评分库 / 事实卡片库 / 提议状态机 / 留痕）
  * 工作区 .evolution_state.json —— 本轮执行凭证（brief / score / check 的确定性凭据）

退出码：
  0  成功 / 门禁通过
  1  参数或数据校验失败 / 收尾门禁 FAIL
  2  文件缺失或格式损坏（不静默兜底）
  3  无数据（仅 list/find/stats 类查询，调用方自行判断是否异常）

依赖：仅标准库。不联网、不删除文件、不执行外部命令。
"""

import argparse
import csv
import json
import os
import re
import sys
import tempfile
from datetime import date, datetime, timedelta

SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_ASSETS = os.path.join(SKILL_ROOT, "assets", "state")

DIMENSIONS = ("content", "visual", "audio", "subtitle", "delivery")
DIM_CN = {
    "content": "内容",
    "visual": "视觉",
    "audio": "音频",
    "subtitle": "字幕",
    "delivery": "交付",
}
LEVELS = ("L1", "L2", "L3", "L4", "L5")
DEFAULT_REVIEW_DAYS = 180
REGRESSION_DELTA = 1.5        # 比近 10 期均值低 ≥1.5 分判退步
RAISE_MIN_SCORE = 9.0         # 连续 3 期该维 ≥9 → 生成提档提议（2026-12-12 修订，见 raise_candidates）
RAISE_STREAK = 3
TREND_WINDOW = 10
# 2026-12-12：原提档条件含「零返工/零打回/零门禁 FAIL」，实测 46 期中 45 期有返工、
# 33 期有门禁 FAIL，条件结构性不可达 → threshold_raise 0 次、B 环死亡。改为相对水位判定：
# 连续 N 期高分即触发，返工/打回数降为证据（不否决），让「变好」环真正能转。
RAISE_MAX_REWORK = 2          # 连续 3 期返工均 ≤2 视为工艺稳定（可达成），超出则不提档

# --- 固定规范第 44 条：全自动进化（2026-12-07 起）---
AUTO_MODE = "auto"                    # 不再有人工确认模式；保留常量供审计/回退
STATUS_AUTO_APPROVED = "auto_approved"
AUTO_TASK_FILE = "auto_tasks.json"    # 待自动固化队列，auto_evolve.py 消费
OPEN_PROPOSAL_STATUSES = ("pending_author", "auto_approved")  # 兼容历史台账

LID_RE = re.compile(r"^###\s+(L\d{3})\s+\[([^\]]+)\]\s*(.*)$", re.M)
STATUS_RE = re.compile(r"^\s*-\s*\*\*状态\*\*\s*[：:]\s*(.+)$", re.M)


# ---------------------------------------------------------------------------
# 基础 IO
# ---------------------------------------------------------------------------

def atomic_write_json(path, data):
    """临时文件 + os.replace 原子写，避免多客户端读到半截 JSON。"""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".evo_", suffix=".json",
                               dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def load_json(path, default, label):
    if not os.path.exists(path):
        return json.loads(json.dumps(default))
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (ValueError, OSError) as e:
        print("[FAIL] %s 读取失败：%s（%s）" % (label, path, e), file=sys.stderr)
        print("       不静默重建——请先人工检查文件，避免覆盖已有台账。", file=sys.stderr)
        sys.exit(2)


def append_log(assets_dir, text):
    path = os.path.join(assets_dir, "evolution_log.md")
    os.makedirs(assets_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    with open(path, "a", encoding="utf-8") as f:
        f.write("- `%s` %s\n" % (stamp, text))


def state_path(workspace):
    return os.path.join(workspace, ".evolution_state.json")


def load_state(workspace):
    path = state_path(workspace)
    return load_json(path, {}, "本轮执行凭证 .evolution_state.json")


def save_state(workspace, data):
    atomic_write_json(state_path(workspace), data)


def today(args):
    return args.date or date.today().isoformat()


def parse_kv(items, label, allow_empty_key=False):
    """解析重复传入的 key=value；value 允许含 '=' 与逗号。"""
    out = {}
    for raw in items or []:
        if "=" not in raw:
            print("[FAIL] %s 格式错误：%r（应为 key=value）" % (label, raw), file=sys.stderr)
            sys.exit(1)
        k, v = raw.split("=", 1)
        k, v = k.strip(), v.strip()
        if not k and not allow_empty_key:
            print("[FAIL] %s 的 key 不能为空：%r" % (label, raw), file=sys.stderr)
            sys.exit(1)
        out[k] = v
    return out


# ---------------------------------------------------------------------------
# 台账读取
# ---------------------------------------------------------------------------

def read_learnings(assets_dir):
    """返回 [(lid, category, title, status_text)]；文件不存在视为空登记簿。"""
    path = os.path.join(assets_dir, "learnings.md")
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    matches = list(LID_RE.finditer(text))
    out = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        block = text[m.end():end]
        sm = STATUS_RE.search(block)
        status = sm.group(1).strip() if sm else ""
        out.append((m.group(1), m.group(2).strip(), m.group(3).strip(), status))
    return out


def learning_ids_set(assets_dir):
    return set(x[0] for x in read_learnings(assets_dir))


def load_scores(assets_dir):
    return load_json(os.path.join(assets_dir, "quality_scores.json"),
                     {"schema_version": 1, "entries": []}, "质量评分库")


def load_cards(assets_dir):
    return load_json(os.path.join(assets_dir, "source_cards.json"),
                     {"schema_version": 1, "next_id": 1, "cards": []}, "事实卡片库")


def load_proposals(assets_dir):
    return load_json(os.path.join(assets_dir, "evolution_proposals.json"),
                     {"schema_version": 1, "next_id": 1, "proposals": []}, "提议状态机")


def new_id(store, prefix):
    n = int(store.get("next_id", 1))
    store["next_id"] = n + 1
    return "%s%03d" % (prefix, n)


def add_proposal(assets_dir, ptype, summary, detail, evidence, episode, day):
    """生成提议 = 自动批准 + 入固化队列（第 44 条全自动，无 pending_author 等待）。"""
    store = load_proposals(assets_dir)
    # 去重：同类型 + 同摘要 且仍在处理中/已生效的不重复生成
    alive = OPEN_PROPOSAL_STATUSES + ("approved", "applied")
    for p in store["proposals"]:
        if (p.get("type") == ptype and p.get("summary") == summary
                and p.get("status") in alive):
            return p["id"], False
    pid = new_id(store, "P")
    store["proposals"].append({
        "id": pid,
        "type": ptype,
        "created_at": day,
        "episode": episode or "",
        "summary": summary,
        "detail": detail,
        "evidence": evidence or "",
        "status": STATUS_AUTO_APPROVED,
        "auto_approved_at": day,
        "approved_at": None,
        "approved_note": None,
        "verification": {"result": None, "evidence": None, "at": None},
    })
    atomic_write_json(os.path.join(assets_dir, "evolution_proposals.json"), store)
    enqueue_task(assets_dir, pid, ptype, summary, detail, evidence, day)
    append_log(assets_dir, "生成提议 %s [%s] %s（自动批准已入固化队列，无需作者确认）" %
               (pid, ptype, summary))
    return pid, True


# ---------------------------------------------------------------------------
# 第 44 条：自动固化队列（auto_evolve.py 消费）
# ---------------------------------------------------------------------------

def load_tasks(assets_dir):
    return load_json(os.path.join(assets_dir, AUTO_TASK_FILE),
                     {"schema_version": 1, "mode": AUTO_MODE, "tasks": []}, "自动固化队列")


def save_tasks(assets_dir, store):
    atomic_write_json(os.path.join(assets_dir, AUTO_TASK_FILE), store)


def enqueue_task(assets_dir, pid, ptype, summary, detail, evidence, day):
    """提议生成即入队，等待本轮 AI 自动固化。幂等：已存在则不重复入队。"""
    store = load_tasks(assets_dir)
    if any(t["id"] == pid for t in store["tasks"]):
        return False
    store["tasks"].append({
        "id": pid,
        "type": ptype,
        "summary": summary,
        "detail": detail,
        "evidence": evidence,
        "status": "queued",
        "queued_at": day,
        "files": [],
        "applied_at": None,
        "applied_evidence": "",
        "rollback_reason": "",
    })
    save_tasks(assets_dir, store)
    return True


def find_task(assets_dir, pid):
    store = load_tasks(assets_dir)
    for t in store["tasks"]:
        if t["id"].upper() == pid.upper():
            return store, t
    return store, None


def count_queued(assets_dir):
    return sum(1 for t in load_tasks(assets_dir)["tasks"] if t.get("status") == "queued")


def set_proposal(assets_dir, pid, status):
    """同步提议台账状态（队列是执行真相源，提议台账供审计）。"""
    store = load_proposals(assets_dir)
    for p in store["proposals"]:
        if p["id"].upper() == pid.upper():
            p["status"] = status
            atomic_write_json(os.path.join(assets_dir, "evolution_proposals.json"), store)
            return True
    return False


def enqueue_legacy(assets_dir, day):
    """把历史 pending_author / 已自动批准但缺队列项的提议补齐入队（幂等）。"""
    props = load_proposals(assets_dir)["proposals"]
    n = 0
    for p in props:
        if p.get("status") in OPEN_PROPOSAL_STATUSES:
            if enqueue_task(assets_dir, p["id"], p.get("type", ""), p.get("summary", ""),
                            p.get("detail", ""), p.get("evidence", ""), day):
                n += 1
    return n


# ---------------------------------------------------------------------------
# 统计
# ---------------------------------------------------------------------------

def trend(entries, current_episode):
    """近 N 期各维均值（排除本轮），返回 {dim: avg} 或 {}。"""
    hist = [e for e in entries if e.get("episode") != current_episode][-TREND_WINDOW:]
    if not hist:
        return {}
    out = {}
    for d in DIMENSIONS:
        vals = [float(e["scores"][d]) for e in hist if d in e.get("scores", {})]
        if vals:
            out[d] = round(sum(vals) / len(vals), 2)
    return out


def raise_candidates(entries):
    """连续 RAISE_STREAK 期某维 ≥9 且工艺稳定 → 提档候选。

    2026-12-12 修订（L155）：原条件要求「零返工/零打回/零门禁 FAIL」，实测 46 期中
    45 期有返工、33 期有门禁 FAIL，结构性不可达 → threshold_raise 从未触发，B 环名存实亡。
    新判据用相对水位：连续 3 期该维 ≥9 且这 3 期平均返工 ≤RAISE_MAX_REWORK（工艺稳定即可），
    返工/打回/门禁 FAIL 数降为证据附在提议里、不再一票否决。提档仍是「提议」，
    具体阈值上调由 AI 结合当期门禁给出，不自动放宽任何硬门禁。
    """
    if len(entries) < RAISE_STREAK:
        return []
    recent = entries[-RAISE_STREAK:]
    avg_rework = sum(int(e.get("rework_count", 0)) for e in recent) / len(recent)
    if avg_rework > RAISE_MAX_REWORK:
        return []
    out = []
    for d in DIMENSIONS:
        ok = all(float(e.get("scores", {}).get(d, 0)) >= RAISE_MIN_SCORE for e in recent)
        if ok:
            out.append(d)
    return out


# ---------------------------------------------------------------------------
# 子命令：audience（第 46 条 · 观众信号，2026-12-12 起）
# ---------------------------------------------------------------------------

def cmd_audience(args):
    """从 metrics.csv 读真实平台数据，输出观众信号报告；不臆造、不修改任何台账。

    这是自我进化 B 环唯一来自「观众」而非「自评」的信号源。有数据则给出
    完播率水位 / 爆款方向 / 高效档位供 Step 0 反哺；无数据则明确输出
    「无数据保守档」，绝不把空表当成「数据很好」。
    """
    path = args.csv
    if not os.path.exists(path):
        print("[无数据] metrics.csv 不存在 → 无数据保守档（S/M 优先、L≤15 分钟、钩子密度上调）")
        return 3
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        print("[无数据] metrics.csv 无数据行 → 无数据保守档")
        return 3

    def num(v):
        if v is None:
            return None
        s = str(v).strip().replace(",", "")
        if not s:
            return None
        m = re.search(r"(\d+(?:\.\d+)?)", s)
        if not m:
            return None
        x = float(m.group(1))
        if "%" in s and x > 1:
            x = x / 100.0
        return x

    data_cols = ["播放", "完播率", "点赞", "评论", "收藏", "涨粉", "爆款"]
    filled = {c: [r for r in rows if str(r.get(c, "")).strip()] for c in data_cols}
    total = len(rows)
    with_data = sum(1 for r in rows if str(r.get("播放", "")).strip())

    print("=" * 62)
    print("观众信号报告 · metrics.csv · %s" % today(args))
    print("=" * 62)
    print("总期数 %d｜有真实平台数据 %d 期（%.0f%%）" %
          (total, with_data, 100.0 * with_data / total if total else 0))
    if with_data == 0:
        print("\n[结论] 无观众数据 → 无数据保守档。所有反哺判定禁用，不得据空表放行选题。")
        print("       先跑 `python3 scripts/douyin_metrics_sync.py sync` 授权拉取（第 46 条）。")
        return 3

    print("\n[各字段回填率]")
    for c in data_cols:
        print("  %-4s %d/%d" % (c, len(filled[c]), total))

    rates = [num(r.get("完播率")) for r in filled["完播率"]]
    rates = [x for x in rates if x is not None]
    if rates:
        avg = sum(rates) / len(rates)
        low = [r for r in rows if num(r.get("完播率")) is not None and num(r.get("完播率")) < 0.20]
        print("\n[完播率] 均值 %.1f%%｜最低 %.1f%%｜<20%% 的期数 %d" %
              (avg * 100, min(rates) * 100, len(low)))
        if low:
            print("  掉速期（下期禁产同类）：")
            for r in low[:10]:
                print("    - #%s《%s》完播 %s｜%s" %
                      (r.get("期号", "?"), r.get("标题", "?")[:24],
                       r.get("完播率"), r.get("训练营", "?")))
    else:
        print("\n[完播率] 无真实完播率数据 → 完播门禁禁用，走保守档（禁止推断）")

    hot = [r for r in rows if str(r.get("爆款", "")).strip().upper().startswith("Y")]
    print("\n[爆款] %d 期" % len(hot))
    for r in hot[:10]:
        print("  - #%s《%s》播放 %s｜%s" %
              (r.get("期号", "?"), r.get("标题", "?")[:24], r.get("播放", "?"), r.get("训练营", "?")))

    # 按训练营分组的完播率，供选题反哺（真实数据才统计）
    by_camp = {}
    for r in rows:
        camp = r.get("训练营", "?") or "?"
        rate = num(r.get("完播率"))
        if rate is not None:
            by_camp.setdefault(camp, []).append(rate)
    if by_camp:
        print("\n[分训练营完播水位]")
        for camp, vals in sorted(by_camp.items()):
            print("  %-10s n=%d 均值 %.1f%%" % (camp, len(vals), sum(vals) / len(vals) * 100))

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "csv": os.path.abspath(path),
        "total": total,
        "with_data": with_data,
        "fill_rate": {c: len(filled[c]) for c in data_cols},
        "completion_avg": round(sum(rates) / len(rates), 4) if rates else None,
        "low_completion_episodes": [r.get("期号") for r in low] if rates else [],
        "hot_episodes": [r.get("期号") for r in hot],
    }
    out = args.out or os.path.join(DEFAULT_ASSETS, "audience_signals.json")
    atomic_write_json(out, report)
    print("\n报告已写入：%s" % out)
    return 0


# ---------------------------------------------------------------------------
# 子命令：brief（Step 0 第 0 条）
# ---------------------------------------------------------------------------

def cmd_brief(args):
    a = args.assets_dir
    day = today(args)
    # 1) 资料卡片到期（确定性：只改 status，不改任何规则）
    expired = expire_cards(a, day, write=True, quiet=True)

    # 1-b) 上轮显式 defer 的任务本轮重新入队（第 44 条：延后不是豁免）
    tstore = load_tasks(a)
    revived = 0
    for t in tstore["tasks"]:
        if t.get("status") == "deferred":
            t["status"] = "queued"
            t["requeued_at"] = day
            revived += 1
    if revived:
        save_tasks(a, tstore)
        append_log(a, "上轮 %d 条延后固化任务本轮重新入队（延后不豁免）" % revived)

    learnings = read_learnings(a)
    open_items = [(lid, cat, st) for lid, cat, _t, st in learnings if "open" in st.lower()]
    unverified = [(lid, cat, st) for lid, cat, _t, st in learnings
                  if st and "open" not in st.lower()
                  and not any(k in st for k in ("verified", "distilled", "archived"))]

    cards = load_cards(a)["cards"]
    stale_cards = [c for c in cards if c.get("status") == "stale"
                   or (c.get("status") == "valid" and (c.get("review_due") or "9999") <= day)]

    props = load_proposals(a)["proposals"]
    pending = [p for p in props if p.get("status") in OPEN_PROPOSAL_STATUSES]
    tasks = load_tasks(a)["tasks"]
    queued = [t for t in tasks if t.get("status") == "queued"]
    pending_verify = [p for p in props
                      if p.get("status") == "applied"
                      and not (p.get("verification") or {}).get("result")]

    scores = load_scores(a)["entries"]
    # 口径与 score 一致：拿「上一轮分数」比「排除上一轮后的近 N 期均值」，避免均值被上轮自身稀释
    last_episode = scores[-1].get("episode", "") if scores else ""
    avgs = trend(scores, last_episode)
    weak = []
    if scores:
        last = scores[-1]
        for d in DIMENSIONS:
            v = float(last.get("scores", {}).get(d, 0))
            if d in avgs and v <= avgs[d] - REGRESSION_DELTA:
                weak.append("%s %s→%.1f（近%d期均值 %.2f）" % (DIM_CN[d], d, v, TREND_WINDOW, avgs[d]))

    print("=" * 62)
    print("本轮进化开工清单 · %s · episode=%s" % (day, args.episode or "(未指定)"))
    print("=" * 62)
    print("\n[A环·防复发] learnings.md 未闭环项：%d" % len(open_items))
    for lid, cat, st in open_items:
        print("  - %s [%s] %s" % (lid, cat, st[:90]))
    if unverified:
        print("  待验证（fixed 未 verified）：%d" % len(unverified))
        for lid, cat, st in unverified:
            print("  - %s [%s] %s" % (lid, cat, st[:90]))
    if not open_items and not unverified:
        print("  （无未闭环项）")

    print("\n[B环·本轮重点改进项]")
    if weak:
        for w in weak:
            print("  - 退步：%s → 本轮须针对性改进，且收尾必须登记 learnings" % w)
    elif avgs:
        print("  - 上轮无维度退步（近%d期均值：%s）" %
              (TREND_WINDOW, ", ".join("%s %.2f" % (DIM_CN[d], v) for d, v in avgs.items())))
    else:
        print("  - 暂无评分数据，本轮无法做趋势对比（不做推断，先录第 1 条评分）")

    retired = [c for c in cards if c.get("status") == "retired"]
    print("\n[内容资料] 到期/待复核事实卡片：%d（本次新标记 stale %d）｜已停用 retired %d（禁复用）" %
          (len(stale_cards), expired, len(retired)))
    for c in stale_cards[:20]:
        print("  - %s [%s] %s（来源 %s，核实于 %s）" %
              (c["id"], c["status"], c["claim"][:60], c.get("source", ""), c.get("verified_at", "")))
    if len(stale_cards) > 20:
        print("  ... 另有 %d 条，用 `source list --status stale` 查看" % (len(stale_cards) - 20))
    if retired:
        print("  retired 结论一律不得复用；`source find` 命中时会明确标注停用原因。")

    print("\n[自动固化队列·无需作者确认] 待固化：%d｜自动批准提议 %d" % (len(queued), len(pending)))
    for t in queued:
        print("  - %s [%s] %s" % (t["id"], t["type"], t["summary"][:80]))
    print("[待验证] 已固化但尚未验证是否生效：%d" % len(pending_verify))
    for p in pending_verify:
        print("  - %s [%s] %s" % (p["id"], p["type"], p["summary"]))

    # 第 46 条：观众信号摘要并入开工清单（B 环唯一观众侧输入，杜绝空转）
    metrics_path = "/Users/ay/WorkBuddy/2026-08-30-21-04-18/metrics.csv"
    print("\n[观众信号·第46条] ", end="")
    if os.path.exists(metrics_path):
        with open(metrics_path, encoding="utf-8-sig", newline="") as f:
            mrows = list(csv.DictReader(f))
        mdata = sum(1 for r in mrows if str(r.get("播放", "")).strip())
        if mdata:
            rates = []
            for r in mrows:
                s = str(r.get("完播率", "")).strip().replace("%", "")
                if s:
                    try:
                        x = float(s)
                        rates.append(x / 100 if x > 1 else x)
                    except ValueError:
                        pass
            low = sum(1 for x in rates if x < 0.20)
            print("真实数据 %d/%d 期｜完播均值 %.1f%%｜<20%% 掉速期 %d → 反哺门禁生效" %
                  (mdata, len(mrows), (sum(rates) / len(rates) * 100) if rates else 0, low))
        else:
            print("7 列全空 → 无数据保守档（S/M 优先、L≤15 分钟、钩子密度上调）；"
                  "先跑 douyin_metrics_sync.py sync 授权拉取")
    else:
        print("metrics.csv 缺失 → 无数据保守档")

    print("\n本轮动作：①逐条核对 A 环 ②对 B 环弱项定改进动作 ③涉及 stale 卡片的主题先回源复核"
          " ④核对观众信号，无数据时走保守档不空转")
    print("          ④Step 1 取材先跑 `source find --keyword <关键词>` 复用已核实事实")
    print("          ⑤【全自动】Step 8 收尾前清空固化队列：AI 自动固化 → `auto applied` / `auto defer`")
    print("=" * 62)

    save_state(args.workspace, {
        "schema_version": 1,
        "episode": args.episode or "",
        "brief_at": datetime.now().isoformat(timespec="seconds"),
        "brief_date": day,
        "checklist": {
            "open_learnings": [x[0] for x in open_items],
            "stale_cards": [c["id"] for c in stale_cards],
            "auto_queue": [t["id"] for t in queued],
            "pending_verify": [p["id"] for p in pending_verify],
            "weak_dimensions": weak,
        },
        "score_at": None,
        "learning_ids": None,
        "no_issues": None,
        "regression_dims": [],
    })
    print("\n已写本轮执行凭证：%s" % state_path(args.workspace))
    return 0


# ---------------------------------------------------------------------------
# 子命令：score（Step 8 收尾）
# ---------------------------------------------------------------------------

def cmd_score(args):
    a = args.assets_dir
    day = today(args)
    scores = parse_kv(args.scores, "--scores")
    evidences = parse_kv(args.evidence, "--evidence")

    missing = [d for d in DIMENSIONS if d not in scores]
    extra = [d for d in scores if d not in DIMENSIONS]
    if missing or extra:
        print("[FAIL] --scores 必须且只能含 5 维：%s；缺 %s，多 %s" %
              (", ".join(DIMENSIONS), missing or "无", extra or "无"), file=sys.stderr)
        return 1
    numeric = {}
    for d in DIMENSIONS:
        try:
            v = float(scores[d])
        except ValueError:
            print("[FAIL] %s 分值不是数字：%r" % (d, scores[d]), file=sys.stderr)
            return 1
        if not (0 <= v <= 10):
            print("[FAIL] %s 分值须在 0~10：%s" % (d, v), file=sys.stderr)
            return 1
        numeric[d] = v
    # 每维必须有证据：防止凭感觉打分（作者硬规则：正确性优先，不臆造）
    no_evidence = [d for d in DIMENSIONS if not evidences.get(d, "").strip()]
    if no_evidence:
        print("[FAIL] 以下维度缺 --evidence（无证据不录分）：%s" % ", ".join(no_evidence), file=sys.stderr)
        return 1

    if bool(args.learning_ids) == bool(args.no_issues):
        print("[FAIL] 必须二选一：--learning-ids <本轮登记的 LID 列表> 或 --no-issues（本轮确无问题）",
              file=sys.stderr)
        return 1
    lids = [x.strip() for x in (args.learning_ids or "").split(",") if x.strip()]
    if lids:
        known = learning_ids_set(a)
        unknown = [x for x in lids if x not in known]
        if unknown:
            print("[FAIL] 以下 LID 在 learnings.md 中不存在（禁止只写 metrics.csv 备注）：%s" %
                  ", ".join(unknown), file=sys.stderr)
            return 1

    store = load_scores(a)
    # 同一 episode 重复录入视为重跑：替换而非追加，保持台账唯一
    store["entries"] = [e for e in store["entries"] if e.get("episode") != args.episode]
    avgs = trend(store["entries"], args.episode)
    regression = []
    for d in DIMENSIONS:
        if d in avgs and numeric[d] <= avgs[d] - REGRESSION_DELTA:
            regression.append(d)

    entry = {
        "episode": args.episode,
        "date": day,
        "title": args.title,
        "camp": args.camp,
        "tier": args.tier,
        "scores": numeric,
        "evidence": {d: evidences[d] for d in DIMENSIONS},
        "rework_count": args.rework,
        "author_rejections": args.rejections,
        "gate_failures": args.gate_failures,
        "learning_ids": lids,
        "no_issues": bool(args.no_issues),
        "regression_dims": regression,
        "notes": args.notes or "",
    }
    store["entries"].append(entry)
    atomic_write_json(os.path.join(a, "quality_scores.json"), store)

    print("已录评分：%s《%s》 %s/%s" % (args.episode, args.title, args.camp, args.tier))
    for d in DIMENSIONS:
        base = ("近%d期均值 %.2f" % (TREND_WINDOW, avgs[d])) if d in avgs else "暂无历史基线"
        print("  %-4s %-8s %4.1f  %s" % (d, DIM_CN[d], numeric[d], base))
    print("  返工 %d / 作者打回 %d / 门禁 FAIL %d" %
          (args.rework, args.rejections, args.gate_failures))

    if regression:
        print("\n[退步告警] 以下维度比近%d期均值低 ≥%.1f → %s" %
              (TREND_WINDOW, REGRESSION_DELTA, ", ".join(DIM_CN[d] for d in regression)))
        print("  本轮收尾**必须**在 learnings.md 登记一条「流程缺口」并在 --learning-ids 里列出；")
        print("  若填了 --no-issues，check 会 FAIL。")
        if args.no_issues:
            print("  [FAIL] 本轮存在退步却声明 --no-issues，评分已写入但收尾门禁不会通过。", file=sys.stderr)

    # 连续达标 → 合并成 1 条「提档提议」，不自动改任何阈值（避免一次刷屏 5 条）
    candidates = raise_candidates(store["entries"])
    if candidates:
        dim_cn = "、".join(DIM_CN[d] for d in candidates)
        summary = "%d 个维度阈值提档（%s；连续%d期 ≥%.0f 且平均返工≤%g）" % (
            len(candidates), dim_cn, RAISE_STREAK, RAISE_MIN_SCORE, RAISE_MAX_REWORK)
        evidence_lines = []
        for d in candidates:
            evidence_lines.append("%s：%s" % (DIM_CN[d], ", ".join(
                "%.1f" % float(e["scores"][d]) for e in store["entries"][-RAISE_STREAK:])))
        pid, created = add_proposal(
            a, "threshold_raise", summary,
            "建议对上述维度各上调一项硬指标一档；具体目标值须由 AI 结合当期门禁输出给出并经作者确认，"
            "确认前脚本与 SKILL.md 一律不动。",
            "最近 %d 期评分｜%s" % (RAISE_STREAK, "；".join(evidence_lines)),
            args.episode, day)
        print("  [自动批准·已入固化队列] %s %s %s" %
              (pid, "(新建)" if created else "(已存在，跳过)", summary))

    st = load_state(args.workspace)
    if not st.get("brief_at"):
        print("  [WARN] 本轮未跑过 brief，执行凭证缺失；check 会 FAIL。", file=sys.stderr)
    st["episode"] = args.episode
    st["score_at"] = datetime.now().isoformat(timespec="seconds")
    st["learning_ids"] = lids
    st["no_issues"] = bool(args.no_issues)
    st["regression_dims"] = regression
    save_state(args.workspace, st)
    append_log(a, "评分 %s《%s》 总分 %.1f｜退步:%s｜登记:%s" %
               (args.episode, args.title, sum(numeric.values()),
                ",".join(regression) or "无", ",".join(lids) or "无问题"))
    return 0


# ---------------------------------------------------------------------------
# 子命令：check（Step 8 收尾门禁）
# ---------------------------------------------------------------------------

def cmd_check(args):
    a = args.assets_dir
    day = today(args)
    st = load_state(args.workspace)
    results = []

    if not st.get("brief_at"):
        results.append(("FAIL", "开工回顾", "本轮未跑 `evolution.py brief`（执行凭证缺失）"))
    elif st.get("brief_date") != day:
        results.append(("WARN", "开工回顾", "brief 日期 %s ≠ 本轮日期 %s（长篇跨天属正常，需确认是同一轮）" %
                        (st.get("brief_date"), day)))
    else:
        results.append(("PASS", "开工回顾", "brief 已跑（%s）" % st["brief_at"]))

    if not st.get("score_at"):
        results.append(("FAIL", "质量评分", "本轮未跑 `evolution.py score`"))
    else:
        store = load_scores(a)
        hit = [e for e in store["entries"] if e.get("episode") == st.get("episode") and st.get("episode")]
        if not hit:
            results.append(("FAIL", "质量评分", "评分库中找不到 episode=%r 的条目" % st.get("episode")))
        else:
            results.append(("PASS", "质量评分", "已录 5 维评分与逐维证据（%s）" % st["score_at"]))

    lids = st.get("learning_ids")
    no_issues = st.get("no_issues")
    regression = st.get("regression_dims") or []
    if lids is None and no_issues is None:
        results.append(("FAIL", "问题登记", "本轮既未声明登记 LID、也未显式声明 --no-issues"))
    elif lids:
        known = learning_ids_set(a)
        unknown = [x for x in lids if x not in known]
        if unknown:
            results.append(("FAIL", "问题登记", "登记的 LID 在 learnings.md 中不存在：%s" % ", ".join(unknown)))
        else:
            results.append(("PASS", "问题登记", "已登记 %d 条：%s" % (len(lids), ", ".join(lids))))
    elif no_issues and regression:
        results.append(("FAIL", "问题登记", "存在退步维度 %s 却声明无问题，必须登记「流程缺口」" %
                        ", ".join(DIM_CN.get(d, d) for d in regression)))
    else:
        results.append(("PASS", "问题登记", "本轮显式声明无新增问题"))

    props = load_proposals(a)["proposals"]
    tasks = load_tasks(a)["tasks"]
    queued = [t for t in tasks if t.get("status") == "queued"]
    pending_verify = [p for p in props
                      if p.get("status") == "applied"
                      and not (p.get("verification") or {}).get("result")]
    # 第 44 条：全自动进化的强制力 —— 队列未清空禁止收尾，防止「自动提议却没人执行」
    if queued:
        results.append(("FAIL", "自动固化", "仍有 %d 条待固化：%s → 本轮须由 AI 自动固化后 `auto applied`，"
                        "或显式 `auto defer --reason` 留痕" %
                        (len(queued), ", ".join(t["id"] for t in queued))))
    else:
        results.append(("PASS", "自动固化", "固化队列已清空（无需作者确认）"))
    results.append(("INFO", "待验证", "%d 条已固化提议待下轮验证（不阻塞收尾）：%s" %
                    (len(pending_verify), ", ".join(p["id"] for p in pending_verify) or "无")))

    print("=" * 62)
    print("自我进化收尾门禁（全自动） · %s · episode=%s" % (day, st.get("episode") or "(未指定)"))
    print("=" * 62)
    for level, name, msg in results:
        print("  [%-4s] %-8s %s" % (level, name, msg))
    fails = [r for r in results if r[0] == "FAIL"]
    if fails:
        print("\n[BLOCK] %d 项未通过 → 本轮收尾未完成，禁止结束；修好后重跑 check。" % len(fails))
        return 1
    print("\n[PASS] 收尾门禁通过。改动须由 auto_evolve.py 自动回归 + commit + 推送 GitHub。")
    return 0


# ---------------------------------------------------------------------------
# 子命令：source（内容资料事实卡片库）
# ---------------------------------------------------------------------------

def expire_cards(a, day, write=False, quiet=False):
    store = load_cards(a)
    n = 0
    for c in store["cards"]:
        if c.get("status") == "valid" and (c.get("review_due") or "9999-12-31") <= day:
            c["status"] = "stale"
            n += 1
    if write and n:
        atomic_write_json(os.path.join(a, "source_cards.json"), store)
        append_log(a, "资料复核：%d 条事实卡片到期自动标记 stale（不改结论，仅标记需复核）" % n)
    if not quiet and n:
        print("已把 %d 条到期卡片标记为 stale。" % n)
    return n


def cmd_source(args):
    a = args.assets_dir
    day = today(args)
    sub = args.action
    store = load_cards(a)
    cards = store["cards"]

    if sub == "add":
        if not args.claim or not args.source:
            print("[FAIL] --claim 与 --source 必填", file=sys.stderr)
            return 1
        if args.level not in LEVELS:
            print("[FAIL] --level 须为 %s" % "/".join(LEVELS), file=sys.stderr)
            return 1
        cid = new_id(store, "SC")
        due = (date.fromisoformat(day) + timedelta(days=args.review_days)).isoformat()
        card = {
            "id": cid,
            "claim": args.claim,
            "source": args.source,
            "level": args.level,
            "version": args.version or "",
            "conditions": args.conditions or "",
            "verified_at": day,
            "review_due": due,
            "status": "valid",
            "used_in": [x.strip() for x in (args.used_in or "").split(",") if x.strip()],
            "review_history": [],
        }
        cards.append(card)
        atomic_write_json(os.path.join(a, "source_cards.json"), store)
        append_log(a, "资料入库 %s [%s] %s（复核到期 %s）" % (cid, args.level, args.claim[:50], due))
        print("已入库 %s [%s] %s" % (cid, args.level, args.claim))
        print("  来源：%s｜版本：%s｜核实：%s｜复核到期：%s" %
              (args.source, args.version or "(未填)", day, due))
        return 0

    def find_card(cid):
        for c in cards:
            if c["id"].upper() == cid.upper():
                return c
        return None

    if sub == "list":
        wanted = args.status or "all"
        rows = [c for c in cards if wanted == "all" or c.get("status") == wanted]
        if not rows:
            print("暂无%s事实卡片。用 `source add` 建立第一条。" %
                  ("" if wanted == "all" else " %s 状态的" % wanted))
            return 3
        for c in rows:
            print("%s [%-7s %-3s] %s" % (c["id"], c["status"], c["level"], c["claim"]))
            print("    来源 %s｜版本 %s｜核实 %s｜到期 %s｜用于 %s" %
                  (c["source"], c.get("version") or "-", c["verified_at"],
                   c.get("review_due") or "-", ",".join(c.get("used_in") or []) or "-"))
        print("共 %d 条。" % len(rows))
        return 0

    if sub == "find":
        keyword = args.keyword or getattr(args, "keyword_pos", "") or ""
        if not keyword.strip():
            print("[FAIL] 用法：source find --keyword <词> 或 source find <词>", file=sys.stderr)
            return 1
        kw = keyword.lower()
        rows = [c for c in cards if kw in c["claim"].lower()
                or kw in c.get("source", "").lower()
                or kw in c.get("version", "").lower()]
        if not rows:
            print("未找到含 %r 的事实卡片 → 本轮按 Step 1 双源核验从零取材，收尾记得 `source add`。" % args.keyword)
            return 3
        for c in rows:
            flags = {
                "valid": "可复用，但仍须回源确认版本未变（第 7 条双源核验不豁免）",
                "stale": "已过复核期 → 必须先回源复核并 `source verify` 后才可用",
                "retired": "已停用 → 禁止复用，须重新取权威来源",
            }
            print("%s [%s %s] %s → %s" %
                  (c["id"], c["status"], c["level"], c["claim"],
                   flags.get(c["status"], "状态异常，人工检查")))
            print("    来源 %s｜版本 %s｜核实 %s" %
                  (c["source"], c.get("version") or "-", c["verified_at"]))
            if c["status"] == "retired" and c.get("retire_reason"):
                print("    停用原因：%s" % c["retire_reason"])
        return 0

    if sub in ("verify", "retire"):
        c = find_card(args.id)
        if not c:
            print("[FAIL] 找不到卡片 %s" % args.id, file=sys.stderr)
            return 1
        if sub == "verify":
            c["review_history"] = c.get("review_history", []) + [{
                "at": day, "before_status": c["status"],
                "version_before": c.get("version", ""), "version_after": args.version or c.get("version", ""),
                "note": args.note or "",
            }]
            c["verified_at"] = day
            c["review_due"] = (date.fromisoformat(day) + timedelta(days=args.review_days)).isoformat()
            c["status"] = "valid"
            if args.version:
                c["version"] = args.version
            if args.source:
                c["source"] = args.source
            atomic_write_json(os.path.join(a, "source_cards.json"), store)
            append_log(a, "资料复核 %s 通过（版本 %s → %s）" %
                       (c["id"], c["review_history"][-1]["version_before"], c["version"]))
            print("%s 已复核通过 → valid，新到期 %s" % (c["id"], c["review_due"]))
        else:
            if not args.reason:
                print("[FAIL] retire 必须给 --reason（结论为何失效）", file=sys.stderr)
                return 1
            c["status"] = "retired"
            c["retire_reason"] = args.reason
            c["retired_at"] = day
            atomic_write_json(os.path.join(a, "source_cards.json"), store)
            append_log(a, "资料停用 %s：%s" % (c["id"], args.reason))
            print("%s 已停用（retired），此后不得再用于任何口播稿。" % c["id"])
        return 0

    if sub == "expire":
        n = expire_cards(a, day, write=True)
        print("到期检查完成：%d 条 valid → stale。" % n)
        return 0

    if sub == "stats":
        print("事实卡片库：共 %d 条" % len(cards))
        for s in ("valid", "stale", "retired"):
            print("  %-8s %d" % (s, sum(1 for c in cards if c.get("status") == s)))
        for lv in LEVELS:
            print("  %-8s %d" % (lv, sum(1 for c in cards if c.get("level") == lv)))
        return 0

    print("[FAIL] 未知 source 子命令：%s" % sub, file=sys.stderr)
    return 1


# ---------------------------------------------------------------------------
# 子命令：蒸馏提议 / 拍板 / 验证
# ---------------------------------------------------------------------------

def cmd_distill(args):
    a = args.assets_dir
    day = today(args)
    lids = [x.strip() for x in (args.lids or "").split(",") if x.strip()]
    if not lids:
        print("[FAIL] --lids 必填（同根因复发的登记编号，逗号分隔）", file=sys.stderr)
        return 1
    known = learning_ids_set(a)
    unknown = [x for x in lids if x not in known]
    if unknown:
        print("[FAIL] 以下 LID 不存在于 learnings.md：%s" % ", ".join(unknown), file=sys.stderr)
        return 1
    summary = args.summary or "蒸馏：%s → %s" % (",".join(lids), args.clause or "待定条款")
    pid, created = add_proposal(
        a, "distill", summary,
        "同根因第 2 次出现（固定规范第 40 条④）。建议固化为 %s；能脚本化的优先脚本化。" %
        (args.clause or "SKILL.md 条款 / 脚本硬门禁"),
        args.evidence or "登记编号：%s" % ",".join(lids), args.episode, day)
    print("%s %s [%s] %s" % (pid, "(新建)" if created else "(已存在，跳过)", "distill", summary))
    print("  状态：auto_approved —— 已入自动固化队列，本轮 Step 8 由 AI 自动固化并 `auto applied`，无需作者确认。")
    return 0


def cmd_proposals(args):
    store = load_proposals(args.assets_dir)
    rows = [p for p in store["proposals"] if not args.status or p.get("status") == args.status]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("暂无提议。")
        return 3
    for p in rows:
        v = p.get("verification") or {}
        print("%s [%-15s %-8s] %s" % (p["id"], p["status"], p["type"], p["summary"]))
        print("    建于 %s｜episode %s｜证据 %s" %
              (p["created_at"], p.get("episode") or "-", (p.get("evidence") or "-")[:100]))
        if p.get("approved_at"):
            print("    批准于 %s：%s" % (p["approved_at"], p.get("approved_note") or "-"))
        if v.get("result"):
            print("    验证：%s（%s）%s" % (v["result"], v.get("at") or "-", (v.get("evidence") or "")[:100]))
    return 0


def set_proposal_status(args, target, note_key):
    a = args.assets_dir
    store = load_proposals(a)
    hit = None
    for p in store["proposals"]:
        if p["id"].upper() == args.id.upper():
            hit = p
            break
    if not hit:
        print("[FAIL] 找不到提议 %s" % args.id, file=sys.stderr)
        return 1
    # 兼容：全自动流程不调用 approve/reject，保留为历史台账与应急否决入口
    if hit["status"] in OPEN_PROPOSAL_STATUSES and target == "approved":
        hit["status"] = "approved"
        hit["approved_at"] = today(args)
        hit["approved_note"] = getattr(args, note_key, "") or ""
        atomic_write_json(os.path.join(a, "evolution_proposals.json"), store)
        append_log(a, "兼容手动确认 %s：%s（全自动流程不经过此命令）" %
                   (hit["id"], hit["approved_note"] or "同意"))
        print("%s → approved（兼容命令；正常流程为自动批准）。" % hit["id"])
        return 0
    if hit["status"] in OPEN_PROPOSAL_STATUSES and target == "rejected":
        hit["status"] = "rejected"
        hit["approved_note"] = getattr(args, note_key, "") or ""
        atomic_write_json(os.path.join(a, "evolution_proposals.json"), store)
        append_log(a, "应急否决 %s：%s（不改动任何规则）" % (hit["id"], hit["approved_note"] or "不同意"))
        print("%s → rejected。技能规则保持原样。" % hit["id"])
        return 0
    print("[FAIL] %s 当前状态 %s，不能转为 %s（只允许待处理 → approved/rejected）" %
          (hit["id"], hit["status"], target), file=sys.stderr)
    return 1


def cmd_verify(args):
    a = args.assets_dir
    store = load_proposals(a)
    hit = None
    for p in store["proposals"]:
        if p["id"].upper() == args.id.upper():
            hit = p
            break
    if not hit:
        print("[FAIL] 找不到提议 %s" % args.id, file=sys.stderr)
        return 1
    if hit["status"] not in ("approved", "applied", STATUS_AUTO_APPROVED):
        print("[FAIL] 只有已批准/已固化的提议才能验证；%s 当前 %s" %
              (hit["id"], hit["status"]), file=sys.stderr)
        return 1
    if not args.evidence:
        print("[FAIL] --evidence 必填（验证结论必须带证据，禁止凭感觉）", file=sys.stderr)
        return 1
    hit["verification"] = {"result": args.result, "evidence": args.evidence,
                           "at": datetime.now().isoformat(timespec="seconds")}
    if args.result == "recurred":
        hit["status"] = "failed"
    atomic_write_json(os.path.join(a, "evolution_proposals.json"), store)
    append_log(a, "进化验证 %s → %s：%s" % (hit["id"], args.result, args.evidence[:120]))
    print("%s 验证结果：%s" % (hit["id"], args.result))
    if args.result == "recurred":
        print("  [提级] 固化后仍复发 → 状态 failed；须重新登记 learnings 并按第 40 条④ 提级蒸馏。")
    elif args.result == "no-recurrence":
        print("  [生效] 未复发，本轮进化闭环完成（status=verified 语义，保留 approved 供审计）。")
    elif args.result == "improved":
        print("  [生效] 指标确有提升，本轮进化闭环完成。")
    else:
        print("  [存疑] no-data：下轮 brief 会继续列为待验证项。")
    return 0


def cmd_auto(args):
    """固定规范第 44 条：全自动进化队列（无需作者确认）。"""
    a = args.assets_dir
    day = today(args)
    sub = args.action
    pid = (args.id or getattr(args, "id_pos", "") or "").strip()

    if sub == "settle":
        # 一次性迁移：历史 pending_author → auto_approved，并补齐固化队列（幂等）
        store = load_proposals(a)
        n = 0
        for p in store["proposals"]:
            if p.get("status") == "pending_author":
                p["status"] = STATUS_AUTO_APPROVED
                p["auto_approved_at"] = day
                p["migrated_from"] = "pending_author"
                n += 1
        if n:
            atomic_write_json(os.path.join(a, "evolution_proposals.json"), store)
        queued = enqueue_legacy(a, day)
        append_log(a, "自动进化启用：迁移 %d 条历史待确认提议 → auto_approved，补入固化队列 %d 条（无需作者拍板）" %
                   (n, queued))
        print("已迁移 %d 条历史提议，补入队列 %d 条；当前待固化 %d 条。" % (n, queued, count_queued(a)))
        return 0

    if sub == "queue":
        rows = [t for t in load_tasks(a)["tasks"] if t.get("status") == "queued"]
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return 0
        if not rows:
            print("固化队列为空（全自动：无需作者确认）。")
            return 3
        print("自动固化队列 · %d 条待处理（无需作者确认）" % len(rows))
        for t in rows:
            print("  %s [%s] %s" % (t["id"], t["type"], t["summary"]))
            print("     建议：%s" % t["detail"][:160])
            print("     证据：%s" % (t["evidence"] or "-")[:160])
        return 0

    if sub in ("applied", "defer", "rollback"):
        if not pid:
            print("[FAIL] %s 需要任务 ID（位置参数或 --id）" % sub, file=sys.stderr)
            return 1
        store, t = find_task(a, pid)
        if not t:
            print("[FAIL] 队列中找不到任务 %s" % pid, file=sys.stderr)
            return 1
        if t.get("status") != "queued" and sub != "rollback":
            print("[FAIL] %s 当前状态 %s，不能重复登记 %s" % (t["id"], t["status"], sub), file=sys.stderr)
            return 1
        files = [x.strip() for x in (args.files or "").split(",") if x.strip()]
        evidence = (args.evidence or "").strip()

        if sub == "applied":
            if not files or not evidence:
                print("[FAIL] applied 必须给 --files 与 --evidence（禁止凭感觉宣称已固化）", file=sys.stderr)
                return 1
            bad = [f for f in files if not os.path.isfile(os.path.join(SKILL_ROOT, f))]
            if bad:
                print("[FAIL] 以下文件在技能仓库中不存在：%s" % ", ".join(bad), file=sys.stderr)
                return 1
            # 轻量回归：改动过的 .py 源码必须可编译（内置 compile，只编译不执行、不产生 pyc）
            for f in files:
                if f.endswith(".py"):
                    path = os.path.join(SKILL_ROOT, f)
                    try:
                        with open(path, "r", encoding="utf-8") as fh:
                            compile(fh.read(), path, "exec")
                    except (SyntaxError, OSError, UnicodeDecodeError) as e:
                        print("[FAIL] 回归不通过（语法检查）：%s → %s" % (f, e), file=sys.stderr)
                        return 1
            t["status"] = "applied"
            t["files"] = files
            t["applied_at"] = day
            t["applied_evidence"] = evidence
            set_proposal(a, t["id"], "applied")
            append_log(a, "自动固化 %s 完成：%s｜证据 %s（无需作者确认，待 auto_evolve.py 推送）" %
                       (t["id"], ",".join(files), evidence[:120]))
            print("%s → applied。已登记 %d 个文件，语法回归通过；等待 auto_evolve.py 自动推送。" %
                  (t["id"], len(files)))
        elif sub == "defer":
            if not args.reason:
                print("[FAIL] defer 必须给 --reason（延后须留痕，不静默）", file=sys.stderr)
                return 1
            t["status"] = "deferred"
            t["rollback_reason"] = args.reason
            append_log(a, "自动固化 %s 显式延后：%s（不静默，下轮 brief 重新入队）" % (t["id"], args.reason))
            print("%s → deferred。原因已留痕，本轮 check 不阻塞，下轮重新入队。" % t["id"])
        else:  # rollback
            if not args.reason:
                print("[FAIL] rollback 必须给 --reason", file=sys.stderr)
                return 1
            t["status"] = "rolled_back"
            t["rollback_reason"] = args.reason
            set_proposal(a, t["id"], "failed")
            append_log(a, "自动固化 %s 回滚：%s（规则恢复原样）" % (t["id"], args.reason))
            print("%s → rolled_back。规则恢复原样，原因已留痕。" % t["id"])
        save_tasks(a, store)
        return 0

    if sub == "status":
        tasks = load_tasks(a)["tasks"]
        counts = {}
        for t in tasks:
            counts[t["status"]] = counts.get(t["status"], 0) + 1
        print("全自动进化模式（第 44 条）· mode=%s" % AUTO_MODE)
        print("  队列任务 %d 条：%s" % (len(tasks), counts or "无"))
        print("  待固化 %d 条 → check 会 BLOCK，须本轮自动固化或显式 defer" % counts.get("queued", 0))
        return 0

    print("[FAIL] 未知 auto 子命令：%s" % sub, file=sys.stderr)
    return 1


def cmd_status(args):
    a = args.assets_dir
    s = load_scores(a)["entries"]
    c = load_cards(a)["cards"]
    p = load_proposals(a)["proposals"]
    l = read_learnings(a)
    print("技能自我进化状态总览 · assets=%s" % a)
    print("  登记簿 learnings : %d 条（open %d / distilled %d）" %
          (len(l), sum(1 for x in l if "open" in x[3].lower()),
           sum(1 for x in l if "distilled" in x[3].lower())))
    print("  质量评分         : %d 期" % len(s))
    if s:
        e = s[-1]
        print("    最近 %s《%s》总分 %.1f｜退步 %s" %
              (e["episode"], e["title"], sum(float(v) for v in e["scores"].values()),
               ",".join(e.get("regression_dims") or []) or "无"))
        avgs = trend(s, "")
        for d, v in avgs.items():
            print("    %-4s %-4s 近%d期均值 %.2f" % (d, DIM_CN[d], TREND_WINDOW, v))
    print("  事实卡片         : %d 条（valid %d / stale %d / retired %d）" %
          (len(c), sum(1 for x in c if x["status"] == "valid"),
           sum(1 for x in c if x["status"] == "stale"),
           sum(1 for x in c if x["status"] == "retired")))
    print("  提议             : %d 条（自动批准 %d / 历史待确认 %d / 已固化 %d / 已否决 %d）" %
          (len(p), sum(1 for x in p if x["status"] == STATUS_AUTO_APPROVED),
           sum(1 for x in p if x["status"] == "pending_author"),
           sum(1 for x in p if x["status"] == "applied"),
           sum(1 for x in p if x["status"] == "rejected")))
    tasks = load_tasks(a)["tasks"]
    print("  自动固化队列     : %d 条（待固化 %d / 已固化 %d / 延后 %d / 回滚 %d）· mode=%s" %
          (len(tasks), count_queued(a),
           sum(1 for t in tasks if t["status"] == "applied"),
           sum(1 for t in tasks if t["status"] == "deferred"),
           sum(1 for t in tasks if t["status"] == "rolled_back"), AUTO_MODE))
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

COMMON_DEFAULTS = {
    "assets_dir": DEFAULT_ASSETS,
    "workspace": os.getcwd(),
    "date": None,
}


def add_common(parser, suppress=False):
    """全局选项同时挂在顶层与每个子命令上 —— 让 `--workspace` 写在子命令前后都能识别。
    子命令侧用 SUPPRESS，避免默认值把顶层已解析的显式值覆盖掉。"""
    d = argparse.SUPPRESS if suppress else DEFAULT_ASSETS
    w = argparse.SUPPRESS if suppress else os.getcwd()
    t = argparse.SUPPRESS if suppress else None
    parser.add_argument("--assets-dir", default=d,
                        help="资产目录（默认技能内 assets/state；仅测试时可覆盖）")
    parser.add_argument("--workspace", default=w,
                        help="工作区路径，用于读写 .evolution_state.json 执行凭证")
    parser.add_argument("--date", default=t, help="覆盖本轮日期 YYYY-MM-DD（测试/补录用）")


def build_parser():
    p = argparse.ArgumentParser(
        description="one-hundred-million 双环自我进化门禁（固定规范第 43 / 44 条 · 全自动进化模式）")
    add_common(p)
    sub = p.add_subparsers(dest="cmd", required=True)

    def make(name, help_text):
        sp = sub.add_parser(name, help=help_text)
        add_common(sp, suppress=True)
        return sp

    b = make("brief", "Step 0 开工回顾：生成本轮防复发清单 + 提升目标")
    b.add_argument("--episode", help="本轮标识（期号/日期序号）")
    b.set_defaults(func=cmd_brief)

    au = make("audience", "第 46 条：从 metrics.csv 读真实观众信号（不臆造/不改台账）")
    au.add_argument("--csv", default="/Users/ay/WorkBuddy/2026-08-30-21-04-18/metrics.csv",
                    help="metrics.csv 路径（默认工作区）")
    au.add_argument("--out", help="报告输出路径（默认 assets/state/audience_signals.json）")
    au.set_defaults(func=cmd_audience)

    s = make("score", "Step 8 录入五维质量评分（每维须带证据）")
    s.add_argument("--episode", required=True)
    s.add_argument("--title", required=True)
    s.add_argument("--camp", required=True)
    s.add_argument("--tier", required=True, choices=("S", "M", "L", "读书长篇"))
    s.add_argument("--scores", nargs="+", required=True,
                   help="content=8 visual=9 audio=9 subtitle=10 delivery=8")
    s.add_argument("--evidence", nargs="+", required=True,
                   help="逐维证据，可重复：content='content_depth_check PASS…' …")
    s.add_argument("--rework", type=int, default=0, help="本轮返工次数")
    s.add_argument("--rejections", type=int, default=0, help="作者审核打回次数")
    s.add_argument("--gate-failures", type=int, default=0, help="门禁 FAIL 次数")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--learning-ids", help="本轮登记进 learnings.md 的 LID，逗号分隔")
    g.add_argument("--no-issues", action="store_true", help="显式声明本轮确无问题")
    s.add_argument("--notes", help="本轮复盘备注（好/坑/下次改）")
    s.set_defaults(func=cmd_score)

    c = make("check", "Step 8 收尾门禁：校验回顾/评分/登记三项均已落实")
    c.set_defaults(func=cmd_check)

    src = make("source", "内容资料事实卡片库")
    src.add_argument("action", choices=("add", "list", "find", "verify", "retire", "expire", "stats"))
    src.add_argument("keyword_pos", nargs="?", help="find 的关键词也可直接写在这里")
    src.add_argument("--review-days", type=int, default=DEFAULT_REVIEW_DAYS)
    src.add_argument("--claim")
    src.add_argument("--source")
    src.add_argument("--level", default="L1")
    src.add_argument("--version")
    src.add_argument("--conditions")
    src.add_argument("--used-in")
    src.add_argument("--status")
    src.add_argument("--keyword")
    src.add_argument("--id")
    src.add_argument("--note")
    src.add_argument("--reason")
    src.set_defaults(func=cmd_source)

    d = make("distill", "同根因复发 → 自动生成蒸馏提议并自动批准入队")
    d.add_argument("--lids", required=True)
    d.add_argument("--clause", help="建议固化到哪个条款/脚本")
    d.add_argument("--summary")
    d.add_argument("--evidence")
    d.add_argument("--episode")
    d.set_defaults(func=cmd_distill)

    pr = make("proposals", "列出提议")
    pr.add_argument("--status")
    pr.add_argument("--json", action="store_true")
    pr.set_defaults(func=cmd_proposals)

    ap = make("approve", "兼容命令：手动确认提议（全自动流程不经过此步）")
    ap.add_argument("id")
    ap.add_argument("--note")
    ap.set_defaults(func=lambda a: set_proposal_status(a, "approved", "note"))

    rj = make("reject", "作者否决提议")
    rj.add_argument("id")
    rj.add_argument("--note")
    rj.set_defaults(func=lambda a: set_proposal_status(a, "rejected", "note"))

    v = make("verify", "下轮验证进化是否生效（必须带证据）")
    v.add_argument("id")
    v.add_argument("--result", required=True,
                   choices=("no-recurrence", "recurred", "improved", "no-data"))
    v.add_argument("--evidence", required=True)
    v.set_defaults(func=cmd_verify)

    au = make("auto", "第 44 条 全自动进化：settle / queue / applied / defer / rollback / status")
    au.add_argument("action", choices=("settle", "queue", "applied", "defer", "rollback", "status"))
    au.add_argument("id_pos", nargs="?", help="任务 ID（applied/defer/rollback 用，也可写 --id）")
    au.add_argument("--id")
    au.add_argument("--files", help="本次固化改动的技能内相对路径，逗号分隔")
    au.add_argument("--evidence", help="固化证据（必填，禁止凭感觉宣称已固化）")
    au.add_argument("--reason", help="defer / rollback 的原因（必填，不静默）")
    au.add_argument("--json", action="store_true")
    au.set_defaults(func=cmd_auto)

    st = make("status", "打印自我进化状态总览")
    st.set_defaults(func=cmd_status)
    return p


def main():
    args = build_parser().parse_args()
    for k, v in COMMON_DEFAULTS.items():
        if not hasattr(args, k):
            setattr(args, k, v)
    # assets-dir / workspace 可以是相对路径，统一转绝对
    args.assets_dir = os.path.abspath(args.assets_dir)
    args.workspace = os.path.abspath(args.workspace)
    # 防污染守卫（沿用 learnings.md L009 的教训：update_catalog.py 在技能仓库根执行会写入仓库）
    # brief/score/check 会写 <workspace>/.evolution_state.json，绝不能落进技能仓库自身。
    if (args.cmd in ("brief", "score", "check")
            and os.path.exists(os.path.join(args.workspace, "SKILL.md"))):
        print("[FAIL] --workspace 指向技能仓库自身（%s）—— 执行凭证不得写进技能仓库。" % args.workspace,
              file=sys.stderr)
        print("       请显式传 `--workspace <本轮视频工作区>` 后重跑（见 references/self-evolution.md §3）。",
              file=sys.stderr)
        return 1
    try:
        return args.func(args)
    except (OSError, ValueError, KeyError) as e:
        print("[FAIL] %s：%s" % (args.cmd, e), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
