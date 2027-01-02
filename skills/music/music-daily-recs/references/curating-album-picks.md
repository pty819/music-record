# 从日报报告里挑 N 张专辑

> ⚠️ **2026-12-04 部分过时（v2 重写）** <!-- v2-2026-12-04 -->
> v2 起 `### ` 标题是可信的「专辑 — 艺人」；报告多了「资讯与专题」「合集提及」「此前已推荐过」三个栏目，分数、风格、来源是报告正文里的固定格式行（`**评分**` / `**风格**` / `**来源**`）；2026-12-07 起没有 json 旁车，查「之前推过没有」用 `python3 bin/rec_ledger.py --artist … --album …`（读本地台账库）。
> 现行做法见 `SKILL.md` 与 `references/2026-12-04-article-to-release-rewrite.md`。

用于「帮我推荐 N 个专辑」这类请求：原料是当天已生成的报告，**不重新抓站、不重新评分**。

## 报告结构

`recommend/YYYY/MM/YYYY-MM-DD.md` 的结构（`## ` 分档 → `### ` 条目 → 字段行 → `> ` 引言）：

```
## 🌟 杰出 (9-10)

### La Raive — Brama
**风格**: avant-garde folk / drone / experimental / hurdy-gurdy / minimalism
**评分**: 9/10  ⭐⭐⭐⭐½
**来源**: [Songlines](https://www.songlines.co.uk/review/la-raive)
**标签**: world music
> 这张专辑在前90秒内就亮明立场：……（整段中文简评，可直接改写后交付）
```

档位标题：`## 🌟 杰出 (9-10)`、`## ⭐ 优秀 (7-8)`、`## ✅ 不错 (5-6)` 等，emoji 与文字都可能变，**按「杰出 / 优秀 / 不错 / 一般」关键词定位，不要写死 emoji**。

## 切出整个档位

读文件工具按行数分页、几百行就会被截断；杰出档常见 30+ 条 × 每条 10 行 ≈ 300+ 行。用脚本切：

```python
import re
txt = open(path, encoding="utf-8").read()
i = txt.index("## 🌟"); j = txt.index("## ⭐ 优秀")
sec = txt[i:j]
blocks = re.split(r'^### ', sec, flags=re.M)[1:]
for b in blocks:
    title = b.split("\n")[0].strip()
    style = re.search(r'\*\*风格\*\*: (.+)', b).group(1).strip()
    score = re.search(r'\*\*评分\*\*: (.+)', b).group(1).strip()
    link  = re.search(r'\*\*来源\*\*: \[(.+?)\]\((.+?)\)', b)
    quote = re.search(r'^> (.+)$', b, re.M).group(1)
```

`### ` 标题有三种形态：标准「艺人 — 专辑」、新闻稿长标题（`Artist confront X on debut album "Y"`）、纯曲名/厂牌精选名。**交付前逐条确认标题里哪个是艺人、哪个是专辑**，引言里通常能回捞艺人名。

## 挑选取样

1. 先在最高档（杰出 9-10）里挑。**最高档条数 < N 时才逐档往下补**（8/10），按「最高档优先 + 逐档补满 N」；跨档之间同样按风格错开，不要在第二档里堆同路子作者。
2. 档内按 `**风格**` 首个标签去重，保证 N 条之间风格不重叠；覆盖不足宁可换条目。
3. 统计各档条数与评分分布用脚本一次性拿直方图，写进答复里的「今天有 4 张杰出」这类数字。
4. 备选组换维度：同一档里挑风格差异最大的 2-3 张，标注「换口味」而不是重复推荐。

## 整文件解析（不依赖档位 emoji）

档位标题的 emoji 与文案会变，`txt.index("## 🌟")` 在文件结构微调后就会失效。整文件按条目切更稳，顺手拿到评分直方图：

```python
import re
from collections import Counter

txt = open(path, encoding="utf-8").read()
items = []
for b in txt.split("\n### ")[1:]:
    lines = b.split("\n")
    rest = "\n".join(lines[1:])
    def grab(pat, default=""):
        m = re.search(pat, rest, re.M)
        return m.group(1).strip() if m else default
    items.append(dict(
        title=lines[0].strip(),
        style=grab(r"\*\*风格\*\*: (.*)"),
        score=int(grab(r"\*\*评分\*\*: (\d+)/10", "0")),
        site=grab(r"\*\*来源\*\*: \[(.*?)\]"),
        url=grab(r"\*\*来源\*\*: \[.*?\]\((.*?)\)"),
        body=grab(r"^> (.*)$"),
    ))
print(Counter(i["score"] for i in items))
```

## 「这张之前推过没有」查台账库，不要翻历史日报

v1 的 `data/music_archive.db`（按整行标题认专辑）已随 v2 退役并删除，**别再去连它**。现行台账是 `data/music_ledger.db`，只能通过 CLI 问：

```bash
cd /home/liyifan/music-record
python3 bin/rec_ledger.py --artist "My Dying Bride" --album "As the Flower Withers"
# prior: 首次 2026-12-15 最近 2026-12-15 最高 8 最近角色 primary 来源 ProgArchives
```

`prior:` 里的「首次 / 最近」早于今天 = 这张之前推过，按重复处理（见下面「按风格筛选」第 3 步）。逐字内容仍以当天报告 markdown 为准，台账只回答身份和历史。

## 当天条目数骤减 = 跨天去重在起作用，不是站点掉链子

报告现在只收「历史账本里没有的 URL」，跨天去重会挡掉此前已推过的条目。抓 351 条、账本挡下 244 条、送评 107 条、保留 89 条是正常形态。

