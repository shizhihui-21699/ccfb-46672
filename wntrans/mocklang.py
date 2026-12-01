"""离线 Mock 翻译模型的语言引擎。

真实部署时由 ``OpenAICompatibleTranslator`` 调用大模型；本模块提供一个
**确定性的测试替身**：用「人工调校的故事术语覆盖表 + 后缀译法 + 字拼音」
生成英文，并配一张叙述短语表做逐短语替换，使 demo 与测试可以离线、可重复运行。

注意：Mock 的英文质量不代表生产翻译质量，它的职责是验证流水线机制
（检索、登记、称呼演变、消歧、幂等），不是翻译本身。
"""
from __future__ import annotations

# ---------------------------------------------------------------------------
# 故事专名的「模型译法」覆盖表（Mock 模型第一次遇到时就采用这些译法并登记）
# ---------------------------------------------------------------------------
TERM_OVERRIDES: dict[str, str] = {
    # 人物
    "沈舟": "Shen Zhou",
    "林玄": "Lin Xuan",
    "苏晚": "Su Wan",
    "周虎": "Zhou Hu",
    "玄真子": "Xuanzhenzi",
    "血魔老祖": "Bloodfiend Patriarch",
    # 门派 / 地点
    "青云门": "Qingyun Sect",
    "青云山": "Qingyun Mountain",
    "栖霞峰": "Qixia Peak",
    "演武场": "Martial Arena",
    "江南小镇": "Jiangnan Town",
    "血煞门": "Bloodfiend Sect",
    "血煞谷": "Bloodfiend Valley",
    "邪功": "Evil Art",
    "青云门大殿": "Qingyun Sect Main Hall",
    "栖霞峰竹林": "Qixia Peak Bamboo Grove",
    "后山": "Back Mountain",
    "山门": "Mountain Gate",
    # 功法 / 招式 / 秘籍
    "青冥剑诀": "Qingming Sword Manual",
    "流云式": "Flowing Cloud Form",
    "惊鸿式": "Startled Swan Form",
    "血煞掌": "Bloodfiend Palm",
    "剑法": "Sword Art",
    "剑诀": "Sword Formula",
    "秘籍": "Secret Manual",
    # 称呼 / 身份
    "师父": "Master",
    "师傅": "Master",
    "掌门": "Sect Leader",
    "老掌门": "Old Sect Leader",
    "宗主": "Sect Master",
    "师姐": "Senior Sister",
    "师兄": "Senior Brother",
    "师弟": "Junior Brother",
    "师妹": "Junior Sister",
    "小师弟": "Little Junior Brother",
    "长老": "Elder",
    "执法长老": "Enforcement Elder",
    "真传弟子": "True Disciple",
    "亲传弟子": "Personal Disciple",
    "执法弟子": "Enforcement Disciple",
    "弟子": "Disciple",
    "徒弟": "Disciple",
    "老祖": "Old Ancestor",
    "真人": "Daoist Master",
    "公子": "Young Master",
    "小姐": "Young Lady",
    "大侠": "Great Hero",
    # 事件
    "传位大典": "Succession Ceremony",
    "入门大典": "Initiation Ceremony",
    "大典": "Grand Ceremony",
    "大比": "Sect Tournament",
    "小比": "Minor Tournament",
    "大会": "Grand Assembly",
    "门派": "Sect",
    "魔教": "Demonic Cult",
}

