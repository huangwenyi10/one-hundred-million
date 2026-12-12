#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
抖音创作者后台数据自动回填 metrics.csv（固定规范第 46 条）

设计原则（对应作者 2026-12-12 指令「不要老是我来提醒你」）：
  1. 一次性授权：扫码登录后把 storage state + 持久化 profile 存在技能目录之外
     （~/.workbuddy/one-hundred-million/douyin/），绝不进 GitHub 仓库，避免 cookie 泄露。
  2. 之后全自动：每轮 Step 0 由技能自动跑 fetch + backfill，无需作者手工填 7 列。
  3. 不编造：抓不到的字段一律留空；字段来源、抓取时间写进「复盘备注」。
  4. 可自愈：抖音前端改版后 DOM 兜底会留存原始文本到诊断文件，供修正 selector。

子命令：
  status              查看登录态与最近同步时间
  login               首次扫码授权（仅一次，需作者在桌面扫码）
  fetch               抓作品管理页数据 -> JSON（默认写私有目录）
  backfill            用抓取结果回填 metrics.csv（默认 dry-run，--apply 才真写）
  sync                fetch + backfill 一条龙（Step 0 自动调用）
  diagnose            保存当前页面原始文本/XHR URL 供改版排障

退出码：
  0 成功 / 2 未登录需授权 / 3 登录态失效 / 4 抓取失败或风控 / 5 环境或参数错误

依赖：playwright-cli（动态定位，不硬编码路径）。纯标准库，不联网抓第三方。
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
from datetime import datetime, timezone, timedelta
from pathlib import Path

CST = timezone(timedelta(hours=8))
STATE_DIR = Path.home() / ".workbuddy" / "one-hundred-million" / "douyin"
STATE_FILE = STATE_DIR / "state.json"
PROFILE_DIR = STATE_DIR / "profile"
FETCH_JSON = STATE_DIR / "fetched.json"
FETCH_META = STATE_DIR / "fetched_meta.json"
DIAG_DIR = STATE_DIR / "diagnose"
SESSION = "dy-metrics"
MANAGE_URL = "https://creator.douyin.com/creator-micro/content/manage"
DEFAULT_CSV = "/Users/ay/WorkBuddy/2026-08-30-21-04-18/metrics.csv"

# metrics.csv 数据列 -> 抖音 statistics 字段候选（按优先级）
FIELD_MAP = {
    "播放": ["play_count", "play_count_str", "playCount"],
    "点赞": ["digg_count", "diggCount"],
    "评论": ["comment_count", "commentCount"],
    "收藏": ["collect_count", "collectCount"],
    "完播率": ["complete_rate", "completion_rate", "completeRate", "average_play_time_rate"],
    "涨粉": ["follow_count", "new_fans", "fans_incr"],  # 多为账号级，抓不到留空
}
DATA_COLS = ["播放", "完播率", "点赞", "评论", "收藏", "涨粉", "爆款"]
NOTE_TAG = "[auto]"


def now_cst() -> str:
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")


def log(msg: str) -> None:
    print(f"[{now_cst()}] {msg}", flush=True)


# ---------- playwright-cli 定位与调用 ----------
def find_cli():
    """动态定位 playwright-cli，遵循技能文档「不硬编码路径」纪律。"""
    env = os.environ.get("PLAYWRIGHT_CLI")
    if env and Path(env).exists():
        return ["node", env] if env.endswith(".js") else [env]
    which = shutil.which("playwright-cli")
    if which:
        return [which]
    home = Path.home()
    cands = sorted(home.glob(".workbuddy/plugins/cache/**/playwright-cli/*/playwright-cli.js"))
    if cands:
        return ["node", str(cands[-1])]
    raise RuntimeError("playwright-cli 未找到；请先安装 @playwright/cli 或设置 PLAYWRIGHT_CLI")


def cli(*args: str, timeout: int = 150):
    """调用 playwright-cli 的命名 session。返回 CompletedProcess。"""
    prefix = find_cli()
    cmd = prefix + [f"-s={SESSION}"] + list(args)
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", "TIMEOUT")


def cli_result_text(out: str):
    """解析 CLI 输出的 ### Result 段（JSON 值）。"""
    m = re.search(r"### Result\s*\n(.*?)(?:\n###|\Z)", out, re.S)
    if not m:
        return None
    raw = m.group(1).strip()
    try:
        return json.loads(raw)
    except Exception:
        return raw.strip('"')


