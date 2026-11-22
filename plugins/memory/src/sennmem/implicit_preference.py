"""Retrieve owned activities, choices and their explicitly stated uses as original events."""
from __future__ import annotations

from dataclasses import dataclass, replace
import math
import re

from .dialog_recall import _QUOTES
from .preference_evidence import _family, _lexemes, _norm, _TIME, _noun, _action, preference_query


_ZH_TRANSLATE = str.maketrans("鬆週時選擇慣習圖寫來為達腦動畫樂讀書裡個這", "松周时选择惯习图写来为达脑动画乐读书里个这")
_PURPOSE_WORDS = {
    "unwind": "relax", "decompress": "relax", "destress": "relax",
    "放松": "relax", "纾压": "relax", "紓壓": "relax", "减压": "relax", "減壓": "relax",
    "表达": "express", "抒发": "express", "抒發": "express", "集中注意力": "focus", "专注": "focus", "專注": "focus",
}
_GOAL_PHRASES = {"wind down":"relax", "clear my head":"relax", "calm down":"relax",
                 "organize my thoughts":"organize thoughts", "organise my thoughts":"organize thoughts",
                 "整理想法":"organize thoughts","整理思绪":"organize thoughts","整理思緒":"organize thoughts",
                 "組織思路":"organize thoughts","组织思路":"organize thoughts","梳理思路":"organize thoughts"}
_TIME_WORDS = {"早上":"morning","早晨":"morning","晨間":"morning","晨间":"morning","清晨":"morning","晚上":"evening",
               "傍晚":"evening","晚間":"evening","晚间":"evening","周末":"weekend","每天":"daily","平日":"weekday"}
_STOP = {"i","me","my","an","the","a","own","in","on","at","to","of","for","by","with","it",
         "form","way","some","usual","usually","regularly","normal","normally","do","doing",
         "oneself","myself","herself","himself","themselves","and","self","their","his","her","every","each"}
_RECUR = r"(?:usually|normally|often|regularly|always|routinely|generally|habitually|tend to)"
_PERIOD = (r"(?:(?:every|each|most) (?:[a-z]+ ){0,1}(?:mornings?|afternoons?|evenings?|nights?|days?|weekends?|weeks?|months?|years?|"
           r"mondays?|tuesdays?|wednesdays?|thursdays?|fridays?|saturdays?|sundays?)|"
           r"on (?:weekends|mondays|tuesdays|wednesdays|thursdays|fridays|saturdays|sundays)|"
           r"(?:daily|weekly|monthly)|(?:twice|once) a (?:day|week|month|year))")
_ZPERIOD = r"(?:每(?:天|日)(?:早上|早晨|清晨|傍晚|晚上)?|每(?:晚|早|周|週|月|年)(?:末|[一二三四五六日天])?|[週周]末|平日|早上|早晨|晚上|傍晚|每逢假日)"
_LEISURE = r"(?:in (?:my|her|his|their|our) (?:spare|free|leisure) time|for fun|for pleasure|as (?:my|a) hobby|空閒時|空闲时|閒暇時|闲暇时|業餘時間|业余时间|當作消遣|当作消遣)"
_CONDITION = re.compile(r"\b(?:if|perhaps|maybe|plans? to|planning|intend|hope|wish|could|would|might|should|will|"
                        r"said|says|told|asked|wrote that|sang that|suggested|recommended|suppose|imagine|forced|had to|only once|"
                        r"last (?:week|month|year|night)|yesterday|tomorrow|once tried|tried once|for the first time|used to|meant to|"
                        r"when i was|back in (?:school|college)|as a (?:kid|child)|one time|just once|tonight)\b"
                        r"|如果|假如|可能|打算|計畫|计划|希望|將來|将来|想試|想试|不得不|被迫|昨天|昨日|明天|去年|上週|上周|那次|只試過|只试过|"
                        r"以前|曾經|曾经|轉述|转述|[說说](?:過|过)?(?:我|她|他)|告訴我|告诉我", re.I)
