# 2026-12-04 文章 → 发行：整条管线的重写记录

v1 的模型是「**一个 URL = 一张专辑**」。v2 改成「**一篇文章 → 它实际评述的 N 张发行**」。这份文件记录为什么改、改成了什么、在真实数据上量到了什么、过程中修掉了哪些 bug、还剩什么没做。现行用法看 `SKILL.md`，这里只留设计与实测。

## 1. v1 的病根（都在仓库上量过）

| 症状 | 根因 |
|---|---|
| 报告里同时有「专辑 — 艺人」「艺人 :: 专辑」「整篇文章标题当专辑名」 | 抓取器用正则从标题里猜艺人 / 专辑（`fast-rss-scrape.py:parse_artist_album` 一个函数对 60 个站，HTML 层 20 多个各写各的拆分函数）；产物 schema 里**没有 `title` 字段**，猜错的结果就是唯一的「事实」 |
| 总结篇 / 榜单被当成一张专辑 | LLM 的输出 schema 只有 `{total_score, genre, cn_summary}`，没有「专辑」这个概念可以表达；`type` 字段写死 `"review"`，从没被读过 |
| 同一张碟换站点 / 换写法就算新的 | 身份 = URL；跨天账本 `data/music_archive.db` 是用正则解析 markdown 的 `###` 标题行重建的 |
| 长文只看开头 | `body[:3000]` 硬截断，不续读 |

量化（2026-12-04，192 份日报）：28,510 个 `###` 标题；归档库 12,589 个「专辑」里 64.2% 没有艺人、14.8% 是合集 / 新闻式标题。真实重复的例子：

- `CREDO We The Disconnected (Neo-Prog, 2026)` 在 2026-12-02 的日报里出现了两次（ProgArchives 两个乐评 URL：`id=3333750` 与 `id=3333827`）。
- `The Sound in San Francisco: Live at Keystone Korner — By Stan Getz` 在 12-02（7/10）和 12-04（6/10）各推了一次，两个 URL 只差一个 `__2773` 后缀——URL 级去重拦不住。
- 12-02 的 `### Harold Budd :: La Bella Vista`（没有艺人字段），12-04 的抓取里同一篇又出现了。

## 2. v2 的模型

| 概念 | 身份键 | 说明 |
|---|---|---|
| 文章 Article | 规范化 URL（`url_norm.item_key`） | 原始 `title`、清洗后的正文、站点标题惯例、抓取器线索（仅供参考） |
| 发行 Release | `归一化(艺人) ∵ 归一化(专辑)`（`rec_identity.release_key`） | 艺人、专辑、演奏者、厂牌、格式、角色（primary / secondary / mention）、证据、风格、分数、中文简评 |

一次 LLM 调用（每篇 / 每块）：`{"kind", "article_summary", "releases": [...]}`。`kind` ∈ album_review / multi_review / news / interview / feature / live / playlist / non_music。

**三道确定性闸门**（代码，不信模型自述）：① `evidence` 必须在正文里逐字存在（`rec_text.norm_match` 归一化后做子串匹配）；② 找不到证据时艺人 / 专辑至少一个要真的出现在标题或正文里；③ 都不满足 → 丢弃并记进 `dropped`。没给分或没写简评的降级成 `mention`（不丢），`mention` 只在合集类文章里保留，进报告的「合集提及」。

**写法差异的宽容**：`rec_identity.same_key` 在艺人相同、专辑名只是写法不同时视为同一张（真实：the_classic_review 那篇的两段分别写成 `Daphnis et Chloé / Le sacre du printemps` 和 `Ravel: Daphnis et Chloé – Stravinsky: Le sacre du printemps`；分数 7 与 4，合并后取平均 6）。单词专辑名、`Album One / Album Two` 不合并。

**跨日台账在本地 sqlite 里**（`data/music_ledger.db`，不进仓库；2026-12-07 起，见第 6 节第 15、16 条）：`rec_ledger.build_ledger()` 只读库、按日期重放。v2 日报 push 成功后，`daily_pipeline` 把当天的发行（身份键、角色、分数、来源）、合集提及、文章 URL 记进去；v1 时代的 192 份旧日报是同日一次性转换进来的——每条 `###` 标题一行（角色一律 primary，没有提及和新闻文章的 URL：旧日报里没有的东西变不出来）。管线不再解析日报 markdown；库文件不在就停下并给出 `python3 bin/rec_ledger.py --import`。旧日报里没拆出艺人的整行标题，按「艺人 + 专辑」压成同一形式去对，所以 `Harold Budd :: La Bella Vista` 能被 v2 的 `(Harold Budd, La Bella Vista)` 认出来。

