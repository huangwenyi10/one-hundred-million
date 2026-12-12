#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
auto_evolve.py — one-hundred-million 技能「全自动进化」执行器
（固定规范第 44 条配套 · 2026-12-07 作者决策「全自动进化，不用确认，自动提交 GitHub」）

职责：把「自动固化」这一环真正跑完，全程无需作者介入：
  1. 扫描技能仓库本次改动（git status --porcelain）
  2. 静态回归：改动的 .py 可编译 / .json 可解析 / 文本文件非空
  3. PASS → git commit → 按第 41 条走 GitHub REST API 推送 → update-ref 同步
  4. FAIL → 精确回滚本次 auto applied 登记的文件 → 提议标 failed → 留痕
  5. 推送失败 → 写 push_pending.json 待推送清单，下次开工首事重试（失败不静默）
  6. 全程写 evolution_log.md，并在工作区写 .evolution_auto.json 执行凭证

安全边界（自动生效，均不需要人工确认）：
  * PAT 只从 macOS 钥匙串读取，绝不写入仓库文件、绝不打印。
  * 回滚只针对本次 auto applied 明确登记且 tracked 的文件，不做 reset --hard、不删 untracked 文件。
  * 不跳过任何既有硬门禁；本脚本只负责「固化后的回归 + 提交 + 推送」，不是质量合格证。
  * 不自动修改自然语言规则本身（语义固化由执行本技能的 AI 完成，见 SKILL.md 第 44 条）。

