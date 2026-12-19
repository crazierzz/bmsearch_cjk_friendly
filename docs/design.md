# `bmsearch` — bitmagnet 混合搜索 CLI 设计文档

> **每次只跑一个模式，由参数显式指定**（不同时查询、不合并结果）：
>
> | 模式 | 数据源 | 排序 | 状态 |
> |---|---|---|---|
> | `--mode fts` | `torrent_contents.tsv`（bitmagnet 官方 FTS） | SQL 侧 `ts_rank_cd` 降序，**不重排、不过滤** | 已定稿 |
> | `--mode name` | `torrents.name` + `gin (lower(name) gin_bigm_ops)` | 召回后内存校验 + 重排 |
>
> 输出**每条结果都带完整详情与磁力链接**（§5.4）。
>
> **硬约束（模式 name）**：不新增、不修改任何表、列、索引。

> **样本名说明**：本文中的查询词与种子文件名都是中性占位词（`示例`、`example`、
> `demo`、`documentary` 等）。文中所有页数、耗时、行数都是当年在参考库上实测的原值，
> 只用于说明量级与相对关系；复现时换成任意同形态的词即可。

---

## 0. 事实基础

**环境基线**（连库实测，2026-11）：

| 项 | 值 |
|---|---|
| 服务器 | PostgreSQL **16.16**（`x86_64-pc-linux-musl`，Alpine 容器） |
| 表规模 | `torrents` 18.6M 行（堆 2.9 GB + 索引 4.6 GB）；`torrent_contents` 18.2M 行（堆 14 GB + 索引 12 GB）；`torrent_files` 193M 行（堆 28 GB + 索引 35 GB）；`torrents_torrent_sources` 18.6M 行；`content` 186K 行 |
| 内存配置 | `shared_buffers = 128 MB`、`effective_cache_size = 4 GB`、`work_mem = 4 MB` |
| 存储 | 单块 HDD（随机页 15–26 ms；ZFS ARC 命中 0.07 ms） |
| 已有索引 | `torrents_name_lower_bigm`（`gin_bigm_ops`，`gin_pending_list_limit=512`）、`torrents_pkey`、`torrents_name_idx`（btree，`idx_scan=1`，可删，见 README 的 Maintenance 节） |

| 事实 | 来源 | 约束 |
|---|---|---|
| 官方 FTS 的 SQL 为 `SELECT *, ts_rank_cd(tsv,$1) AS _order_0 ... ORDER BY _order_0 DESC LIMIT 21` | `log_min_duration_statement` 实测 | 默认按相关度排序；列由 `SELECT *` 固定 |
| 官方搜索每次触发 11 条并行 `budgeted_count`（facets/totalCount） | 同日志 | **不走 GraphQL**，直连数据库只跑召回 SQL |
| `tsv` 不含汉字，只有逐字拼音（首字母大写）与拉丁词 | `tsvector_to_array(tsv)` 实测 | 中文不进模式 A |
| 中文经拼音走 FTS 同样不可用：`'San' & 'Ti'` / `'San' <-> 'Ti'` 均 **>3 min** | 实测 | 中文只走模式 B，永久 |
| 从 AND 中删除一个词只会**扩大**候选（增加回表），不能降本 | `example` 6576 页 vs `example 1999` 2634 页 | 模式 A **保留全部词** |
| 模式 B 中每加一个召回词：索引 +几十 ms、候选降一个量级 | `示例 第四季` 0.64 ms/20 候选 → `+国语` 22.5 ms/3 候选 | 模式 B **全部正 term 进召回**（§4.2） |
| `tsv` 中的拉丁词已小写（`the` `example` `1080p` `s01e08`） | 同上 | 模式 A 天然大小写不敏感 |
| `ts_rank_cd` 需要每行的 `tsv` 原文，GIN 无法 index-only | `Bitmap Heap Scan` 计划 | **排序 = 必须读完整个候选集** |
| 冷堆页读取 15–26 ms、OS 缓存命中 0.1 ms（**`shared read` 不区分二者**） | 同一查询两次执行：59 618 ms → 295 ms，`read` 分别为 2265 / 2655 | 成本 = 候选页数 ×（冷/热单价）；评估必须报告冷、热两个数 |
| 排序成本与 `LIMIT` 无关：`LIMIT 21 / 300 / 1000` 的 `Buffers` 相同 | 实测 | 截断是自由的，候选量不是 |
| `pg_bigm` 仅支持 `LIKE`；1 字符模式提取 0 个 bigram 时源码置 `GIN_SEARCH_MODE_ALL`（全索引扫描） | `bigm_gin.c` `gin_extract_query_bigm()` | 词长 < 2 一律拒绝 |
| 短语 `<->` 的 recheck 淘汰 99%（365 候选 → 1 行），回表 15.5 s | `San <-> Ti` 实测 | 模式 A 不用 `<->` |
| `gin_pending_list_limit` 作为 reloption 只接受整数，单位 kB | 实测报错 | 配置写 `512` |

---

**如何从官方 bitmagnet 开始把这套装起来**（编译 `pg_bigm`、挂载、建索引、验证）见
README 的 First-time database setup 一节；本文档只描述 bmsearch 用到的结构与查询。

## 1. 总体结构

```mermaid
flowchart TD
    A["CLI：--mode + 查询串"] --> B["parse.py<br/>AND 词 + -排除<br/>引号按标点丢弃"]
    B --> C{"--mode"}
    C -- "fts<br/>（仅拉丁）" --> D["recall_fts.py<br/>tsv @@ tsquery<br/>ORDER BY ts_rank_cd DESC LIMIT … OFFSET …"]
    D --> D2["JOIN torrents<br/>（仅对当前页的行）"]
    C -- "name<br/>（任意语种）" --> E["recall_name.py<br/>lower(name) LIKE likequery(word) AND …"]
    E --> E2["verify.py<br/>内存连续性校验"]
    D2 --> F["format.py<br/>详情块 + 磁力链接"]
    E2 --> F
```

**一次调用只走一条流水线**：没有跨模式合并、没有跨模式排序、没有"结果不足时用另一模式补齐"。
模式由 `--mode` 强制指定；缺省不猜（缺省 → 退出码 2）。

### 1.1 设计原则（后续所有决策的依据）

| 原则 | 含义 | 明确禁止 |
|---|---|---|
| **不把用户当傻子** | 用户理解"词越多越准、结果越少"、"没有结果就该自己删词"。工具只做用户说的事 | 0 结果自动丢词重试、自动补同义词、自动加时间窗/类型过滤来"帮忙" |
| **不做隐式语义变更** | 查询串解析成什么就是什么：全部 term 为 AND，`-` 才是排除，其余标点（含引号）按 §2.2 丢弃 | 把 `AND` 自动改 `OR`；把引号当短语又不兑现；静默丢弃超量关键词 |
| **一切可观察** | 页首固定输出解析后的 `terms`；降级与异常一律走 `stderr`；`--explain` 打印真正发给库的语句与它的执行计划 | 静默截断、静默换词、把超时/失败当"无结果" |
| **失败要快且可行动** | 超时即报错，`hint` 指出"加关键词"；错误里带具体毫秒数 | 让用户等到超时却拿不到任何可行动信息 |
| **召回可以宽，语义必须紧** | 召回用词级 AND（允许宽松），语义由 §4.3 的校验兑现 | 把召回结果直接当最终语义 |
| **不编造观测** | 只展示真实可得的量：进度条显示「已等 / 上限 / 剩余」（§5.7），因为 PG 对 `SELECT` 没有进度视图 | 显示「完成 47%」这类无从得知的百分比 |
> 这几条的判据是：**任何"替用户做决定"的行为，都必须有显式的用户请求**（参数），否则不做。

## 2. 通用层：解析与词

### 2.1 语法

```
query := term+
term  := ["-"] bare
bare  := 非空白连续片段
```

- 空白切词，所有 term 之间为 **AND**；`-` 前缀表示 **排除**（§2.4）；
- **引号不是语法**：它和 `.` `/` `()` 一样，在 §2.2 归一化时被当分隔符丢掉。
  没有 phrase 概念，也就没有跨词连续性校验；
- 解析后 term 数为 0（空串、只有空白或符号）→ 退出码 2，不访问数据库；
- **至少要有 1 个正词**：纯 `-词` 查询没有索引可走（见 §2.4）。

| 输入 | term |
|---|---|
| `Example 1999` | `example`, `1999` |
| `The.Example` | `the`, `example`（点号是分隔符） |
| `"The Example"` | `the`, `example` —— **引号被丢弃，等价于不加引号** |
| `示例第四季` | `示例`, `第四季`（CJK 分词） |
| `"示例 第四季"` | `示例`, `第四季` |
| `example -cam` | `example`, `-cam`（排除） |
| `示例 -预告` | `示例`, `-预告` |
| `-sample -cam` | **退出码 2**：没有正词 |
| `+example` | **退出码 2**：不支持 `+`（§2.4） |

### 2.2 归一化 `normalize(s)`（仅内存，仅模式 B 使用）

1. Unicode **NFKC**；2. 转小写；3. 连续的非 `[0-9a-zA-Z　一-鿿]` 替换为单个空格；4. 折叠空格、去首尾。

| 输入 | `normalize()` |
|---|---|
| `The.Example.1999.1080p.BluRay` | `the example 1999 1080p bluray` |
| `S01E03` / `S01.E03` | `s01e03` / `s01 e03`（**不等价**） |
| `C++` | `c`（符号丢失 → 触发最小长度规则） |

### 2.3 最小长度规则（硬性）

每个 term 归一化后必须 `nchar >= 2`，否则**退出码 2**，两个模式统一生效，但**依据不同、提示也不同**：

| 模式 | 依据（实测） | hint |
|---|---|---|
| `name` | 1 字符提不出 bigram，`pg_bigm` 退化成全索引扫描（1.5–2.5 GB） | `the 2-gram index needs at least 2 characters; please complete the term` |
| `fts` | 1 字符仍能建成 tsquery，但 posting list 大到不可用：`tsv @@ to_tsquery('simple','7')` **120 s 未完成** | `mode fts needs at least 2 characters per term: a 1-character token matches millions of rows in tsv (measured: never finished in 120 s)` |

典型触发：`EXAMPLE TITLE 7`（`7` 单字符）。不做"自动丢掉短词"（§1.1）：那会静默改变语义，
用户要么自己删掉它（`EXAMPLE TITLE`），要么换更具体的词。

---

### 2.4 取反（`-` 前缀）

**语法**：`-` 紧贴在 term 前面（`-cam`、`-2160p`）。`-` 后有空白时不算取反
（`foo - bar` 里的 `-` 是普通 token，会被判定为"无可搜索字符"→ 退出码 2）。排除项就是一个
普通词：没有引号、没有短语、同样受 §2.2/§2.3 约束。

| 规则 | 说明 |
|---|---|
| 只支持 `-`，**不支持 `+`** | `+example` → 退出码 2（`+` 没有定义，不做"加权"这种隐式语义） |
| 取反项同样受 §2.3 最小长度约束 | `-5` → 退出码 2（2-gram 索引需要 ≥2 字符） |
| **必须至少有一个正词** | 纯排除没有索引可走：`NOT LIKE` 用不上 2-gram 索引，`tsv @@ !'x'` 命中几乎全表 → 等于全表扫描。直接退出码 2，而不是让用户等 45 s 后超时 |
| 以 `-` 开头的名字**无法直接检索** | `-RARBG` 一定是排除 `RARBG`。这是去掉引号语法后的已知代价：改搜它旁边的词（发行组、年份），再用 `show` 确认 |
| 两个模式语义一致 | 模式 A：`-"word"` 交给 `websearch_to_tsquery`（§3.1）；模式 B：召回不用它，内存里排除（§4.3） |
| 负数举例 | `example -1999` 表示"排除 1999"，不是"负一九九九" |

**实测**（`-mode name 示例 -4K`）：召回 248 行 → `verified=231`、`excluded=17`、`dropped=0`，
两次查询的 `candidates` 都是 248（取反不改变召回集合，只改变最终可见集合）；
`-mode fts 'example 1999' -cam` 生成的 tsquery 为 `"example" "1999" -"cam"`，候选仍为 2634。

**两个模式的排除粒度不同（已知，不作为 bug）**：模式 A 把 `-cam` 交给 tsquery 的 `!'cam'`，按
**tsv 词元**排除（`WebCAM` 是单个词元，不会被排除）；模式 B 在内存里按 `normalize(name)` 的
**子串**排除（`WebCAM` 会被排除）。前者零额外成本，后者更贴近"名字里有 cam 就别给我"的直觉。