判据看 cron 输出的 `## Response` 段四段数（抓取总数 / 账本挡下 / 实际送评 / 评分保留）：**挡下数大而保留数小 = 去重生效**；只有「抓取总数本身骤降」才需要查站。答复里主动说清这一点，否则用户看到条数比昨天少一半会以为管道坏了。

cron 输出路径：`/root/.hermes/cron/output/a889d709f680/<YYYY-MM-DD>_<HH-MM-SS>.md` 的 `## Response` 段（永久保留，不受原始数据 3 天清理影响）。

## 链接可达性实测（交付前必做）

报告里的链接是**抓取当日**记下的 URL，站方事后挂上 WAF/Cloudflare 挑战就会让昨天的 200 变成今天的 403。挑选完必须逐条实测，**不可达的条目直接换成同档其它站的条目**，不要交付点不开的链接。

```bash
# 逐条测；Chrome UA 避免被裸 curl 拒
for u in "$URL1" "$URL2"; do
  code=$(curl -sS -L -o /dev/null -w '%{http_code}' --max-time 40 \
    -A 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36' "$u")
  echo "$code $u"
done
```

- 挑战页的识别：状态码 403/503，或 200 但响应体是 `Just a moment...` / `Performing security verification` / `Checking your browser`。
- **不要靠加请求头硬闯。** 实测 progarchives.com 的 Review 页（`http://www.progarchives.com/Review.asp?id=…`）对普通 UA、全套浏览器头、换 https、换浏览器渲染一律停在 Cloudflare 挑战页——它是常驻反爬源，**选品时优先选其它站的同档条目**，别在这里耗时间。
- **整个风格的条目都出自这类站时，别把选品全砍掉**：改交付该发行的官方厂牌页 / Bandcamp 页（先搜「艺人 + 专辑 + bandcamp / 厂牌名」，再逐条实测 200），并在答复里说明「原乐评链接被 Cloudflare 拦，这里给的是官方页」。交付死链和因为一个站不可达就少给几张，都比换个可达入口差。
- **检查文章日期**：存档货源（如 fluid_radio 的 archive pick）会把几年前的旧评混进当天报告，URL 里的年份明显早于当天就剔除，并在答复里说明剔了哪条、为什么。
- **ProgArchives 的 Review 多为旧专辑重评**（实测出现过 Opeth《Sorceress》、Pink Floyd《Atom Heart Mother》、Dream Theater《Images and Words》、Ulver《Kveldssanger》、Kansas、Masayoshi Takanaka 等几十年前的作品），且现在已是 Cloudflare 硬拦（curl 与浏览器都返回 “Sorry, you have been blocked”，不是挑战页）。所以它整站基本无法交付，也不该把旧专辑重评当新发行推荐；只有偶尔一条真正的新作（如 Steven Wilson 2026）值得拿厂牌官网页替换后交付。
- **年尾 / 年初榜单季**：报告条目会骤减（25–39 条常见），且大部分条目来自年度榜单 / 冬季预告一篇里拆出的多条同链接（Post-Punk.com best-of、Noise Not Music list-favorite、ACL preview、ARBAN 杂志），属正常，不是抓取故障。
- 一次实测 92 条通常有 10-12 条非 200（403/超时/404），属常态；备选池里挑同档替代即可，不必因此降低评分口径。
- 替换后要把「被换掉的那几条」记下来在内部留档，避免下次又挑中同一条死链。

## 按风格筛选（「给我推荐点电子 / 金属 / 爵士」）

同一份当天报告，按 `**风格**` 里的关键词过滤后再按分数排。关键词表按请求现列（电子：electronic / electro / synth / techno / EBM / industrial / ambient / glitch / IDM / drum and bass / darkwave / hyperpop / MIDI…；金属：metal / doom / thrash / death metal / gothic / hard rock / technical / dungeon synth…），命中即可，别只认整词。

四步不能省：

1. **过滤后先报命中数**（「82 条里电子相关 53 条」），让用户知道池子有多大；某风格命中很少时直说「今天这个风格只有 N 条」，不要为了凑数把非该风格的条目硬塞进来。
2. **风格标签会错，交付前对着原文核一遍。** 标签来自抽取环节，可能被封面 / 标题带偏——真实例子：一张被标成 experimental death metal 的专辑，原文明确写它是 progressive rock / neo-prog、「一点也不重」，只因封面像死亡金属。风格筛选请求里这种误标会直接误导用户，所以命中条目要读 `> ` 引言，必要时抓原文确认；发现误标就剔除，并在答复里点名纠正。
3. **逐条过台账**（`rec_ledger.py --artist … --album …`）。当天报告里仍可能出现前几天推过的发行（换了个来源站就绕过了跨日抑制），重复的一律不交付。
4. **同源聚类要说明。** 一篇年度榜单 / 艺人专题会被拆成多条共用一个 URL 的条目，交付时按风格差异取舍，并在答复里写清「这几条出自同一篇文章」，别让用户以为是 N 篇独立乐评。

## 交付格式要点

- 每条：`**N. 艺人 — 专辑** ｜风格标签` + 2-4 句中文简评 + 裸链接。
- 简评从报告的 `> ` 引言改写：保留乐器编制、主题、编曲手法这类信息量最高的细节，删掉「这张专辑值得一听」这类空话。
- 开头一句交代挑选口径（评分同档 + 风格不重叠），避免用户追问公平性。
- 全量清单用 GitHub 链接兜底，不要把 30+ 条全贴进微信。
