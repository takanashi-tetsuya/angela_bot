"""Select verbatim, speaker-owned evidence for current personal tastes."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
import math
import re
import unicodedata

from .dialog_recall import _QUOTES


def _norm(s):
    return unicodedata.normalize("NFKC", s).casefold().replace("’", "'").strip()


# Nouns and verbs describe the question's domain. No candidate answer is a synonym.
_TOPICS = {
    "music": ("music|songs?|albums?|bands?|musicians?|音乐|音樂|歌曲|乐队|樂隊",
              "listen(?:ing)? to|聆?听|聆?聽"),
    "books": ("books?|reading|authors?|novels?|书籍|書籍|书|書|作者|小说|小說", "read(?:ing)?|阅讀|閱讀|阅读|读|讀"),
    "films": ("films?|movies?|cinema|电影|電影|影片", "watch(?:ing)?|观赏|觀賞|观看|觀看"),
    "food": ("foods?|cuisines?|dishes|meals?|食物|菜式|料理|美食|菜", "eat(?:ing)?|吃"),
    "drinks": ("drinks?|beverages?|饮料|飲料|饮品|飲品", "drink(?:ing)?|喝"),
    "games": ("games?|gaming|游戏|遊戲", "playing games|玩游戏|玩遊戲"),
}


def _pattern(terms):
    parts = []
    for term in terms.split("|"):
        parts.append(r"\b(?:" + term + r")\b" if term.isascii() else term)
    return re.compile("|".join(parts))


_NOUNS = {key: _pattern(pair[0]) for key, pair in _TOPICS.items()}
_ACTIONS = {key: _pattern(pair[1]) for key, pair in _TOPICS.items()}
_BROAD_NOUN = {key: _pattern(words) for key, words in {
    "music":"music|音樂|音乐", "books":"books?|reading|書籍|书籍|書|书",
    "films":"films?|movies?|cinema|電影|电影", "food":"foods?|食物|美食",
    "drinks":"drinks?|beverages?|飲料|饮料|飲品|饮品", "games":"games?|gaming|遊戲|游戏",
}.items()}
_ACTION_EN = r"listen to|read|watch|eat|drink|play"
_ATTITUDE = r"like|love|prefer|enjoy|adore"
_RELATION_EN = rf"(?:(?:{_ATTITUDE})(?: to (?:{_ACTION_EN})| (?:listening to|reading|watching|eating|drinking|playing))?|{_ACTION_EN})"
_TYPE = r"(?:(?:kinds?|types?|sorts?|genres?|styles?) of )?"
_WH = r"(?:what|which)"
_DEGREE = r"(?:(?:usually|normally|particularly|especially|really|most|generally) )?"
_PURPOSE = r"(?:as (?:a |an )?|for |to |in order to )"
_SETTING = r"(?:while |when |at |during |on )"
_TAIL = rf"(?: (?P<cue>{_PURPOSE}|{_SETTING})(?P<condition>[a-z][a-z '-]*))?"
_NP = r"(?P<topic>[a-z][a-z -]*?)"
_QUERY_EN = (
    re.compile(rf"{_WH} {_TYPE}{_NP} (?:does|do) @ {_DEGREE}(?P<act>{_RELATION_EN})(?: the most| most| best)?{_TAIL}"),
    re.compile(rf"{_WH} (?:is|are) @'s (?:favou?rite|preferred) {_TYPE}{_NP}{_TAIL}"),
    re.compile(rf"{_WH} {_TYPE}{_NP} (?:is|are) @'s (?:favou?rite|preference){_TAIL}"),
    re.compile(rf"{_WH} (?:does|do) @ {_DEGREE}(?:like to |love to |prefer to |enjoy )?(?P<act>{_ACTION_EN}|listening to|reading|watching|eating|drinking){_TAIL}"),
)
_QUERY_ZH = (
    re.compile(r"@(?:平時|平时|通常|最)?(?:喜歡|喜欢|熱愛|热爱|偏好|愛|爱)?"
               r"(?P<act>聽|听|讀|读|看|吃|喝|玩)?(?:哪些|哪種|哪种|哪類|哪类|什麼|什么)"
               r"(?:(?:類型|类型|種類|种类)的?)?(?P<topic>[\u3400-\u9fff]{0,14}?)"
               r"(?:(?P<cue>用來|用来|作為|作为|以便|用於|用于)(?P<condition>[\u3400-\u9fff]{1,14}))?"),
    re.compile(r"@(?:最喜歡|最喜欢|最愛|最爱|偏好)的(?P<topic>[\u3400-\u9fff]{1,14})是(?:哪些|哪種|哪种|什麼|什么)"),
)
_TIME = re.compile(r"\b(?:before|after|since|until|last|yesterday|formerly|as of|ago|previously|used to)\b|以前|之前|之後|之后|當時|当时|去年|上個|上个|\d")
_EN_PAST = re.compile(r"\b(?:was|were|did|had|that|she|he|they|used|asked|said)\b")
_BAD_NOUN = {"about","someone","someone's","something","one","ones","thing","things","anything","stuff","person","people","it","what","which","activity about","东西","東西","事情"}
_JOINS = re.compile(r"\b(?:and|or|with|whose|who|by|of|from|does|do|that|about|is|are|like|likes|regarding|in|for|when|during|on|at|as|to)\b")
_STOPWORDS = frozenset("a an the of form forms way ways means kind type self myself himself herself oneself themselves their his her own and or as to for".split())


@dataclass(frozen=True)
class PreferenceQuery:
    owner: str
    topic: str
    modifiers: tuple[str, ...] = ()
    condition: tuple[str, ...] = ()
    condition_role: str = ""
    # Existing callers compare the identity of the requested owner/category.
    # Degree affects ranking within that category.
    strongest: bool = field(default=False, compare=False)


def _family(word):
    """Conservative English surface normalization shared by questions and their sources."""
    if len(word) <= 3:
        return word
    if word.endswith("ies"):
        word = word[:-3] + "y"
    elif word.endswith("s") and not word.endswith(("ss","us","is")):
        word = word[:-1]
    if len(word) > 5:
        for suffix in ("ation","ing","ion","ed"):
            if word.endswith(suffix) and len(word) - len(suffix) >= 3:
                word = word[:-len(suffix)]
                if len(word) > 3 and word[-1] == word[-2] and word[-1] not in "sz":
                    word = word[:-1]
                break
    return word[:-1] if len(word) > 4 and word.endswith("e") else word


def _lexemes(text):
    words = re.findall(r"[a-z]+|[\u3400-\u9fff]+", text)
    return tuple(dict.fromkeys(_family(w) if w.isascii() else w for w in words if w not in _STOPWORDS))


def _has_terms(terms,text):
    words = _lexemes(text)
    return all((w in text if not w.isascii() else w in words) for w in terms)


def _intent(owner, noun_phrase, action, cue, qualifier):
    term = re.sub(r"(?:的)?(?:類型|类型|種類|种类)$", "", noun_phrase.strip())
    if term in _BAD_NOUN or _JOINS.search(term) or not term and not action:
        return None
    if cue:
        role = "setting" if re.fullmatch(_SETTING, cue) or cue == "時" else "purpose"
        if _EN_PAST.search(qualifier) or re.search(r"\b(?:who|does|about|or)\b",qualifier):
            return None
        if not qualifier.isascii():
            qualifier = re.sub(r"^(?:一種|一种)|(?:的)?(?:一種|一种)?(?:方式|方法)$", "", qualifier)
        condition = _lexemes(qualifier)
        if not condition or len(condition) > 5:
            return None
    else:
        role, condition = "", ()
    domains = [(topic,pattern) for topic,pattern in _NOUNS.items() if pattern.search(term)]
    if len(domains) > 1:
        return None
    if domains:
        topic, pattern = domains[0]
        # A narrower class such as 'album' still has to be evidenced. Another
        # item in the broad music domain cannot establish a favorite album.
        remaining = pattern.sub(lambda m: " " if _BROAD_NOUN[topic].fullmatch(m[0]) else m[0],term).strip().strip("的")
        modifiers = _lexemes(remaining)
    elif term:
        words = term.split()
        if len(words) > 4 or any(w in _BAD_NOUN for w in words):
            return None
        topic = words[-1]
        if (topic.isascii() and not re.fullmatch("[a-z]{3,}", topic)) or len(topic) > 16:
            return None
        modifiers = _lexemes(" ".join(words[:-1]))
    else:
        topic = next((name for name,pattern in _ACTIONS.items() if pattern.fullmatch(action)),None)
        if not topic:
            return None
        modifiers = ()
    return PreferenceQuery(owner, topic, modifiers, condition, role)


def preference_query(question: str, speakers: Iterable[str]) -> PreferenceQuery | None:
    """Resolve an explicit speaker, a taste relation, and any constraints on its object."""
    q = _norm(question).strip(" ?!？。").removesuffix("呢")
    q = re.sub(r"^what's\b", "what is", q)
    q = re.sub(r"\s+", " ", q)
    if not q or _TIME.search(q) or "@" in q:
        return None
    matches = []
    for name in dict.fromkeys(speakers):
        word = _norm(name)
        if not word:
            continue
        pattern = re.escape(word)
        if word[0].isascii() and word[0].isalnum():
            pattern = r"(?<![a-z0-9_])" + pattern
        if word[-1].isascii() and word[-1].isalnum():
            pattern += r"(?![a-z0-9_])"
        if re.search(pattern,q):
            matches.append((name,re.sub(pattern,"@",q)))
    if len(matches) != 1:
        return None
    name,template = matches[0]
    template = template.removeprefix("請問").removeprefix("请问").strip(" ,，")
    situ = re.match(r"^@(?:在)?([^，,。！？?]{1,8})[時时](?=(?:最|喜歡|喜欢|偏好|愛|爱))",template)
    if situ and situ[1] in {"平","平常"}:
        situ = None
    if situ:
        template = "@" + template[situ.end():]
    for expr in (*_QUERY_EN,*_QUERY_ZH):
        m = expr.fullmatch(template)
        if not m:
            continue
        f = m.groupdict()
        act = f.get("act") or ""
        if expr in _QUERY_ZH and not act and not re.search("喜歡|喜欢|偏好|最愛|最爱|熱愛|热爱",template):
            return None
        if situ and f.get("condition"):
            return None
        query = _intent(name,f.get("topic") or "",act,"時" if situ else f.get("cue") or "",
                        situ[1] if situ else f.get("condition") or "")
        if query is not None:
            strongest = bool(re.search(r"\bfavou?rite\b|\b(?:like|love|enjoy|prefer) (?:the )?(?:most|best)\b|"
                                       r"\bmost (?:like|love|enjoy|prefer)\b|最(?:喜歡|喜欢|愛|爱)", q))
            return replace(query, strongest=strongest)
    return None


_PRED = re.compile(
    r"\b(?:i\s+(?:(?:really|particularly|especially|personally|absolutely|generally|usually|always|often|also|love to)\s+)*"
    r"(?:like|love|prefer|enjoy|adore|listen to|read|watch|eat|drink)"
    r"|i(?:'m| am)\s+(?:(?:really|especially|particularly|quite|very) )*"
    r"(?:hooked on|into|fond of|a (?:big )?fan of|getting into)"
    r"|i(?:'ve| have) (?:always |recently |lately )?(?:been (?:getting into|listening to|reading|watching)|started (?:listening to|reading|watching)|loved|enjoyed|preferred)"
    r"|my favou?rite(?: [\w-]+){0,3}? (?:is|are)|my (?:hobby is|hobbies are|interest is|interests are))\s+"
    r"|我(?:自己|個人|个人|本身)?(?:一直|一向|特別|特别|最|非常|很|也|通常|經常|经常|習慣|习惯|愛好|爱好|平常|平時|平时)*"
    r"(?:喜歡|喜欢|熱愛|热爱|偏好|愛聽|爱听|愛看|爱看|愛吃|爱吃|愛喝|爱喝|愛讀|爱读|愛玩|爱玩|沉迷(?:於|于)?|迷上(?:了)?|最愛|最爱)"
    r"|我(?:平時|平时|經常|经常|每天|常常|通常|習慣|习惯)(?:聽|听|讀|读|看|吃|喝|玩)"
    r"|我的(?:興趣|兴趣|愛好|爱好)(?:是|包括)"
)
_NO = re.compile(r"\bi (?:(?:do not|don't|never|no longer|cannot|can't) (?:really )?(?:like|love|enjoy|prefer|stand|listen to|read|watch|eat|drink)"
                 r"|(?:used to|stopped|quit|gave up|hate|dislike|avoid)\b)|\bi(?:'m| am) (?:no longer|not) (?:into|interested in|fond of|a fan of)"
                 r"|我(?:現在|现在|已經|已经|曾經|曾经|從前|从前|以前|也|並|并|其實|其实)*(?:不再|不太|不|從不|从不|未曾|再也不)"
                 r"(?:喜歡|喜欢|愛|爱|聽|听|讀|读|看|吃|喝|玩|迷|感興趣|感兴趣)|我(?:以前|曾經|曾经)(?:喜歡|喜欢|愛|爱)|我(?:討厭|讨厌|厭惡|厌恶)")
_NONFACT = re.compile(r"\b(?:if|suppose|pretend|imagine|wish|would|might|maybe|apparently|hypothetically|joking|kidding)\b"
                      r"|\b(?:said|says|claims?|thought|thinks?|asked|wrote|quoted|told me|assum(?:e|es|ed))\b"
                      r"|如果|假如|要是|假設|假设|但願|但愿|希望|可能|想像|想象|開玩笑|开玩笑|以為|以为|說過|说过|他說|她說|她说|他说|寫道|写道|[說说](?:過|过)?我|[覺觉]得我|[認认][為为]我")
_TEMPORARY = re.compile(r"\b(?:only (?:this|that|for|at|on|once)|just (?:this|once|at (?:this|that))|one[- ]off|for (?:today|tonight|this occasion)|"
                        r"not (?:usually|normally|anymore|any more))\b|只(?:是|在|有|限)?(?:這次|这次|這一|这一|那次|今天|今日|今晚)|僅限|仅限")
_LOCAL_ONLY = re.compile(r"\b(?:today|tonight|here|there|at work|at school|in (?:class|the office)|during|"
                         r"only when|only if|yesterday|last (?:week|night|month))\b|今天|今晚|今日|昨天|昨日|上班|上課|上课|在這裡|在这里|在那裡|在那里")
_TURN_SPLIT = re.compile(r"(?<=[.!?…。！？;；])\s*|\s+[-–—]\s+|(?:,\s*|\s+)(?:but|whereas|although|while)\s+|[，,]?(?:但(?:是)?|不過|不过|然而)")
_OTHER = re.compile(r"\b(?:your|you|his|her)\b|你[的們们]?|妳[的們们]?|您[的們们]?|[他她]的")
_STOP = re.compile(r"(?:,\s*(?:and |though |which |because |so |but |yet |(?:he|she|my |they |i |you )))|"
                   r"\s+(?:and|but|because)\s+(?:i|he|she|you|they|my|their|your)\b|"
                   r"\s+and\s+[\w'-]+(?: [\w'-]+)? (?:likes|loves|enjoys|prefers|hates|drinks|listens)\b|"
                   r"[，,；;]|(?:而且|因為|因为|他覺得|她覺得|他觉得|她觉得)")
_REF = re.compile(r"^(?:listening to |reading |watching )?(?:it|them|those|these|that|this|their)\b|^(?:聽|听|讀|读|看|吃|喝|玩)?(?:他們的|他们的|它們的|它们的|那個|那个|這個|这个|那些|這些|这些|它)")
_REACTION = re.compile(r"^(?:how |the (?:fact|way) |what |to (?:see|hear) you|hearing about|not |不)"
                       r"|^that [\w'-]+ (?:is|are|has|can|plays?|performs?|enjoys?|writes?|makes?|sings?)\b")
_ANTECEDENT = re.compile(r"\b(?:been to|(?:was|lived|stayed|grew up) in|travelled to|traveled to|worked with|"
                         r"called|named|visited|visit|band|group|artist|book|restaurant|film|novel|music)\b"
                         r"|來自|来自|去了|去過|去过|叫作|叫做|樂隊|乐队|音樂|音乐|作者|這本|这本")
_HOBBY = re.compile(r"我(?:做|研究|從事|从事|學習|学习|練習|练习)([^，,。！？?!]{1,30}?)"
                    r"(?:[零〇一二兩两三四五六七八九十百數数幾几\d]+年)(?:了)?[,，]\s*(?:這|这|那)(?:一直)?是我的(?:興趣|兴趣|愛好|爱好)")
_ASK_TASTE = re.compile(r"\b(?:like|love|enjoy|prefer|favou?rite|listen to|read|eat|drink|watch)\b|喜歡|喜欢|最愛|最爱|偏好|常[聽听看看吃喝]|平[时時]")


@dataclass(frozen=True)
class _Claim:
    predicate: str
    value: str
    clause: str


def _visible(text):
    return _QUOTES.sub(" ", text.partition("[Sharing image")[0])


def _claims(text):
    visible = _visible(text)
    if _TEMPORARY.search(_norm(visible)):
        return
    for piece in _TURN_SPLIT.split(visible):
        clause = _norm(piece).strip(" ,，")
        if not clause or clause.endswith(("?", "？")) or _NONFACT.search(clause) or _NO.search(clause) or _LOCAL_ONLY.search(clause):
            continue
        if m := _HOBBY.search(clause):
            yield _Claim("是我的興趣", m.group(1), clause)
        for m in _PRED.finditer(clause):
            value = _STOP.split(clause[m.end():], maxsplit=1)[0].strip(" .!！。:：")
            if not value or _OTHER.search(value) or _REACTION.search(value):
                continue
            yield _Claim(m.group(), value, clause)


def _contains(text, value):
    return re.search(r"(?<!\w)" + re.escape(value) + r"(?!\w)", text) is not None if value.isascii() else value in text


def supports_self_interest(text: str, value: str | None = None) -> bool:
    """Whether an explicit positive first-person interest binds the literal requested value."""
    if value is not None and not _norm(value):
        return False
    possible = [c for c in _claims(text) if value is None or _contains(c.value, _norm(value))]
    for c in possible:
        if _REF.search(c.value):
            continue
        if not any(_overlaps_value(neg, c.value) or _REF.search(obj) for neg, obj in _denials(_visible(text))):
            return True
    return False


def _denials(body):
    for clause in _TURN_SPLIT.split(_norm(body)):
        if (m := _NO.search(clause)) and not _NONFACT.search(clause) and not clause.endswith(("?", "？")):
            yield clause[m.start():], clause[m.end():].strip()


def denies_self_interest(text: str, value: str | None = None) -> bool:
    """A first-person negative or retired interest in this specific literal value."""
    visible = _visible(text)
    if _TEMPORARY.search(_norm(visible)) or _LOCAL_ONLY.search(_norm(visible)):
        return False
    def canonical(target):
        target = target.strip(" .,;!?，。；！？")
        target = re.sub(r"(?:\s+(?:at all|anymore|any more)|了)$", "", target)
        return re.sub(r"^(?:the |我的)", "", target)
    for neg, target in _denials(visible):
        if neg.startswith("i used to "):
            target = re.sub(r"^(?:love|like|enjoy|prefer|listen to|read|watch|eat|drink)\s+", "", target)
        obj = canonical(_STOP.split(target, maxsplit=1)[0])
        if not obj or _OTHER.search(obj) or _REF.search(obj):
            continue
        if value is None or obj == canonical(_norm(value)):
            return True
    return False


def _overlaps_value(neg, value):
    if _contains(neg, value):
        return True
    tokens = set(re.findall(r"[a-z0-9]+", value)) - {
        "that", "this", "those", "these", "their", "the", "its", "and", "with", "when", "which", "for", "from", "some"}
    if any(len(t) > 2 and _contains(neg, t) for t in tokens):
        return True
    chinese = re.findall(r"(?=([\u3400-\u9fff]{2}))", value)
    return any(t in neg for t in chinese)


def _noun(query, text):
    pattern = _NOUNS.get(query.topic)
    return bool(pattern.search(text)) if pattern is not None else _has_terms(_lexemes(query.topic), text)


def _action(query, text):
    pattern = _ACTIONS.get(query.topic)
    return bool(pattern and pattern.search(text))


_PURPOSE_LINK = re.compile(r"\b(?:as (?:a |an )?|for |to |because (?:it |i )|so (?:that )?i |"
                           r"(?:lets?|allows?|helps?) me )|用[來来]|作[為为]|以便|用[於于]|讓我|让我")
_SETTING_LINK = re.compile(r"\b(?:while |when |during |at |on )|(?:我)?(?:在|當|当)")
_COUNTERPART = re.compile(r"\b(?:you|your|she|he|his|her|herself|himself|they|them|their)\b|[他她你妳您]")
_SOURCE_BOUNDARY = re.compile(r"[.!?。！？;；]|\b(?:but|whereas|although)\b|[，,]|\band (?:i|he|she|they|you)\b")
_CONDITION_DENIAL = re.compile(r"\b(?:not|never|except|without|unless|can't|don't)\b|不|並非|并非|除了")
_FAVORITE_PREDICATE = re.compile(r"\bmy favou?rite\b|我最(?:喜歡|喜欢|愛|爱)")
_FAVORITE_OBJECT = re.compile(r"(?P<object>[\w '’-]+?)\s+(?P<relation>(?:is|are|remains?) my favou?rite(?: [\w'-]+){0,4})[.!]?$")
_FAVORITE_OBJECT_ZH = re.compile(r"(?P<object>[\u3400-\u9fff]{1,24}?)(?P<relation>是我最(?:喜歡|喜欢|愛|爱)的[\u3400-\u9fff]{1,12})[。！]?$")
_SETTING_ZH = re.compile(r"^(我(?:在)?[\u3400-\u9fff]{1,8}[時时][,，]?\s*)(?=(?:最|喜歡|喜欢|偏好|愛|爱))")


def _rank_claims(body):
    yield from _claims(body)
    if _TEMPORARY.search(_norm(body)):
        return
    # In "The red one is my favorite notebook" the grammatical subject is the
    # choice; "my" names the owner. This is a retrieval cue, never a durable write.
    for part in _TURN_SPLIT.split(body):
        clause = _norm(part)
        setting = _SETTING_ZH.match(clause)
        if setting and not (_COUNTERPART.search(setting[1]) or _CONDITION_DENIAL.search(setting[1]) or _NONFACT.search(setting[1])):
            # Keep this scoped statement in retrieval. An activity under
            # stated conditions does not become a new unconditional durable interest.
            for claim in _claims("我" + clause[setting.end():]):
                yield _Claim(setting[1] + claim.predicate.removeprefix("我"), claim.value, clause)
        m = _FAVORITE_OBJECT.fullmatch(clause) or _FAVORITE_OBJECT_ZH.fullmatch(clause)
        if not m or _NONFACT.search(clause) or _NO.search(clause):
            continue
        obj = m["object"]
        if not (_OTHER.search(obj) or _REACTION.search(obj) or re.search(r"\b(?:not|never)\b|[不沒没]",obj)):
            yield _Claim(m["relation"],obj,clause)


def _qualifies(query, claim, body):
    """A purpose or setting must modify this person's activity in this source."""
    if not query.condition:
        return True
    text = claim.predicate + claim.value if query.condition_role == "setting" else claim.value
    # The v1 ownership parser ends a clause before 'while'. Inspect only an
    # immediately attached time phrase, keeping separate sentences and speakers out.
    if query.condition_role == "setting":
        _, found, tail = _norm(body).partition(claim.clause)
        if found and re.match(r"^\s+while\s+", tail):
            text += _SOURCE_BOUNDARY.split(tail, maxsplit=1)[0]
    else:
        # The very next sentence can unambiguously give the motive of this
        # activity, e.g. "It helps me relax." Preserve the same original turn.
        _, found, tail = _norm(body).partition(claim.clause)
        if found and re.match(r"^\s*(?:it|this|doing (?:that|this)) (?:helps?|lets?|allows?) me\b",tail):
            text += " " + _SOURCE_BOUNDARY.split(tail.strip(),maxsplit=1)[0]
    if not text.isascii() and query.condition_role == "setting":
        # 前置狀語 may occur before the self predicate without a preposition.
        setting = claim.clause.partition(claim.predicate)[0]
        if re.search(r"[時时](?:[，,]\s*)?$", setting) and _has_terms(query.condition, setting):
            return not _COUNTERPART.search(setting)
    link = _PURPOSE_LINK if query.condition_role == "purpose" else _SETTING_LINK
    for m in link.finditer(text):
        context = _SOURCE_BOUNDARY.split(text[m.end():], maxsplit=1)[0]
        if _COUNTERPART.search(context) or _CONDITION_DENIAL.search(context):
            continue
        if m.group().strip() in {"while","when"} and not re.match(r"^(?:i\b|[a-z]+ing\b|on\b|in\b|at\b)",context):
            continue
        if m.group().strip() == "to" and (not text[:m.start()].strip()
                or re.search(r"\b(?:listen(?:ed|s|ing)?|refer(?:s|red|ring)?|respond(?:s|ed|ing)?|similar)\s*$",text[:m.start()])):
            continue
        if (m.group().strip() == "for" and re.match(r"^(?!me\b|myself\b)[a-z]+ to \w",context)
                or m.group().strip() == "to" and re.search(r"\bfor (?!me\b|myself\b)[a-z]+\s+$",text[:m.start()])
                or re.match(r"^(?:help|let|allow) (?!me\b|myself\b)[a-z]+",context)):
            continue
        if _has_terms(query.condition,context):
            return True
    return False


