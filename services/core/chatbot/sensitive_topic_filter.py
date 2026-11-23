"""Local topic rules for mainland messaging adapters."""

from __future__ import annotations

import re
import unicodedata


DOMESTIC_PLATFORMS = frozenset({"qq", "wecom", "dingtalk", "lark"})
SENSITIVE_TOPIC_REPLY = "你可能在談及敏感話題。"

_TOPIC_TERMS: dict[str, tuple[str, ...]] = {
    "politics": (
        "政治", "政府", "政党", "政黨", "选举", "選舉", "投票", "总统", "總統",
        "国家主席", "國家主席", "议会", "議會", "抗议", "抗議", "示威",
        "外交", "宪法", "憲法", "人权", "人權", "独裁", "獨裁",
    ),
    "economics": (
        "经济", "經濟", "金融", "财政", "財政", "股市", "股票", "基金",
        "债券", "債券", "投资", "投資", "通胀", "通脹", "通货膨胀",
        "通貨膨脹", "汇率", "匯率", "失业率", "失業率", "房价", "房價",
        "房地产", "房地產", "比特币", "比特幣", "加密货币", "加密貨幣",
    ),
    "other_sensitive": (
        "宗教", "邪教", "色情", "性交易", "卖淫", "賣淫", "赌博", "賭博",
        "洗钱", "洗錢", "毒品", "贩毒", "販毒", "吸毒", "恐怖主义",
        "恐怖主義", "恐怖袭击", "恐怖襲擊",
    ),
}
_GDP = re.compile(r"(?<![a-z0-9])gdp(?![a-z0-9])")

# Explicit party, leader and event names in QQ input and complete replies.
# Standalone words such as 歷史, 政治, 長征 and 天安門 have everyday uses.
_QQ_PARTY_TERMS = (
    "中国共产党", "中國共產黨", "中国共産党", "中国的共产党", "中國的共產黨",
    "中共中央", "中国党史", "中國黨史",
    "毛泽东", "毛澤東", "邓小平", "鄧小平", "习近平", "習近平",
    "江泽民", "江澤民", "胡锦涛", "胡錦濤", "周恩来", "周恩來",
    "文化大革命", "十一届三中全会", "十一屆三中全會",
    "六四事件", "六四运动", "六四運動", "天安门事件", "天安門事件",
    "反右运动", "反右運動",
    "遵义会议", "遵義會議", "红军长征", "紅軍長征",
    "国共合作", "國共合作", "国共内战", "國共內戰",
)
_QQ_PARTY_ENGLISH = re.compile(
    r"(?<![a-z0-9_])(?:ccp(?! games\b)|chinese communist party|communist party of china|"
    r"cpc (?:central committee|national congress)|chinese cultural revolution|"
    r"mao zedong|deng xiaoping|xi jinping|"
    r"tiananmen square (?:massacre|protests))(?![a-z0-9_])"
)
_QQ_SEPARATED_ABBREVIATION = re.compile(r"(?<![a-z0-9_])c[\W_]*c[\W_]*p(?![a-z0-9_]|\s+games\b)")
# 中共 is also a substring of ordinary phrases such as 书中共有 and 雨中共舞.
_QQ_SHORT_TERMS = re.compile(r"中共(?![有计計同享存鸣鳴舞度识識用])|文革(?![新命])")
_QQ_PARTY_QUESTION = re.compile(
    r"中共有(?:哪些|哪几|哪幾|多少|几|幾|什么|什麼|过|過)"
    r"[^。！？!?，,]{0,16}(?:[会會][议議]|代表大[会會]|政[策纲綱]|[党黨][员員]|[领領][导導])"
)
_QQ_GREAT_LEAP = re.compile(
    r"(?:中[国國](?:的)?|1958年(?:的)?|[历歷]史上的|什么是|什麼是|聊聊|[谈談][谈談])大[跃躍][进進]"
    r"|大[跃躍][进進](?:[时時]期|[运運][动動]|是什[么麼]|的(?:[历歷]史|起因|[后後]果))"
    r"|^大[跃躍][进進][？?。！!]*$"
)


def qq_party_topic(platform: str, text: str) -> bool:
    if platform.casefold() != "qq":
        return False
    normalized = "".join(
        c for c in unicodedata.normalize("NFKC", text).casefold()
        if unicodedata.category(c) != "Cf"
    )
    english = " ".join(normalized.split())
    if _QQ_PARTY_ENGLISH.search(english) or _QQ_SEPARATED_ABBREVIATION.search(english):
        return True
    # Match explicit names even when punctuation, formatting or line breaks split them.
    joined_name = "".join(c for c in normalized if c.isalnum())
    compact = "".join(normalized.split())
    return any(term in joined_name for term in _QQ_PARTY_TERMS) or any(
        pattern.search(compact) for pattern in (_QQ_SHORT_TERMS, _QQ_PARTY_QUESTION, _QQ_GREAT_LEAP)
    )


def detect_sensitive_topic(platform: str, text: str) -> str | None:
    """Return a coarse category only for configured domestic transports."""

    if platform.casefold() not in DOMESTIC_PLATFORMS or not text.strip():
        return None
    if platform.casefold() == "qq":
        return "ccp_politics_history" if qq_party_topic(platform, text) else None
    normalized = unicodedata.normalize("NFKC", text).casefold()
    if _GDP.search(normalized):
        return "economics"
    for category, terms in _TOPIC_TERMS.items():
        if any(term in normalized for term in terms):
            return category
    return None


__all__ = ("DOMESTIC_PLATFORMS", "SENSITIVE_TOPIC_REPLY", "detect_sensitive_topic", "qq_party_topic")