# 后缀 -> 英文（长后缀优先匹配）
SUFFIX_GLOSS: list[tuple[str, str]] = [
    ("掌门夫人", "Sect Leader's Wife"), ("执法长老", "Enforcement Elder"),
    ("传功长老", "Scripture Elder"), ("护教法王", "Protector Dharma King"),
    ("掌门人", "Sect Leader"), ("掌门", "Sect Leader"), ("宗主", "Sect Master"),
    ("教主", "Cult Leader"), ("门主", "Sect Leader"), ("帮主", "Gang Leader"),
    ("盟主", "Alliance Leader"), ("阁主", "Pavilion Master"),
    ("宫主", "Palace Master"), ("庄主", "Manor Lord"), ("城主", "City Lord"),
    ("寨主", "Fort Chief"), ("堡主", "Fort Master"), ("长老", "Elder"),
    ("师父", "Master"), ("师傅", "Master"), ("师祖", "Grand Master"),
    ("师公", "Grand Master"), ("师叔", "Martial Uncle"), ("师伯", "Martial Uncle"),
    ("师兄", "Senior Brother"), ("师姐", "Senior Sister"),
    ("师弟", "Junior Brother"), ("师妹", "Junior Sister"),
    ("小师弟", "Little Junior Brother"), ("小师妹", "Little Junior Sister"),
    ("真传弟子", "True Disciple"), ("亲传弟子", "Personal Disciple"),
    ("执法弟子", "Enforcement Disciple"), ("弟子", "Disciple"),
    ("徒弟", "Disciple"), ("徒儿", "Disciple"), ("传人", "Successor"),
    ("夫人", "Madam"), ("公子", "Young Master"), ("小姐", "Young Lady"),
    ("大侠", "Great Hero"), ("少侠", "Young Hero"), ("老祖", "Old Ancestor"),
    ("祖师", "Founding Ancestor"), ("真人", "Daoist Master"),
    ("道人", "Daoist"), ("道长", "Daoist Priest"), ("方丈", "Abbot"),
    ("住持", "Abbot"), ("前辈", "Senior"), ("施主", "Benefactor"),
    ("阁下", "Your Excellency"),
    ("宗门", "Sect"), ("门派", "Sect"), ("教派", "Cult"), ("宗派", "Sect"),
    ("宗", "Sect"), ("门", "Sect"), ("派", "Sect"), ("教", "Cult"),
    ("帮", "Gang"), ("会", "Society"), ("盟", "Alliance"),
    ("山脉", "Mountain Range"), ("山峰", "Peak"), ("山庄", "Mountain Manor"),
    ("山", "Mountain"), ("峰", "Peak"), ("谷", "Valley"), ("崖", "Cliff"),
    ("洞", "Cave"), ("窟", "Cavern"), ("渊", "Abyss"),
    ("城", "City"), ("州", "Prefecture"), ("府", "Prefecture"),
    ("郡", "Commandery"), ("县", "County"), ("镇", "Town"), ("村", "Village"),
    ("关", "Pass"), ("塞", "Frontier Pass"),
    ("岛", "Island"), ("湖", "Lake"), ("江", "River"), ("河", "River"),
    ("海", "Sea"), ("泽", "Marsh"), ("洲", "Islet"), ("浦", "Bank"), ("渡", "Ford"),
    ("林", "Forest"), ("原", "Plains"), ("漠", "Desert"), ("野", "Wilds"),
    ("寺", "Temple"), ("庙", "Temple"), ("宫", "Palace"), ("殿", "Hall"),
    ("院", "Courtyard"), ("堂", "Hall"), ("楼", "Tower"), ("台", "Terrace"),
    ("亭", "Pavilion"), ("桥", "Bridge"), ("街", "Street"), ("巷", "Alley"),
    ("市", "Market"), ("集", "Market"),
    ("庄", "Manor"), ("寨", "Stronghold"), ("堡", "Fort"),
    ("场", "Ground"), ("坡", "Slope"), ("小镇", "Town"),
    ("剑诀", "Sword Manual"), ("剑法", "Sword Art"), ("刀诀", "Blade Formula"),
    ("刀法", "Blade Art"), ("剑谱", "Sword Manual"), ("刀谱", "Blade Manual"),
    ("枪谱", "Spear Manual"), ("掌法", "Palm Art"), ("拳法", "Fist Art"),
    ("指法", "Finger Art"), ("腿法", "Leg Art"), ("步法", "Footwork"),
    ("身法", "Movement Art"), ("心法", "Heart Method"), ("功法", "Cultivation Art"),
    ("神功", "Divine Art"), ("真经", "True Scripture"), ("秘籍", "Secret Manual"),
    ("秘典", "Secret Codex"), ("招式", "Move"),
    ("掌", "Palm"), ("拳", "Fist"), ("剑", "Sword"), ("刀", "Blade"),
    ("枪", "Spear"), ("诀", "Formula"), ("经", "Scripture"), ("功", "Art"),
    ("式", "Form"), ("招", "Move"),
    ("比武大会", "Tournament"), ("传位大典", "Succession Ceremony"),
    ("入门大典", "Initiation Ceremony"), ("大典", "Grand Ceremony"),
    ("大会", "Grand Assembly"), ("大比", "Tournament"), ("比试", "Contest"),
    ("仪式", "Ceremony"), ("庆典", "Celebration"), ("宴会", "Banquet"),
    ("之战", "Battle"), ("之役", "Battle"), ("大战", "Great Battle"),
    ("围攻", "Siege"),
    ("子", "Zi"),
]

