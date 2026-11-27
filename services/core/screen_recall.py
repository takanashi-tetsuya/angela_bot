"""Direct, local answers to explicit requests for recent observations."""
import asyncio
from datetime import datetime, timedelta
import re
import sqlite3
import unicodedata

_TIME = r"(?:刚才|刚刚|方才|稍早|之前)"
_VERB = r"(?:(?:都)?(?:正?在)?(?:做|看|忙|弄|干|写|打开)(?:了|着|过)?(?:什么|啥)|(?:正?在)?干嘛)"
_SCREEN = r"(?:(?:我的?)?(?:屏幕|画面|桌面)(?:里|上|中)?)"
_ZH = re.compile(
    rf"(?:你|妳|您)?(?:还)?(?:记不记得|记得|记得住|能想起|能回忆起)?"
    rf"(?:(?:我{_TIME}|{_TIME}(?:你(?:看到|看见)(?:的)?)?我){_VERB}|"
    rf"{_TIME}(?:你)?(?:在{_SCREEN})?(?:看到|看见)了?(?:什么|啥)|"
    rf"{_TIME}{_SCREEN}(?:显示|有)了?(?:什么|啥))(?:吗|呢|啊|呀)?"
)
_PERSON = r"(?:(?:私|わたし|僕|ぼく|俺)(?:が|は)?)"
_WHEN = r"(?:さっき|先ほど|先程|少し前)"
_JA = re.compile(
    rf"(?:{_WHEN}(?:まで)?(?:{_PERSON})?|{_PERSON}{_WHEN})(?:、)?"
    rf"(?:(?:何|なに)(?:を)?(?:して|やって|見て|読んで)(?:いた|た)|"
    rf"(?:画面に(?:は)?)?(?:何|なに)(?:が)?(?:映って|見えて)(?:いた|た))"
    rf"(?:か)?(?:覚えて(?:い?る|い?ます)|覚えてるかな|わかる|分かる)?(?:の|かな|か)?"
)
_EN = re.compile(r"(?:do you (?:still )?remember )?what (?:was i|i was) (?:doing|working on|looking at) "
                 r"(?:just (?:now|before)|a (?:moment|minute|while) ago|earlier|recently)"
                 r"|what (?:did you see|was) on my screen (?:just now|earlier|a moment ago)")
_SIMPLIFIED = str.maketrans("剛還記見螢畫裡顯麼嗎幹寫過開著憶", "刚还记见屏画里显么吗干写过开着忆")
NO_OBSERVATION = "その頃の画面について、確かめられる記憶は残っていないわ。"

_DAY_ZH = re.compile(r"(?:你|妳)?(?:还)?(?:记得|看到|看见)?(今天|昨天|前天)"
                     r"(?:你(?:看到|看见)(?:的)?)?(?:我(?:的)?)?(?:屏幕|画面|桌面)"
                     r"(?:里|上|中)?(?:都有|有|显示了?|出现了?|看到了?)?(?:些)?(?:什么|啥)(?:吗|呢)?")
_DAY_JA = re.compile(r"(今日|昨日|一昨日)の(?:私の)?(?:画面|デスクトップ)"
                     r"(?:には?|で)(?:何|なに)(?:が|を)?(?:映っていた|映ってた|見えていた|見えた|見た)(?:の|か)?")


def _day_offset(text):
    compact = re.sub(r"[\s、,]", "", unicodedata.normalize("NFKC", text)).rstrip("?!。.").translate(_SIMPLIFIED)
    match = _DAY_ZH.fullmatch(compact) or _DAY_JA.fullmatch(compact)
    if match:
        return {"今天":0, "今日":0, "昨天":1, "昨日":1, "前天":2, "一昨日":2}[match[1]]
    return None


def is_recall_request(text: str) -> bool:
    if len(text) > 140 or "\n" in text:
        return False
    if _day_offset(text) is not None:
        return True
    request = unicodedata.normalize("NFKC", text).strip().casefold().rstrip("?!。.")
    if _EN.fullmatch(" ".join(request.split())):
        return True
    compact = re.sub(r"\s+", "", request)
    compact = re.sub(r"^(?:angela|アンジェラ|安吉拉|安潔拉)[、,]?", "", compact)
    return bool(_ZH.fullmatch(compact.translate(_SIMPLIFIED)) or _JA.fullmatch(compact))


async def recall_activity(autonomy, text="") -> str:
    if autonomy is None:
        return NO_OBSERVATION
    from services.autonomy.runtime import OWNER

    try:
        offset = _day_offset(text)
        if offset is not None:
            day = datetime.fromtimestamp(autonomy.clock()).date() - timedelta(days=offset)
            observations = await asyncio.to_thread(autonomy.store.screen_activity_on, OWNER, day)
            if not observations:
                return NO_OBSERVATION
            return f"{day.month}月{day.day}日の共有画面では、" + " ".join(o.description() for o in observations)
        observed = await asyncio.to_thread(autonomy.store.recent_screen_activity, OWNER)
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
        return "今は画面についての記憶を読み出せないわ。"
    if observed is None:
        return NO_OBSERVATION
    minutes = max(0, int((autonomy.clock() - observed.observed_at) / 60))
    when = "つい先ほど" if not minutes else f"{minutes}分ほど前"
    return f"{when}の共有画面では、{observed.description()}具体的な作業内容までは分からないの。"