_NEGATIVE = re.compile(r"\b(?:never|not|no longer|don't|didn't|stopped|quit|gave up|rather not)\b|不再|再也不|從不|从不|並不|并不|沒有|没有|並非|并非", re.I)
_THIRD = re.compile(r"\b(?:she|he|they|his|her|their|him|you|your|someone|my (?:friend|sister|brother|partner|mother|father)'s)\b"
                    r"|\b[\w'-]+'s\s+|[你妳他她您]|朋友的|別人|别人", re.I)
_SPLIT = re.compile(r"[^.!?。！？；;\n]+[.!?。！？；;]*")
_WITHDRAW = re.compile(r"^(?:i (?:no longer|do not|don't|never|stopped|quit|gave up) |"
                       r"i(?:'ve| have) (?:stopped|quit|given up) |我(?:現在|现在|已經|已经|早已)?(?:不再|再也不|已停止|停止|從不|从不))(?P<value>.+)$",re.I)
_NEW = re.compile(r"\b(?:switched|switch(?:ed)? to|now (?:use|choose|do|prefer).*\binstead\b)|(?:我(?:現在|现在)?(?:改用|改以|改靠|改成|改為|改为))", re.I)
_PURPOSE = re.compile(r"\s+(?:in order to|so (?:that )?i can|as (?:a |my )?way to|to|for)\s+|"
                      r"(?:以便|用來|用来|藉此|借此|從而|从而|來|来|讓自己|让自己)")
_SET = re.compile(_LEISURE + "|" + _PERIOD + "|" + _ZPERIOD, re.I)
_HABIT = re.compile(rf"^i (?P<marker>{_RECUR}) (?P<value>.+)$",re.I)
_CONTINUE = re.compile(r"^i(?:'ve| have) been (?P<value>[a-z]+ing\b.*?)(?: for (?:years|months|weeks|[\w-]+ (?:years|months|weeks))| since .+)?$",re.I)
_HABIT_ZH = re.compile(rf"^我(?:自己)?(?P<marker>通常|一向|總是|总是|經常|经常|常常|平時|平时|習慣|习惯|一直|多年來|多年来|{_ZPERIOD})(?:都會|都会|都|會|会)?(?P<value>.+)$")
_ACTIVITY = re.compile(r"^(?:[a-z]+ing\b|my (?:habit|practice|routine) of )",re.I)
_BENEFIT = re.compile(r"^(?P<value>.+?)\s+(?P<marker>(?:helps? me|lets? me|allows? me to|gives? me a way to|"
                      r"(?:is|are) (?:a |an |my )?(?:(?:good|great|useful|effective|favorite|preferred|usual|go-to) )*"
                      r"(?:way|method|outlet) for me to))\s+(?P<goal>.+)$",re.I)
_BENEFIT_ZH = re.compile(r"^(?P<value>.+?)(?P<marker>(?:可以|能夠|能够|能|會|会)?(?:幫助我|帮助我|幫我|帮我|讓我|让我))(?P<goal>.+)$")
_WAY_ZH = re.compile(r"^(?P<value>.+?)是我(?P<goal>.+?)(?:的(?:好)?(?:方法|方式)|的途徑|的途径)$")
_GENERIC = re.compile(r"^(?:it|that|this|them|something|anything|things|doing (?:it|that)|"
                      r"他|她|這件事|这件事|這個|这个|那個|那个|這樣|这样|那樣|那样)$",re.I)
_OTHER_AGENT = re.compile(r"\b(?:because|so|while|when|that|and) (?:she|he|they|you|[a-z]+ (?:does|likes|wants|uses|thinks))\b"
                          r"|\bso (?!i\b)\w+ can\b|\b(?:help|let|allow) (?:her|him|them|you)\b|讓[他她你]|让[他她你]",re.I)
_EXTERNAL = re.compile(r"\b(?:for|help|helping|let|allow) (?:my|our|the|a) (?:friends?|family|parents?|sisters?|brothers?|"
                      r"partners?|mother|father|team|guests?|class|clients?|customers?|colleagues?|coworkers?|co-workers?|boss|supervisor)\b"
                      r"|\b(?:under orders|mandatory|required|assigned|requires? (?:it|me|us)|ordered me|obliged to|forced to|no choice)\b"
                      r"|\b(?:teach|taught|coach|encourage|remind|tell|advise) .{1,48}?\bto\b"
                      r"|送[給给]|交[給给]|替[人同朋家]|[幫帮]我(?:的)?(?:家人|姊姊|姐姐|妹妹|哥哥|弟弟|同事|朋友)|奉命|被要求|規定|规定",re.I)