**为什么取反不能在召回层做（模式 B）**：`lower(name) NOT LIKE likequery('x')` 无法使用
`gin (lower(name) gin_bigm_ops)`（GIN 只能回答"包含哪些 bigram"）。因此取反项只参与
**内存过滤**（§4.3），这也意味着 `candidates` 仍由正词决定，被排除的行单独计数
为 `excluded`（不与 `dropped` 混在一起）。

---

## 3. 模式 A：全文搜索

### 3.1 输入前提

| 维度 | 条件 | 依据 |
|---|---|---|
| 语种 | term 必须**不含 CJK** | `tsv` 无汉字，中文 `@@` 恒 0 命中 |
| 长度 | ≥ 2 字符（建议 ≥ 3） | 1 字符 token 的 posting list 过大 |
| 停用词 | **保留全部词，一个都不删**；仅当所有词都在停用词表内（如只输入 `the`）→ 退出码 2，提示「请给更有区分度的词」 | 删词会扩大候选：`example`(6576 页) vs `example 1999`(2634 页) |
| 标点（含引号） | 按 §2.2 归一化后作为普通分隔符丢弃，不做短语/连续性处理 | 本模式不实现连续语义，`tsv` 里也没有标点，任何「字面量」承诺都无法在索引层兑现（§3.5） |
| 运算符 | 每个词单独加双引号传给 `websearch_to_tsquery`（`"example" "1999" -"cam"`）；`+` 前缀 → 退出码 2；`-` 是唯一支持的运算符（§2.4） | 否则 `websearch_to_tsquery` 会把 `or` / `"a b"` 解释成 OR / `<->`，与 §2.1「全部 AND」冲突；`-` 我们显式拼成 `-"word"` |

### 3.2 SQL：两种形态（详情按需取）

**排序必须留在 SQL 里**（`ORDER BY rank DESC, info_hash`）—— 那是"全库相关性"的定义，
去掉它只会得到"先扫到的 2,001 行里的最好结果"（那次实验的记录见 §3.3.6）。

**但展示列不该跟着排序走**：`languages`（jsonb）、`video_*`、`seeders`、`name`/`size` 如果出现在
SELECT 里，它们必须随排序一起流动，于是**每个候选都要回堆取一次宽列**。

于是分成两种形态，按"要多少行的详情"选择：

| 场景 | SQL | 为什么 |
|---|---|---|
| 文本 / 交互式（只要一页） | **窄形态**：只取 `info_hash + rank`，详情由 `enrich.py` 补 10 行 | 页数 7,038 vs 17,031（2.4×，§3.3.6） |
| `--json`（整池 2,000 行） | **宽形态**：一次取全（含 `JOIN torrents`） | 2,000 次随机回表要 ~70 s 冷；宽语句 17k 页 ≈ 40 s |

```sql
-- 窄形态（默认）：排序 + LIMIT，只投影两列
WITH q AS (SELECT websearch_to_tsquery('simple', $3) AS tsq),
top AS (
    SELECT tc.info_hash, ts_rank_cd(tc.tsv, q.tsq) AS rank
    FROM torrent_contents tc CROSS JOIN q
    WHERE tc.tsv @@ q.tsq
    ORDER BY rank DESC, tc.info_hash      -- info_hash 保证全序，翻页不重复/不跳行
    LIMIT $1
    OFFSET $2
)
SELECT info_hash, rank FROM top ORDER BY rank DESC, info_hash;

-- 宽形态（--json）：把所有展示列放进 CTE，LIMIT 之后再 JOIN torrents
--   …… 见 mode_fts.WIDE_SQL
```

`--type` / `--min-seeders` **不存在**（§5.2）：候选量由词频决定，这两个条件只在少数查询上有效，
且会静默改变用户给定的语义（§1.1）。收窄只能靠用户换更具体的词。

四条强制规则（每条都对应一次实测踩坑）：

| 规则 | 反例（禁止） | 原因 |
|---|---|---|
| 排序只作用于 `torrent_contents`，`torrents` 的 JOIN 放在 `LIMIT` 之后 | `torrent_contents JOIN torrents ... ORDER BY rank LIMIT 20` | 每个候选多取一次 `torrents` 堆页，成本翻倍 |
| 窄形态里**不要**出现展示列 | 把 `languages`/`video_*` 塞进窄 CTE | 宽列跟着排序流动 → 每个候选回堆一次：17,031 → 7,038 页的差距就是这么来的 |
| 禁止用窗口函数做 top-N | `row_number() OVER (ORDER BY rank DESC)` | 窗口需在全部候选上算完，`LIMIT` 失效 |
| 排序键加 `info_hash` 作为第二键 | 仅 `ORDER BY rank DESC` | 并列 rank 的先后不确定，翻页会重复/漏行 |

### 3.3 性能模型

#### 3.3.1 三级缓存，两种单价

`Buffers: shared read` **不等于磁盘读**。它只表示"该页不在 `shared_buffers` 中，需要向 OS 层取"；
OS 层可能是 ZFS ARC（RAM）也可能是磁盘。判定必须用 `耗时 / read`：

| 层级 | 触发形态 | 单价 |
|---|---|---|
| `shared_buffers`（PG 自身缓冲池） | `shared hit` | **0.03 ms / 次访问** |
| OS / ZFS ARC（RAM） | `shared read` 但命中 | **0.07 ms / 页** |
| 真磁盘 | `shared read` 且未命中 | **10–14 ms / 页**（bitmagnet 并发写入时可到 26 ms） |

判据：

```
ms/read < 1  →  全在内存（`shared_buffers` 或 ARC）
ms/read > 5  →  真正在读盘
其间 1–5     →  混合，标注 `mixed`
```

#### 3.3.2 索引侧的两项成本

```
索引扫描 ≈ pending list 扫描（固定，约 250 页）+ Σ 各 key 的 posting list 解码（CPU，∝ 词频）
```

- 单词查询：固定项主导，实测 30–130 ms；
- 多常见词叠加：解码项可到秒级（实测 `head first java` 用 414 个 buffer 却花 2 190 ms，纯 CPU）；
- pending list 可用函数清理（非 DDL）：

```sql
SELECT * FROM pg_gin_pending_stats('torrent_contents_content_type_tsv_idx');
SELECT gin_clean_pending_list('torrent_contents_content_type_tsv_idx');
```

#### 3.3.3 实测样本（同一 SQL 形状）

| 查询 | 候选 行/页 | 索引扫描 | 堆耗时 | read | ms/read | 判定 |
|---|---|---|---|---|---|---|
| `example 1999`（ARC） | 2634 / 2632 | 30.9 ms | 357 ms | 4802 | 0.074 | 内存 |
| `example 1999`（shared_buffers） | 2634 / 2632 | 15.3 ms | 203 ms | 0 | — | 内存 |
| `arcaea`（稀有词） | 26 / 26 | 93.9 ms | 780 ms | 57 | 13.7 | 磁盘 |
| `documentary` | 5094 / 5085 | 123.7 ms | 75 703 ms | 6674 | 11.3 | 磁盘 |
| `debian` | 2580 / 2575 | 125.7 ms | 30 130 ms | 2964 | 10.2 | 磁盘 |
| `head first java` | 98 / 98 | **2 190 ms** | 3 411 ms | 343 | 9.9 | 磁盘 |
| `the`（病态单词，测试时用 30 s 超时，当时默认值是 30 s） | — | — | — | — | — | 被切断；`a`（单字符）已在 §2.3 拒绝 |

由此得到三条结论：

1. **稀有词不等于快**：`arcaea` 只有 26 页，仍花 780 ms（13.7 ms/页）；页少只影响回表项，不影响冷页单价。
2. **常见词的代价在回表**：`documentary` 索引仅 124 ms，回表 75.7 s。
3. **多常见词的代价在索引**：`head first java` 索引 2.19 s，回表仅 3.4 s。

#### 3.3.4 最差情况与超时

实测（同一 SQL 形状；这些数字是**带 `ORDER BY created_at` 的旧形态**，见 §3.3.5 的变更）：

| 查询 | 实测 | `read` 页 | ms/read | 候选 | **冷缓存等价**（×26 ms） |
|---|---|---|---|---|---|
| `arcaea`（稀有词） | 1.54 s | 375 | 4.1 | 26 | ~10 s |
| `example 1999` | 36.4 s | 4580 | 7.9 | 2634 | **119 s** |
| `documentary`（常见词） | 4.46 s | 6730 | 0.66 | 5091 | **175 s** |

关键：**同一条查询的实测值没有参考意义，冷缓存等价才是上界**。`documentary` 实测 4.46 s 是因为 ARC 全命中，
真冷时 175 s。因此不能按"我测到 36 秒"来定阈值。

连库实测（服务器 `shared_buffers = 128 MB`、bitmagnet 正在写入）：

| 查询 | 第 1 页（OFFSET 0） | 第 2 页（OFFSET 20） | 第 3 页（OFFSET 200） |
|---|---|---|---|
| `example 1999`（2632 候选页） | **130 s** | **264 ms** | **176 ms** |
| `documentary`（5091 候选页） | **132 s** | **300 ms** | — |

第 2 页实测 `Buffers: shared hit=6757 read=1` —— 候选页全部落在 `shared_buffers`（21–41 MB，容量 128 MB）。

**决定**：

- `--timeout-fts = 240 s`。冷页第 1 页已实测 130 s，争用下会到 200 s 级；
  若把上限压到 180 s，用户等满 3 分钟却拿不到结果，是最差结局。
- 超时即失败（退出码 3），提示换更具体的词；不做自动收窄（§1.1）。
- 等待期间显示**时间型进度条**，条的上限就是 240 s（§5.7）；结束/超时/中断都会先清除条形再输出。

#### 3.3.5 没有分页参数：一次取回 pool，之后全在内存

早期有 `--page` / `OFFSET` 翻页，实测第 2 页几乎免费（缓存命中）。**现已整块删除**：

- `--page` 取消，召回只有一种形态：`LIMIT pool + 1`、**无 OFFSET、无 ORDER BY**（模式 B）；
- 交互式翻页在内存里切片（不变的体验），`--json` 直接返回整个 pool；
- 多取的那 1 行只用来判断"是否超过 pool"；但**只有模式 B 会报** `page_exhausted` —— 模式 A 按相关性
  排序，`pool` 之外的是最不相关的那批，截断没有信息价值，所以静默（§4.5.3）。

这样做的收益（实测，§3.3.6）：`demo` 从 118,373 页降到 8,701 页（13.6×），因为不再需要
"按 `created_at` 排序"—— 而没有 `created_at` 索引时，排序会强迫位图扫描读完**全部**匹配行，
哪怕最后要被 `pool` 截断。交集 ≤ pool 时无序与有序返回的**集合完全相同**（实测 `示例`：248 = 248，
集合相同、仅顺序不同），而顺序不影响输出（重排是全序），所以无损。

#### 3.3.6 冷时间 = 触碰页数 × 页单价（各查询形状实测）

用 `EXPLAIN (ANALYZE, BUFFERS)`（关闭并行以免计数器重复）统计每个形状
**真正读了多少页 / 多少行**，再乘以页单价估算冷时间。

先把页单价标定出来（同一台库，历史冷查询实测 / 本次统计的页数）：

| 查询 | 冷耗时（实测） | pages | ⇒ ms/page |
|---|---|---|---|
| `name` `示例` | 4.9 s | 301 | 16.3 |
| `name` `example` | 29.4 s | 13,000 | 2.3 |
| `fts` `example 1999` | 130 s | 16,766 | 7.8 |

页单价不是一个常数：**随机读**（几百页的小结果）≈16 ms/页；**流式读**（上万页连续扫描）≈2.3 ms/页；
fts 介于中间（索引页与堆页交错）≈7.8 ms/页。所以估算给区间，而不是一个数。

各形状实测（结果行 / 堆扫描行 / 触碰页数）：

| mode | 查询 | 输出行 | 堆扫描行 | pages | 其中索引 | 冷@2.3ms | 冷@16ms |
|---|---|---|---|---|---|---|---|
| name | `示例 第四季` | 20 | 20 | 106 | — | 0.2 s | 1.7 s |
| name | `示例` | 248 | 248 | 301 | — | 0.7 s | 4.8 s |
| fts | `demo and video s01` | 167 | 167 | 3,051 | — | 7 s | 49 s |
| name | `example 1999` | 430 | 430 | 8,658 | — | 20 s | 139 s |
| name | `demo video s01` | 568 | 568 | 11,996 | — | 28 s | 192 s |
| name | `example` | 2001 | 4,188 | 13,000 | — | 30 s | 208 s |
| **name** | **`demo and video s01`** | **552** | **552** | **16,043** | **7,529** | **37 s** | **257 s** |
| fts | `example 1999` | 2001 | 2,634 | 16,766 | — | 39 s | 268 s |
| name | `s01` | 2001 | 693,012 | 337,977 | — | 13 min | 90 min |
| name | `and` | 2001 | 1,321,904 | 368,523 | — | 14 min | 98 min |

