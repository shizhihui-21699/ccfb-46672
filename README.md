# wntrans —— 网文长篇连载 · 模型翻译术语一致性流水线

用 Python 把几百章中文网文逐章交给大模型翻译成英文。解决的核心难题不是翻译本身，
而是**长篇连载的专名一致性**：

- 人名 / 地名 / 门派 / 招式在几百章里译名必须前后统一；
- 整本术语表塞不进上下文，必须**按本章实际出现的词**只挑相关条目；
- 新专名第一次译出后要**自动登记**，供后续章节沿用；
- 同一个人物身份变化、称呼变化（师父 → 掌门 → 掌门师父并存），
  **不能被强行统一成一个译法**；同一个词（「掌门」）还可能指不同门派的不同人，
  需要按上下文消歧。

本项目零第三方依赖（仅 Python 标准库，Python ≥ 3.10），自带离线 Mock 模型、
十章武侠演示语料和 16 个单元测试，`python -m wntrans demo` 一条命令即可看完整链路。

---

## 1. 核心数据模型：实体 + 多个「称名形式」

传统术语表是 `中文词 → 英文译法` 的扁平字典，无法表达「同一个人有多个称呼、
称呼随章节演变、同一个词有多个义项」。wntrans 用两层模型：

```
Entity（实体：一个人 / 一个门派 / 一个地方 / 一部功法）
  ├── canonical_zh / canonical_en   规范名（林玄 = Lin Xuan）
  ├── category                       person / sect / place / technique / ...
  └── Form（表面形式：一个中文出现形式 + 它自己的英文译法 + 生效章节区间）
        ├── 林玄   → Lin Xuan            (name,   Ch.1+)
        ├── 长老   → Elder              (title,  Ch.1+)   # 时任长老
        ├── 师父   → Master             (title,  Ch.1+)   # 沈舟对他的称呼，始终有效
        └── 掌门   → Sect Leader        (title,  Ch.6+)  # 第6章接任后新增
```

关键规则：

- **称呼演变 = 同一 Entity 下新增一个 Form**，而不是修改旧译法。
  第 1 章的 `师父→Master` 和第 6 章的 `掌门→Sect Leader` 并存，
  提示词明确要求模型「译出当前句子里实际出现的那个形式，禁止把不同称呼归一」。
- **多义 surface = 同一中文词挂在不同 Entity 下的多个 Form**。
  演示里 `掌门` 有三个义项：血魔老祖（Ch.5）、玄真子（Ch.5，前任）、
  林玄（Ch.6，新任）。检索时把本章命中的全部义项都放进术语块的
  `AMBIGUOUS` 区，并给出上下文支持词，由模型按句消歧；离线 Mock 也按句做
  共现支持度消歧。
- Form 带 `chapter_from / chapter_to` 区间与 `context_hint`，
  提示词会渲染成 `[Ch.6+]`、`[Ch.1-5]` 这样的时效标注。

术语库是 SQLite（`glossary.db`），可随时 `glossary export` 成 JSON 归档/评审。

---

## 2. 每章的处理流程

`wntrans/pipeline.py` 顺序处理章节目录（文件名需含章节号，如 `ch001.txt`、
`第012章_风云.txt`）：

1. **章节状态检查**：`chapters` 表记录每章源文件 SHA-256；已完成且哈希不变则
   跳过（断点续跑 / 幂等重跑），`--force` 强制重译。
2. **本章检索**（`select.py` + `matcher.py`）：
   - Trie 最长匹配扫出本章出现的所有已知表面形式与词频；
   - 选择分三层、按优先级入预算：
     `matched`（本章命中的词，含全部多义项）→
     `entity`（命中实体在本章区间内生效的其他称呼，如只出现「掌门」也带上
     「林玄」「师父」）→ `relation`（关系一跳，如人物所属门派）；
   - 在 `--budget-tokens`（默认 1500）和 `--max-entries`（默认 80）内贪心装入，
     超预算丢弃低优先级条目并计数；每章产出 `output/selection/chXXX.json`
     记录每条入选理由、得分、被省略数。
3. **疑似新专名预扫描**（`extractor.py`）：后缀锚定（门/宗/山/峰/剑诀/式/
   掌门/师姐/老祖/大典……）+ 姓氏人名 + 介绍模式（`少年沈舟`、`名叫X`），
   经高精度闸门过滤（人名需介绍模式/称谓直接邻接/复现证据；完整词头部长度与
   停用字检查；区间包含剪枝），产出候选清单随提示词发给模型。
4. **模型翻译**（`translators.py`）：system prompt 规定术语复用、称呼演变、
   多义消歧、新词条回传 JSON 契约；provider 可为 `mock`（离线确定性替身）或
   `openai`（任意 OpenAI 兼容 `/chat/completions` 端点，标准库 urllib，
   支持 JSON mode 与 400 降级重试）。
5. **登记新词条**（`register.py`）：模型回传的 `new_terms` 逐条入库——
   全新表面建 Entity+Form（`auto`）；同表面同译法计复现；同表面不同译法记
   `conflict` 事件且**不覆盖**；模型给出 `entity_zh` 时直接挂为已知实体的
   新称呼/新义项。模型没回报但闸门采信的候选以 `candidate`（无译法）入审核队列。