**抑制规则**（`rec_render.assemble_day`）：台账里出现过的发行进「此前已推荐过」，除非上次只是合集提及、或上次 ≤ 4 分而这次 ≥ 8 分（后者标 `**再评**`）。

## 3. 模块

```
抓取产物 ──rec_ingest──▶ 文章 ──rec_ledger──▶ 跳过已推过的
                          │
                       rec_llm（唯一调 LLM 的地方，分块 → 逐条校验 → 跨段归并）
                          │
                       rec_identity（同日合并）──▶ rec_render ──▶ md ──push 成功──▶ rec_ledger 记进本地库
```

`rec_text`（HTML → 保留段落的文本、实体解码、feed 页脚剥离、分块、归一化）、`rec_grammars`（站点标题惯例 + `--probe`）、`provider_failover`（容错、输出预算、token 用量）。

## 4. 在真实数据上量到的

**台账对账**（192 份日报）：12,541 张发行、13,304 个 URL，URL 集合与旧归档库 `appearances` 表**完全一致**（旧库 28,510 条出现记录）。181 个标题的 12-02 + 12-04 两天是 179 张碟（上面那两处重复）。

**2026-12-04 这一天**（`tests/fixtures/day_2026-12-04/` 的真实抓取产物）：8 个来源文件（2 个为空）共 383 条 → 接入后 **361 篇文章**（同一 URL 的多条并成一篇：Point of Departure 的合集页 5 条共用一个 URL，mikiki 每篇在 `html_reviews.json` 里出现两次）；台账挡下 5 篇；**351 篇需要调 LLM**，共 434 个正文块（48 篇多块，最长 11 块）。

**MiniMax-M4 的输出预算**（历史记录：2026-12-06 已改回 M3.1-Flash，见下。同一篇 3,355 字符的年度榜单，同一 prompt）：

| 设置 | 结果 |
|---|---|
| `max_tokens=8192` | `stop_reason=max_tokens`，`thinking_tokens=8192`，正文 0 字符，104.5 秒 |
| `thinking.type="disabled"` | HTTP 400：`model "MiniMax-M4" requires adaptive thinking` (2013) |
| `max_tokens=32768` + `thinking.budget_tokens=4096` | 成功：输出 18,762 token（思考 16,692，预算参数不被理会），6,551 字符，10 张发行，210 秒 |

所以 `provider_failover` 的做法是：8192 起步，`stop_reason=max_tokens` 就 ×4 重试（不占重试次数），上限 32768；到顶仍截断则返回残缺正文 + `note="truncated"`，由 `rec_llm.parse_response` 打捞已完整的条目，并在报告脚注写明。

**2026-12-06：主模型改回 MiniMax-M3.1-Flash**（用户决定：「这个 skill 不要用 M4，改回去就用 M3.1 Flash，M4 随便用一下就没用量了」；范围只有这个 skill，网关和 OpenViking 不动）。改之前实测了一件关键的事：**M3.1-Flash 在默认自适应思考下并不比 M4 省**——12-05 那篇拆出 9 张的合集（「ACL 2026 ~ The Year's Best Ukrainian Music」，2 个正文块），每一块第一次都把 8192 的预算全花在思考上、正文 0 字符，加到 32768 才出结果，整篇输出 39,608 token（思考 37,200）、226 秒。v1 时代它省，是因为 v1 每次只要一个分数加一句短评。

两个模型都不允许关思考（`thinking.type="disabled"` → 400 (2013)）。逐个试了别的写法，只有 Anthropic 的 `output_config={"effort": …}` 真被执行：