结论：

1. **`LIMIT pool+1` 限制的是输出，不是工作量**。`demo and video s01` 只出 552 行，却碰了 16,043 页 ——
   其中 **7,529 页是 GIN 索引页**，用来把 `and`（160 万条 posting）和 `s01`（88 万条）的位图建出来；
2. 堆扫描也会放大：`Bitmap Heap Scan` 只留下 552 行，却访问了 8,514 个堆页（`Recheck Cond` 在过滤），
   因为交集行散布在全表；
3. 因此**冷时间与词的常见程度成正比，与结果行数无关**。`and` 一条就能单独吃掉 14 分钟（冷）。

**词组（把几个词锁成一个 term）能省成本吗？实测：不能。**同一个查询的四种写法：

| 写法 | 输出行 | 索引条目 | 堆行 | 页数 |
|---|---|---|---|---|
| `%demo% AND %and% AND %video% AND %s01%`（现在的形态） | 552 | 985 | 552 | 16,059 |
| 字面 `%demo and video%` + `%s01%` | 168 | 985 | 168 | 20,410 |
| `%demo%and%video%s01%`（任意分隔符、有顺序） | 551 | 985 | 551 | 16,073 |
| `%demo%video%` | 2,001 | 6,032 | 5,574 | 14,082 |

成本由 **bigram 集合**决定，而词组的 bigram 集合与「逐词 AND」完全相同（`demo`+`and`+`video` 就是
`ri ic ck an nd mo or rt ty`），所以索引侧不省；堆侧反而常常更多（字面写法匹配到更多行）。
**词组是精度特性，不是性能特性**：它只改变"要不要按顺序/相邻"，不改变要读多少页。

索引层面能做什么、"物化排名列 + 索引"为什么救不了 `ts_rank_cd`，见 README 的 Maintenance 节。

**fts 只取 `info_hash + rank`、详情延后（同一 `LIMIT 2001`）**：

| 查询 | 宽列 + `JOIN torrents`（原） | 只取 id + rank | 页数变化 |
|---|---|---|---|
| `example 1999` | 17,031 页 | **7,038 页** | 2.4× |
| `documentary` | 18,873 页 | **8,880 页** | 2.1× |
| `demo and video s01` | 3,270 页 | **2,447 页** | 1.3× |

补详情本身也不免费，且**冷热差距极大**：同一批 hash 在冷缓存下 291 行要 **18.4 s**（63 ms/行，随机堆读），
页一进缓存就只要 **22 ms**。所以 `--json`（要整池详情）仍用宽形态一次取回，2,000 次随机回表不如一次位图顺序扫。

**把召回上限从 2001 降到 10 有用吗？看情况。**实测（触碰页数）：

| 查询 | `LIMIT 10` | `LIMIT 2001` | 说明 |
|---|---|---|---|
| `demo`（39k 匹配） | **69 页** | 8,707 页 | 真匹配密集 → 差 126× |
| `示例`（248 匹配） | 74 页 | 311 页 | 同上，量级小 |
| `纪录片`（356 匹配） | 80 页 | 426 页 | 同上 |
| `example`（4,188 匹配） | 6,485 页 | 9,230 页 | 收益有限 |
| `remastered`（1,337 匹配） | **15,720 页** | 17,671 页 | **几乎无效** |

两类情况的区别：

- **真匹配密集**（短常见词、CJK）：`LIMIT` 越小越省，扫描能在少数页里凑够行；
- **bigram 假阳性主导**（长拉丁词）：pg_bigm 只保证"这些 bigram 都出现"，不保证相邻；
  `in/te/er/st/ll/ar` 这类 bigram 让候选位图比真匹配大一个数量级（`remastered`：1,337 行真匹配 vs 17k 页候选），
  `LIMIT 10` 也必须回堆 recheck 到凑够 10 个真匹配 —— `LIMIT` 帮不上。

`torrents` 上**没有 `created_at` 索引**（官方 schema 只有 `pkey(info_hash)`、`btree(name)`、`gin(lower(name))`），
所以任何 `ORDER BY created_at` 都必然是整份堆扫描（这也是删掉排序之后 `--pool` 才开始有意义的原因）。

**两种模式对同一拉丁查询的实测对比**（页数，越小越省）：

| 查询 | `--mode name` | `--mode fts` |
|---|---|---|
| `example 1999` | **8,722 页** | 16,902 页 |
| `demo and video s01` | 16,107 页 | **3,187 页** |
| `remastered` | **17,725 页** | 20,253 页 |
| `demo` | **8,763 页** | 58,178 页 |
| `示例` | **365 页** | 不适用（tsv 无汉字） |

（fts 列用的是 bmsearch 的**真实** SQL：CTE 里 `ts_rank_cd` + 排序 + 之后才 JOIN；
用"只取 info_hash"的简化 SQL 会把 fts 低估一半以上 —— 这一点本身也值得记。）

没有"哪个模式一定更快"：fts 的代价 ≈ 排序**全部**匹配行的堆页，name 的代价 ≈ bigram 位图 + recheck。

- **多词**拉丁（含常见词）：fts 明显更省（词元交集小：3.2k vs 16k）；
- **单词**拉丁：**name 更省**（`demo` 8.8k vs 58k，`remastered` 17.7k vs 20.3k），
  但两者都贵 —— 真正的解是**加词**，而不是换模式或调 `--pool`。

### 3.4 输出

按 `rank` 降序，原样输出（**不重排、不过滤**），渲染为 §5.3 的详情块，含 §5.4 的磁力链接。
`--explain` 打印语句与计划（§5.9），不改变结果、不重复执行。

本模式**没有** `dropped` 指标 —— 没有过滤环节。是否超过 `pool` 由 SQL 多取的 1 行判定
（不额外计数，避免一次全量 `count(*)`）。

候选数**不计算**：`count(*)` 的成本与真实查询同阶（§4.5.3 已删掉闸门探测），所以模式 A 的
`candidates` 恒为 `null`。想知道规模，看 `--explain` 计划里 `rows=` 的估算。

### 3.5 为什么不在 `LIMIT` 之后做池内校验

因为**没有东西需要校验**：`tsv @@ tsquery` 已经是精确命中。

早期设计过「引号 = 严格短语」，靠事后校验兑现。后来整块删掉了，原因有三：

1. `tsv` 里**没有标点**，`The.Example` 这类字面量在索引层无法表达，只能「按词召回 + 内存校验」，
   于是分页要改成「分批取够一页」，复杂度全花在一个很少用的功能上；
2. 引号语法**到不了程序**：`bmsearch "The Example"` 里引号已被 shell 吃掉，要传进去得写
   `'"The Example"'`（bash 专属，Windows `cmd` 不可移植）；
3. 想要更严格的结果有更简单的办法：加词（`example 1999`）、加排除（`-cam`）、
   或把名字里真实出现的片段直接拆成多个词。

现在的规则：**召回即结果**，SQL 之外不做任何过滤。模式 B 的 §4.3 校验是另一回事 ——
那是 `LIKE` 召回本身不精确所必需的补偿。

## 4. 模式 B：文件名匹配

### 4.1 输入前提

| 维度 | 条件 |
|---|---|
| 索引 | `torrents` 上存在 `gin (lower(name) gin_bigm_ops)`（假定已存在，不探测、不创建） |
| 语种 | 任意（拉丁 / 数字 / CJK） |
| 词长 | 归一化后 ≥ 2 字符 |

### 4.2 召回 SQL

**按词召回，不按短语召回**；每个词一个 `LIKE`，AND 连接。

```sql
SELECT info_hash, name, size, extension, created_at
FROM torrents
WHERE lower(name) LIKE likequery(%(w0)s)
  AND lower(name) LIKE likequery(%(w1)s)
ORDER BY created_at DESC, info_hash      -- 分页要求稳定全序，见 §4.4
LIMIT %(pool)s;
```

- 按词而非按短语：名字 `我的示例.第四季` 不含连续子串 `示例 第四季`，按短语召回会漏；按词召回能取到，"连续"由 §4.3 施加。
- 本模式**不剔除停用词**（召回本就精确，丢词只会引入噪音）。
- **所有正 term 全部进索引召回，不设数量上限。**

实测依据（`示例` + 标签词，同一会话，`LIMIT 1` 只计索引侧）：

| 召回词 | 索引耗时（热） | 候选 TID |
|---|---|---|
| `示例 第四季` | 0.64 ms | 20 |
| `+国语` | 22.5 ms | 3 |
| `+中字` | 27.2 ms | 0 |

带 `ORDER BY created_at DESC` 的真实查询：

| 召回词 | 索引耗时 | 候选 | 总耗时 |
|---|---|---|---|
| `示例 1080p web` | 54.4 ms | 12 | **54.6 ms** |
| `示例 1080p web 中文字幕 国语` | 50.6 ms | 3 | **50.8 ms** |

结论：**加一个词的索引成本是几十 ms，而候选数会掉一个量级**（39 → 12 → 3），回表节省远大于索引增量。
代价不成立的说法（"2 词 277 ms → 3 词 3 087 ms"）来自未预热会话的冷索引页读取，不是词数的函数。

- **取反项（`-词`）不进召回 SQL**（§2.4）：`NOT LIKE` 用不上 2-gram 索引；它们只在 §4.3 的内存校验里生效；
- **候选为 0 时直接返回空结果（退出码 1），不自动放宽查询**：用户自行删词。任何"自动丢词重试"都会改变用户给定的语义（见 §1.1）。
- 多词 AND → `BitmapAnd`；词数 = 索引查找次数。
- 单词且仅提取到 1 个 bigram 时（如 2 字中文），索引判定**精确、无 recheck**。

### 4.3 连续性校验（内存）

> **正 term 命中 ⟺ `normalize(term)` 是 `normalize(name)` 的连续子串。**
> **负 term（`-词`）命中 ⟺ 它出现在 `normalize(name)` 里 → 该行被排除。**

```python
def verify(hits, parsed):
    positives = [t.text for t in parsed.positive_terms]   # 已归一化
    negatives = [t.text for t in parsed.negative_terms]
    kept, dropped, excluded = [], 0, 0
    for h in hits:
        n = normalize(h.name)
        if positives and not all(p in n for p in positives):
            dropped += 1                 # 正词不连续：不是用户要找的东西
            continue
        if negatives and any(x in n for x in negatives):
            excluded += 1                # 用户自己要求排除的
            continue
        kept.append(h)
    return kept, dropped, excluded
```

`dropped` 与 `excluded` **分开计数**：前者是"引擎判错"，后者是"用户要求排除"。合并成一个数字
会让用户无法判断到底是查询写错了还是排除生效了（§1.1 一切可观察）。

校验的严格程度由**词边界**决定：`示例第四季` 是 2 个 term（各自连续即可），`"示例第四季"` 是 1 个
term（必须整体连续）—— 这就是双引号在模式 B 的全部作用（§2.5）。

边界（明确定义）：

| 情况 | 行为 |
|---|---|
| `"The.Example"` 与 `The Example 1999` | 命中（分隔符归一化后等价） |
| `"atrix"` 与 `example` | 命中（子串语义，不要求词边界） |
| `"example 1999"` 与 `examplex 1999` | 不命中 |
| `"示例 第四季"` 与 `我的示例第四季` | 不命中（中间无空格） |
| `示例 第四季`（无引号）与 `我的示例第四季` | 命中（两个 WORD 各自命中） |
| `"S01E03"` 与 `Show.S01.E03` | 不命中（`s01e03` 不是 `s01 e03` 的子串） |

校验只保证"不返回错误结果"，不保证"返回全部正确结果"；`dropped` 出现在 `--json` 的 `page.dropped` 与页脚。

### 4.4 流水线与成本

```
召回 pool 行（SQL 有序，确定子集） → 校验（丢行） → 重排（定最终序） → 切片分页
       ①                              ②              ③                ④
```

| 阶段 | 作用 | 为何不能省 |
|---|---|---|
| ① SQL `ORDER BY created_at DESC, info_hash` | **确定地选出哪 `pool` 个候选** | 无 `ORDER BY` 时每次召回的子集可能不同，翻页会重复/跳行 |
| ② 校验（§4.3） | 丢弃不满足连续性/全部 term 的行 | 引号语义在这里兑现 |
| ③ 重排（§4.6） | 决定**最终展示顺序** | SQL 的 `ORDER BY` 只保证候选集确定，不是最终顺序 |
| ④ 分页切片 | 在重排结果上切 `[offset, offset+page_size)` | 页序因此天然稳定 |

成本：