6. **称呼共现链接 / 义项补全**：用本章文本里「称呼词 ↔ 人物名」的同小句邻接
   （间隙 ≤12 字、不跨句界/小句界/引号、排除 `X的头衔` 领属结构与对话
   说话人反例）自动把新称呼挂到人物实体，并为已存在的称呼表面补全新人物义项。
   这是高置信兜底；复杂指代以模型 `entity_zh` 和人工审核为准。
7. **复现计数 / 本章词频**写库。
8. **QA**（`qa.py`）：检查入选术语的英文译法是否在译文中落地、真实模型译文
   是否残留大量汉字、引号是否闭合；只告警不阻断。
9. **落盘**：`output/chapters/chXXX.en.txt`（译文）、
   `output/selection/chXXX.json`（检索明细）、`output/reports/chXXX.json`
   （统计与告警），并更新章节状态与事件流。

顺序处理是有意的：第 N 章登记的新词立即进入 Trie，第 N+1 章就能带上。
单章失败被捕获并标记 `failed`，不拖垮整批；修好后重跑即可（成功章自动跳过）。

---

## 3. 目录结构

```
wntrans/
  models.py        数据结构：Entity / Form / Candidate / ProposedTerm / Selection ...
  storage.py       SQLite 术语库 + 章节状态 + 事件 + 种子导入/实体合并/JSON 导出
  matcher.py       中文 Trie 最长匹配、章节号解析、句切分
  extractor.py     疑似新专名规则扫描 + 高精度闸门
  select.py        本章条目检索、预算贪心、术语块（glossary block）渲染
  prompt.py        翻译 system/user 提示词与模型 JSON 宽容解析
  translators.py   MockTranslator（离线）/ OpenAICompatibleTranslator（真实端点）
  mocklang.py      Mock 的确定性译法/拼音/叙述短语表（仅测试与演示）
  register.py      新词条登记、冲突记录、称呼邻接链接、多义义项补全
  qa.py            译文一致性轻量检查
  pipeline.py      章节发现与逐章编排
  cli.py           命令行：demo / run / scan / glossary ...
  demo_data.py     内置十章武侠演示语料（师父→掌门演变 + 两派掌门消歧 + 新招式）
tests/test_pipeline.py   16 个离线测试
scripts/make_demo.py     只生成演示章节文本
scripts/run_demo.sh      一键演示
examples/               演示章节（chapters/）；运行后生成 state/ 与 output/
```

---

## 4. 快速开始

```bash
# 无需安装任何依赖（Python 3.10+）
python3 -m wntrans demo
# 或：bash scripts/run_demo.sh
```

`demo` 会：生成 `examples/chapters/ch001..ch010.txt` → 用 Mock 模型跑完整十章
→ 打印每章检索/登记统计 → 打印术语库演变树 → 输出到 `examples/output/` 与
`examples/state/glossary.db`。

看关键结果：

```bash
# 术语演变树（林玄同时有 林玄/长老/师父/掌门 四个形式）
python3 -m wntrans glossary tree --db examples/state/glossary.db

# 第 7 章译文：同一章里 Sect Leader（掌门）与 Master（师父）并存
cat examples/output/chapters/ch007.en.txt
# 第 8 章：Bloodfiend Sect Sect Leader Bloodfiend Patriarch 与
#          Qingyun Sect Sect Leader Lin Xuan 同场消歧
cat examples/output/chapters/ch008.en.txt

# 每章为什么选了这些条目
cat examples/output/selection/ch006.json
```

跑测试：

```bash
python3 -m unittest discover -s tests -v
```

---

## 5. 接真实大模型

支持任何 OpenAI 兼容 Chat Completions 端点（OpenAI、DeepSeek、通义、Kimi、
本地 vLLM / Ollama 等），用环境变量配置：

```bash
export WN_LLM_API_KEY="sk-..."          # 也兼容 OPENAI_API_KEY
export WN_LLM_BASE_URL="https://api.deepseek.com/v1"   # 可选，默认 OpenAI
export WN_LLM_MODEL="deepseek-chat"      # 可选，默认 gpt-4o-mini

python3 -m wntrans run \
  --chapters ./chapters \
  --db ./glossary.db \
  --out ./output \
  --provider openai \
  --budget-tokens 1500
```

`--provider auto`（默认）在检测到 API key 时用真实端点，否则回落 Mock，
方便在没有密钥的环境里先验证流水线。也可用 `--model/--base-url/--api-key`
命令行覆盖。客户端会请求 `response_format=json_object`；端点不支持时（HTTP 400
且报错含 `response_format`）自动去掉该参数重试一次。

模型契约见 `wntrans/prompt.py`：返回
`{"translation": "...", "new_terms": [{"zh","en","category","form_type",
"entity_zh","note"}], "notes": ""}`。`entity_zh` 是把新称呼挂到已知人物的
关键字段（例如第 6 章模型应回传 `{"zh":"掌门","en":"Sect Leader",
"entity_zh":"林玄","form_type":"title"}`）。