| 文章 | 默认自适应 | `effort=low` | `effort=medium` |
|---|---|---|---|
| 合集（9 张，2 块） | 输出 39,608（思考 37,200），226 秒 | 2,465，18 秒 | 5,507，34 秒 |
| 乐评（2 块） | 未测 | 514，8 秒 | 2,396，18 秒 |
| 新闻（1 块） | 5,023（思考 4,735），37 秒 | 1,135，11 秒 | 1,287，15 秒 |

`reasoning_effort` / `reasoning.effort` / `thinking.budget_tokens` 接口都返回 200，但思考量反而更大（1 万上下），等于没理。质量对照（medium，12-05 的 12 篇真实文章 vs 当天已出的结果）：9 篇发行名单完全一致，没有一篇变少；另 3 篇是同一张碟的专辑名写得长短不同，或多找出了发行（都过了证据校验）；简评没有一条少于 150 字。low 有几条简评短于 150 字（提示词要求 150–300），所以定 medium。14 次调用合计输出 22,132 token，平均每次 1.6k。**接口对漏传的参数不报错**，所以加了单测盯着 `REASONING_PARAMS`。

**改回之后的第一次真实全量**（cron 2026-12-06 08:10）：45 篇文章（台账挡下 129 篇）全部抽到，0 失败、0 不完整；56 次调用，输入 98,669 / 输出 61,676 token（思考 45,273），用时 9 分钟，全部走 MiniMax，GLM 一次没被用到。日报 53 条推荐 + 21 篇资讯，没有"未完成"脚注。对比 12-05（M4 默认自适应 + GLM 兜底）：64 篇有结果花了 80 次调用、输出 250,893 token、45 分钟，还丢了 27 篇。

**12-05 的补跑**（2026-12-06 04:31 UTC，上限删除之后）：只重试那 27 篇失败的文章，27/27 拿到结果（M3.1-Flash + medium：42 次调用，输入 85,406 / 输出 40,364 token，6.6 分钟），日报重写并 push。12-05 的日报从 61 条推荐 / 29 篇资讯变成 **70 条推荐 / 39 篇资讯**，另有 80 条合集提及（heavy_blog_is_heavy 的榜单一篇带 75 条）。12-04 不受影响：那天保留的是 v1 的日报。

**兜底 GLM-5.3-Flash**（MiniMax 配额 429 时走这条路，2026-12-04 首次验证）：4 篇样本、6 次调用、输入 12,169 / 输出 28,794 token（思考 23,068）、321 秒；4 篇全部抽对（年度榜单 10 张、日文原名、古典乐评两段并一张），预算加倍触发 1 次。

**额度是硬约束（2026-12-04 11:00 UTC 查 `api.z.ai/api/monitor/usage/quota/limit`）**：GLM Coding Plan 是 Pro 档，周额度已用 **63%**（12-09 重置），5 小时窗口 9%；MiniMax 的 Token Plan 从当天 05:35 UTC 起一直是 429 / 2056（10-25、11-09 也发生过，是要充值 / 升级才恢复的那种）。当天在生产台账下的真实规模（纯计数）：361 篇文章 → 台账挡下 155 篇 → **203 篇需要调 LLM、228 个正文块**，其中 boomkat 110 条（v1 每天只处理一小截，这批从没进过台账，是迁移带来的一次性积压）。也就是一次全量至少是 228 次 GLM 调用——所以没有做 GLM 全量跑，并且给兜底加了**每次运行限量**（`FALLBACK_MAX_CALLS`，默认 60）、给报过配额封顶的 provider 加了 **10 分钟冷却**、4xx 不再重试。放开多少由用户决定。
​
**→ 2026-12-06 更正**：用户否决了这个限量（「glm不要设置上限。我们本来就是fallback链，谁让你设置上限了？那我东西变少了怎么办」），限量已从代码里删除。它已经造成了实际损失：12-05 的日报因此少了 27 篇。

**受监督的一次真实运行**（2026-12-04 11:15–11:20 UTC，生产目录，兜底上限临时设成 20）：v1 的 `processed.json` 被改名迁移 → 接入 361 篇 → 台账挡下 155 篇 → 206 篇待处理（203 篇要 LLM + 3 篇预过滤）。MiniMax 429 → 进入冷却 → GLM 接了 20 次 → 其余文章立刻带着原因失败（不撞 MiniMax）。结果：23 篇拿到结果、183 篇失败，失败原因统一是「MiniMax 配额封顶（429 原文…10 分钟内不再重试）；兜底上限（20）已到」。GLM 用量：输入 35,760 / 输出 58,652 token（思考 47,866），607 秒。成品保护生效：origin 上是 v1 日报 → 保留、不 push、没有旁车。