# 头部前缀单字的意义化译法（老掌门 -> Old Sect Leader）
HEAD_MEANING: dict[str, str] = {
    "老": "Old", "前": "Former", "旧": "Old", "新": "New",
    "大": "Great", "小": "Little", "内": "Inner", "外": "Outer",
    "正": "Chief", "副": "Deputy",
}

# 演示术语头部用到的汉字拼音（Mock 专用；未收录字走确定性兜底）
PINYIN: dict[str, str] = {
    "青": "qing", "云": "yun", "门": "men", "山": "shan", "沈": "shen",
    "舟": "zhou", "林": "lin", "玄": "xuan", "苏": "su", "晚": "wan",
    "周": "zhou", "虎": "hu", "真": "zhen", "子": "zi", "血": "xue",
    "煞": "sha", "魔": "mo", "老": "lao", "祖": "zu", "栖": "qi", "邪": "xie",
    "霞": "xia", "峰": "feng", "演": "yan", "武": "wu", "场": "chang",
    "江": "jiang", "南": "nan", "小": "xiao", "镇": "zhen", "冥": "ming",
    "流": "liu", "式": "shi", "惊": "jing", "鸿": "hong", "谷": "gu",
    "执": "zhi", "法": "fa", "长": "zhang", "传": "chuan", "位": "wei",
    "大": "da", "典": "dian", "秋": "qiu", "高": "gao", "深": "shen",
    "墨": "mo", "黑": "hei", "漆": "qi", "旗": "qi", "旌": "jing",
    "拍": "pai", "掀": "xian", "翻": "fan", "攻": "gong", "进": "jin",
    "杀": "sha", "惨": "can", "烈": "lie", "厮": "si", "照": "zhao",
    "影": "ying", "自": "zi", "创": "chuang", "新": "xin", "闷": "men",
    "哼": "heng", "退": "tui", "逼": "bi", "连": "lian", "夜": "ye",
    "败": "bai", "论": "lun", "功": "gong", "赏": "shang", "册": "ce",
    "封": "feng", "管": "guan", "刑": "xing", "罚": "fa", "师": "shi",
    "父": "fu", "弟": "di", "姐": "jie", "妹": "mei", "掌": "zhang",
    "宗": "zong", "主": "zhu", "剑": "jian", "诀": "jue", "谱": "pu",
    "秘": "mi", "籍": "ji", "典": "dian", "招": "zhao", "镇": "zhen",
    "后": "hou", "竹": "zhu", "林": "lin", "傍": "bang", "晚": "wan",
    "旧": "jiu", "柄": "bing", "重": "zhong", "木": "mu", "铁": "tie",
    "他": "ta", "她": "ta", "你": "ni", "我": "wo", "们": "men",
    "少": "shao", "年": "nian", "来": "lai", "去": "qu", "走": "zou",
    "跪": "gui", "拜": "bai", "收": "shou", "徒": "tu", "长": "chang",
    "老": "lao", "长": "zhang",
}


def _pinyin_head(head: str) -> str:
    syls = [PINYIN.get(ch, f"x{ord(ch) % 26:02d}") for ch in head]
    # 普通专名头部：音节连写并首字母大写（Qingyun / Qixia）
    return "".join(s.capitalize() for s in syls)


def render_mock_term(zh: str, kind: str = "other") -> str:
    """把一个中文候选词渲染成 Mock 英文译法（确定性）。"""
    if zh in TERM_OVERRIDES:
        return TERM_OVERRIDES[zh]
    # 找最长后缀
    for suf, en_suf in SUFFIX_GLOSS:
        if zh.endswith(suf) and len(zh) > len(suf):
            head = zh[: -len(suf)]
            if head in HEAD_MEANING:
                return f"{HEAD_MEANING[head]} {en_suf}"
            head_en = _pinyin_head(head)
            return f"{head_en} {en_suf}"
        if zh == suf:
            return en_suf
    # 无后缀：按人名风格拼音（姓 + 名）
    syls = [PINYIN.get(ch, f"x{ord(ch) % 26:02d}") for ch in zh]
    if kind == "person" and len(syls) >= 2:
        return syls[0].capitalize() + " " + "".join(s.capitalize() for s in syls[1:])
    return "".join(s.capitalize() for s in syls)


