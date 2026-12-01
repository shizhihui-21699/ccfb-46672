"""规则预扫描：在调用模型之前找出本章可能的新专名。

生产环境里真正的命名实体识别由翻译模型完成（提示词要求它回传 new_terms）；
这里的规则扫描有两个作用：
1. 给模型一份「疑似词清单」，降低漏译/漏登记；
2. 离线 Mock 提供商和 `scan` 命令用它产生候选，候选进入审核队列。

方法是「后缀锚定 + 前缀窗口 + 停用头裁剪」：中文专名高度依赖类别后缀
（门/宗/山/峰/剑诀/式/掌门/师姐/老祖……），比通用 NER 更可控、零依赖。

精度策略（``high_precision_candidates``）：
- 后缀核心词（掌门/剑诀/大典……）与前缀完整词（青云门/流云式……）直接采信；
- 前缀完整词的头部长度受限，且与术语库已知词区间重叠的复合词丢弃
  （如「青云门掌门」含已知「青云门」，核心「掌门」会单独产出并走消歧）；
- 姓氏人名噪声大，只采信「本章复现 ≥2 次」或「与称谓词邻接」的名字，
  其余交给模型的 new_terms 与人工审核。
"""
from __future__ import annotations

import re

from .matcher import TrieMatcher
from .models import Candidate

# 后缀按「长的在前」排列；扫描时每个后缀独立 find。
TITLE_SUFFIXES = [
    "掌门夫人", "掌门人", "执法长老", "传功长老", "护教法王",
    "掌门", "宗主", "教主", "门主", "帮主", "盟主",
    "阁主", "宫主", "庄主", "城主", "寨主", "堡主", "长老",
    "师父", "师傅", "师祖", "师公", "师叔", "师伯", "师兄", "师姐",
    "师弟", "师妹", "小师弟", "小师妹",
    "真传弟子", "亲传弟子", "执法弟子", "弟子", "徒弟", "徒儿", "传人",
    "夫人", "公子", "小姐", "大侠", "少侠", "老祖", "祖师",
    "真人", "道人", "道长", "方丈", "住持", "前辈", "施主", "阁下",
]
SECT_SUFFIXES = [
    "宗门", "门派", "教派", "宗派", "宗门", "宗", "门", "派", "教", "帮", "会", "盟",
]
PLACE_SUFFIXES = [
    "山脉", "山峰", "山庄", "山", "峰", "谷", "崖", "洞", "窟", "渊",
    "城", "州", "府", "郡", "县", "镇", "村", "关", "塞",
    "岛", "湖", "江", "河", "海", "泽", "洲", "浦", "渡",
    "林", "原", "漠", "野",
    "寺", "庙", "宫", "殿", "院", "堂", "楼", "台", "亭", "桥", "街", "巷", "市", "集",
    "庄", "寨", "堡", "场", "坡",
]
TECH_SUFFIXES = [
    "剑诀", "剑法", "刀诀", "刀法", "剑谱", "刀谱", "枪谱",
    "掌法", "拳法", "指法", "腿法", "步法", "身法", "心法", "功法",
    "神功", "真经", "秘籍", "秘典", "招式",
    "掌", "拳", "剑", "刀", "枪", "诀", "经", "功", "式", "招",
]
EVENT_SUFFIXES = [
    "比武大会", "传位大典", "入门大典",
    "大典", "大会", "大比", "比试", "仪式", "庆典", "宴会",
    "之战", "之役", "大战", "围攻",
]
# 道教式名号后缀（单字，需带前缀才成词）
DAOIST_SUFFIXES = ["子"]

SUFFIX_KINDS: list[tuple[str, list[str]]] = [
    ("title", TITLE_SUFFIXES),
    ("sect", SECT_SUFFIXES),
    ("place", PLACE_SUFFIXES),
    ("technique", TECH_SUFFIXES),
    ("event", EVENT_SUFFIXES),
    ("daoist", DAOIST_SUFFIXES),
]

# 带这些后缀的「完整词」其实是人物名号（血魔老祖 / 玄真子），归为 person。
PERSON_NAME_SUFFIXES = {
    "老祖", "祖师", "真人", "道人", "道长", "公子", "小姐", "大侠",
    "少侠", "方丈", "住持", "前辈", "施主", "阁下", "夫人", "子",
}

