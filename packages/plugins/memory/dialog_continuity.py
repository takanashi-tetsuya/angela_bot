"""Recognize a delivered request for elaboration; keep only its source locators."""
import re


_QUESTION = re.compile(
    r"(?:(?:could|can|would) you (?:please )?)?(?:tell me more|elaborate|say more|share more)"
    r"(?: (?:about|on) (?:that|it|this))?|what happened(?: next)?|how did (?:that|it) happen"
    r"|(?:那|那麼|那么)?(?:你|您)?(?:願意|愿意|可以|可不可以|能|能不能|能否)?"
    r"(?:再)?(?:多|詳細|详细|具體|具体)?(?:說|说|講|讲)(?:得)?(?:詳細|详细|具體|具体)?"
    r"(?:說|说|講|讲|一點|一点|一些|一點點|一点点)?(?:嗎|吗|呢)?"
    r"|(?:後來|后来)(?:發生|发生)了什[麼么](?:事|事情)?", re.I)
_DETAIL = re.compile(r"^(?:是|因[為为]|原[來来]|其實|其实|當時|当时|後來|后来|結果|结果|我(?![的們们]?(?:朋友|同事|家人)))"
                     r"|^(?:I|we|it was|it turned out|because|then|the reason)\b", re.I)
_NON_ACCOUNT = re.compile(r"[?？「」『』“”\"]|(?:假設|假设|如果|聽說|听说|換個話題|换个话题|別的事|别的事)"
                          r"|\b(?:suppose|if|heard that|someone said|on another note)\b", re.I)


def asked_for_details(reply):
    # The whole final question must ask about the preceding topic. An assistant
    # can mention or suggest a new topic in a question; such a prompt is ineligible.
    sentences = re.split(r"[.!?。！？\n]+", reply.strip())
    last = next((s.strip() for s in reversed(sentences) if s.strip()), "")
    return reply.rstrip().endswith(("?", "？")) and _QUESTION.fullmatch(last) is not None


def previous_exchange(turns, source_text):
    if len(turns) < 2 or not source_text or not _DETAIL.search(source_text.strip()):
        return None
    if _NON_ACCOUNT.search(source_text) or len(re.sub(r"[\W_]", "", source_text)) < 4:
        return None
    human, assistant = turns[-2:]
    if (human.role != "user" or assistant.role != "assistant" or not human.source_user_text
            or not asked_for_details(assistant.content)):
        return None
    return (human.message_id, assistant.message_id)