想接自有 SDK / 其他协议，只需实现 `translators.Translator` 协议
（`translate(*, chapter_no, text, selection, candidates) -> TranslationResult`）
并在 `build_translator` 注册。

---

## 6. 术语库维护工作流（工作室日常）

自动登记的条目一律是 `auto`（机器提议）或 `candidate`（规则发现、尚无译法），
不直接当作权威。建议流程：

```bash
# 1) （可选）先只做全量候选扫描，人工先审术语再翻译
python3 -m wntrans scan --chapters ./chapters --db ./glossary.db

# 2) 查看待审条目 / 冲突
python3 -m wntrans glossary list  --db ./glossary.db --status auto
python3 -m wntrans glossary list  --db ./glossary.db --status candidate
python3 -m wntrans glossary conflicts --db ./glossary.db

# 3) 确认译法（可同时补英文）；确认后状态变 confirmed，检索加权
python3 -m wntrans glossary approve 12 --db ./glossary.db --en "Lin Xuan"
python3 -m wntrans glossary reject 13 --db ./glossary.db     # 噪声，不再参与检索

# 4) 人工补种子术语（开书前的设定集/术语表）
python3 -m wntrans glossary add --zh 林玄 --en "Lin Xuan" --category person
python3 -m wntrans glossary add --zh 掌门 --en "Sect Leader" \
    --type title --entity-zh 林玄 --from-ch 6 --hint "接任青云门掌门后"

# 5) 归并自动产生的临时实体（如「小子」其实就是沈舟）
python3 -m wntrans glossary merge --db ./glossary.db --src 小子 --dst 沈舟

# 6) 导出 JSON 做版本化评审 / 备份
python3 -m wntrans glossary export --db ./glossary.db --out glossary.json
```

种子文件格式（也可用 `GlossaryStore.import_seed` 导入）：

```json
{
  "entities": [
    {
      "zh": "林玄", "en": "Lin Xuan", "category": "person",
      "forms": [
        {"zh": "林玄", "en": "Lin Xuan", "type": "name"},
        {"zh": "师父", "en": "Master", "type": "title", "from": 1},
        {"zh": "掌门", "en": "Sect Leader", "type": "title", "from": 6,
         "hint": "第6章接任青云门掌门"}
      ]
    }
  ]
}
```

维护原则（对应题目的关键约束）：

- **不要把一个人物的所有称呼改成同一个英文**。`师父` 和 `掌门` 是两个 Form，
  各自译法、各自章节区间；叙事需要时两个称呼可以在同一章并存（演示第 7、10 章）。
- **同一个中文词的不同义项不要互相覆盖**：`掌门` 下可以有林玄、玄真子、
  血魔老祖多个 Form；提示词的 AMBIGUOUS 区会让模型按上下文选择。
- 审核时重点看 `conflicts` 事件与 `auto` 条目；`rejected` 条目立即退出检索。
- 术语库 JSON 导出建议纳入工作室的版本管理，`glossary.db` 本身是运行状态。

---

## 7. 几百章规模的工程建议

- **顺序翻译 + 即时登记**保证术语随剧情生长；单章失败不影响批次，重跑只补失败章。
- 若要并行提速：可以按「卷」分片，每片用共享术语库的快照；或先跑
  `scan` + 人工/模型批量审校形成 `confirmed` 种子库，再并行翻译
  （已 confirmed 的条目稳定，跨 worker 用 SQLite 或导出 JSON 分发均可）。
- 每章的 `selection/chXXX.json` 是可审计的「本章带了哪些词、为什么」记录，
  适合做质检；`reports/chXXX.json` 的 `warnings` 可接入人工复核队列。
- token 预算按模型上下文调整 `--budget-tokens`；条目很多时优先保证
  `matched` 层，`entity/relation` 层先被裁剪（代码里 tier 顺序即优先级）。
- 章节文件统一命名 `ch%04d.txt` 可获得最稳的章节号；也支持 `第N章`、
  `chapter N`。

## 8. 已知边界（诚实说明）

- `extractor.py` 的规则扫描是**高召回提示器**，中文人名识别不可能完美；
  生产路径里真正的 NER/新词条发现由翻译模型完成（提示词强制回传
  `new_terms`），规则结果只是防漏与离线兜底。规则误报会进入 `auto/candidate`
  审核队列，不会覆盖人工确认条目。
- `register.py` 的邻接链接是高置信启发式（同小句、直接相邻、排除对话与领属）；
  跨句指代、对话中说话人/称呼对象反转等复杂情况可能链错，已通过事件留痕，
  用 `glossary merge` / `add --entity-zh` 修正即可；真实模型回传 `entity_zh`
  时优先采用模型判断。
- `MockTranslator` 是确定性测试替身（短语替换 + 拼音兜底），**译文质量不代表
  生产效果**；它的价值是让整条机制（检索、登记、演变、消歧、幂等、CLI）
  可离线、可重复、可测试。接入真实模型后，译文质量由所选模型与提示词决定。
- QA 目前是轻量字符串/残留检查，不做语义对齐；工作室可在此基础上加
  回译校验、术语命中率统计或人工抽检流程。