_CHOICE = re.compile(r"^(?P<marker>(?:whenever|when) (?:i (?:have|get) (?:a|the) choice|i (?:can|am free to) (?:choose|pick))"
                     r"(?: between [^,;]+)?),?\s*i (?:usually |always )?(?:choose|pick|go for|opt for) (?P<value>.+)$",re.I)
_CHOICE_ZH = re.compile(r"^(?P<marker>(?:(?:兩|两|二|幾|几)種都|[兩两]者都|[兩两]種都|[兩两]種|自由)?(?:能|可以|可)?"
                        r"(?:選擇|选择|選|选)(?:擇|择)?(?:時|时|的時候|的时候))[,， ]*我(?:一向|通常|總是|总是|都會|都会|常常|會|会)?"
                        r"(?:選擇|选择|挑選|挑选|選|选|挑|拿)(?P<value>.+)$")
_CHOOSE_VERB = re.compile(r"^(?:choose|pick|opt for|go for)\s+|^(?:選擇|选择|挑選|挑选|選|选|挑|拿)")
_EN_SELF = re.compile(r"^i\s+(?P<value>[a-z][^?]*)$",re.I)
_ZH_SELF = re.compile(r"^我(?:會|会)?(?P<value>.+)$")
_SELF_ACTION = re.compile(r"^(?:am|was|have to|had to|want|wanted|hope|wish|think|believe|know|need|can|may|must|"
                          r"went|did|made|saw|took|chose|picked|bought|used|tried|liked|loved|read about|ran|swam|wrote|sang|"
                          r"flew|sat|rode|drew|drove|taught|built|had|went|knew|felt|meaning to|thinking of|hoping|considering|"
                          r"[a-z]+ed)\b|^(?:想|覺得|觉得|認為|认为|被迫|試過|试过|打算|曾|聽說|听说)",re.I)


def _clean(value):
    return value.strip(" \t\n,.!?;:'\"，。！？；：")


_UPSET = re.compile(r"\bstress(?:ed)?\b|\boverwhelmed\b|\banxious\b|\bagitated\b|\bupset\b|心[煩烦]|焦慮|焦虑|緊張|紧张|有壓力|有压力")


def _scope_tokens(value):
    return " ".join(_tokens(value))


def implicit_scope_keys(assertion):
    """Canonical, independently scoped purpose and situation for withdrawals or erasure."""
    return _scope_tokens(assertion.purpose), _scope_tokens(assertion.setting)


def _tokens(value):
    text = _norm(value).translate(_ZH_TRANSLATE)
    text = re.sub(_LEISURE," leisure ",text,flags=re.I)
    for source,en in _TIME_WORDS.items():
        text = text.replace(source.translate(_ZH_TRANSLATE)," "+en+" ")
    for phrase, replacement in _GOAL_PHRASES.items():
        text = text.replace(phrase.translate(_ZH_TRANSLATE), " " + replacement + " ")
    for src, en in _PURPOSE_WORDS.items():
        if not src.isascii():
            text = text.replace(src, " " + en + " ")
    words = re.findall(r"[a-z]+|[\u3400-\u9fff]+", text)
    return tuple(dict.fromkeys(_family(_PURPOSE_WORDS.get(w,w)) if w.isascii() else w
                               for w in words if w not in _STOP))


def _contains(required, text):
    available = _tokens(text)
    return bool(required) and all(any(t == w or (not w.isascii() and w in t) for t in available) for w in required)


def activity_key(value):
    """Comparable scoped activity, with English tense and Chinese script normalization."""
    text = _norm(value).translate(_ZH_TRANSLATE)
    text = re.sub(r"^(?:doing |do |use |using |去|用|以|靠|改用|改成|我(?:会)?)", "", text)
    return " ".join(_tokens(text))


@dataclass(frozen=True)
class ImplicitAssertion:
    kind: str
    basis: str
    value: str
    key: str
    topic: str
    purpose: str
    setting: str
    quote: str
    predicate: str
    supersedes_topic: bool = False
    start: int = -1
    end: int = -1