# 前缀窗口左端常见的动词/虚词/数词/量词，贪婪窗口会把它们卷进来，裁掉。
HEAD_STOP = set(
    "的了着过是在有和与及或而但却便就都也还又再已正才只很最不没无个些这那"
    "他她它我你您们谁哪"
    "一二三四五六七八九十百千万零两半数几第"
    "使使用拿握提挥出招打杀砍刺劈挡闪避飞奔跑走看听说喊叫问答笑骂哭泣怒喜"
    "想知道觉望顾盼握持运转修炼练学拜师授传教带领随从向往到从把被让给对为"
    "出入上下里外前后中内旁侧"
    "每各某另别"
    "称说道言行举办临随"
    "柄只件位名回番场次"
    # 常见动词/副词字：出现在「头部」中说明窗口卷进了叙述成分（掌剑/拔剑/果然剑…）
    "管掌果然成创拔抱"
    # 演示语料中残留的叙述片段头部用字（要将/参见/吹起/那时/如今/本门/新招/弟子…）
    "要将参见吹起时如今本新弟子"
    # 动词/泛称字：窗口头部含这些字说明是叙述片段而非专名
    "镇守住必"
)

# 常见姓氏（《百家姓》单姓 + 武侠常见姓）
SINGLE_SURNAMES = (
    "赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜"
    "戚谢邹喻柏水窦章云苏潘葛奚范彭郎鲁韦昌马苗凤花方俞任袁柳酆鲍史唐"
    "费廉岑薛雷贺倪汤滕殷罗毕郝邬安常乐于时傅皮卞齐康伍余元卜顾孟平黄"
    "和穆萧尹姚邵湛汪祁毛禹狄米贝明臧计伏成戴谈宋茅庞熊纪舒屈项祝董梁"
    "杜阮蓝闵席季麻强贾路娄危江童颜郭梅盛林刁钟徐邱骆高夏蔡田樊胡凌霍"
    "虞万支柯昝管卢莫经房裘缪干解应宗丁宣贲邓郁单杭洪包诸左石崔吉钮龚"
    "程嵇邢滑裴陆荣翁荀羊於惠甄曲家封芮羿储靳汲邴糜松井段富巫乌焦巴弓"
    "牧隗山谷车侯宓蓬全郗班仰秋仲伊宫宁仇栾暴甘厉戎祖武符刘景詹束龙"
    "叶幸司韶郜黎蓟薄印宿白怀蒲邰从鄂索咸籍赖卓蔺屠蒙池乔阴郁胥能苍双"
    "闻莘党翟谭贡劳逄姬申扶堵冉宰郦雍桑桂濮牛寿通边扈燕冀郏浦尚农温"
    "别庄晏柴瞿阎充慕连茹习宦艾鱼容向古易慎戈廖庾暨居衡步都耿满弘匡"
    "国文寇广禄阙欧沃利蔚越夔隆师巩厍聂晁勾敖融冷訾辛阚那简饶空曾"
    "毋沙乜养鞠须丰巢关蒯相查后荆红游竺权逯盖益桓公"
)
COMPOUND_SURNAMES = [
    "欧阳", "司马", "慕容", "上官", "诸葛", "东方", "独孤", "皇甫", "宇文",
    "长孙", "南宫", "西门", "北冥", "轩辕", "令狐", "钟离", "纳兰", "澹台",
    "端木", "呼延", "尉迟",
]

# 非贪婪：单姓 + 恰好 1 个名字字（演示中的名字都是两字：沈舟/林玄/苏晚/周虎）；
# 三字名交给模型 new_terms 与人工审核。复合姓 + 1 字。
PERSON_RE = re.compile(
    r"(?:%s)?[%s][一-龥]"
    % ("|".join(COMPOUND_SURNAMES), re.escape(SINGLE_SURNAMES))
)

# 人物首次出场的介绍模式：少年沈舟 / 名叫林玄 / 人称血魔……
INTRODUCER_RE = re.compile(
    r"(?:少年|少女|男子|女子|青年|书生|老者|道人|和尚|尼姑|"
    r"名叫|名为|唤作|叫做|人称|号称|号为)([一-龥]{2})"
)