GLM 抽出来的东西（人工看了全部 20 篇）：年度榜单那篇抽出 10 张、名字全对；boomkat 的 17 篇都是干净的「艺人 ∵ 专辑」，没有 v1 那种格式混乱；Mayo Thompson 那篇分出主打的新专辑和次要的 1970 年旧作；证据句都是正文原句。三个问题：① **打分偏高**——18 篇里 16 篇 ≥ 7，档位几乎没有区分度（样篇上 M4 的给分也没有明显更严，需要更多数据）；② 两篇 boomkat 单曲评述（The Bug《Ladybug 5》、serpentwithfeet《sentinel》）被判成 album_review 却一张发行都没给，v2 代码把它原样存下、不留痕迹 → 已改成归进资讯 + `dropped` 记 `no_release`；模型为什么这样输出没有查（要看原始输出得再花一次调用）；③ 文章概要常以「Boomkat 乐评：」开头，是模型自己加的站名前缀，无害。

**测试**：`tests/` 111 个用例约 55 秒全绿。夹具全是真实数据——12-04 的抓取产物、两份旧日报原件、7 份真实 LLM 响应录制（MiniMax-M4）；端到端用例把 `daily_pipeline.py` 当子进程跑在沙箱里（本地 bare origin、假 SDK 按 URL 回放录制）。

**夹具不进仓库**：`pty819/music-record` 是公开仓库，而夹具（1.9 MB）是 82 个站点的文章全文和带全文的 LLM 录制——push 上去就等于替这些刊物公开发布全文，也和仓库自己的策略（raw 抓取产物不进仓库）相悖。所以 `tests/fixtures/` 被 `.gitignore` 排除，只留在 amer1 的 `/home/liyifan/music-record/tests/fixtures/`；没有夹具的机器上读夹具的用例会明确跳过（`conftest._real_fixtures_present`），`test_provider_budget` / `test_rec_grammars` / `test_rec_identity` 三个纯单元测试文件照常跑。夹具的重建方法：抓取产物从当天的 `YYYY/MM/YYYY-MM-DD/` 目录拷贝，LLM 录制用 `rec_llm.py --fixtures --ids … --record tests/fixtures/llm`。

**真实抓取验证**（worktree，输出到临时目录）：RSS 102 条、HTML 155 条，16 个脚本正常；`mixmag_asia` 在 180 秒超时被杀时只抓到 14/21 篇 → 单站超时调到 480 秒。

## 5. 迁移当天改了什么

- **删**：`bin/process_reviews.py`、`bin/generate_report.py`、`bin/merge_scraped.py`、`tests/test_incremental.py`（8 个用例的场景全部移植到 `tests/test_pipeline_e2e.py`）。
- **抓取器**：26 个 `scrape_*.py` 的产物加 `title`；`fast-rss-scrape.py` 保留原始标题、正文改用 `rec_text.html_to_text`（保留段落、实体全解码）、补上 worker 提示词里引用了却不存在的 `--site`；`kanban-swarm.py` 的 worker 输出格式改成「一个 URL 一条、必带 title」。
- **接入层**：同一 URL 的多条产物并成一篇（合集页每段的「艺人 — 专辑」写回段首）；旧产物没 `title` 但艺人 / 专辑是分开的两个字段时按 `艺人 — 专辑` 拼（`title_source="fields"`）；`sot_review_<id>` 这种每条一个的 site_id 归一回 `sea_of_tranquility`。
- **写死的年份**：`prune_raw_data.py`、`scrape_html_parallel.py`、`kanban-swarm.py` 和 6 个抓取器里写死的 `2026` / `2026/06/某天` 全部改成按日期推算（跨年不用再改代码）。
- **站点表生成器**：`gen_skill_site_table.py` 自 2026-10-27 起一直是坏的（`musique_machine` 同时在 RSS 层和 `SCRIPTS` 里，四层相加 83 ≠ 82，直接 `sys.exit`），所以文档里的「83 站 / 5 个 worker」早就过期。修好后：**82 站 = 60 RSS + 17 HTML（14 纯 HTTP + 3 Camofox）+ 4 Camofox worker + 2 skip**，双轨站单列。
- **`.gitignore`**：`/2026/` → `/20*/`（锚定仓库根不变，跨年不用改）。
- **成品保护加了第二条**：origin 上还是 v1 的日报、而这一轮需要 LLM 的文章里过半没抽到时，不拿残缺的 v2 报告盖它（`daily_pipeline.legacy_report_on_origin` / `_mostly_failed`）。失败原因留在 `processed.json`，`--if-needed` 接着重试，直到不再过半失败才换。新的一天没有旧报告可保护时不受影响：照常出报告、脚注写明"未完成"。（当时靠「origin 上有没有 `.json` 旁车」区分 v1 / v2；2026-12-07 起改成按日期判断：`LAST_V1_DAY = 2026-12-04`。）