def _period(text):
    match = _SET.search(text)
    return match[0] if match else ""


def _separate(value):
    setting = _period(value)
    if setting:
        value = _clean(value.replace(setting,"",1))
    links = list(_PURPOSE.finditer(value))
    for link in reversed(links):
        before, after = _clean(value[:link.start()]), _clean(value[link.end():])
        if (not before or not after or _THIRD.search(after) or re.search(r"\bfor (?!me\b|myself\b)\w+$",before,re.I)
                or re.search(r"\b(?:listen(?:ing)?|refer(?:ring)?|similar|look forward)\s*$",before,re.I)):
            continue
        if link[0].strip().lower() == "for" and re.match(r"(?:[\d-]+|years?|weeks?|months?|the first time)\b",after,re.I):
            continue
        return before, after, setting
    return _clean(value), "", setting


def _assertion(kind,basis,value,goal,setting,quote,predicate,replace=False):
    value = _clean(value)
    key = activity_key(value)
    if not key or len(key) > 180 or _GENERIC.fullmatch(value) or _OTHER_AGENT.search(value):
        return None
    words = _tokens(goal)
    topic = "purpose:" + " ".join(words) if words else ("setting:" + " ".join(_tokens(setting)) if setting else "")
    return ImplicitAssertion(kind,basis,value,key,topic,goal,setting,quote,predicate, bool(replace and topic))


def _extract(clause, quote):
    if _CONDITION.search(clause) or quote.endswith(("?","？")):
        return
    if denial := _WITHDRAW.fullmatch(clause):
        target = re.sub(r"\s+(?:anymore|any more|now)$|了$","",denial["value"],flags=re.I)
        value,goal,setting = _separate(target)
        yield _assertion("withdraw","withdrawal",value,goal,setting,quote,clause[:denial.start("value")])
        return
    if (_NEGATIVE.search(clause) or _OTHER_AGENT.search(clause) or _EXTERNAL.search(clause)
            or re.search(r"\b(?:for|to help) [A-Z][a-z]+\b",clause)
            or re.search(r"\bfor (?!me\b|myself\b)(?:my \w+|\w+) to [a-z]+\b",clause,re.I)):
        return
    trigger = (re.fullmatch(r"我(?:每當|每当|只要|一)(?P<state>[^,，就]{1,12})[,，]?就(?:會|会)?(?P<value>.+)",clause)
               or re.fullmatch(r"(?P<marker>whenever|every time) i(?:'m| am| feel| get) (?P<state>[^,;]{2,45}),\s*i (?P<value>.+)",clause,re.I))
    if trigger and not _THIRD.search(trigger["value"]) and not _SELF_ACTION.search(trigger["value"]):
        yield _assertion("report","routine",trigger["value"],"",trigger["state"],quote,trigger.groupdict().get("marker") or "就")
        return
    # In Mandarin an instrumental method and its result often have no linker.
    # Only accept that construction when the second verb explicitly heads a goal.
    action = re.fullmatch(r"我(?:現在|现在|通常|一向|平時|平时)?(?P<marker>改用|改靠|改以|用|靠|藉由|借助)"
                          r"(?P<value>.+?)(?:來|来)?(?P<goal>(?:整理|組織|组织|梳理|管理|調節|调节|改善|維持|维持|保持|"
                          r"放鬆|放松|紓壓|纾压|緩解|缓解|表達|表达|集中|訓練|训练|追蹤|追踪|記錄|记录).+|放鬆|放松|紓壓|纾压)",clause)
    if action and not _THIRD.search(action["value"] + action["goal"]):
        yield _assertion("report","personal_function",action["value"],action["goal"],"",quote,action["marker"],action["marker"].startswith("改"))
        return
    subject = _CHOICE.fullmatch(clause) or _CHOICE_ZH.fullmatch(clause)
    if subject:
        value,goal,setting = _separate(subject["value"])
        yield _assertion("report","repeated_choice",value,goal,setting,quote,subject["marker"])
        return
    fn = _BENEFIT.fullmatch(clause) or _BENEFIT_ZH.fullmatch(clause) or _WAY_ZH.fullmatch(clause)
    if fn:
        value, goal = fn["value"], fn["goal"]
        if ((not value.isascii() or _ACTIVITY.match(value)) and not _THIRD.search(value + " " + goal)
                and not re.search(r"(?:[\w']+ )?(?:recommendation|advice|submission)\b",value,re.I)):
            marker = fn.groupdict().get("marker") or "是我"
            yield _assertion("report","personal_function",value,goal,_period(clause),quote,marker)
        return
    # A leading recurrent setting belongs to the same sentence as the human action.
    leading = re.match(rf"^(?P<when>{_LEISURE}|{_PERIOD}|{_ZPERIOD})\s*[,，]?\s*(?=(?:i\b|我))",clause,re.I)
    when = leading["when"] if leading else ""
    rest = clause[leading.end():] if leading else clause
    regular = _HABIT.fullmatch(rest) or _HABIT_ZH.fullmatch(rest)
    ongoing = _CONTINUE.fullmatch(rest)
    single = regular or ongoing or _EN_SELF.fullmatch(rest) or _ZH_SELF.fullmatch(rest)
    if not single:
        return
    value = single["value"]
    switched = bool(_NEW.search(rest))
    if switched:
        value = re.sub(r"^(?:now (?:use|choose) |(?:現在|现在)?(?:改用|改以|改靠|改成|改為|改为))","",value,flags=re.I)
        if m := re.search(r"\s+instead of\s+([^,.!?]+)", value,re.I):
            prior,goal,scope = _separate(m[1])
            yield _assertion("withdraw","withdrawal",prior,goal,scope,quote,m[0])
            value = value[:m.start()] + (" to " + goal if goal else "")
        value = re.sub(r"\s+instead\b","",value,flags=re.I)
    if _SELF_ACTION.search(value) or _THIRD.search(value):
        return
    activity, goal, setting = _separate(value)
    when = when or setting or (_period(regular["marker"]) if regular else "")
    if not (regular or ongoing or when or goal):
        return
    basis = "routine" if regular or when else ("ongoing" if ongoing else "personal_function")
    if regular and (select := _CHOOSE_VERB.match(activity)):
        basis, activity = "repeated_choice",activity[select.end():]
    marker = regular["marker"] if regular else (rest[:ongoing.start("value")] if ongoing else (when or rest[:single.start("value")]))
    yield _assertion("report",basis,activity,goal,when,quote,marker,switched)