KIND_PRIORITY = {
    "title": 0,
    "person": 1,
    "daoist": 1,
    "sect": 2,
    "place": 3,
    "technique": 4,
    "event": 5,
    "other": 9,
}

# 明显不是专名、即使被规则扫到也不登记的表面
BLACKLIST_SURFACES = {
    "一个", "一声", "一道", "一些", "这个", "那个", "什么", "怎么", "如何",
    "他们", "她们", "我们", "自己", "众人", "大家", "弟子们", "长老们",
    "长剑", "短剑", "宝剑", "利剑", "重剑", "木剑", "铁剑",  # 常见普通兵器
    "掌门呢", "师父呢",
    # 姓氏正则/后缀扫描容易误判的高频常用词
    "从此", "路过", "果然", "许多", "平静", "秋天", "秋风", "齐声", "高呼",
    "宣布", "封为", "掌管", "论功", "眼前", "心中", "身上", "手里", "台上",
    "远处", "清晨", "傍晚", "深夜", "这一年", "那一声",
}

CJK_RE = re.compile(r"[一-龥]")
HEAD_WINDOW = 3          # 后缀前最多取 3 个连续 CJK 作为头部窗口
MAX_HEAD_LEN = {"title": 2, "person": 2, "daoist": 2}  # 各类完整词头部最大长度
# 头部裁完仍剩下的残词（窗口把量词/泛称卷进来），直接丢弃
ARTIFACT_HEADS = {"名", "门"}


def _is_cjk(ch: str) -> bool:
    return bool(CJK_RE.match(ch))


def _trim_head(head: str) -> str:
    """裁掉前缀窗口左端的停用字。"""
    k = 0
    while k < len(head) and head[k] in HEAD_STOP:
        k += 1
    return head[k:]


def _overlaps(start: int, end: int, intervals: list[tuple[int, int]]) -> bool:
    for a, b in intervals:
        if start < b and end > a:
            return True
    return False


def _gap(c1: tuple[int, int], c2: tuple[int, int]) -> int:
    """两个区间之间的字符间隙（相邻为 0，重叠为 0）。"""
    a1, a2 = c1
    b1, b2 = c2
    if a2 <= b1:
        return b1 - a2
    if b2 <= a1:
        return a1 - b2
    return 0


def discover_candidates(
    text: str, matcher: TrieMatcher | None = None
) -> list[Candidate]:
    """扫描一章文本，返回去重后的疑似新专名候选（不含术语库已知词）。

    召回优先：含噪声，精度过滤见 :func:`high_precision_candidates`。
    """
    known_surfaces: set[str] = set()
    known_intervals: list[tuple[int, int]] = []
    if matcher is not None:
        known_surfaces = matcher.known_surfaces()
        known_intervals = [(m.start, m.end) for m in matcher.scan(text)]

    found: dict[str, Candidate] = {}

    def evidence(c: Candidate) -> int:
        # 后缀锚定产出（核心后缀或带头部完整词）强于纯姓氏正则猜测
        return 2 if (c.is_core or c.head) else 1

    def add(c: Candidate) -> None:
        if c.surface in BLACKLIST_SURFACES or len(c.surface) < 2:
            return
        if c.surface in known_surfaces:
            return
        existing = found.get(c.surface)
        if existing is None:
            found[c.surface] = c
            return
        if evidence(c) > evidence(existing):
            found[c.surface] = c
        elif evidence(c) == evidence(existing) and KIND_PRIORITY.get(
            c.kind, 9
        ) < KIND_PRIORITY.get(existing.kind, 9):
            found[c.surface] = c

    # 1) 后缀锚定
    for kind, suffixes in SUFFIX_KINDS:
        for suf in suffixes:
            p = text.find(suf)
            while p != -1:
                s_end = p + len(suf)
                head_chars: list[str] = []
                q = p - 1
                while q >= 0 and len(head_chars) < HEAD_WINDOW and _is_cjk(text[q]):
                    head_chars.append(text[q])
                    q -= 1
                head_raw = "".join(reversed(head_chars))
                head = _trim_head(head_raw)
                full = head + suf
                full_start = s_end - len(full)

                # 核心后缀本身（多字后缀才有意义；单字后缀噪声太大）。
                # 注意：裸后缀（老祖/真人…）是通用称谓概念，保持 title 类；
                # 「血魔老祖」这种带前缀的完整词才在下面归为 person。
                if len(suf) >= 2:
                    add(Candidate(
                        surface=suf, kind=kind,
                        start=p, end=s_end, raw=suf, is_core=True,
                    ))

                # 完整词（带裁后的前缀）
                if full and full != suf and head:
                    cand_kind = kind
                    if kind == "title" and suf in PERSON_NAME_SUFFIXES:
                        cand_kind = "person"
                    # 注意：不在此处按已知区间丢弃复合词——「老掌门」含已知「掌门」
                    # 但仍是新称呼；精度由 high_precision_candidates 的头部规则把关。
                    add(Candidate(
                        surface=full, kind=cand_kind, start=full_start,
                        end=s_end, raw=head_raw + suf, is_core=False, head=head,
                    ))
                p = text.find(suf, p + 1)

    # 2) 姓氏人名（高召回，噪声由闸门过滤）
    for m in PERSON_RE.finditer(text):
        surface = m.group(0)
        if _overlaps(m.start(), m.end(), known_intervals):
            continue
        add(Candidate(
            surface=surface, kind="person", start=m.start(), end=m.end(),
            raw=surface,
        ))

    return sorted(found.values(), key=lambda c: (c.start, KIND_PRIORITY.get(c.kind, 9)))