| 项 | 值 |
|---|---|
| 召回 | 读完全部候选（因为要 `ORDER BY` 与重排）：`候选页数 × 页单价` |
| 中文 2 字词 | 候选约 200–250 页 → 冷 3–5 s、热 15 ms |
| 多词 AND | 候选通常只有几十（`示例 & 第四季` = 20） |
| 超时 | `--timeout-name`，默认 **30 s** |
| 翻页实测 | `示例`：第 1 页 **4.9 s**（冷）、OFFSET 20 **3 ms**、OFFSET 100 **2.8 ms** |
| `pool` | **2000**（硬上限）；截断**不提示**（相关性排序，pool 外的是最不相关的，§4.5.3） |

### 4.5 召回层的已决定项

#### 4.5.1 SQL `ORDER BY` 的作用（它到底决定什么）

模式 B 的召回是 `... ORDER BY <key> LIMIT pool`。因为**重排是全序**（`score DESC, size DESC, info_hash`），
最终展示顺序与 SQL 的输入顺序**无关**。所以 `ORDER BY` 只决定两件事：

| 作用 | 说明 |
|---|---|
| ① **截断时丢谁** | 若候选数 > `pool`，`LIMIT` 丢弃的是排在后面的一批 |
| ② **翻页的集合确定性** | 无 `ORDER BY` 时 PG 返回的行由计划决定，可能每次不同 |

因为 `pool` 默认 2000 远大于正常查询的候选数（中文 2 字词 248、多词 20），① **基本不会发生**；② 也被重排的全序覆盖。
因此 `ORDER BY` 只是**保护性约束**：万一候选超过 `pool`，被丢掉的应该是"最旧的行"，而不是随机的行。

**决定**：保留 `ORDER BY created_at DESC, info_hash`。

- `created_at` 不可变（与 `updated_at` 不同），翻页稳定；
- `info_hash` 作为第二键保证全序唯一；
- 不选 `info_hash` 单独作键：它只是"确定性"，没有业务含义。

#### 4.5.2 标签词不剔除（已决定）

`1080p` / `remux` / `2160p` 这类词在 `name` 中占比极高，剔除它们确实能减少索引侧解码成本，
但会**扩大召回**（AND 少一个条件），从而增加最贵的回表成本；而"是否高质量"已由 §4.6 的
`quality` / `tech` 在打分阶段处理。

**决定**：召回阶段不做任何词剔除（既不剔停用词、也不剔标签词），所有正 term 全部进索引召回（§4.2）。

#### 4.5.3 不做"闸门"探测，超时即失败

初版设计过一道闸门：召回前先跑 `count(*)`（400–800 ms 预算），超时或超上限就跳过本模式。
**实测否定了它**：

| 探测 | 结果 |
|---|---|
| `count(*) 示例` | 54 ms（248 行） |
| `count(*) example` | 174 ms（4182 行） |
| `count(*) the` | 超时（1.4 s 才被切断） |

前两个"很快"是因为堆页刚被同一次会话的查询暖热（`example` 的 6528 页正是 30 秒前读进来的）。
冷缓存下 `count(*)` 与真实查询**同阶**（`count(example)` 冷等价 169 s）。

由此得到闸门的致命缺陷：

- 冷缓存下 `示例`（正常查询，冷价 6.4 s）会让 800 ms 探测超时 → 被误判为"候选过多"；
- 用户看到的错误原因是错的（真实原因是缓存冷），违反 §1.1 的「一切可观察」。

**决定：删除闸门。** 失败路径只有一条 —— 超时：

```
ERROR 查询超过 45 s 被取消
hint  常见词（and / the / s01 这类 2-3 字符的高频串）会让 pg_bigm 展开上百万条 posting list，
      即使最终只命中几百行；请去掉这类词，或改用 --mode fts（拉丁名更适合）
```

| 参数 | 值 | 依据 |
|---|---|---|
| `--timeout-name` | **45 s** | 正常中文查询冷价 ≤6.4 s；单词查询冷价 20–40 s 级（见 §3.3.6），45 s 让"能出但慢"的那批能跑完，同时仍能掐断真正退化的（`and` 级：约 14 分钟） |
| `pool` | 2000 | 仅作硬上限；模式 B 命中时标注 `page_exhausted: true`（截断的是"任意 2000 条"），模式 A 不提示 |

#### 4.5.4 仍待校准

无。原「多词时选哪 3 个词进索引」的问题已随 §4.2「全部正 term 进召回」取消。

### 4.5.5 常见词的代价在「位图构建」，不在「结果行数」

`EXPLAIN` 的 `rows=` 只是**输出行数**的估算，不是工作量。实测（`demo and video s01` 那条查询，
每个词单独跑，真实形状 `ORDER BY created_at DESC LIMIT 2001`）：

| 单个 `LIKE` | GIN 位图条目 | 堆行数 | 堆页读取 | 耗时（缓存半热） |
|---|---|---|---|---|
| `%demo%` | 137,277 | 13,061 | 114,508 | 2.5 s |
| `%and%` | **1,625,853** | **440,627** | **366,289** | 12.7 s |
| `%video%` | 14,748 | 5,645 | 15,524 | 0.55 s |
| `%s01%` | 879,063 | 230,999 | 336,188 | 10.0 s |

四个词一起 AND 时，`BitmapAnd` 只把**交集**（552 行 / 4897 页）交给堆扫描，热缓存下 0.47 s；
但四个位图**都必须先建出来** —— `and` 一条就是 160 万条 posting，冷缓存下光读它的 GIN 页
就要几十秒。这就是「结果只有 552 行、计划却写 `rows=1`，实际跑了 30 s」的全部原因。

两条实用结论：

1. **去掉高频词是最有效的加速**（用户侧：`demo video s01`），而不是加超时；
2. 拉丁名（`and`/`the`/`S01` 这类）用 `--mode fts` 通常更快：`tsv` 的 posting list 比 2-gram 短得多，
   而 `demo and video s01` 的最终候选只有几百行。

超时提示也据此改写（`db.HINTS["name"]`），直接点名这类词并给出退出路径。
不自动删词：删词会扩大召回、可能把更老的行挤出 `pool`（§4.5.2 的决定仍然有效）。

### 4.6 重排（rerank）

重排作用于**通过校验的全部候选**（不做去重），输出按分数降序；分页在重排之后切片。

#### 4.6.0 原则与不变量

**重排只改变顺序，不淘汰任何行。** `pool` 内的每一行都会出现在某个页上，用户翻页可达全部；
因此分数**只用于排序，绝不用于过滤**（过滤只发生在 §4.3 的校验，以及 `junk`/`episode` 的排序惩罚）。

由此得到一条必须成立的不变量：

> **好内容的分数下界 > 坏内容的分数上界。**

| 定义 | 组成 | 分数 |
|---|---|---|
| **好**：`pack=1` 或 `season=1` | 最差情形：`qgrade=0`、无 `tech`、`len>80`（0.7）、`pos=0` | `0.30 + 0.12×0.7 = 0.384` |
| **坏**：`episode=1` | 最好情形：`qgrade`/`tech` 满分、`len≤80`（1.0）、`pos` 1.0 | `−0.12 + 0.15 + 0.05 + 0.12 + 0.05 = 0.25` |
| **坏**：`junk=1` | 同上 | `−0.23` |

`0.384 > 0.25`（余量 0.134），因此**任何整季/合集都不会被排到任何单集之后**；`junk` 余量 0.61。
这就是「不要把好的压到太后面」的量化保证。修改任何权重时必须重新验算这条不等式。

注意 `episode` 只给 **−0.12**（旧版 −0.40）：单集不是"垃圾"，它常常是用户真正要找的东西
（搜 `示例 第05集` 时全库结果都是单集）。惩罚只用来把单集排在整季之后，不把它埋到末页。

配套条件：`pool` 必须 ≥ 候选总数，否则被截断的行连翻页也到不了。`pool` 默认 2000 作为硬上限，
达到上限时该结果集标注 `page_exhausted: true`（模式 A 不标：它按相关性排序，多出来的是最不相关的）。

#### 4.6.1 不去重：同名不同 `info_hash` 是不同种子

同一发布常被多个 tracker 收录成不同 `info_hash`。名字可能完全相同，但**磁力链接不同**，
且往往是不同产物（重打包、不同字幕组、不同来源、seeders 不同）。它们是并列的选项，**全部保留**。

| 理由 | 说明 |
|---|---|
| 磁力链接不同 | `magnet:?xt=urn:btih:...` 由 `info_hash` 决定，不同 hash = 不同种，用户可能都需要 |
| 可能是不同内容 | 同名但不同压制/字幕/音轨时，`size` 与 `files_count` 都会不同 |
| 不做隐式选择 | 折叠属于"替用户做决定"（§1.1）；要折叠是展示层的事 |

代价是输出里会出现连续同名行（实测 `example` 的第 7、8 行同名）。
`show <hash>` 可用来区分它们的具体差异。

#### 4.6.2 分数

```
score = 0.40·pack + 0.30·season + 0.15·qgrade + 0.05·tech
      + 0.12·len_band + 0.05·pos_band
      − 0.12·episode − 0.60·junk
```

#### 4.6.3 三个互斥标志位（优先级 pack > season > episode）

| 标志 | 正则（单行字面量，`~*` 大小写不敏感） |
|---|---|
| `pack_raw` | `(全\d+[集话話季]|全集|合集|complete|S\d{2}E\d{1,3}\s*[-~～—]\s*E?\d{1,3}|S\d{2}\s*[-~～—]\s*S\d{2}|第\s*\d{1,4}\s*[-~～—]\s*\d{1,4}\s*[集话話期季]|\[\s*\d{1,3}\s*[-~～—]\s*\d{1,3}|\d+\s*[集话話]\s*全)` |
| `season_raw` | `(\mS\d{2}\M|season\s*\d)` |
| `ep_raw` | `(S\d{2}E\d{1,3}|第\s*\d{1,4}\s*[集话話期]|\d{1,3}\s*\.(mp4|mkv|avi|rmvb|wmv|ts)\M|[-_]\s*\d{1,3}\M)` |

```
pack    =  pack_raw
season  =  season_raw AND NOT ep_raw AND NOT pack_raw
episode =  ep_raw AND NOT pack_raw
```

| 规则 | 原因（实测） |
|---|---|
| `pack` **不含** `\mS\d{2}\M` | 现代发布名几乎都含 `S01.`/`S04.`，把它当"全集"会让 `pack` 恒为 1、`episode` 恒为 0，惩罚完全失效 |
| 单独的 `Sxx`/`Season N` 只算 `season`（+0.30） | `S01` 通常表示整季但不保证；`[第08集]…S04…` 这类单集也会含 `S04.`，必须靠 `NOT ep_raw` 排除。权重取 0.30 而非与 `pack` 等值，因为季标记不等于全集承诺 |
| 识别范围式集数（`SxxE01-E08`、`第01-09集`、`[01-11`、`15集全`） | 这些才是"全集"的硬证据；否则整季包会被当成单集扣分 |
| `episode` 识别中文与裸集数（`第N集`、`N.mp4`、`- 03`） | 中文种子几乎不用 `SxxExx`，只认西式格式会漏掉全部单集 |

#### 4.6.4 其余特征

| 特征 | 计算 | 取值 |
|---|---|---|
| `qgrade` | **分级**：`2160p\|4k\|uhd → 1.0`；`1080p → 0.7`；`720p → 0.4`；其他 → 0 | 0–1 |
| `tech` | `(bluray\|blu-ray\|web-?dl\|webrip\|bdrip\|remux\|x265\|hevc\|x264\|h\.?26[45]\|avc\|高码\|全景声\|杜比视界\|hdr\|atmos)` | 0/1 |
| `len_band` | `len ≤ 80 → 1.0`；`> 80 → 0.7`（**不再惩罚短名**，见 §4.6.6） | 1.0/0.7 |
| `pos_band` | `position(w0 in normalize(name))`：`0 → 0`；`≤5 → 1.0`；`>5 → 0.5` | 0/0.5/1.0 |
| `junk` | `\m(sample\|trailer)\M\|预告\|花絮\|抢先版` | 0/1（−0.60） |

并列时决胜：`size DESC` → `info_hash`。

#### 4.6.5 为什么删掉了 v2 的 `cover` 与 `pos` 高权重

| v2 项 | 实测 | 处置 |
|---|---|---|
| `cover = len(q)/len(name)`（权重 0.15） | 2 字查询下取值区间仅 **0.024–0.083**，贡献 ≤0.009，等于常数 | 删除 |
| `pos`（权重 0.30） | 好结果 `pos` = 1/2/3 **或 23/25/27**（`【高清剧集网 www.BTHDTV.com】` 前缀 20 字符）；垃圾 `pos` = 2–23 | 降到 0.05 |
| `len_pref = 1−len/120`（权重 0.30，单调） | 越长越低 → 单集文件名最短，反而被抬高（`示例13.mp4` 升 220 位） | 改区间带，权重 0.15 |