def implicit_assertions(text: str) -> tuple[ImplicitAssertion,...]:
    """Return literal human evidence, never a durable like. No cross-message reconstruction."""
    raw = text.partition("[Sharing image")[0]
    def mask_quote(match):
        # Preserve a sentence boundary at the end of a quoted sentence.
        terminal = "." if re.search(r"[.!?。！？][\"'”’」』]$",match[0]) else " "
        return " " * (len(match[0])-1) + terminal
    masked = _QUOTES.sub(mask_quote,raw).replace("’","'")
    result = []
    for match in _SPLIT.finditer(masked):
        original = raw[match.start():match.end()]
        start = match.start() + len(original) - len(original.lstrip())
        end = match.start() + len(original.rstrip())
        quote = raw[start:end]
        clause = _clean(match[0])
        if clause:
            result.extend(replace(a,start=start,end=end) for a in _extract(clause, quote) if a is not None)
    return tuple(result)


@dataclass(frozen=True)
class ImplicitQuery:
    owner: str
    intent: str
    topic: str
    condition: tuple[str,...] = ()
    condition_role: str = ""
    modifiers: tuple[str,...] = ()


_OWNER = r"@"
_QUESTION_TIME = re.compile(r"\b(?:yesterday|today|tomorrow|did|was|were|will|would|might|used to|as of)\b|昨天|今日|今天|明天|曾經|曾经|剛才|刚才|上次|當時|当时",re.I)
_UNRELATED = re.compile(r"\b(?:think|feel about|say|know|meet|describe|recommend|plan|intend|wish|believe|what happened|regard)\b"
                        r"|評價|评价|覺得|觉得|認為|认为|計畫|计划|打算|希望|有何看法|怎麼看待|怎么看待",re.I)
_HOW = re.compile(r"^(?:how (?:does|do) @ (?:usually |typically |normally )?|"
                  r"what (?:does|do) @ (?:usually |typically |normally )?do (?:in order )?to |"
                  r"what (?:activities|methods|ways|practices) (?:does|do) @ (?:use|do|turn to) to )(?P<goal>[a-z][a-z '-]{1,90})$")