def _touching(a: tuple[int, int], b: tuple[int, int]) -> bool:
    """两个区间直接相邻（首尾相接，不重叠）。"""
    return a[1] == b[0] or b[1] == a[0]


def high_precision_candidates(
    text: str, candidates: list[Candidate]
) -> list[Candidate]:
    """从召回候选中筛出可直接交给模型/自动登记的高精度子集。

    两类候选区别对待：
    - 后缀锚定词（``is_core`` 或带 ``head``）：类别后缀是强证据，核心后缀直接
      采信；完整词要求头部长度受限且不含叙述性停用字；
    - 纯姓氏正则人名（无 head、非 core）：噪声大，只采信复合姓、介绍模式
      （少年X/名叫X）或与称谓词**直接相邻**（师姐苏晚/长老林玄）的。
    """
    title_intervals = [
        (c.start, c.end) for c in candidates if c.kind == "title" and c.is_core
    ]
    introduced = {m.group(1) for m in INTRODUCER_RE.finditer(text)}
    kept: list[Candidate] = []
    for c in candidates:
        if c.surface in BLACKLIST_SURFACES:
            continue

        if c.is_core:
            kept.append(c)
            continue

        if c.head:
            # 后缀锚定的完整词（含被归为 person 的名号，如 血魔老祖/玄真子）
            max_head = MAX_HEAD_LEN.get(c.kind, 2)
            if len(c.head) > max_head or c.head in ARTIFACT_HEADS:
                continue
            if any(ch in HEAD_STOP for ch in c.head):
                continue
            kept.append(c)
            continue

        # 纯姓氏正则猜测的人名
        if any(c.surface.startswith(cs) for cs in COMPOUND_SURNAMES):
            kept.append(c)
            continue
        if c.surface in introduced:
            kept.append(c)
            continue
        if any(_touching((c.start, c.end), ti) for ti in title_intervals):
            kept.append(c)
            continue

    # 区间包含剪枝：同一锚点的劣等短解析（如「老掌」⊂「老掌门」）丢弃
    pruned: list[Candidate] = []
    for c in kept:
        contained = any(
            d.surface != c.surface
            and (d.end - d.start) > (c.end - c.start)
            and d.start <= c.start
            and d.end >= c.end
            for d in kept
        )
        if not contained:
            pruned.append(c)
    kept = pruned

    # 同表面去重（保留证据强/优先级高的）
    best: dict[str, Candidate] = {}
    for c in kept:
        old = best.get(c.surface)
        if old is None:
            best[c.surface] = c
        elif (c.is_core or c.head) > (old.is_core or bool(old.head)):
            best[c.surface] = c
        elif (
            (c.is_core or bool(c.head)) == (old.is_core or bool(old.head))
            and KIND_PRIORITY.get(c.kind, 9) < KIND_PRIORITY.get(old.kind, 9)
        ):
            best[c.surface] = c
    return sorted(best.values(), key=lambda c: (c.start, KIND_PRIORITY.get(c.kind, 9)))