# ---------------------------------------------------------------------------
# 叙述短语表：Mock 用最长匹配把常见叙述短语替换成英文，产出可读的伪译文。
# 生产环境不需要这张表（真实模型直接翻译整章）。
# ---------------------------------------------------------------------------
DEFAULT_PHRASES: dict[str, str] = {
    # 章节/时间/开场
    "第一章": "Chapter 1", "第二章": "Chapter 2", "第三章": "Chapter 3",
    "第四章": "Chapter 4", "第五章": "Chapter 5", "第六章": "Chapter 6",
    "第七章": "Chapter 7", "第八章": "Chapter 8", "第九章": "Chapter 9",
    "第十章": "Chapter 10",
    "少年": "a young man", "来自": "came from", "江南小镇": "Jiangnan Town",
    "背着": "carrying on his back", "一柄": "a", "旧剑": "an old sword",
    "走了三个月": "traveled for three months", "终于": "finally",
    "来到": "arrived at", "高耸入云": "towered into the clouds",
    "山上": "on the mountain", "天下闻名": "famous throughout the world",
    "剑道大宗": "a great sword sect", "山门前": "before the Mountain Gate",
    "排着长队": "stood in a long queue", "都是": "all were", "前来": "who had come",
    "拜师": "to seek apprenticeship", "的少年": "young men",
    "跪在": "kneeled before", "整整": "a full", "一天一夜": "day and night",
    "路过": "passed by", "见他": "saw that he", "眼神坚定": "his gaze was firm",
    "便收他为徒": "and took him as a disciple", "是": "was", "的长老": "an elder of",
    "剑法高深": "his sword art was profound", "磕头行礼": "kowtowed",
    "从此": "from then on", "称": "called", "为": "as", "大声喊道": "shouted loudly",
    "微微一笑": "smiled faintly", "带他进入": "led him into", "成了": "became",
    "一名": "a",
    # 第二章
    "入门三日": "Three days after joining the sect", "把": "took", "带到": "brought to",
    "我辈练剑": "We who practice the sword", "先学": "must first learn",
    "筑基": "to lay the foundation", "说道": "said", "本门": "our sect's",
    "镇派秘籍": "guardian secret manual", "拔剑演示": "drew his sword and demonstrated",
    "剑势": "the sword momentum", "如云卷云舒": "like clouds rolling and unrolling",
    "第一式": "the first form", "名为": "was called", "重在": "the key is",
    "一个": "one", "顺": "smoothness", "字": "character", "收剑": "sheathed his sword",
    "剑要顺": "the sword must flow smoothly", "气也要顺": "the breath must flow too",
    "身旁的": "beside him,", "她是": "She was", "亲传弟子": "Personal Disciple",
    "已得真传": "had inherited the true tradition", "递给": "handed",
    "一把木剑": "a wooden sword", "接过": "took", "照着": "following",
    "轨迹": "trajectory", "一遍又一遍": "again and again", "挥剑": "swung the sword",
    # 第三章
    "有七峰": "has seven peaks", "是弟子": "where disciples", "日常修炼": "practiced daily",
    "清晨": "at dawn", "雾气未散": "the mist had not lifted", "已经": "already",
    "竹林中": "in the bamboo grove", "练剑": "practicing sword", "练了": "practiced",
    "一万遍": "ten thousand times", "剑光": "the sword light", "终于有了几分云意": "at last carried a hint of cloud",
    "走来": "walked over", "指出": "pointed out", "手腕": "wrist", "的毛病": "problem",
    "出剑时": "when striking", "腕要松": "the wrist must be loose", "力从腰起": "power rises from the waist",
    "依言调整": "adjusted as told", "果然": "sure enough", "剑势顺畅许多": "the sword flow became much smoother",
    "问道": "asked", "什么时候": "when", "能学": "could learn", "第二式": "the second form",
    "笑道": "laughed and said", "先把": "first master", "练到炉火纯青": "until it reaches perfection",
    "远处传来钟声": "a bell sounded from afar", "那是": "that was", "召集弟子": "summoning the disciples",
    "的信号": "signal",
    # 第四章
    "每年秋季": "every autumn", "都有": "held", "小比": "a minor tournament",
    "地点在": "held at", "这一年": "this year", "第一次": "for the first time",
    "参加": "took part in", "他的对手": "his opponent", "外门弟子": "outer sect disciple",
    "生得": "was", "膀大腰圆": "broad and burly", "使一柄": "wielded a",
    "重剑": "heavy sword", "一上来": "right from the start", "就是猛攻": "pressed a fierce attack",
    "带着风声": "whistling through the air", "砸下": "smashed down", "身形游走": "moved his body nimbly",
    "拆解": "defused", "三十招后": "after thirty exchanges", "抓住破绽": "seized an opening",
    "木剑轻点": "the wooden sword lightly touched", "手腕": "wrist", "手里的剑": "the sword in his hand",
    "当啷落地": "clattered to the ground", "我输了": "I lose", "倒也爽快": "was good-natured about it",
    "抱拳认输": "cupped his fists and conceded", "看台上": "on the viewing platform",
    "微微点头": "nodded slightly", "轻声道": "said softly", "这小子": "this boy",
    "已成了": "has truly mastered", "走下": "walked down", "衣袂被秋风卷起": "his sleeves stirred by the autumn wind",
    "心里却很平静": "his heart was calm",
    # 第五章
    "平静的日子": "the peaceful days", "没过多久": "did not last long", "北方": "the north",
    "传来噩耗": "brought grim news", "魔教": "the Demonic Cult", "大举扩张": "expanded aggressively",
    "亲自": "personally", "修成": "had cultivated", "邪功": "an evil art",
    "掌风过处": "where the palm wind passed", "寸草不生": "not a blade of grass survived",
    "据说": "it was said", "本是": "had originally been", "百年前": "a hundred years ago",
    "的天才": "a genius", "误入邪道": "who strayed onto the evil path", "一身": "his",
    "已到第九重": "had reached the ninth level", "连灭": "destroyed in succession",
    "三个门派": "three sects", "下一个目标": "the next target", "正是": "was none other than",
    "大殿上": "in the main hall", "长老们": "the elders", "商议对策": "deliberated on a response",
    "主张": "advocated", "加固": "strengthen", "山门": "the Mountain Gate",
    "却决定": "decided instead", "亲自写信": "to write letters personally", "联络": "to rally",
    "各门派": "the various sects", "来势汹汹": "their onslaught is fierce", "不能独自应战": "we cannot fight alone",
    "在殿外值守": "stood guard outside the hall", "听见": "heard", "三个字": "the three words",
    "握紧了手中的剑": "gripped the sword in his hand tightly",
    # 第六章
    "秋天": "autumn", "举行": "held", "传位大典": "Succession Ceremony",
    "年事已高": "was advanced in years", "要将": "was to pass", "之位": "the position",
    "传给": "to", "大典之上": "at the ceremony", "亲手": "with his own hands",
    "把": "the", "信物": "token", "交给": "handed to", "三日后": "three days later",
    "接任": "succeeded as", "自这一天起": "from that day on", "门中上下": "everyone in the sect",
    "都称他": "called him", "站在人群之中": "stood in the crowd", "望着台上的": "watched",
    "心中激动": "his heart surged", "想起": "remembered", "多年前": "years ago",
    "跪在山门前的自己": "his younger self kneeling at the Mountain Gate", "和那一声": "and that cry of",
    "典礼结束后": "after the ceremony", "走到": "walked up to", "面前": "before him",
    "拍了拍他的肩膀": "patted his shoulder", "舟儿": "Zhou'er", "以后": "from now on",
    "我是掌门": "I am the Sect Leader", "可你我师徒之情": "but the bond between master and disciple",
    "不变": "never changes", "眼圈一热": "his eyes grew warm", "躬身行礼": "bowed deeply",
    # 第七章
    "大殿之上": "in the main hall", "身份": "in his capacity", "主持": "presided over",
    "入门大典": "Initiation Ceremony", "门中弟子": "the sect disciples", "齐声高呼": "chanted in unison",
    "参见": "Greetings to", "队列最前": "at the front of the ranks", "心中却想起": "yet his mind returned to",
    "从前": "the old days", "那时": "at that time", "还是": "was still", "每日清晨": "every dawn",
    "去": "went to", "竹林": "the bamboo grove", "恭恭敬敬地": "reverently",
    "叫一声": "called out", "如今": "now", "不再只是": "was no longer only",
    "一人的": "one person's", "可在": "but in", "心里": "his heart", "永远是": "would always be",
    "这一日傍晚": "that evening", "后山": "the Back Mountain", "练剑": "practicing sword",
    "独自走来": "approached alone", "您的": "your", "又精进了": "has improved again",
    "笑道": "smiled", "你我之间": "between us", "不必": "need not", "守": "observe",
    "礼节": "formalities",
    # 第八章
    "深秋": "late autumn", "大举进攻": "launched a full-scale attack on",
    "亲自出手": "made his move in person", "掌中": "in his palm", "漆黑如墨": "jet-black as ink",
    "拍向": "struck toward", "拔出": "drew", "长剑": "long sword", "以": "with",
    "迎上": "met it head-on", "相交": "clashed", "气浪": "the shockwave",
    "掀翻了": "overturned", "演武场的旌旗": "the banners of the Martial Arena",
    "率领": "led", "执法弟子": "Enforcement Disciples", "守住": "held",
    "她如今已是": "she had by now become", "一剑挡住": "one sword blocked",
    "三名": "three", "血煞门弟子": "Bloodfiend disciples", "随": "together with",
    "出战": "went into battle", "第一次见到": "saw for the first time", "如此惨烈的厮杀": "such brutal fighting",
    "身边": "around him", "不断有弟子倒下": "disciples kept falling", "咬着牙": "gritting his teeth",
    "把": "and", "一招招": "move after move", "使出来": "brought out",
    # 第九章
    "战至酣处": "at the height of battle", "越打越急": "attacked ever more fiercely",
    "渐渐": "gradually", "落在下风": "was pushed onto the defensive", "心知": "knew in his heart",
    "不能再等": "he could wait no longer", "想起": "recalled", "从未练成的一式": "a form he had never mastered",
    "纵身跃起": "leapt into the air", "自半空": "from mid-air", "斜斜划出": "sliced diagonally down",
    "这一剑": "this sword strike", "如惊鸿照影": "like a startled swan glimpsed in water",
    "正是": "was none other than", "临阵自创的新招": "the new move he had created in battle",
    "剑光一闪": "the sword light flashed", "竟将": "actually split", "黑气": "black qi",
    "劈开": "apart", "闷哼一声": "grunted", "退了三步": "retreated three steps",
    "抓住机会": "seized the chance", "第七式": "the seventh form", "刺出": "thrust out",
    "逼退": "forced back", "众人": "the crowd", "见首脑受伤": "seeing their leader wounded",
    "无心再战": "had no heart to fight on", "连夜": "that night", "退回": "retreated to",
    "一战": "battle", "守住了山门": "had held the Mountain Gate", "可谁都知道": "but everyone knew",
    "不会就此罢休": "would not let the matter rest",
    # 第十章
    "一战": "the battle", "大败": "was heavily defeated", "声威大振": "its prestige soared",
    "以掌门之尊": "in his capacity as Sect Leader", "论功行赏": "rewarded merit",
    "守山有功": "for defending the mountain", "被册封为": "was conferred the title of",
    "掌管": "took charge of", "门中刑罚": "the sect's discipline", "临阵创招": "created a move in battle",
    "救下同门": "saved his fellow disciples", "当众宣布": "announced publicly",
    "为": "as", "从今日起": "from today onward", "跪下叩首": "knelt and kowtowed",
    "望着": "gazed at", "心中只有一个念头": "had only one thought", "要把": "to pass on",
    "师父的剑道": "Master's sword way", "一代代传下去": "generation after generation",
    "山风穿过大殿": "mountain wind swept through the hall", "吹起": "stirred", "衣袍": "robes",
    "坐在高处": "sat high above", "站在眼前": "stood before him", "这两样": "these two things",
    "都是": "were both", "沈舟的道": "Shen Zhou's Way",
    # 少量高频单字/词（谨慎，仅在最长匹配未覆盖时兜底）
    "的": " ", "了": " ", "着": " ", "在": " ", "和": "and", "与": "and",
    "也": "also", "都": "all", "便": "then", "就": "then", "却": "yet",
    "但": "but", "而": "and", "又": "again", "已": "already", "正": "just",
    "不": "not", "没": "not", "很": "very", "最": "most", "一": "one",
    "他": "he", "她": "she", "你": "you", "我": "I", "这": "this", "那": "that",
}