_ROUTINE_Q = re.compile(rf"^what (?:does|do) @ (?:(?:{_RECUR}|typically) )?do(?: (?P<scope>[^?]+))?$")
_ZH_METHOD = re.compile(r"^@(?:平常|平時|平时|通常|一般|習慣|习惯)?(?:如何|怎[麼么](?:樣|样)?|用什[麼么]方式|用哪些方法)(?P<goal>[\u3400-\u9fff]{1,25})$")
_ZH_ROUTINE = re.compile(rf"^@(?P<a>平常|平時|平时|通常|一般|習慣|习惯|{_ZPERIOD})?(?P<b>{_ZPERIOD})?(?:通常|一般)?"
                         r"(?:都會|都会|會|会|都)?(?:做|從事|从事)(?:些|點|点)?(?:什麼|什么|哪些)(?:活動|活动|事|事情)?$")


def _subject(q, speakers):
    matches = []
    for speaker in dict.fromkeys(speakers):
        name = _norm(speaker)
        if not name:
            continue
        pat = re.escape(name)
        if name[0].isascii() and name[0].isalnum():
            pat = r"(?<![a-z0-9_])" + pat
        if name[-1].isascii() and name[-1].isalnum():
            pat += r"(?![a-z0-9_])"
        if re.search(pat,q):
            matches.append((speaker,re.sub(pat,"@",q)))
    return matches[0] if len(matches)==1 else (None,None)


def implicit_query(question: str, speakers) -> ImplicitQuery | None:
    """Identify current owned methods, recurring actions or observed choices."""
    q = _norm(question).strip(" ?!？。").removesuffix("呢").removeprefix("請問").removeprefix("请问").strip()
    q = re.sub(r"^what's\b","what is",q)
    if not q or "@" in q or _TIME.search(q) or _QUESTION_TIME.search(q) or _UNRELATED.search(q):
        return None
    speakers = tuple(dict.fromkeys(speakers))
    if any(_norm(s) == "i" for s in speakers):
        q = re.sub(r"^(what (?:is|are) )my\b", r"\1i's", q)
    owner, masked = _subject(q,speakers)
    if not owner:
        return None
    choice_template = re.sub(r"(@ (?:usually |typically |often |normally )?)(?:choose|pick|opt for|go for)$",r"\1prefer",masked)
    choice_template = re.sub(r"@(?:通常|一般|平時|平时|經常|经常)?(?:會|会)?(?:挑選|挑选|選擇|选择|選|选|挑)(?=哪|什)", "@偏好", choice_template)
    explicit = preference_query(choice_template.replace("@",owner),[owner])
    if explicit:
        if explicit.strongest:
            return None
        role = explicit.condition_role
        condition = tuple(_PURPOSE_WORDS.get(t,t) for t in explicit.condition)
        if role:
            return ImplicitQuery(owner,"method" if role=="purpose" else "domain_activity",explicit.topic,condition,role,explicit.modifiers)
        action = re.search(r"\b(?:listen to|read|watch|eat|drink|play)\b|[聽听讀读看吃喝玩]", masked)
        return ImplicitQuery(owner,"domain_activity" if action else "choice",explicit.topic,modifiers=explicit.modifiers)
    if re.fullmatch(r"(?:what are @'s (?:hobbies|pastimes)|how (?:does|do) @ (?:usually )?spend (?:my|his|her|their) (?:free|spare|leisure) time|"
                    r"what (?:does|do) @ (?:usually )?do (?:for fun|in (?:my|his|her|their) (?:spare|free) time)|"
                    r"@(?:空閒|空闲|閒暇|闲暇|業餘|业余)(?:時|时|時間|时间)?(?:通常|一般)?(?:會|会)?做什[麼么]|@有(?:什麼|什么|哪些)(?:消遣|娛樂|娱乐))",masked):
        return ImplicitQuery(owner,"routine","",_tokens("in my spare time"),"setting")
    named_routine = (re.fullmatch(r"what (?:is|are) @'s (?P<scope>[a-z ]+?) (?:routine|ritual|routines|rituals|habits)", masked)
                     or re.fullmatch(r"@(?:的)?(?P<scope>[\u3400-\u9fff]{1,6})(?:慣例|惯例|習慣|习惯|例行活動|例行活动)(?:是|有)?(?:什麼|什么|哪些)",masked))
    if named_routine:
        terms = _tokens(named_routine["scope"])
        return ImplicitQuery(owner,"routine","",terms,"setting") if terms else None
    facilitated = re.fullmatch(r"(?:what|which (?:activities|methods|practices)) (?:usually |typically )?(?:helps?|allows?|enables?) @ (?:to )?(?P<goal>[a-z][a-z '-]{1,90})",masked)
    assisted = re.fullmatch(r"(?:什麼|什么|哪些(?:活動|活动|方法))(?:可以|能)?(?:[讓让]|幫助|帮助|幫|帮)@(?P<goal>[\u3400-\u9fff]{1,24})",masked)
    m = _HOW.fullmatch(masked) or _ZH_METHOD.fullmatch(masked) or facilitated or assisted
    if m:
        goal = m["goal"]
        if goal.startswith(("do ","feel ","look ","be ","get to know ","準備明天","准备明天")):
            return None
        terms = _tokens(goal)
        return ImplicitQuery(owner,"method","",terms,"purpose") if terms and len(terms)<=7 else None
    triggered = re.fullmatch(r"@(?:在)?(?P<state>[^，,]{1,10}?)(?:時|时|的時候|的时候)(?:通常|一般)?(?:都會|都会|會|会)?做(?:些)?(?:什麼|什么|哪些事)",masked)
    if triggered and triggered["state"] not in {"平","當","当"}:
        return ImplicitQuery(owner,"routine","",_tokens(triggered["state"]),"setting")
    m = _ROUTINE_Q.fullmatch(masked) or _ZH_ROUTINE.fullmatch(masked)
    if m:
        scope = (m.groupdict().get("scope") or m.groupdict().get("b") or m.groupdict().get("a") or "").strip()
        when = _period(scope)
        if scope and not when and scope not in ("平常","平時","平时","通常","一般","習慣","习惯"):
            return None
        if not when and not re.search(rf"\b(?:{_RECUR}|typically)\b|通常|一般|平時|平时|習慣|习惯|平常",masked):
            return None
        return ImplicitQuery(owner,"routine","",_tokens(when),"setting" if when else "")
    return None