def _matches(query, claim, body, previous):
    if not _qualifies(query, claim, body):
        return None
    own = claim.predicate + " " + claim.value
    previous_text = _norm(_visible(previous))
    prior, _, following = _norm(body).partition(claim.clause)
    prior += " " + claim.clause.partition(claim.predicate)[0]
    # Some self-reports give the general domain in an immediately following
    # anaphoric sentence, e.g. "I enjoy X. The books in that series ...".
    next_sentence = next((s.strip() for s in _TURN_SPLIT.split(following) if s.strip()), "")
    continuation = bool(re.search(r"^(?:its |their |the [\w -]+ (?:from|in|of|by) (?:that|those|the same)\b|它的|它們的|它们的)", next_sentence)
                        and _noun(query, next_sentence))
    own_domain = _noun(query, own) or _action(query, own)
    if not own_domain and any(pattern.search(own) for name, pattern in _NOUNS.items() if name != query.topic):
        return None
    pronoun = bool(_REF.search(claim.value))
    owns_modifiers = _has_terms(query.modifiers, own)
    question_context = bool(previous_text.endswith(("?", "？")) and _ASK_TASTE.search(previous_text)
                            and _noun(query, previous_text) and _has_terms(query.modifiers, previous_text))
    if not owns_modifiers:
        if not own_domain and question_context:
            return "previous_reference"
        return None
    if pronoun:
        if prior.strip() and (_noun(query, prior) or _ANTECEDENT.search(prior)):
            return "self_reference" if own_domain or _noun(query, prior) else None
        if previous_text and (_noun(query, previous_text) or (own_domain and _ANTECEDENT.search(previous_text))):
            return "previous_reference"
        return None
    if own_domain or continuation:
        return "self_report"
    # A direct reply to "Which books do you like?" binds a named item to that topic.
    if question_context:
        return "previous_reference"
    return None