退出码：0 成功 / 1 回归失败或推送失败 / 2 环境或参数错误
"""

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime

SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_DIR = os.path.join(SKILL_ROOT, "assets", "state")
LOG_PATH = os.path.join(STATE_DIR, "evolution_log.md")
TASKS_PATH = os.path.join(STATE_DIR, "auto_tasks.json")
PENDING_PATH = os.path.join(STATE_DIR, "push_pending.json")
PUSH_SCRIPT = os.path.expanduser("~/.workbuddy/scripts/push_github_api.py")
EVOLUTION_PY = os.path.join(SKILL_ROOT, "scripts", "evolution.py")
RECEIPT_NAME = ".evolution_auto.json"

REPO_OWNER = "huangwenyi10"
REPO_NAME = "one-hundred-million"


# ---------------------------------------------------------------------------
# 基础
# ---------------------------------------------------------------------------

def log(text):
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write("- `%s` [auto_evolve] %s\n" % (stamp, text))
    print("[LOG] %s" % text)


def git(args):
    return subprocess.run(["git"] + args, cwd=SKILL_ROOT,
                          capture_output=True, text=True)


def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (ValueError, OSError) as e:
        print("[FAIL] 台账读取失败 %s：%s（不静默重建，请先人工检查）" % (path, e), file=sys.stderr)
        sys.exit(2)


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def changed_files():
    """返回 [(status, repo相对路径)]；跳过 .DS_Store 等非交付文件。"""
    r = git(["-c", "core.quotepath=false", "status", "--porcelain"])
    if r.returncode != 0:
        print("[FAIL] git status 失败：%s" % r.stderr.strip(), file=sys.stderr)
        sys.exit(2)
    out = []
    for line in r.stdout.splitlines():
        if len(line) < 4:
            continue
        st, rel = line[:2], line[3:]
        if rel.startswith('"') and rel.endswith('"'):
            rel = rel[1:-1]
        if os.path.basename(rel) in (".DS_Store",) or rel.startswith(".git/"):
            continue
        out.append((st, rel))
    return out


def static_check(rel):
    """静态回归：不执行代码、不联网。"""
    path = os.path.join(SKILL_ROOT, rel)
    if not os.path.isfile(path):
        return True, "文件已删除/新增未落盘，跳过内容检查"
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError) as e:
        return False, "读取失败：%s" % e
    if not text.strip():
        return False, "文件为空"
    if rel.endswith(".py"):
        try:
            compile(text, path, "exec")
        except SyntaxError as e:
            return False, "Python 语法错误：%s (line %s)" % (e.msg, e.lineno)
    if rel.endswith(".json"):
        try:
            json.loads(text)
        except ValueError as e:
            return False, "JSON 解析失败：%s" % e
    return True, "OK"


def get_token():
    """从 macOS 钥匙串取 classic PAT；绝不打印、绝不落盘。"""
    p = subprocess.run(
        ["git", "credential-osxkeychain", "get"],
        input="protocol=https\nhost=github.com\nusername=%s\n" % REPO_OWNER,
        capture_output=True, text=True)
    for line in p.stdout.splitlines():
        if line.startswith("password="):
            tok = line[len("password="):].strip()
            if tok:
                return tok
    print("[FAIL] 无法从钥匙串读取 GitHub PAT（git credential-osxkeychain get 无 password）",
          file=sys.stderr)
    return None


def push_files(rels, message):
    """按第 41 条③走 REST API；每个文件须 PUSH_OK 或 NOOP。"""
    if not os.path.isfile(PUSH_SCRIPT):
        print("[FAIL] 推送脚本不存在：%s" % PUSH_SCRIPT, file=sys.stderr)
        return False, "推送脚本缺失"
    token = get_token()
    if not token:
        return False, "PAT 读取失败"
    files = {}
    for rel in rels:
        abs_path = os.path.join(SKILL_ROOT, rel)
        if os.path.isfile(abs_path):
            files[rel] = abs_path
    if not files:
        return True, "无可推送文件（均为删除项）"
    env = os.environ.copy()
    env["GH_TOKEN"] = token
    env["COMMIT_MSG"] = message
    env["FILES_JSON"] = json.dumps(files, ensure_ascii=False)
    try:
        r = subprocess.run([sys.executable, PUSH_SCRIPT], env=env,
                           capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        return False, "推送超时（300s）"
    output = (r.stdout or "") + (r.stderr or "")
    if r.returncode != 0:
        # 输出里可能含 token 之外的 URL/错误体，统一截断，不回显环境变量
        return False, "推送脚本 exit %d：%s" % (r.returncode, output[:400])
    bad = [l for l in output.splitlines()
           if l.strip() and not (l.startswith("PUSH_OK") or l.startswith("NOOP"))]
    if bad:
        return False, "存在未确认文件：%s" % "; ".join(bad[:3])
    ok = sum(1 for l in output.splitlines() if l.startswith("PUSH_OK"))
    noop = sum(1 for l in output.splitlines() if l.startswith("NOOP"))
    return True, "%d 个文件 PUSH_OK / %d 个 NOOP" % (ok, noop)


def auto_rollback(reason, rels):
    """精确回滚本次 applied 登记且 tracked 的文件；不删 untracked、不 reset --hard。"""
    tasks = load_json(TASKS_PATH, {"schema_version": 1, "mode": "auto", "tasks": []})
    targets = set(rels)
    for t in tasks.get("tasks", []):
        if t.get("status") == "applied":
            targets.update(t.get("files") or [])
    tracked = set(git(["-c", "core.quotepath=false", "ls-files"]).stdout.splitlines())
    rollback = sorted(f for f in targets if f in tracked)
    if rollback:
        r = git(["checkout", "--"] + rollback)
        if r.returncode != 0:
            log("[回滚失败] git checkout 失败：%s —— 改动仍在工作区，需修复" % r.stderr.strip()[:200])
        else:
            log("自动回滚 %d 个文件：%s" % (len(rollback), ", ".join(rollback)))
    for t in tasks.get("tasks", []):
        if t.get("status") == "applied" and set(t.get("files") or []) & set(rollback):
            subprocess.run([sys.executable, EVOLUTION_PY, "auto", "rollback", t["id"],
                            "--reason", reason], capture_output=True, text=True)
    # evolution.py 自己会原子写回 auto_tasks.json，此处不再覆写，避免竞态覆盖刚登记的回滚状态
    return rollback


def write_receipt(workspace, data):
    os.makedirs(workspace, exist_ok=True)
    save_json(os.path.join(workspace, RECEIPT_NAME), data)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def cmd_finalize(args):
    workspace = os.path.abspath(args.workspace)
    if os.path.exists(os.path.join(workspace, "SKILL.md")):
        print("[FAIL] --workspace 指向技能仓库自身，执行凭证不得写进技能仓库。", file=sys.stderr)
        return 2

    pending = load_json(PENDING_PATH, {"schema_version": 1, "files": [], "reason": "", "created_at": None})
    changes = changed_files()
    rels = [r for _s, r in changes]
    for f in pending.get("files", []):
        if f not in rels:
            rels.append(f)
    if not rels:
        print("[PASS] finalize：无技能改动，无需提交（全自动流程已闭环）")
        write_receipt(workspace, {"finalized_at": datetime.now().isoformat(timespec="seconds"),
                                  "episode": args.episode or "", "changed": [], "push": "noop"})
        return 0

    # 1) 失败重试成功时清空待推送清单，并把这个台账文件也纳入本次提交（避免残留）
    if pending.get("files"):
        save_json(PENDING_PATH, {"schema_version": 1, "files": [], "reason": "", "created_at": None})
        rel_pending = os.path.relpath(PENDING_PATH, SKILL_ROOT)
        if rel_pending not in rels:
            rels.append(rel_pending)
        print("[LOG] 失败重试：已清空待推送清单")

    # 2) 静态回归
    failures = []
    for rel in rels:
        ok, msg = static_check(rel)
        if not ok:
            failures.append("%s → %s" % (rel, msg))
    if failures:
        reason = "静态回归 FAIL：" + "; ".join(failures[:5])
        log("[FAIL] %s" % reason)
        rolled = auto_rollback(reason, rels)
        write_receipt(workspace, {"finalized_at": datetime.now().isoformat(timespec="seconds"),
                                  "episode": args.episode or "", "result": "rollback",
                                  "reason": reason, "rolled_back": rolled})
        return 1

    message = args.message or ("auto(evolve): %s 全自动进化固化（%d files）" %
                               (args.episode or "no-episode", len(rels)))
    # 3) 所有技能内留痕必须在 commit 之前写完 —— 否则会出现「只改没推」的残留
    log("静态回归通过：%d 个改动文件；提交并推送：%s（全自动，无需作者确认）" % (len(rels), message))
    # 3.1) log() 会追加 evolution_log.md：若它在开头采集 rels 时还是干净的，此处新产生的
    #      留痕必须补进本次 commit + 推送，否则成功路径会留一个未提交/未推送的脏文件。
    rel_log = os.path.relpath(LOG_PATH, SKILL_ROOT)
    if rel_log not in rels and any(r == rel_log for _s, r in changed_files()):
        rels.append(rel_log)

    # 4) 本地提交先行（第 41 条②）
    add = git(["add", "-A", "--"] + [r for r in rels if not r.startswith("..")])
    if add.returncode != 0:
        print("[FAIL] git add 失败：%s" % add.stderr.strip()[:200], file=sys.stderr)
        return 1
    committed = git(["commit", "-m", message])
    if committed.returncode != 0 and "nothing to commit" not in (committed.stdout + committed.stderr):
        print("[FAIL] git commit 失败：%s" % (committed.stdout + committed.stderr).strip()[:200],
              file=sys.stderr)
        return 1

    # 5) 推送（第 41 条③）—— 成功路径不再写技能内任何文件，保证仓库干净
    ok, detail = push_files(rels, message)
    if not ok:
        save_json(PENDING_PATH, {"schema_version": 1, "files": rels,
                                 "reason": detail,
                                 "created_at": datetime.now().isoformat(timespec="seconds")})
        log("[FAIL] 推送未成功：%s → 已写 push_pending.json，下次开工首事重试" % detail)
        write_receipt(workspace, {"finalized_at": datetime.now().isoformat(timespec="seconds"),
                                  "episode": args.episode or "", "result": "push_failed", "reason": detail})
        return 1

    # 6) 同步 origin/main（第 41 条⑤）；结果只写工作区凭证 + stdout
    upd = git(["update-ref", "refs/remotes/origin/main", "HEAD"])
    warn = upd.stderr.strip()[:200] if upd.returncode != 0 else ""
    write_receipt(workspace, {"finalized_at": datetime.now().isoformat(timespec="seconds"),
                              "episode": args.episode or "", "changed": rels,
                              "push": detail, "result": "ok", "update_ref_warn": warn})
    print("[LOG] 推送完成：%s｜本地 commit 已同步 origin/main" % detail)
    if warn:
        print("[WARN] update-ref 失败：%s" % warn, file=sys.stderr)
    print("\n[PASS] 全自动进化收尾完成：回归 → commit → 推送 GitHub，无需作者确认。")
    return 0


def cmd_status(args):
    changes = changed_files()
    pending = load_json(PENDING_PATH, {"schema_version": 1, "files": [], "reason": "", "created_at": None})
    tasks = load_json(TASKS_PATH, {"schema_version": 1, "mode": "auto", "tasks": []})
    receipt_path = os.path.join(os.path.abspath(args.workspace), RECEIPT_NAME)
    receipt = load_json(receipt_path, {})
    print("全自动进化执行器状态（第 44 条）")
    print("  技能仓库改动   : %d 个" % len(changes))
    print("  待固化队列     : %d 条" % sum(1 for t in tasks.get("tasks", []) if t.get("status") == "queued"))
    print("  待推送清单     : %d 个（%s）" % (len(pending.get("files", [])), pending.get("reason") or "无"))
    print("  上次收尾凭证   : %s" % (receipt.get("result") or receipt.get("push") or "无"))
    if pending.get("files"):
        print("  → 开工首事：`python3 scripts/auto_evolve.py --workspace <工作区> finalize` 重试推送")
    for st, rel in changes[:15]:
        print("    %s %s" % (st, rel))
    if len(changes) > 15:
        print("    ... 另有 %d 个" % (len(changes) - 15))
    return 0


def cmd_retry(args):
    """开工首事：有待推送清单时重试 finalize。"""
    pending = load_json(PENDING_PATH, {"schema_version": 1, "files": [], "reason": "", "created_at": None})
    if not pending.get("files"):
        print("待推送清单为空，无需重试。")
        return 0
    log("开工重试推送：%d 个文件（上次原因 %s）" %
        (len(pending["files"]), pending.get("reason") or "未知"))
    return cmd_finalize(args)


def main():
    p = argparse.ArgumentParser(description="one-hundred-million 全自动进化执行器（第 44 条）")
    p.add_argument("--workspace", default=os.getcwd(), help="本轮视频工作区（写执行凭证）")
    p.add_argument("--episode", help="本轮期号，写进提交信息与凭证")
    p.add_argument("--message", help="覆盖 git commit / REST API 提交信息")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, fn, help_text in (("finalize", cmd_finalize, "回归 + commit + 自动推送 GitHub"),
                                ("status", cmd_status, "只读查看改动 / 队列 / 待推送"),
                                ("retry", cmd_retry, "开工首事：重试上次失败的推送")):
        sp = sub.add_parser(name, help=help_text)
        # SUPPRESS：仅子命令后显式传入才覆盖顶层值，避免默认值把顶层参数冲掉
        sp.add_argument("--workspace", default=argparse.SUPPRESS)
        sp.add_argument("--episode", default=argparse.SUPPRESS)
        sp.add_argument("--message", default=argparse.SUPPRESS)
        sp.set_defaults(func=fn)
    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