#### 4.6.6 校准证据（`示例` 实测，候选 248 行；v2 → v5）

连库实测（`示例`，候选 248 行；分类统计为 pack 50 / season 10 / other 47 / episode 141）：

| 类别 | 名次区间（v6） |
|---|---|
| `pack` | **1–60**（中位 25） |
| `season` | **43–52** |
| `other`（整部作品、单文件全集等） | **61–124**（中位 101） |
| `episode` | **80–248**（中位 178） |

关键点：`pack` / `season` 的**分数下界 0.384 高于 `episode` 的上界 0.25**，因此
所有整季/合集必然排在所有单集之前；而单集最小值是 80 名（不是旧版的 108 名以后），仍在可翻页范围内。

单项对比（同一份数据，v5 → v6）：

| 行 | v5 名次 | v6 名次 | 变化原因 |
|---|---|---|---|
| `S01E01~30` 全 30 集包 | 12 | **9** | — |
| `示例广播剧.S01-S02`（pack） | 57 | 57 | — |
| `示例（4K）S01E01`（单集） | 108 | **80** | ep 惩罚 −0.40 → −0.12 |
| `示例·周年纪念版`（整部作品） | 118 | **97** | 取消"短名"惩罚 |
| `示例有声小说` | 119 | **98** | 同上 |
| `示例广播剧` | 121 | **102** | 同上 |
| `示例.zip` | 124 | **106** | 同上 |
| `示例第01集.mp4`（单集） | 222 | **187** | ep 惩罚降低 |

#### 4.6.6.0 多场景实测（6 个查询）

| 查询 | 候选 | 前 3 名（P=整季/合集，S=季标记，-=单片） |
|---|---|---|
| `示例` | 248 | `示例[4K高码+全景声][全30集]` P · `剧版示例[全30集]` P · `[示例].The.Example.Show...S01.Complete` P |
| `documentary` | >2000 | `DOCUMENTARY.S01-S04.COMPLETE.1080p` P · `Documentary.And.Daughter.S01E03-04` P · `Young.Documentary.S01E01-04` P |
| `example` | 4182 | `The.Example.Sequel...COMPLETE.UHD.BLURAY` P · `The.SampleBox...COMPLETE.BLURAY` P · `[SampleBox] Sample Show S01` S |
| `示例电影` | 216 | `示例电影[两部合集]...2020&2023` P · `示例电影2[高码版][共2部合集]` P · `示例电影两部合集` P |
| `古典剧集` | 300 | `古典剧集（1987）全36集 4K修复版` P · `[新古典剧集][720P全集]` P · `示例剧古典剧集...全集` P |
| `示例影片` | 79 | 全部 2160p 单片（`-`），按 `qgrade` 与 `pos` 分层 |

`qgrade` 分级的效果（`示例影片`，旧版全部并列 0.37）：

| 行 | qgrade | 分数 |
|---|---|---|
| `...2023 V1 ULTRAHD BluRay 2160p HEVC`（pos≤5） | 1.0 | 0.370 |
| `[47BT]...2160p.UHD.BluRay.10Bit`（pos>5） | 1.0 | 0.345 |
| `...2023 1080p Blu-ray AVC DTS-HD` | 0.7 | ≈0.325 |

#### 4.6.6.0.1 已知的三类排序缺陷（重排无法解决）

| 缺陷 | 实例 | 原因 |
|---|---|---|
| **季标记压过同名电影** | 查 `example`：`Healing Example S03`(0.445) 排在 `The.Example.1999.2160p`(0.370) 之前 | `season` +0.30 是硬加成，而电影没有任何完整性标记可拿分；重排无法判断"用户要剧集还是电影" |
| **无关合集白拿 pack 加成** | 查 `示例电影`：`示例电影.示例甲.示例乙…2019贺岁新片合集`(0.570) 排在单片 `示例电影2…2160p`(0.370) 之前 | 名字里有"合集"就给 +0.40，不判断合集的**主体**是否是查询词所指 |
| **无关子串命中与真实结果同分** | 名字里只是**包含**查询词的长名字（`示例视频…`）与真正的 `示例广播剧` 同为 0.17 | 召回是子串匹配（`LIKE '%示例%'`），只保证这几个字出现在名字里，不保证它是一个独立词 |

共同点：**这三类都需要内容语义（题材/主体/是否成人），而重排只看名字字符串**（§1.1 不编造信号）。
可行的用户侧解法：换更具体的查询（`example 1999`、`示例 第一季`、`示例电影 2019`），或改用 `--mode fts`。

#### 4.6.6.0.2 两个方向的实测

**(a) 同一查询下两种模式的差异**（`example 1999`，同一台库、同一时点）

| 模式 | 前 5 名 | 排序依据 |
|---|---|---|
| `fts` | `The.Example.1999.iNTERNAL.DVDRip` · `…RERIP.UHD.2160p` · `…2160p.UHD.BluRay.X265` · `…REMASTERED.1080p` · `The Example 1999 BluRay 1080p` | `ts_rank_cd`（词频/覆盖密度） |
| `name` | `The.Example.1999.COMPLETE.UHD.BLURAY` · `The.Example.Complete.Trilogy.1999-2003` · `黑客帝国三部曲 The Complete Example Trilogy` ×3 | `pack` +0.40 主导（`COMPLETE`/`Trilogy` 命中） |

- **结果集几乎相同**（top-20 交集 = 20），差别在顺序：
  - `fts` 偏好"词全、标题干净"的单片发行；
  - `name` 偏好"标了 COMPLETE/Trilogy 的合集"。
- 两者各有合理性，这也是保留两个模式而非合并的原因（§1.1）。
- 耗时（同一时刻、冷缓存）：`fts` 约 130 s；`name` 约 90 s（候选 2000 上限）。

**(b) 查询本身已限定到单集时，目标是否排第一**

`示例 第05集`（召回 = `示例` AND `第05集`）：

| 名次 | 分数 | 名字 |
|---|---|---|
| 1 | 0.19 | `【高清剧集网】示例[第05集][中文字幕].Example.Body.2023.WEB-DL...`（1080p） |
| 2 | 0.05 | `示例第05集.mp4` |

`documentary S01E05`：

| 名次 | 分数 | 名字 | 说明 |
|---|---|---|---|
| 1–2 | 0.70 | `Documentary.And.Daughter.S01E05-06.1080p.WEB-DL` | 两集连包命中 `pack`（范围式集数），比单集更优 |
| 3 | 0.19 | `Young Documentary S01E05 2160p AMZN WEB-DL` | 真正的单集 |

结论：**当查询本身把范围缩到单集时，`episode` 惩罚对所有候选同权**（它们全是单集），
所以不会破坏排序，画质更高的那条自然排第一。单集惩罚只在"宽查询（如 `示例`）"里起作用，
用来把单集排到整季之后。

#### 4.6.6.1 为什么取消"短名惩罚"

旧版 `len < 12 → 0.3` 的假设是"名字短 = 单集文件"。实测反例：

| 名字 | 长度 | 真实含义 | 旧版得分 |
|---|---|---|---|
| `示例广播剧` | 5 | **整部有声剧**（2 GB） | 被压到 121 名 |
| `示例有声小说` | 6 | 整部有声书 | 119 名 |
| `示例.zip` | 6 | 打包全集 | 124 名 |

单集已由 `episode` 标志准确识别（`第N集` / `N.mp4` / `- 03`），短名惩罚是重复且错误的信号，故删除。

#### 4.6.6.2 重排无法解决的问题（必须知晓）

子串召回只保证查询词的字出现在名字里，不保证它是一个独立的词：`示例视频 合集`、
`示例文档…` 这类只是**包含** `示例` 的名字，和真正的 `示例广播剧`、`示例.zip` 命中在重排里
得到同一量级的分数。重排只看名字字符串，**无法判断它是不是用户要找的那部作品**：

| 名字 | 性质 |
|---|---|
| `示例视频 合集 [4K]` | 只包含子串，与查询词所指无关 |
| `示例广播剧` | 真实命中 |

要解决只能换更具体的查询词（`示例 第一季`）或用 `--mode fts`；**重排不做内容分类**
（§1.1：不编造信号）。

## 5. CLI 与输出

### 5.1 用法

```bash
bmsearch --mode fts  'The Example 1999'        # 全文搜索：按相关度
bmsearch --mode name 'The Example 1999'        # 文件名匹配
bmsearch --mode name 示例 第四季
bmsearch --mode fts  example --explain --timeout-fts 60000   # SQL + plan on stderr
bmsearch --mode name 示例 --page-size 20
bmsearch show 8fe419f224a23b9732edb2565b797336e982abb8      # 详情（§5.6）
bmsearch show <hash> --verbose                 # 追加条目相关全部信息
bmsearch show <hash> --json                    # 结构化输出（§5.6.7）
bmsearch show <hash> --json --verbose          # 结构化 + 全部字段
bmsearch show <hash> --files 30 --verify       # 附带一致性校验
```

- `--mode` **必填**：不同时查询、不合并、不互相补齐；
- 缺失 `--mode` → 退出码 2，并打印两个模式的一句话说明。

### 5.2 参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `--mode fts\|name` | **必填** | 选择召回模式 |
| `query...` | — | 位置参数，按空格拼接后解析 |
| `--page-size N` | 10（非交互）；交互时按终端高度自动算 | 非交互时打印多少条；交互时的每页条数。`--json` 忽略它（总是返回整个 pool） |
| `--pool N` | 2000 | 召回上限。`name` 命中时标注 `page_exhausted`；`fts` 命中截断不提示（§4.5.3） |
| `--files N` | 10（`--verbose` 时 50） | 仅 `show`：文件列表条数（必须 `LIMIT`） |
| `--verify` | off | 仅 `show`：校验 `sum(files.size)` 与 `torrents.size`、文件行数与 `files_count` |
| `--verbose` | off | 仅 `show`：追加条目的全部可获取信息（§5.6.3） |
| `--no-progress` | off | 关闭进度条（非 TTY 时自动关闭） |
| `--no-pager` | off | 关闭交互式翻页，打印前 `--page-size` 条后退出（脚本用） |
| `--timeout-fts MS` | **240000** | 模式 A 的 `statement_timeout`（实冷冷页 130 s，争用下 200 s 级） |
| `--timeout-name MS` | **45000** | 模式 B 的 `statement_timeout`（单词查询冷价 20–40 s 级，留余量；`and` 级仍会被掐断） |
| `--json` | off | 结构化输出；搜索与 `show` 都支持（`show` 的结构见 §5.6.7） |
| `--dsn` | env `BMSEARCH_DSN` | — |
| `--width N` | 终端宽度 | 详情块折行宽度，最小 60（`magnet` 除外，见 §5.4） |
| `--explain` | off | 把真正发出的语句、绑定参数和它的 **`EXPLAIN (VERBOSE)` 计划**打到 `stderr`（**不执行**：连 130 s 的冷 fts 查询也只要毫秒；`show` 打印它主语句的计划） |

**已删除的参数及原因**：

| 已删除 | 原因 |
|---|---|
| `--type` / `--min-seeders` | 模式 A 的收窄手段无效：候选量由词频决定，这两个条件只在少数查询上有效，且会静默改变语义；由用户换更具体的词代替 |
| `--compact` | 详情块是唯一输出形态（每条都要含磁力链接） |
| `--only` / `--detail` | 已被 `--mode` 与「详情块恒开」取代 |
| `--limit` | 已被 `--page-size` 取代 |

不提供任何「放宽/收紧语义」的开关：语义由输入形态与 `--mode` 决定。

### 5.3 输出：详情块（默认）

每条结果一个区块，字段左对齐到 14 显示列（`east_asian_width` 计宽），块间用 `─` 分隔线。

**一行里带多个值的字段，子列定宽对齐**（不随值宽抖动），这样竖着扫一列不会错位：

| 子列 | 宽度 | 对齐 |
|---|---|---|
| `size` | 10 | **左**（`153.66 GiB` / `1.38 GiB  `）—— 数值必须和其他字段的值一样从第 15 列开始 |
| `ext` | 5 | 左（`mkv  ` / `-    `） |
| `files` | 5 | 右（`   32` / `88561`） |
| `seeders` / `leechers` | 不定宽 | 左（`0 / 1`、`1234 / 5678`），同样从第 15 列开始 |

**所有值都从第 15 列开始**（标签固定 14 列宽），所以 `name`/`size`/`status`/`added`/`info_hash`
第一个字符严格同一列。只有 `size` 之后的 `ext`/`files` 是二级子列，靠 `size` 的定宽补白对齐。