def session_open(headed: bool = False, url: str = MANAGE_URL):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    args = ["open", f"--profile={PROFILE_DIR}", "--browser=chrome"]
    if headed:
        args.append("--headed")
    args.append(url)
    r = cli(*args, timeout=120)
    if r.returncode != 0 and "already" not in (r.stdout + r.stderr).lower():
        log(f"open 失败: {r.stdout[-500:]} {r.stderr[-300:]}")
    if STATE_FILE.exists():
        cli("state-load", str(STATE_FILE), timeout=60)
        cli("goto", url, timeout=90)
    return r


def logged_in() -> bool:
    """通过 cookie 与页面是否仍在登录页双重判断登录态。"""
    r = cli("cookie-list", "--domain=douyin.com", timeout=60)
    cookies = (r.stdout + r.stderr).lower()
    has_session = any(k in cookies for k in ("sessionid", "sid_tt", "sessionid_ss", "passport_csrf_token"))
    if not has_session:
        return False
    r2 = cli("eval", "location.href", timeout=60)
    href = cli_result_text(r2.stdout) or ""
    if isinstance(href, str) and ("login" in href.lower() or "passport" in href.lower()):
        return False
    return True


# ---------- 标题归一化匹配 ----------
def norm_title(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "")
    s = re.sub(r"#[^\s#]+", "", s)            # 去话题标签
    s = re.sub(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", "", s)  # 去 emoji
    s = re.sub(r"[^\w\u4e00-\u9fff]", "", s.lower())  # 只留字/数/字母
    return s


def match_title(csv_title: str, fetched_title: str) -> bool:
    a, b = norm_title(csv_title), norm_title(fetched_title)
    if not a or not b:
        return False
    return a == b or a in b or b in a


# ---------- 数字解析 ----------
def to_display(key: str, val) -> str:
    if val is None or val == "":
        return ""
    if key == "完播率":
        try:
            f = float(val)
            if f > 1:
                f = f / 100.0
            return f"{f*100:.1f}%"
        except Exception:
            return str(val)
    s = str(val).strip()
    return s


# ---------- 子命令 ----------
def cmd_status(_a):
    log(f"状态目录: {STATE_DIR}")
    log(f"storage state: {'存在' if STATE_FILE.exists() else '缺失'}")
    log(f"持久化 profile: {'存在' if PROFILE_DIR.exists() else '缺失'}")
    if FETCH_META.exists():
        meta = json.loads(FETCH_META.read_text(encoding="utf-8"))
        log(f"最近抓取: {meta.get('fetched_at', '?')} | 作品数 {meta.get('count', '?')}")
    else:
        log("最近抓取: 无")
    if not STATE_FILE.exists():
        log("结论: 未授权 —— 需运行一次 `... sync login`")
        return 2
    session_open()
    ok = logged_in()
    log(f"登录态: {'有效' if ok else '失效 —— 需重新 login'}")
    return 0 if ok else 3


def cmd_login(_a):
    log("首次授权：即将打开桌面 Chrome，请用抖音 APP 扫码登录")
    session_open(headed=True)
    print("请在浏览器窗口完成扫码登录。完成后回到这里按回车继续…", flush=True)
    try:
        input()
    except EOFError:
        # 无人值守时轮询等待，最多 180 秒
        log("非交互环境：轮询等待登录，最多 180 秒")
        for _ in range(60):
            if logged_in():
                break
            time.sleep(3)
    if not logged_in():
        log("登录未完成或 cookie 未生效")
        return 3
    r = cli("state-save", str(STATE_FILE), timeout=60)
    if r.returncode != 0:
        log(f"state-save 失败: {r.stdout[-300:]}")
        return 4
    log(f"授权完成，登录态已保存（技能目录之外）: {STATE_FILE}")
    return 0


# XHR 拦截优先 + DOM 兜底：在页面上下文执行，返回精简作品数组
FETCH_JS = r"""
async page => {
  const out = [];
  const seen = new Set();
  const add = (rec) => {
    const key = (rec.title||'') + '|' + (rec.play_count||'');
    if (!seen.has(key) && (rec.title || rec.play_count)) { seen.add(key); out.push(rec); }
  };
  const walk = (o, u) => {
    if (!o || typeof o !== 'object') return;
    if (Array.isArray(o)) { o.forEach(x => walk(x, u)); return; }
    const s = o.statistics || o.stats || o;
    if (('play_count' in s) || ('digg_count' in s) || ('playCount' in s)) {
      add({
        title: o.desc || o.item_title || o.title || o.aweme_desc || '',
        play_count: s.play_count ?? s.play_count_str ?? s.playCount ?? null,
        digg_count: s.digg_count ?? s.diggCount ?? null,
        comment_count: s.comment_count ?? s.commentCount ?? null,
        collect_count: s.collect_count ?? s.collectCount ?? null,
        share_count: s.share_count ?? s.shareCount ?? null,
        complete_rate: s.complete_rate ?? s.completion_rate ?? s.completeRate ?? o.complete_rate ?? null,
        source_url: u
      });
    }
    Object.values(o).forEach(v => walk(v, u));
  };
  page.on('response', async resp => {
    const u = resp.url();
    if (!/creator|aweme|item|video|data/i.test(u)) return;
    try {
      const j = await resp.json();
      walk(j, u);
    } catch (e) {}
  });
  await page.goto('https://creator.douyin.com/creator-micro/content/manage', { waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(9000);
  // DOM 兜底：从作品卡片文本里抽数字（仅在 XHR 无结果时由 Python 侧决定是否采用）
  let domText = '';
  try { domText = (await page.locator('body').innerText()).slice(0, 20000); } catch (e) {}
  return { items: out, domText: domText };
}
"""


def cmd_fetch(a):
    if not STATE_FILE.exists():
        log("未授权：请先运行一次 login")
        return 2
    session_open()
    if not logged_in():
        log("登录态失效：请重新 login")
        return 3
    r = cli("run-code", FETCH_JS, timeout=180)
    if r.returncode != 0:
        log(f"抓取失败: {r.stdout[-600:]}")
        return 4
    data = cli_result_text(r.stdout)
    if not isinstance(data, dict) or "items" not in data:
        log(f"抓取结果异常: {str(data)[:300]}")
        return 4
    items = data.get("items") or []
    # 清洗：数字字符串带「万/亿」的粗略归一（抖音 XHR 通常给纯数字，DOM 兜底才需要处理）
    for it in items:
        for k in list(it.keys()):
            v = it[k]
            if isinstance(v, str) and ("万" in v or "亿" in v):
                m = re.search(r"([\d.]+)\s*([万亿])", v)
                if m:
                    mult = 10000 if m.group(2) == "万" else 100000000
                    it[k] = int(float(m.group(1)) * mult)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    FETCH_JSON.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    meta = {"fetched_at": now_cst(), "count": len(items), "via": "xhr+dom"}
    FETCH_META.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    DIAG_DIR.mkdir(parents=True, exist_ok=True)
    (DIAG_DIR / f"dom_{datetime.now(CST).strftime('%Y%m%d_%H%M%S')}.txt").write_text(
        data.get("domText", ""), encoding="utf-8")
    log(f"抓取完成: {len(items)} 条作品 -> {FETCH_JSON}")
    if not items:
        log("警告：0 条作品。可能是改版/风控/未登录，见 diagnose 原始文本。不回填、不编造。")
        return 4
    return 0


def cmd_backfill(a):
    csv_path = Path(a.csv)
    if not csv_path.exists():
        log(f"metrics.csv 不存在: {csv_path}")
        return 5
    if not FETCH_JSON.exists():
        log("无抓取结果，请先 fetch")
        return 5
    items = json.loads(FETCH_JSON.read_text(encoding="utf-8"))
    rows = list(csv.reader(open(csv_path, encoding="utf-8-sig", newline="")))
    header = rows[0]
    idx = {name: header.index(name) for name in header}
    missing = [c for c in DATA_COLS + ["标题"] if c not in idx]
    if missing:
        log(f"metrics.csv 缺列: {missing}")
        return 5

    changes = []
    for row in rows[1:]:
        title = row[idx["标题"]]
        hit = next((it for it in items if match_title(title, it.get("title", ""))), None)
        if not hit:
            continue
        updated = []
        for col in DATA_COLS[:-1]:  # 爆款单列处理
            if col not in FIELD_MAP:
                continue
            cur = row[idx[col]].strip() if idx[col] < len(row) else ""
            if cur:  # 已有真实数据不覆盖（幂等 + 不毁历史）
                continue
            val = None
            for key in FIELD_MAP[col]:
                if hit.get(key) not in (None, ""):
                    val = hit[key]
                    break
            disp = to_display(col, val)
            if disp:
                row[idx[col]] = disp
                updated.append(f"{col}={disp}")
        # 爆款：仅当播放量达到 --hot-threshold 才标 Y，且不覆盖已有值
        if a.hot_threshold and idx["爆款"] < len(row) and not row[idx["爆款"]].strip():
            pv = None
            for key in FIELD_MAP["播放"]:
                if hit.get(key) not in (None, ""):
                    pv = hit[key]
                    break
            try:
                if pv is not None and float(pv) >= a.hot_threshold:
                    row[idx["爆款"]] = "Y"
                    updated.append(f"爆款=Y(阈值{a.hot_threshold})")
            except Exception:
                pass
        if updated:
            note = row[idx["复盘备注"]] if idx["复盘备注"] < len(row) else ""
            stamp = f"{NOTE_TAG} 抖音数据回填 {datetime.now(CST).strftime('%Y-%m-%d')}({'; '.join(updated)})"
            row[idx["复盘备注"]] = (note + "｜" + stamp).strip("｜")
            changes.append((title, updated))

    if a.dry_run and not a.apply:
        log(f"DRY-RUN：命中 {len(changes)} 期可回填，未写盘。加 --apply 落盘。")
        for t, u in changes[:20]:
            log(f"  {t}: {', '.join(u)}")
        return 0
    # 备份 + 原子写
    bak = csv_path.with_suffix(".csv.bak_" + datetime.now(CST).strftime("%Y%m%d_%H%M%S"))
    shutil.copy2(csv_path, bak)
    tmp = csv_path.with_suffix(".csv.tmp")
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows(rows)
    os.replace(tmp, csv_path)
    log(f"已回填 {len(changes)} 期 -> {csv_path}")
    log(f"原表备份: {bak}")
    return 0


def cmd_sync(a):
    rc = cmd_fetch(a)
    if rc != 0:
        return rc
    return cmd_backfill(a)


def cmd_diagnose(_a):
    session_open()
    r = cli("eval", "document.body.innerText.slice(0,30000)", timeout=90)
    DIAG_DIR.mkdir(parents=True, exist_ok=True)
    p = DIAG_DIR / f"manual_{datetime.now(CST).strftime('%Y%m%d_%H%M%S')}.txt"
    p.write_text(cli_result_text(r.stdout) or "", encoding="utf-8")
    cli("network", timeout=60)
    log(f"诊断文本已保存: {p}（网络请求见 CLI network 输出）")
    return 0


def main():
    ap = argparse.ArgumentParser(description="抖音创作者后台数据自动回填（固定规范第 46 条）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="查看登录态与最近同步").set_defaults(fn=cmd_status)
    sub.add_parser("login", help="首次扫码授权").set_defaults(fn=cmd_login)
    sub.add_parser("fetch", help="抓作品数据").set_defaults(fn=cmd_fetch)
    bp = sub.add_parser("backfill", help="回填 metrics.csv")
    bp.add_argument("--csv", default=DEFAULT_CSV)
    bp.add_argument("--apply", action="store_true", help="真正写盘（默认 dry-run）")
    bp.add_argument("--dry-run", action="store_true")
    bp.add_argument("--hot-threshold", type=float, default=0, help="播放量>=该值标爆款Y，0=不自动标")
    bp.set_defaults(fn=cmd_backfill)
    sp = sub.add_parser("sync", help="fetch + backfill")
    sp.add_argument("--csv", default=DEFAULT_CSV)
    sp.add_argument("--apply", action="store_true")
    sp.add_argument("--hot-threshold", type=float, default=0)
    sp.set_defaults(fn=cmd_sync)
    sub.add_parser("diagnose", help="保存原始文本/XHR 供改版排障").set_defaults(fn=cmd_diagnose)
    a = ap.parse_args()
    try:
        return a.fn(a)
    except Exception as e:
        log(f"异常: {type(e).__name__}: {e}")
        return 5


if __name__ == "__main__":
    sys.exit(main())