## 6. 过程中发现并修掉的真实 bug

1. **M4 只改了安装版**：早先那次「音乐评分换 M4」改的是安装版 skill 的 `scripts/provider_failover.py`，生产跑的是仓库 `bin/`，两小时后被同步覆盖回 M3.1-Flash。现在仓库母版是 M4。
2. **`git add` 把必须品和可有可无品放在一起**：`git add <报告> <旁车> data/fluid_radio_archive.json` 里只要归档文件不存在，整条命令 fatal，报告和旁车也加不进去。拆成两次 add，并逐个用 `git ls-files --error-unmatch` 确认。
3. **「下次运行自动重试」是空话**：`--if-needed` 只在有新尾巴文件时才补货，上一轮抽取失败的文章永远不会被重试。改成 `meta.error_keys` 非空也补货。
4. **测试和生产共用一把锁**：沙箱跑测试时占着 `/tmp/music-daily-recs.lock`，恰好撞上 08:10 的 cron，那次生产运行会以为「另一条管道正在跑」直接退出。沙箱用自己的锁。
5. **空正文被静默当成失败**：推理模型把预算全用于思考时，接口返回 200、只有一个空的 thinking 块；旧代码只取 text 块，拿到空串就当失败，日志里什么都没有。现在空正文是带原因的异常，预算自动加倍。
6. **同一张碟在长文两段里写成两个专辑名** → 漏成两张（`same_key` + `group_by_release`）。
7. **台账静默为空**：根目录指错时台账是空的，跨日去重整体失效却没有任何提示。现在会打印警告。
8. **HTTP 错误看不到响应体**：`_call_openai` 直接让 `urllib` 的 `HTTPError` 冒出来，`str(e)` 只有 `HTTP Error 400: Bad Request`——2026-10-09 的事故记录把这条列为头号教训，代码里却一直没改。现在响应体进异常文本（配额判断、`processed.json` 的 `errors`、自检输出都能看到原因）。
9. **（已撤回）我给兜底加了每次运行限量**：2026-12-04 以「GLM 周额度已用 63%」为由，给兜底加了 `FALLBACK_MAX_CALLS`（默认 60 次 / 运行）。这是替用户做了「少出内容换额度」的取舍，用户没有授权过——v1 起兜底就是不设上限的 fallback 链。直接后果：12-05 MiniMax 封顶后，GLM 用满 60 次，剩下的 27 篇失败，而且 cron 只处理当天、不会自动补。2026-12-06 用户要求删除，已删，并补跑了 12-05。
10. **配额封顶后每篇再打一次 429**：配额是 provider 级的，一天几百篇一篇打一次既没意义也是在硬撞。现在报过一次就冷却 10 分钟，到点再探。
11. **4xx 也重试**：2026-10-09 的事故记录把"订阅类错误不该重试"写成了教训，代码里一直没改。现在 4xx 直接换下一个 provider。
12. **乐评没有发行时静默消失**：模型判成 album_review / multi_review 却一张发行都不给（或只有被降级后丢掉的提及）时，文章不进推荐、不进资讯、`dropped` 也是空的。真实运行里两篇 boomkat 单曲评述就这样没了。现在归进资讯并记 `no_release`。
13. **旁车被 `.gitignore` 挡住时 push 成功**：`git add` 打印 "ignored" 但退出码是 0。现在报告没进 index 就 `SystemExit`。（2026-12-07 起不再有旁车，这道检查只盯日报，见第 14、15 条。）
14. **（已撤回）我把日报的 json 旁车当成成品提交进了仓库**：v2 上线时让 `git_push_daily` 把 `recommend/YYYY/MM/YYYY-MM-DD.json` 和日报一起提交，12-05、12-06、12-07 三天每天多一个 json。这违反了仓库自己的纪律（只提交成品；用户早就说过别把没用的东西放进仓库），而 SKILL.md 里「报告**和旁车**都要在 tree 里」的说法又把这个错误写成了验收标准。用户 2026-12-07：「你怎么给我把每天的整理json也搞进github仓里面了…我只需要这个整理干净的md就好了」。改法：`.gitignore` 加 `/recommend/**/*.json`；`git_push_daily` 只 add 日报、index 检查也只查日报；`legacy_report_on_origin` 改成按日期（`LAST_V1_DAY`）区分 v1 / v2，不再看 origin 上有没有旁车；三份已提交的旁车用 `git rm --cached` 停止跟踪（本地文件保留，没有重写历史，旧提交里还能看到它们）。旁车本身照常生成，`rec_ledger` 照常读它。（同日稍后被第 15 条取代：旁车彻底取消。）