def implicit_supports_query(query: ImplicitQuery, evidence: ImplicitAssertion) -> bool:
    """Check one independently verified original; speaker/scope/order remain caller responsibilities."""
    if evidence.kind != "report":
        return False
    if query.intent == "choice" and evidence.basis != "repeated_choice":
        return False
    if query.intent == "routine" and evidence.basis == "personal_function":
        return False
    if query.condition_role == "purpose" and not _contains(query.condition,evidence.purpose):
        # A recurrent response to distress is relevant context for unwinding.
        # It remains a situation-bound report and cannot establish effectiveness.
        related_setting = (query.condition == ("relax",) and evidence.basis == "routine"
                           and not evidence.purpose and bool(_UPSET.search(_norm(evidence.setting))))
        if not related_setting:
            return False
    if query.condition_role == "setting" and not _contains(query.condition,evidence.setting):
        return False
    if query.topic:
        # Only the owned activity establishes category membership. Its motive
        # and nearby turns cannot turn an unrelated act into an instance.
        target = _norm(evidence.predicate + " " + evidence.value if evidence.basis == "repeated_choice" else evidence.value)
        seat = (query.topic in {"座位","座席"} and re.search(r"(?:[靠近鄰邻向背朝][\u3400-\u9fff]{1,3}位|座位|座席)",target))
        if evidence.basis=="repeated_choice" and re.fullmatch(r"(?:a |an |my |the )[\w -]{1,30}",evidence.purpose,re.I):
            head = _norm(evidence.purpose).split()[-1]
            if _noun(query,head):
                target += " " + head
        if not (_noun(query,target) or _action(query,target) or seat):
            return False
        if query.modifiers and not _contains(query.modifiers,evidence.value):
            return False
    return True