def preference_supports_topic(query: PreferenceQuery, text: str, value: str | None = None) -> bool:
    """Single-turn predicate/topic support; callers bind the source's speaker separately."""
    return supports_self_interest(text, value) and any(
        (value is None or _contains(c.value, _norm(value))) and _matches(query, c, _visible(text), "")
        for c in _claims(text))


@dataclass(frozen=True)
class PreferenceCandidate:
    anchor_id: str
    source_ids: tuple[str, ...]
    session: int
    predicate: str
    raw_rank: int
    model_score: float | None


@dataclass(frozen=True)
class PreferenceSelection:
    owner: str
    topic: str
    candidates: tuple[PreferenceCandidate, ...]
    selected: tuple[PreferenceCandidate, ...]
    model_pairs: int
    explicit_favorite: bool = False

    @property
    def source_ids(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(k for item in self.selected for k in item.source_ids))


def rank_preference_evidence(
    question: str,
    sessions: Iterable[Iterable[Mapping[str, str]]],
    ranked_ids: Iterable[str],
    *,
    score_pairs: Callable[[list[tuple[str, str]]], Iterable[float]] | None = None,
    limit: int = 4,
) -> PreferenceSelection | None:
    """Return original IDs only. None means the caller must preserve its baseline packet."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")
    sessions = [list(session) for session in sessions]
    query = preference_query(question, (r["speaker"] for session in sessions for r in session))
    if query is None:
        return None
    ranked_ids = tuple(ranked_ids)
    order = {key: position for position, key in enumerate(ranked_ids, 1)}
    if len(order) != len(ranked_ids):
        raise ValueError("Ranked originals must be unique")
    locations = {}
    negatives = []
    options = []
    for n, session in enumerate(sessions):
        for j, row in enumerate(session):
            key = row["id"]
            if key in locations:
                raise ValueError("Original IDs must be unique within the authorized collection")
            locations[key] = row
            if row["speaker"] != query.owner:
                continue
            body = _visible(row["text"])
            prev = session[j - 1] if j else None
            background = _visible(prev["text"]) if prev else ""
            for neg, obj in _denials(body):
                if _action(query, neg) or _noun(query, neg) or (_REF.search(obj) and _noun(query, _norm(background))):
                    return None
                negatives.append(neg)
            if key not in order:
                continue
            matches = []
            for c in _rank_claims(body):
                mode = _matches(query, c, body, background)
                if mode:
                    ids = (prev["id"], key) if mode == "previous_reference" else (key,)
                    matches.append((order[key], key, n, ids, c))
            if matches:
                best = max(matches, key=lambda item: bool(query.strongest and _FAVORITE_PREDICATE.search(item[-1].predicate)))
                options.append(best)
    if not order.keys() <= locations.keys():
        raise ValueError("A ranked original falls outside the authorized collection")
    if not options or any(_overlaps_value(neg, c.value) for _, _, _, _, c in options for neg in negatives):
        return None
    # An explicit scoped favorite takes priority before either the 48-pair cap
    # or relevance reranking can displace it with incidental personal likes.
    explicit_favorite = False
    if query.strongest:
        exact = [option for option in options if _FAVORITE_PREDICATE.search(option[-1].predicate)]
        explicit_favorite = bool(exact)
        options = exact or options
    options.sort(key=lambda item: item[0])
    options = options[:48]
    scores = [None] * len(options)
    if score_pairs is not None:
        pairs = [(question, "\n".join(locations[k]["speaker"] + ": " + _visible(locations[k]["text"]) for k in ids))
                 for _, _, _, ids, _ in options]
        scores = list(score_pairs(pairs))
        if len(scores) != len(options) or not all(math.isfinite(s) for s in scores):
            raise ValueError("One finite relevance score per candidate is required")
    ranked = [PreferenceCandidate(key, ids, n, c.predicate.strip(), rank, s)
              for (rank, key, n, ids, c), s in zip(options, scores, strict=True)]
    if score_pairs is not None:
        ranked.sort(key=lambda item: (-item.model_score, item.raw_rank))
    chosen = []
    seen = set()
    for item in ranked:
        if item.session not in seen:
            chosen.append(item)
            seen.add(item.session)
        if len(chosen) == limit:
            break
    if len(chosen) < limit:
        remaining = [item for item in ranked if item not in chosen]
        chosen.extend(remaining[:limit - len(chosen)])
    return PreferenceSelection(query.owner, query.topic, tuple(ranked), tuple(chosen),
                               len(scores) if score_pairs else 0, explicit_favorite)