15. **（用户纠正）json 旁车根本不该存在，去重该用本地 sqlite**：第 14 条我只做到「旁车不进仓库」，还把它留在 amer1 的工作区里当台账的数据源。用户 2026-12-07：「而且这json本来不就是一次性的吗，你用完制作好了markdown了删了就好」「之前我们不是有个本地的sqlite，不追踪不上库的，用它来做去重的吗」。核实 v1 的代码（`/root/.hermes/skill-backups/music-daily-recs.2026-12-04-v1/scripts/daily_pipeline.py`）：v1 确实把本地不进 git 的 `data/music_archive.db` 当跨天账本——`history_keys()` 从它读已推过的条目，push 成功后用 `build_archive_db.py` 重建它。是 v2 重写拆掉了这条路。改法：新增本地台账库 `data/music_ledger.db`（`.gitignore` 挡着。旧库按「标题整行」认专辑、分不出艺人和专辑名，结构没有沿用；旧库和 `build_archive_db.py` 当时保留；同日稍后用户要求删除旧库文件，已删，脚本还在）；`rec_ledger.record_day()` 在日报 push 成功后把当天的发行 / 提及 / 文章 URL 记进去，`build_ledger()` 按日期重放——库里有记录的日子读库，其余日子解析日报 markdown；`rec_render` 不再写 json。12-05 ~ 12-07 三天用当时的 json 种进库（158 / 54 / 65 行），新旧实现导出的台账逐字段比对一致（195 天、12,787 张发行、13,480 个 URL）之后才删 json。两个设计点：① **必须按日期重放**——第一版先放库里的记录再放旧日报，195 天里有 14 张碟（先在旧日报里出现、后来又被评过）的「最近一次」被取成旧的那次，上线前比对时抓到，已补单测；② **库只记 push 成功的日子**——没发出去的报告不进台账，不会压掉之后真正发得出去的推荐。库文件坏了（不是合法的 SQLite）时，读的那一侧退回解析 markdown 并说明，写的那一侧把坏文件挪到一旁重建。

16. **（用户纠正）旧日报该一次性转换进库，运行时不该再读 markdown**：第 15 条上线时库里只有 v2 的 3 天，192 份 v1 日报每次开跑现解析；我接着又打算留一条「库里缺哪天就去读 md 补上」的运行时路径。用户 2026-12-07：「我们把老的md每一条都丢进新格式里面不就行了吗，这个阻碍是什么？」——没有阻碍，是我做复杂了。改法：`import_markdown()`（命令行 `python3 bin/rec_ledger.py --import`）把每份旧日报的每条 `###` 标题转成一行，和 v2 入账的行在同一张表；表里加了 `kind`（v2 / legacy）和行里的 `legacy`、`title_raw` 两列——`Harold Budd :: La Bella Vista` 这种没拆出艺人的整行标题原样存，`prior()` 靠它去对。`build_ledger()` 只读库，库文件不在就 `SystemExit` 并给出 `--import` 命令（带着空台账跑完的后果比不出报告严重：跨日去重整体失效、旧文章全部重新调 LLM）。旧日报里没有的东西变不出来：角色一律 primary，没有合集提及和新闻文章的 URL。实测：转换 192 天用时 2.2 秒，库 12.4 MB（28,787 行发行 + 28,369 行 URL）；转换后与「每次解析 md」的旧实现导出的台账逐字段一致（195 天、12,787 张发行、13,480 个 URL）；把 `recommend/` 整个挪走后读出来的台账不变；开跑只读库约 1.5 秒。

