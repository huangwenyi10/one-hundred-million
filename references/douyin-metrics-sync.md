# 抖音数据自动回填链路（固定规范第 46 条）

> 目的：把发布后的真实平台数据（播放/完播率/点赞/评论/收藏/涨粉/爆款）自动拉回 `metrics.csv`，
> 供 Step 0 数据反哺门禁与自我进化 B 环（观众信号）使用。**作者只需一次性扫码，之后每轮自动，不需提醒。**

## 一、为什么必须走这条链路

- `完播率` 是抖音创作者后台专有数据，第三方数据平台拿不到，无法用公开点赞/评论替代。
- 2026-12-12 前 82 期 `metrics.csv` 的 7 个数据列全空，Step 0「完播率<20% 禁产同类」门禁一直空转，B 环从未收到观众信号。
- 手工逐期填 7 列不现实（作者明确「不能总让我手工」）。本链路一次性授权后全自动。

## 二、一次性授权（作者本人操作，仅此一次）

```bash
python3 <技能目录>/scripts/douyin_metrics_sync.py login
```

- 命令会打开桌面 Chrome 到抖音创作者中心登录页，用抖音 APP 扫码登录。
- 登录成功后按回车，脚本把 storage state + 持久化 profile 存到
  `~/.workbuddy/one-hundred-million/douyin/`（**技能目录之外**）。
- 该目录含 cookie，**严禁放进技能仓库 / 推 GitHub**，否则泄露登录态。
- 登录态一般可用数月；失效时脚本 exit 3，Step 0 会明确告警「需重新授权」，重跑 `login` 即可。

## 三、每轮自动执行（无需作者介入）

技能已在两处固化调用，定时生产任务按 SKILL.md 自动跑：

| 时机 | 命令 | 作用 |
|------|------|------|
| Step 0 第 2 条（开工） | `python3 scripts/douyin_metrics_sync.py sync` | 拉最新数据 → 回填 `metrics.csv` → 供选题反哺 |
| Step 8 第 2 条（发布后） | `python3 scripts/douyin_metrics_sync.py sync --apply` | 回填当期数据（幂等） |

`sync` = `fetch`（抓创作者后台作品数据）+ `backfill`（按标题匹配写回 CSV）。

## 四、子命令速查

| 命令 | 用途 |
|------|------|
| `status` | 查看登录态是否有效、最近同步时间 |
| `login` | 首次/失效后扫码授权 |
| `fetch` | 只抓数据 → `~/.workbuddy/one-hundred-million/douyin/fetched.json` |
| `backfill [--apply] [--hot-threshold N]` | 按标题回填 CSV；默认 dry-run，`--apply` 才写盘 |
| `sync [--apply]` | fetch + backfill 一条龙 |
| `diagnose` | 保存原始页面文本 + 网络请求，供改版排障 |

退出码：`0` 成功 / `2` 未授权 / `3` 登录态失效 / `4` 抓取失败或风控 / `5` 参数或环境错误。

## 五、数据纪律（不可放宽）

1. **不编造**：抓不到的字段留空，复盘备注写 `[auto] 抖音数据回填 <日期>(字段=值…)` 注明来源。
2. **幂等不覆盖**：已有真实数据的单元格不动；回填前自动备份 `metrics.csv.bak_<时间戳>`，原子写。
3. **标题归一化匹配**：去话题标签/空格/emoji/全角后精确或包含匹配；匹配不上不写。
4. **空表 ≠ 数据好**：7 列全空 = 无数据保守档（S/M 优先、L≤15 分钟、钩子密度上调），禁止据此放行选题。
5. **爆款不自动标**：默认 `--hot-threshold 0` 不标爆款；需标时显式给播放量阈值，且只标不覆盖。
6. **完播率唯一来源**：只能走本链路授权抓取，不得用点赞率等指标冒充。

## 六、抖音改版自愈

抖音前端改版后 XHR/DOM 可能抓不到（exit 4 或 0 条作品）：

```bash
python3 scripts/douyin_metrics_sync.py diagnose
# 查看 ~/.workbuddy/one-hundred-million/douyin/diagnose/ 下的原始文本
# 据实修正脚本内 FETCH_JS 的 selector / FIELD_MAP，重跑 sync
```

失败期间按保守档继续生产，**不编造数据、不停工**。

## 七、观众信号如何进入进化

```bash
python3 scripts/evolution.py --workspace <工作区> audience
```

- 从 `metrics.csv` 读真实数据 → `assets/state/audience_signals.json`（完播水位/掉速期/爆款方向）。
- `evolution.py brief` 每轮自动附「观众信号」段——这是 B 环唯一的观众侧输入。
- 无数据时明确输出「无数据保守档」，不臆造。