@dataclass(frozen=True)
class ImplicitCandidate:
    anchor_id: str
    source_ids: tuple[str,...]
    session: int
    predicate: str
    raw_rank: int | None
    model_score: float | None
    basis: str
    quote: str


@dataclass(frozen=True)
class ImplicitSelection:
    query: ImplicitQuery
    candidates: tuple[ImplicitCandidate,...]
    selected: tuple[ImplicitCandidate,...]
    source_ids: tuple[str,...]
    model_pairs: int
    focused: bool

    @property
    def owner(self):
        return self.query.owner

    @property
    def intent(self):
        return self.query.intent

    @property
    def topic(self):
        return self.query.topic


def rank_implicit_evidence(question,sessions,ranked_ids,*,score_pairs=None,limit=4):
    """All authorized original turns may nominate support; raw rank is a prior, never a prerequisite."""
    if type(limit) is not int or limit<1:
        raise ValueError("limit must be a positive integer")
    sessions = [list(s) for s in sessions]
    query = implicit_query(question,(r["speaker"] for s in sessions for r in s))
    if not query:
        return None
    priority = list(ranked_ids)
    raw = {k:i for i,k in enumerate(priority,1)}
    if len(raw)!=len(priority):
        raise ValueError("Ranked source IDs must be unique")
    ids,options,retired,amended = {},[],{},{}
    for n,session in enumerate(sessions):
        for row in session:
            key = row["id"]
            if key in ids:
                raise ValueError("Original source IDs must be unique")
            pos = len(ids)
            ids[key]=pos
            if row["speaker"]!=query.owner:
                continue
            for ordinal,ev in enumerate(implicit_assertions(row["text"])):
                source_order = (pos,ordinal)
                if ev.kind=="withdraw":
                    retired[(ev.key,*implicit_scope_keys(ev))]=source_order
                    continue
                if ev.supersedes_topic:
                    amended[implicit_scope_keys(ev)]=source_order
                if implicit_supports_query(query,ev):
                    options.append((source_order,n,key,ev))
    if not raw.keys()<=ids.keys():
        raise ValueError("A ranked original falls outside the authorized collection")
    available = {}
    for pos,n,key,ev in options:
        goal, setting = implicit_scope_keys(ev)
        relevant_scopes = {("",""),(goal,""),("",setting),(goal,setting)}
        cutoff = max(max(retired.get((ev.key,g,s),(-1,-1)),amended.get((g,s),(-1,-1))) for g,s in relevant_scopes)
        if pos < cutoff:
            continue
        available.setdefault(key,(pos,n,key,ev))
    if not available:
        return None
    ranked = sorted(available.values(),key=lambda r:(raw.get(r[2],len(raw)+1),r[0]))
    # Retain one independent candidate per session before filling the pair cap.
    heads={}
    for r in ranked:
        heads.setdefault(r[1],r)
    shortlist=list(heads.values())
    head_ids={r[2] for r in shortlist}
    shortlist.extend(r for r in ranked if r[2] not in head_ids)
    shortlist=shortlist[:48]
    scores=[None]*len(shortlist)
    if score_pairs is not None:
        scores=list(score_pairs([(question,query.owner+": "+r[3].quote) for r in shortlist]))
        if len(scores)!=len(shortlist) or not all(math.isfinite(x) for x in scores):
            raise ValueError("One finite score per original is required")
    candidates=[ImplicitCandidate(key,(key,),n,ev.predicate,raw.get(key),score,ev.basis,ev.quote)
                for (_,n,key,ev),score in zip(shortlist,scores,strict=True)]
    candidates.sort(key=lambda c:(-(c.model_score or 0.),raw.get(c.anchor_id,len(raw)+1),ids[c.anchor_id]))
    distinct={}
    for item in candidates:
        distinct.setdefault(item.session,item)
    chosen=list(distinct.values())[:limit]
    chosen.extend([c for c in candidates if c not in chosen][:limit-len(chosen)])
    chosen.sort(key=lambda c:ids[c.anchor_id])
    return ImplicitSelection(query,tuple(candidates),tuple(chosen),tuple(c.anchor_id for c in chosen),
                             len(scores) if score_pairs is not None else 0,
                             bool(query.topic) and query.intent=="method"
                             and all(bool(available[c.anchor_id][3].purpose) for c in chosen))