## 7. 一次事故（如实记录）

2026-12-04 跑端到端测试时，两个用例的沙箱里只放了一个来源文件、没有 `rss_merged.json`。`--if-needed` 于是按「补货」逻辑**真的去抓了全部站点**（RSS + 17 个 HTML 站 + Camofox），两份并发，持续约 9 分钟。发现后：杀掉全部进程、关掉 Camofox 留下的 2 个标签（`activeTabs: 0`）、还原 `data/fluid_radio_archive.json`、删除临时沙箱。产物都落在临时目录，没有碰生产数据，也没有 push。`Sandbox.watchdog()` 现在对「沙箱里必须有 `rss_merged.json`」做硬性断言。

## 8. 已知遗留

- **songlines 的窗口是 ±45 天**（期刊月份粒度，沿用旧实现），不是 1.5 天。靠台账防重复，但它是「严格 1.5 天窗口」的一个破例。
- **musique_machine 双轨**：RSS 层（截断 300 字的摘要）+ HTML 层（全文）。接入层按 URL 合并、取正文最长的那条。
- **打分区分度**：GLM-5.3-Flash 给分明显偏高（见上）。v2 没有像 v1 那样的「≤ 2 分物理删除」，低分只是不展示（< 3）。要等有一次全量（最好 M4 和 GLM 各一次）再决定是调评分细则、还是按当天分布重新分档。
- **12-04 留下的是一个半成品状态**：生产目录里是 v2 的 `processed.json`（23 篇有结果、183 篇带失败原因）和改名后的 `processed.v1.json`，日报仍是 v1 的那 79 条。MiniMax 配额恢复后跑 `bin/daily_pipeline.py --date 2026-12-04 --skip-scrape --skip-swarm`（或 `--if-needed`）会只重试那 183 篇，然后换成 v2 报告；不做也没关系，3 天后随原始数据一起清理。
- `data/music_archive.db` / `build_archive_db.py` 保留为分析工具（v2 的 `### 专辑 — 艺人` 格式它照样能解析），管道不再依赖它。
- 安装版 `scripts/provider_failover.py.bak-20261204T000142` 是早先改 M4 时留下的备份，同步脚本不看 `.bak`，留在原地。
- 没有任何真实录制带 `role=mention` 的输出，所以「合集提及」这条路径只用构造的条目测过。等拿到带列名的真实合集响应（配额恢复后 `rec_llm.py --fixtures --ids tc_year_in_review --record tests/fixtures/llm`）再补一个真实用例。
- **按 M4 没有做过一次真实全量**（12-06 用户决定不用 M4）。12-05 的 cron 是第一次真实全量：MiniMax 撑了 8 分钟抽了 16 篇后再次 2056，其余靠 GLM，GLM 用满我加的 60 次上限后 27 篇失败——**这 27 篇是兜底上限造成的**（上限已于 12-06 删除并补跑，结果见下）。改回 M3.1-Flash + medium 之后的第一次全量是 12-06 08:10，跑完后把 `meta.llm` 的实测数抄到这里。

## 9. 回滚

合并前的状态是 `origin/main` 的 `da46aba`（v1）。回滚 = `git revert` 合并提交，或在 main 上 `git reset --hard da46aba && git push --force-with-lease`（后者会重写 main 的历史，需要用户点头）。安装版 skill 的 `scripts/` 由同步脚本从仓库覆盖，仓库回滚后下一次同步（≤ 2 小时）自动跟上；`SKILL.md` 是安装版 → 仓库方向，回滚文档要手动把安装版换回去。