`files_status` 与 bitmagnet 分类**不补空格**：`files_status` 的取值 5–14 字符、分类 1–17 字符，
任何一种定宽都会在多数行中间留一个空洞（`multi` 比 `over_threshold` 短 9 个字符）。
它们合成一行（`status       multi   tv_show`），时间戳单独占一行（`added        2025-06-10 23:21`）——
每行都短、没有空洞，`added` 靠固定标签天然对齐，且与模式 A 的版式一致（它也有一行 `added`）。

**两个模式共用同一版式**（字段顺序固定，缺数据的行整行省略）：

```
 [1] ────────────────────────────────────────────────────────────────────
 name         <torrents.name，超宽折行>
 size         <size>   ext <ext>   files <files_count>
 content      <content>   added <created_at> [  updated <updated_at>]
 video        <resolution · source · codec · modifier>   languages <langs>
 seed/leech   <seeders> / <leechers>
 info_hash    <40 位 hex>
 magnet       magnet:?xt=...
```

| 标签 | `--mode fts` | `--mode name` |
|---|---|---|
| `name` | `torrents.name` | 同 |
| `size` | `pg_size_pretty(size)` + `extension` + `files_count`（二级子列定宽） | 同 |
| `content` | `content_type / content_source / content_id`，空值 `-` | bitmagnet 的分类（`content_type` 去重排序），无分类 `-` |
| `content` 尾部 | `added <created_at>`，`updated_at` 不同才追加 `updated …` | 同 |
| `video` | `video_resolution · source · codec · modifier`，空段省略 | 同（同一 hash 的 `torrent_contents` 聚合） |
| `languages` | `languages::text`，与 `video` 同行 | 同 |
| `seed/leech` | `seeders / leechers`，空值 `-` | 同（`max(seeders)` / `max(leechers)` 聚合） |
| `info_hash` | 40 位小写十六进制，可直接粘给 `show` | 同 |
| `magnet` | §5.4 拼装的磁力链接，永不折行 | 同 |

`content` 列定宽 20（`movie / tmdb / 603` 是 18 列），使第二列的 `added` 在所有行上对齐。

**`rank` 不打印**：它是 SQL 的排序依据（`ts_rank_cd`），顺序本身已表达相关性；需要原值看 `--json`。
**`files_status` 也不在块里**：它对近半数行没有信息量，要看用 `show` 或 `--json`。

```
$ bmsearch --mode fts 'example 1999'
terms: example | 1999

 [1] ────────────────────────────────────────────────────────────────────────
 name         [ www.Torrenting.com ] - The.Example.1999.iNTERNAL.DVDRip.XviD.AC3-XviK
 size         1.38 GiB     ext -       files     8
 content      movie / tmdb / 603     added 2025-07-27 02:23
 video        DVD · XviD   languages en
 seed/leech   0 / 1
 info_hash    9c3155b0a29e4d9833b77fb5deb3f88814bdf870
 magnet       magnet:?xt=urn:btih:9c3155b0a29e4d9833b77fb5deb3f88814bdf870&dn=%5B%20www.Torrenting.com%20%5D%20-%20The.Example.1999.iNTERNAL.DVDRip.XviD.AC3-XviK&xl=1480812651
 [2] ────────────────────────────────────────────────────────────────────────
 ...
 page 1 · 5 条/页 · 有下一页
```

- `magnet` **永不折行**：整条链接必须留在同一行，否则粘贴到客户端会被识别成两条（§5.4）；
  因此开启链接后该行允许超出 `--width`，其他字段仍严格折行；
- 页首固定输出一行 `terms:`（解析与分词结果），便于用户确认引擎如何理解输入：
  取反项带 `-` 前缀（`terms: 示例 | -sample`）；引号不参与语法，输入 `"示例 第四季"` 得到的
  就是 `terms: 示例 | 第四季`（§2.1）；
- 不存在紧凑模式：每条结果都必须是完整的详情块；
- 页脚在计数非零时显示 `· 校验丢弃 N`（模式 B 的正词不连续）与 `· 排除 N`
  （模式 B 的 `-词`），两者分开；
- **每条结果打印 `info_hash`**（40 位十六进制），它就是 `show` 的入参，复制即可用；
  `magnet` 仍然给全，供直接投给 BT 客户端；`--json` 两个字段都有。

### 5.4 磁力链接拼装

```
magnet:?xt=urn:btih:<40 位十六进制>&dn=<百分号编码的 name>&xl=<size 字节>
```

| 项 | 规则 |
|---|---|
| `btih` | `encode(info_hash,'hex')`，小写 40 位（不使用 Base32） |
| `dn` | `torrents.name` 按 **RFC 3986 unreserved** 规则百分号编码；空格编码为 `%20`（**不用 `+`**） |
| `xl` | `size`（字节）。`size = 0` 时省略该参数 |
| `tr` | 可选，来自配置 `[magnet] trackers`（数组）；库内不保证有 tracker 信息，故默认不输出 |

规则：

1. 参数顺序固定为 `xt → dn → xl → tr...`，保证同一行输出可复现、可 diff；
2. `dn` 为空（`name` 为空串）时省略 `dn`；
3. 编码实现不得依赖 `urllib.parse.quote_plus`（它会输出 `+`）；
4. `magnet` 在**文本与 JSON 里都不折行**：链接一旦被换行隔断，粘贴时就会变成两条（实测被客户端
   识别为两个链接）。文本输出因此允许这一行超出 `--width`，这是刻意的例外。

### 5.5 退出码

| 码 | 含义 |
|---|---|
| 0 | 有结果 |
| 1 | 无结果 |
| 2 | 参数/解析错误：缺 `--mode`、空查询、`nchar<2`、`--mode fts` 但含 CJK（提示「中文请用 --mode name」）、全部词都在停用词表内 |
| 3 | 数据库错误（连接失败、超时） |

### 5.6 `show` 子命令：查看单个条目的详情

```bash
bmsearch show 8fe419f224a23b9732edb2565b797336e982abb8      # 40 位十六进制（搜索结果里复制）
bmsearch show <hash> --verbose                               # 追加"条目相关的全部信息"
bmsearch show <hash> --files 30                              # 文件列表条数
bmsearch show <hash> --verify                                # 一致性校验
```

入参**只有** 40 位十六进制（hex）；磁力链接、Base32 `btih`、其他形式 → 退出码 2。
因为搜索结果现在直接打印 `info_hash`（§5.3），hash 就是句柄；交互式翻页里的「数字」键是另一个入口。
不受理磁力链接是刻意的：链接把 hash 藏在 URL 里，还得处理 `dn` 之类的噪音，而我们要查的只是 hash。

#### 5.6.1 涉及的表与关键事实

| 表 | 行数 | 体积 | 说明 |
|---|---|---|---|
| `torrents` | 18.6M | 9.1 GB | 主表；`pkey(info_hash)` |
| `torrent_contents` | 18.3M | 25 GB | 一个 hash 可对应**多行**；唯一索引 `(info_hash, content_type, content_source, content_id)` |
| `content` | 617 | 173 MB | `pkey(type, source, id)`；`title/original_title/release_date/release_year/runtime/popularity/vote_average/vote_count/overview/adult/original_language/tsv` |
| `content_attributes` | 1886 | 101 MB | `pkey(content_type, content_source, content_id, source, key)`，值在 `value` |
| `content_collections(_content)` | 1152 | 59 MB | 流派/系列：`type/source/id/name` |
| `torrents_torrent_sources` | 36K | 6.3 GB | **seeders/leechers/published_at 按 source 分行**；`source/import_id/seeders/leechers/published_at/created_at/updated_at` |
| `torrent_files` | 大 | 28 GB 堆 + 35 GB 索引 | `pkey(info_hash, path)`、`(info_hash, index)`；**统计严重过期**（`n_live_tup=143K`，`count(*)` 实测 120 s 未完成） |
| `torrent_pieces` | **0** | 16 kB | 空表；列 `info_hash/piece_length/pieces(bytea)/created_at` |
| `torrent_hints` | **0** | 16 kB | 空表 |
| `torrent_tags` | **0** | 32 kB | 空表；列 `info_hash/name` |

`"FilesStatus"` 枚举：`no_info` / `single` / `multi` / **`over_threshold`**（此时 `extension` 为 NULL）。

#### 5.6.2 默认输出：与"搜索该条目"直接相关的信息

| 段 | 字段 | 来源 |
|---|---|---|
| ① 基本信息 | `name`、`size`、`files_status`、`files_count`、`extension`、`private`、`created_at`、`updated_at` | `torrents` |
| ② 内容元数据 | 每个 content 一行：`type/source/id`、`title`、`original_title`、`release_year`、`release_date`、`runtime`、`vote_average`、`vote_count`、`popularity`、`original_language`、`adult`、`overview` | `torrent_contents` ⋈ `content` |
| ③ 画质/音轨标签 | `video_resolution`、`video_source`、`video_codec`、`video_modifier`、`video_3d`、`release_group`、`languages`、`episodes` | `torrent_contents` |
| ④ 活跃度 | 聚合 `seeders`/`leechers`/`published_at`；并按 source 列出 `source / seeders / leechers / published_at` | `torrent_contents`、`torrents_torrent_sources` |
| ⑤ 流派/系列 | `collections`：`type/source/id/name` | `content_collections_content` ⋈ `content_collections` |
| ⑥ 文件 | 文件总数（`torrents.files_count`）+ 前 `--files` 条（按 `size DESC`） | `torrent_files` |
| ⑦ 磁力链接 | §5.4 | — |

#### 5.6.3 `--verbose`：追加"条目相关的全部可获取信息"

| 段 | 追加内容 |
|---|---|
| ① `torrents` 全列 | 含 `files_status` 枚举原值、`extension`（`over_threshold` 时为 `-`） |
| ② `torrent_contents` 全列 | `id`（`hex:type:source:id`）、`size`、`files_count`、`created_at`、`updated_at`、**`tsv` 原样**（换行缩进对齐） |
| ③ `content` 全列 | 含 `tsv` |
| ④ `content_attributes` | 全部 `source / key / value`（按 source, key 排序） |
| ⑤ `content_collections` 全列 | 含 `created_at`/`updated_at` |
| ⑥ `torrents_torrent_sources` 全列 | 含 `import_id`、`created_at`、`updated_at` |
| ⑦ `torrent_tags` | 全部标签（空表 → `-`） |
| ⑧ `torrent_hints` 全列 | 空表 → `-` |
| ⑨ `torrent_pieces` | `piece_length`、分片数 = `length(pieces)/20`、`pieces` 字节数（空表 → `-`） |
| ⑩ 文件扩展名统计 | 按 `extension` 分组：`count(*)`、`sum(size)`（**只对当前 `info_hash`**，走索引） |
| ⑪ 文件清单 | 前 `--files` 条（`--verbose` 时默认 50），含 `index/path/size/extension/created_at` |

`--verbose` **不改变**任何查询条件，只增加列与段落；输出宽度仍受 `--width` 约束（超宽折行，
`magnet` 除外）。

#### 5.6.4 禁线（实现必须遵守）

1. `torrent_files` **禁止 `count(*)`** —— 统计过期且实测 120 s 未完成；总数取 `torrents.files_count`。
2. `torrent_files` 任何列表查询**必须带 `LIMIT`**（一个包可能几千个文件）。
3. `torrent_pieces` / `torrent_hints` / `torrent_tags` 当前为**空表**，不查询或查询后显示 `-`；
   保留代码路径，以"表为空"处理而不是报错。
4. 所有查询一律 `WHERE info_hash = $1`（或 content 的复合主键），不做全表条件。

#### 5.6.5 参考 SQL（已验证可跑）

```sql
-- ① 基本信息
SELECT encode(info_hash,'hex') AS hash, name, size, files_status, files_count,
       extension, private, created_at, updated_at
FROM torrents WHERE info_hash = $1;

-- ②③ 内容元数据 + 标签（一个 hash 多行）
SELECT tc.content_type, tc.content_source, tc.content_id,
       tc.seeders, tc.leechers, tc.published_at,
       tc.video_resolution, tc.video_source, tc.video_codec, tc.video_modifier,
       tc.video_3d, tc.release_group, tc.languages, tc.episodes,
       c.title, c.original_title, c.release_year, c.release_date, c.runtime,
       c.vote_average, c.vote_count, c.popularity, c.original_language, c.adult, c.overview
FROM torrent_contents tc
LEFT JOIN content c
  ON c.type = tc.content_type AND c.source = tc.content_source AND c.id = tc.content_id
WHERE tc.info_hash = $1;

-- ④ 来源与活跃度
SELECT source, seeders, leechers, published_at, updated_at
FROM torrents_torrent_sources WHERE info_hash = $1 ORDER BY source;

-- ⑤ 流派/系列
SELECT cc.type, cc.source, cc.id, cc.name
FROM content_collections_content x
JOIN content_collections cc
  ON cc.type = x.content_collection_type AND cc.source = x.content_collection_source
 AND cc.id   = x.content_collection_id
WHERE x.content_type = $2 AND x.content_source = $3 AND x.content_id = $4;

-- ⑥ 文件列表（禁止 count(*)）
SELECT index, path, extension, size
FROM torrent_files WHERE info_hash = $1 ORDER BY size DESC LIMIT $5;
```

