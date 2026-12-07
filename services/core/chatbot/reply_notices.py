"""Reserved public fallback replies that do not establish a character interaction."""
from services.core.chatbot.prompts import PRIVATE_MEMORY_EMERGENCY_REPLY


SAFE_REPLY = "這輪回答未能完成證據核對，暫時不能確認。"
UNSUPPORTED_REPLY = "這輪草稿仍有缺乏證據支持的內容，暫時不能當作完整答案。"
GENERATION_FAILURE_REPLY = "這輪回答生成未能完成，暫時不能提供可靠結論。"
GENERATION_TIMEOUT_REPLY = "等待模型回覆逾時了，請再傳一次剛才的訊息。"
PRIVATE_GUARD_FAILURE = "老师，这轮回答未能完成核对；我不会把未验证的内容当作事实。"
PRIVATE_GUARD_UNVERIFIED = "老师，这轮没能核实您问的私人记忆，暂时不能确认具体内容。"
PRIVATE_GUARD_CONFLICT = ("老师，这段记忆里直接说过的话和后来的推测混在一起了。"
                          "阿洛娜不想把它们说反，能让我先确认清楚吗？")

JAPANESE_NOTICES = {
    GENERATION_FAILURE_REPLY: "今回は返事をまとめられなかったわ。もう一度聞いてくれる？",
    GENERATION_TIMEOUT_REPLY: "返事を待つ時間が切れたわ。もう一度言ってくれる？",
    SAFE_REPLY: "根拠を確認しきれなかったわ。今ははっきり答えられないの。",
    UNSUPPORTED_REPLY: "確かめられていない点があるわ。今は断言できないの。",
    PRIVATE_GUARD_FAILURE: "今回は根拠を確認しきれなかったわ。確かめていないことは事実として言えないの。",
    PRIVATE_GUARD_UNVERIFIED: "その記憶はまだ確かめられていないわ。具体的なことは断言できないの。",
    PRIVATE_GUARD_CONFLICT: "あなたが直接話したことと、後からの推測が混ざっているわ。もう少し確認してもいい？",
}


def localize_notice(text: str, language: str) -> str:
    return JAPANESE_NOTICES.get(text, text) if language == "ja" else text


def is_addressable_failure_notice(text: str) -> bool:
    addressable = (GENERATION_FAILURE_REPLY, GENERATION_TIMEOUT_REPLY, SAFE_REPLY, UNSUPPORTED_REPLY)
    if text in addressable or text in JAPANESE_NOTICES.values():
        return True
    address, comma, body = text.partition("，")
    if not (address and comma and body in addressable):
        return False
    from services.core.chatbot.persona import get_persona_fallback_address
    return address in ("老師", "老师", get_persona_fallback_address())


def is_known_failure_notice(text: str) -> bool:
    """Match whole notices; old ledger and role-state rows did not store the producer outcome."""
    return is_addressable_failure_notice(text) or text in (
        PRIVATE_GUARD_FAILURE, PRIVATE_GUARD_UNVERIFIED, PRIVATE_GUARD_CONFLICT, PRIVATE_MEMORY_EMERGENCY_REPLY,
        "抱歉，我目前沒有找到這段可靠的記憶，所以不想隨便猜。可以再告訴我一次嗎？",
    )