实测耗时（首次 / 之后）：① 124 ms、② 451 ms、④ 41 ms、⑤ 4 ms、⑥ 356 ms → 稳定态均为 ms 级。

#### 5.6.6 一致性校验（仅 `--verify`）

| 校验 | 处理 |
|---|---|
| `files_count` vs 实际文件行数 | 仅在 `--verify` 时 `count(*)`，并提示代价 |
| `sum(files.size)` vs `torrents.size` | 仅 `--verify`；不一致时输出差值 |
| `files_status = no_info / over_threshold` | 文件段显示 `-`，并说明"未抓取文件信息" |

#### 5.6.7 `--json` 输出

`show --json` 输出单个 JSON 对象（**不是数组**），字段与 §5.6.2 的段落一一对应；
`--verbose` 时追加 `verbose` 子对象（对应 §5.6.3 的 11 项）。JSON 里**不折行、不截断**，`--width` 不起作用。

```json
{
  "torrent": {
    "info_hash": "8fe419f224a23b9732edb2565b797336e982abb8",
    "name": "The.Example.1999.1080p.BluRay.x264-GRP",
    "size": 1462890496,
    "size_human": "1.36 GiB",
    "files_status": "multi",
    "files_count": 1,
    "extension": "mkv",
    "private": false,
    "created_at": "2025-06-08T15:26:30Z",
    "updated_at": "2025-06-09T02:11:04Z"
  },
  "contents": [
    {
      "content_type": "movie", "content_source": "tmdb", "content_id": "603",
      "seeders": 12, "leechers": 3, "published_at": "1999-03-31T00:00:00Z",
      "video": { "resolution": "1080p", "source": "BluRay", "codec": "x264",
                 "modifier": null, "3d": null },
      "release_group": "GRP",
      "languages": ["en"],
      "episodes": null,
      "content": {
        "title": "The Example", "original_title": "The Example",
        "release_year": 1999, "release_date": "1999-03-31", "runtime": 136,
        "vote_average": 8.7, "vote_count": 23000, "popularity": 84.2,
        "original_language": "en", "adult": false, "overview": "…"
      },
      "collections": [ { "type": "genre", "source": "tmdb", "id": "28", "name": "Action" } ]
    }
  ],
  "sources": [
    { "source": "dht", "seeders": 12, "leechers": 3,
      "published_at": null, "updated_at": "2026-09-25T10:02:51Z" }
  ],
  "files": {
    "total": 1,
    "listed": 1,
    "items": [ { "index": 0, "path": "The.Example.1999.1080p.mkv", "extension": "mkv", "size": 1462890496 } ]
  },
  "magnet": "magnet:?xt=urn:btih:8fe419f224a23b9732edb2565b797336e982abb8&dn=…&xl=1462890496"
}
```

`--json --verbose` 追加（结构对应 §5.6.3）：

```json
{
  "…": "上面全部字段原样保留",
  "verbose": {
    "torrent_raw":    { "…": "torrents 全列" },
    "contents_raw":   [ { "id": "8fe4…:movie:tmdb:603", "tsv": "'1999':1A,3 'example':2A", "size": 1462890496, "files_count": 1, "created_at": "…", "updated_at": "…" } ],
    "content_raw":    [ { "…": "content 全列，含 tsv" } ],
    "content_attributes": [ { "content_type": "movie", "content_source": "tmdb", "content_id": "603",
                              "source": "tmdb", "key": "poster", "value": "https://…" } ],
    "collections_raw":    [ { "type": "genre", "source": "tmdb", "id": "28", "name": "Action",
                              "created_at": "…", "updated_at": "…" } ],
    "sources_raw":        [ { "source": "dht", "import_id": null, "seeders": 12, "leechers": 3,
                              "published_at": null, "created_at": "…", "updated_at": "…" } ],
    "tags":   [],
    "hints":  [],
    "pieces": { "piece_length": 4194304, "piece_count": 349, "bytes": 6980 },
    "file_extension_stats": [ { "extension": "mkv", "count": 1, "size": 1462890496 } ],
    "files_full": [ { "index": 0, "path": "…", "extension": "mkv", "size": 1462890496,
                      "created_at": "…", "updated_at": "…" } ]
  }
}
```

规则：

| 项 | 规则 |
|---|---|
| 顶层字段 | `torrent` / `contents` / `sources` / `files` / `magnet` 恒存在 |
| 空值 | 统一 `null`（不输出 `"-"` 这种占位符） |
| 空表 | 数组为空 `[]`；`pieces` 在空表时为 `null` |
| 时间 | RFC 3339（`2025-06-08T15:26:30Z`），统一 UTC |
| 字节数 | 数值型（`size`、`files[].size`），另给 `size_human` 便于人读 |
| `verbose` | 仅在 `--verbose` 时出现；出现时其子键**全部**存在（空则 `[]` / `null`） |
| 错误 | 失败时不输出任何 JSON；`stderr` 给文本错误 + 退出码（§5.5） |

### 5.7 等待反馈：时间型进度条

查询可能跑 130–240 s（冷缓存），期间必须让用户知道"还在跑"而不是"卡死了"。

**为什么是"时间型"而不是"真进度"**：PostgreSQL 只为少数操作暴露进度视图
（`pg_stat_progress_vacuum` / `create_index` / `analyze` / `copy` 等），**普通 `SELECT` 没有进度视图**。
所以进度条只能按已等待时间画，表达"已等 / 上限 / 剩余"。

```
查询中 [████████████░░░░░░░░░░░░░░░░] 102.3s / 240s   剩余 138s   Ctrl+C 取消
```

| 项 | 规则 |
|---|---|
| 输出目标 | **`stderr`**（`stdout` 永远只放结果，`--json` 时尤其重要） |
| 启用条件 | `sys.stderr.isatty()` 为真；**非 TTY（重定向/管道）自动关闭** |
| 显式关闭 | `--no-progress` |
| 上限 | 取当前模式的 `--timeout-fts` / `--timeout-name`（`show` 用 **15 s**/语句） |
| 刷新率 | **5 Hz**（200 ms）；只用 `\r` 回车不换行，避免刷屏 |
| 宽度 | 固定 28 格，不随 `--width` 变化（`--width` 只管结果排版） |
| 起算点 | 语句发出前；重排/渲染阶段不显示 |

三种结束方式：

| 结束原因 | 动作 |
|---|---|
| 正常完成 | `\r` + 清除整行（空格覆盖）→ 输出结果 |
| 超时（`57014`） | 清除整行 → `ERROR 查询超过 240 s 被取消` + `hint`（§5.5） |
| Ctrl+C | 清除整行 → `canceling …` → 退出码 130（§6.5） |

实现要点：进度条只是"提示"，**不得影响查询** —— 写 `stderr`、5 Hz、单行覆盖，
不要每帧 `flush` 之外的额外 I/O。

### 5.8 交互式翻页（默认行为）

一次查询取回 `pool` 行，之后翻页在内存中完成（不再发 SQL，见 §3.3.5）。

```
page 1/25 · 10 条/页 · 候选 248   [n]下一页  [p]上一页  [数字]查看详情  [q]退出
```

每页条数：**交互模式下按当前终端高度自动计算**，公式
`max(1, (rows - 4) // BLOCK_LINES[mode])`，其中 `BLOCK_LINES` 是实测的块高
（`name` 7 行：分隔线 + name + size + status + added + info_hash + magnet；`fts` 8 行：
分隔线 + name + size + content + video/languages + seed/published + added + info_hash + magnet），
`rows - 4` 预留页脚、提示符和两行余量。40 行的终端 → `name` 5 条/页、`fts` 4 条/页（`(40-4)//8`）。
显式传 `--page-size N` 时以它为准（配置文件的 `page_size` 只在非交互时生效）。

块高只是估计（长 `name` 会折行、`video` 行时有时无），所以**开画之前会实测一次**：把当前页渲染成行数组，
按**终端实际折行**换算成屏幕行数（`visual_height()`），若 `屏幕行数 > 终端行数 - 2` 就减 1 条重算，
直到放得下（`_fit_page_size`）。

这里有两个容易忽略的点：

1. 折行看的是**终端宽度**，不是 `--width`（`--width` 只决定我们自己在哪里断行；终端仍按自己的宽度折）；
2. `magnet` 我们**从不主动折行**（要保证可整段复制），但终端会把它折成 3–8 行 —— 用"列表条目数"当屏幕行数
   会严重低估，尤其在种子名很长（磁力链接几百列）时。实测 40×120 终端下，带长 magnet 的 `name` 块
   实际要占 7–11 行，页大小会被压到 3 条/页。

每页渲染前**清屏并把光标归位**（`[H[2J`，Windows 下先开 VT processing），
所以每页的第一行都落在终端顶端，不会出现半屏滚动后的残影。

| 键 | 动作 |
|---|---|
| `n` / 空格 / Enter | 下一页 |
| `p` / `b` | 上一页 |
| 数字 + Enter（如 `3`） | 对本页第 3 条执行 `show <hash>`（§5.6），回车返回后**重新打印刚才那一页** |
| `q` / Ctrl+D | 退出（退出码 0） |
| Ctrl+C | 中断当前 SQL（若仍在查询）或退出（§6.5） |

| 项 | 规则 |
|---|---|
| 启用条件 | `stdout` 为 TTY 且未传 `--no-pager` / `--json`；否则打印前 `--page-size` 条后退出 |
| 显式关闭 | `--no-pager` |
| 页码显示 | `page {当前}/{总页数}`，总页数 = `ceil(可用行数 / page_size)` |
| 无结果 | 打印 `no results`，退出码 1（不进入交互） |

### 5.9 `--explain`：语句与执行计划

`--explain` 把**本次运行里发出的每一条查询**（自检、tsquery 校验、召回、enrich、`show` 的子查询……）、
**绑定参数**以及它的**执行计划**打到 `stderr`。它**不重新执行**语句，所以不改变结果、不增加等待。

实现方式是**包装连接对象**（`db.TracingConnection`）而不是在各调用点埋点 —— 这正是修 §3.3.6 时的教训：
手写埋点会漏，漏掉的那条正好是最贵的那条。

```
SQL  SELECT info_hash, name, size, extension, created_at
FROM torrents
WHERE lower(name) LIKE likequery($1)
ORDER BY created_at DESC, info_hash
LIMIT $2

args ('示例', 2001)
PLAN
     Limit  (cost=22129.93..22134.92 rows=2001 width=98)
       Output: info_hash, name, size, extension, created_at
       ->  Sort  (cost=22129.93..22144.85 rows=5970 width=98)
             Sort Key: torrents.created_at DESC, torrents.info_hash
             ->  Bitmap Heap Scan on public.torrents  (cost=235.19..21772.73 rows=5970 width=98)
                   ->  Bitmap Index Scan on torrents_name_lower_bigm  (cost=0.00..233.70 rows=5970)
```

| 项 | 规则 |
|---|---|
| 计划来源 | `EXPLAIN (VERBOSE)`，**没有 `ANALYZE`** —— 语句不会被执行。冷缓存下 130 s 的 fts 查询，打印计划仍是毫秒级 |
| 内容 | 节点树、`cost=`/`rows=` 估算、`Output`、`Index Cond`/`Filter`、真正选用的索引名 |
| 不包含 | 真实耗时、`shared read/hit`、缓存层级 —— 那些必须 `ANALYZE`，也就是要再执行一次（那条通道已删除） |
| 输出目标 | `stderr`；`stdout` 的结果与 `--json` 完全不受影响 |
| 覆盖范围 | **所有** `fetch/fetchrow/fetchval`；跳过 `SET` / `SHOW` / `EXPLAIN` / `SELECT set_config(...)` 这类会话语句 |
| 参数显示 | 大参数自动缩写：`<356 items>`、`<20 bytes>` |
| 失败时 | 打印 `PLAN (unavailable: …)` 后继续执行查询（诊断失败不中断业务） |

用途：确认索引到底用没用上（`Bitmap Index Scan` vs `Seq Scan`）、`likequery` 有没有被降级、
`LIMIT` 落在哪个节点上（有没有被 `Sort` 拦住）—— 这些只看 SQL 文本是看不出来的。

## 6. 工程细节

### 6.1 目录结构

```
bmsearch/
├── pyproject.toml            # deps: asyncpg, jieba, rich
├── README.md
├── docs/design.md            # 本文档（唯一的内部文档）
├── bmsearch.toml.example
├── bmsearch/
│   ├── cli.py                # 参数 + 编排（两个模式独立调用）
│   ├── config.py             # 默认值 / TOML / 环境变量
│   ├── models.py             # Term / ParsedQuery / Hit / PageInfo
│   ├── parse.py              # 空白切词 / `-` 取反 / CJK 分词 / 最小长度
│   ├── lang.py               # normalize / CJK 判定 / jieba
│   ├── db.py                 # 连接、会话设置、--explain 追踪、自检、cancel
│   ├── mode_fts.py           # 模式 A：窄/宽两种 SQL + tsquery + 召回
│   ├── mode_name.py          # 模式 B：召回 SQL（列随行返回）
│   ├── enrich.py             # 详情补取：torrents 列 + torrent_contents 聚合
│   ├── verify.py             # §4.3 连续性校验
│   ├── rerank.py             # §4.6 特征 + 分数 + 全序
│   ├── format.py             # 详情块 / 页脚 / JSON（east_asian_width 计宽）
│   ├── show.py               # show 子命令（默认 / --verbose / --json）
│   ├── magnet.py             # 磁力链接拼装（RFC 3986 百分号编码）
│   ├── page.py               # 内存分页切片 / total_pages（交互式翻页与页脚）
│   ├── progress.py           # 时间型进度条（stderr、5 Hz、无百分比）
│   ├── pager.py              # 交互翻页（n / p / 数字 / q）
│   └── interrupt.py          # Ctrl+C → pg_cancel_backend → 验证 → 130
└── tests/
    ├── test_parse.py  test_normalize.py  test_page.py
    ├── test_mode_fts_sql.py      # SQL 形状（无窗口函数、JOIN 在 LIMIT 之后）
    ├── test_mode_name_sql.py     # 每词一个 LIKE、无 ORDER BY、无 DDL
    ├── test_verify.py            # §4.3 边界表
    ├── test_rerank.py            # 不变量 / qgrade / 短名 / junk / 全序
    ├── test_format.py  test_show.py  test_progress.py  test_pager.py
    ├── test_cli.py               # 纯参数错误路径（不连库）
    └── test_integration.py       # 需 BMSEARCH_DSN：cancel / 无长事务 / 自检
```

### 6.2 会话设置

```python
TIMEOUTS = {"fts": 240_000, "name": 45_000}     # 可被 --timeout-fts / --timeout-name 覆盖

async def configure(conn, mode: str, timeout_ms: int | None = None) -> None:
    ms = timeout_ms or TIMEOUTS[mode]
    await conn.execute("SET application_name = 'bmsearch'")      # 便于 pg_stat_activity 定位
    await conn.execute("SET statement_timeout = %s", (ms,))
    await conn.execute("SET default_transaction_read_only = on")
    await conn.execute("SET work_mem = '64MB'")
    # 不 BEGIN：每条语句自动提交，避免长事务压低 xmin 视界（见 §6.6.1）
```

**超时按模式分别管理**，两个值互不影响：模式 A 允许 240 s（冷页实测 130 s），模式 B 给 45 s
（正常中文查询冷价 ≤6.4 s；超时说明是单词/常见词这类退化查询，应立即放弃并提示加词）。

### 6.3 启动自检

| 检查 | 失败行为 |
|---|---|
| `pg_extension` 含 `pg_bigm` | 缺失时 `--mode name` 退出码 3 |
| `pg_indexes` 中 `torrents` 有 `gin ... lower(name)` | 缺失时退出码 3（模式 B） |
| `pg_indexes` 中 `torrent_contents` 有 `gin ... tsv` | 缺失时 `stderr` 警告（模式 A 仍可运行，结果正确但慢） |

**为什么不是 `EXPLAIN` 探测**：`EXPLAIN SELECT 1 ... LIMIT 1` 会选 `Seq Scan`（LIMIT 1 让顺序扫更便宜），
而真实查询用的是 `Bitmap Index Scan` —— 按计划判定会误报「索引缺失」。查 catalog 既确定又几乎免费。

### 6.4 安全

- 全部参数化查询；`likequery()` 在 DB 侧转义 `%` `_` `\`；
- `default_transaction_read_only = on`；
- `statement_timeout` 强制生效；
- **不执行任何 DDL**。

---

### 6.5 中断处理（Ctrl+C）

**核心要求：中断后服务端的查询必须真的停止，而不是"客户端不等了"。**

关闭连接或退出进程**不会**取消已在执行的 SQL —— PostgreSQL 会把这条语句跑完（继续读磁盘），
只是没人接收结果。一条 240 s 的查询如果这样"放弃"，磁盘仍会被占用 240 s。
因此必须显式发 cancel 请求，并**验证**它已终止。

| 要求 | 做法 | 反例（禁止） |
|---|---|---|
| 服务端终止 | `conn.cancel()`（PG 的 cancel-request 通道，按 `backend pid` 定向取消） | 直接 `close()` 连接、`sys.exit()` |
| 等待确认 | 等查询任务抛出 `QueryCanceled`，最多等 2 s | 发完 cancel 立刻退出 |
| 事后验证 | 用**另一条连接**查 `pg_stat_activity`，该 pid 不得再是 `active` | 只看客户端不报错就认为停了 |
| 二次 Ctrl+C | 升级为 `pg_terminate_backend(pid)`，退出码 130 | 无限等待 |
| 输出 | 不输出部分结果；`stderr` 先清除进度条（§5.7），再打印 `canceling …` / `canceled` | 把已取到的几行当结果打印；把进度条残留在屏幕上 |

```python
async def run_with_cancel(coro_factory, pool, timeout_s: float = 2.0) -> None:
    conn = await pool.acquire()
    backend_pid = await conn.fetchval("SELECT pg_backend_pid()")
    hit_sigint = False

    def on_sigint():
        nonlocal hit_sigint
        if hit_sigint:                                    # 第二次：强杀
            raise SystemExit(130)
        hit_sigint = True
        print("canceling …", file=sys.stderr)
        asyncio.create_task(conn.cancel())                # 定向 cancel，不是断连

    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGINT, on_sigint)

    try:
        return await asyncio.wait_for(coro_factory(conn), None)
    except (asyncio.CancelledError, QueryCanceledError):
        # 验证服务端确实已空闲（用同一 pool 的另一条连接查询）
        async with pool.acquire() as probe:
            for _ in range(20):                           # 最多等 2 s
                state = await probe.fetchval(
                    "SELECT state FROM pg_stat_activity WHERE pid = $1", backend_pid)
                if state in (None, "idle"):
                    break
                await asyncio.sleep(0.1)
            else:
                await probe.execute("SELECT pg_terminate_backend($1)", backend_pid)
        print("canceled", file=sys.stderr)
        raise SystemExit(130)
```

补充约束：

- `statement_timeout` 仍然是兜底（超时由服务端切断），与本节的用户中断互不替代；
- 中断后**连接可复用**（cancel 只终止当前语句，连接仍可用），进程退出时关闭池；
- 退出码：用户中断 = **130**；超时 = **3**（两者必须区分）。

### 6.6 对 bitmagnet 的影响与隔离

本 CLI 只读、只用 1 个连接、不执行 DDL。对正在抓取的 bitmagnet 的影响面：

| 影响项 | 程度 | 说明 |
|---|---|---|
| 磁盘 I/O | **主要** | 一次重查询读 2000–6500 个随机页；空闲 15 ms/页，争用下实测 26 ms/页。表现为 bitmagnet 入库排队变长，不是失败 |
| `shared_buffers` / ARC 驱逐 | 次要 | 扫描会把页压入缓冲池，可能挤掉 bitmagnet 的热页 |
| CPU | 轻微 | `ts_rank_cd` + 正则，单线程 |
| 连接数 | 可忽略 | 1 个连接；bitmagnet 自身占 5–8 个 |
| 锁 | **无** | 只取 `ACCESS SHARE`，与 `INSERT/UPDATE` 不冲突；无 DDL |
| WAL / 复制 | **无** | 只读 |
| **挡住 autovacuum** | 需主动避免 | 长读事务压低 `xmin` 视界 → 死元组清不掉 → 表膨胀 |

#### 6.6.1 三条硬约束

```python
await conn.execute("SET application_name = 'bmsearch'")           # 可观测：出问题能在 pg_stat_activity 里认出来
await conn.execute("SET default_transaction_read_only = on")      # 防误写
await conn.execute("SET statement_timeout = %s", (ms,))           # 防挂死
# 硬约束：不 BEGIN。每条语句自动提交 → 事务立即结束，不压 xmin 视界
```

`default_transaction_read_only` 只防写，**不缩短事务**；唯一避免"挡住 vacuum"的手段是**不做长事务**。
任何实现都不得引入显式 `BEGIN`、也不得出现 `idle in transaction`。

#### 6.6.2 上线前实测方法

制造负载的同时观察 bitmagnet 是否被拖住：

```sql
-- 判读：bitmagnet 出现 IO / DataFileRead 等待 → 预期内的"变慢"
--       出现 Lock / transactionid 等待 → 异常，需排查
--       出现 idle in transaction       → 违反 §6.6.1
SELECT pid, application_name, state, wait_event_type, wait_event,
       now() - query_start AS dur, left(query, 60)
FROM pg_stat_activity
WHERE datname = 'bitmagnet' AND state <> 'idle'
ORDER BY dur DESC;
```

#### 6.6.3 使用建议

| 场景 | 建议 |
|---|---|
| 日常查询（20–250 页 ≈ 1–6 s） | 无需干预 |
| 重查询（单词/常见词，数千页） | 避开抓取高峰；真正的开关是**增加关键词**（候选↓ → I/O↓）或改用 `--mode fts`。缩小 `--pool` 只在"真匹配密集"时有效（`demo` 8,729→69 页），对长拉丁词无效 |
| 需要立即止血 | `SELECT pg_cancel_backend(<pid>)`，用 `application_name = 'bmsearch'` 定位 |

## 7. 测试

测试就在 `tests/` 里，以代码为准，本文档不再重复整张断言表。覆盖面：

| 文件 | 覆盖 |
|---|---|
| `test_parse.py` / `test_normalize.py` | 引号按标点丢弃、CJK 分词、`-` 取反、最小长度、归一化边界 |
| `test_verify.py` | §4.3 的连续性子串判定与 `-` 排除计数 |
| `test_rerank.py` | 不变量（0.384 > 0.25）、qgrade 分级、junk 沉底、全序 |
| `test_mode_fts_sql.py` / `test_mode_name_sql.py` | SQL 形状：fts 里排序留在 SQL、投影最小化；name 无 ORDER BY、每词一个 LIKE、无 DDL |
| `test_format.py` / `test_show.py` | 版式（列对齐、magnet 不折行、页脚文案）、`show` 的默认/`--verbose`/`--json` 结构 |
| `test_progress.py` / `test_pager.py` / `test_page.py` | 进度条（无百分比、结束时清除）、翻页按键、内存分页算术 |
| `test_cli.py` | 纯参数错误路径（不连库）、`_fit_page_size` 的实测收缩 |
| `test_integration.py` | 需 `BMSEARCH_DSN`：会话只读、无长事务、Ctrl+C 真的 cancel、自检、时区/超时 |

运行：`python -m pytest tests -q`（离线）；`BMSEARCH_DSN=... python -m pytest tests -q` 追加集成测试。

---

## 8. 演进路线

| 阶段 | 动作 | 触碰库结构 |
|---|---|---|
| v1 | 模式 A 定稿（本文档 §3）；模式 B 最小可用（§4.2 + §4.3） | 否 |
| v1.1 | 模式 B 重排（§4.5 的五项） | 否 |
| v2 | 模式 B 若需按名称聚簇，可引入瘦表 | 是（届时另行设计） |

---

## 9. 附：与官方搜索的关系

1. **返回列**：官方的 GraphQL 只能选字段，底层 SQL 是固定的 `SELECT *`；本 CLI 直连数据库，
   模式 A 的召回只取 `info_hash + rank`（详情按需补，§3.2），模式 B 的召回只取 `torrents` 的 9 列。
2. **排序**：官方是 `ORDER BY ts_rank_cd(tsv, tsquery) DESC LIMIT 21`。模式 A 与之同构
   （排序仍在 SQL 里，`LIMIT` 由 `--pool` 控制），所以**结果顺序与官方一致**；差别只在于
   我们取回的是前 `--pool` 条、并且展示细节是随后按需补的。
3. **模式 B 没有官方对应物**：它建立在自行安装的 `pg_bigm` 与 `gin(lower(name) gin_bigm_ops)` 之上
   （部署见 README），只读，不改库。
