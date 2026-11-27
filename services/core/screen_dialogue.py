"""Direct desktop questions answered from one consent-scoped local observation."""
import re
import unicodedata


# Match the entire conversational request. A quotation, conditional, tutorial or
# pasted code containing one of these phrases is still an ordinary chat turn.
_ZH_LOOK = r"(?:看(?:一看|看|一下|下|一眼)?|观察(?:一下)?|瞧(?:一瞧|瞧|一下)?)"
_ZH_SCREEN = r"(?:(?:我(?:的)?|当前(?:的)?|现在(?:的)?)?(?:电脑(?:的)?)?(?:桌面|屏幕|画面))"
_ZH_ACTIVITY = r"我(?:现在|目前|此刻)?(?:正在|在)?(?:(?:做|干|忙|看)(?:什么|啥)|干嘛)"
_ZH = re.compile(
    r"(?:请|麻烦)?(?:你|妳)?(?:现在)?(?:能不能|可不可以|能否|可否|可以|能)?(?:帮我)?(?:再)?"
    rf"(?:{_ZH_LOOK}(?:到|见)?{_ZH_SCREEN}(?:(?:告诉我?)?{_ZH_ACTIVITY})?|"
    rf"(?:{_ZH_LOOK}(?:出来|出|到|见)?)?{_ZH_ACTIVITY}|"
    rf"(?:{_ZH_LOOK})?{_ZH_SCREEN}上?(?:现在)?(?:有什么|是什么|显示(?:着|了)?什么|在显示什么))"
    r"(?:吗|呢|吧|呀|啊|么)?"
)
_ZH_CHARS = str.maketrans({"請":"请", "現":"现", "幫":"帮", "電":"电", "腦":"脑", "畫":"画",
                           "螢":"屏", "觀":"观", "麼":"么", "幹":"干", "甚":"什",
                           "嗎":"吗", "當":"当", "訴":"诉", "顯":"显", "來":"来", "煩":"烦", "見":"见"})
_JA_SCREEN = r"(?:(?:私|わたし|僕|ぼく|俺)の)?(?:今の|いまの|共有中の)?(?:画面|デスクトップ)"
_JA_LOOK = r"見て(?:みて|くれる|くれない|ほしい|ください|ちょうだい)?"
_JA_PERSON = r"(?:私|わたし|僕|ぼく|俺)(?:は|が)?"
_JA_ACTIVITY = rf"(?:(?:今|いま)(?:{_JA_PERSON})?|{_JA_PERSON}(?:今|いま)?)(?:何|なに)(?:を)?(?:してる|している)"
_JA = re.compile(
    rf"(?:ねえ)?(?:ちょっと)?(?:"
    rf"{_JA_SCREEN}(?:を)?{_JA_LOOK}(?:{_JA_ACTIVITY}(?:かわかる|か分かる|か教えて)?)?|"
    rf"{_JA_SCREEN}(?:に|には|で)(?:今|いま)?(?:何|なに)(?:が)?(?:映ってる|映っている|見える|ある)|"
    rf"{_JA_ACTIVITY}"
    rf"(?:か(?:わかる|分かる|見て|教えて)|と思う|の)?)(?:かな|かしら|ですか|の|よ|ね)?"
)


def asks_to_inspect(text: str) -> bool:
    if len(text) > 120 or "\n" in text:
        return False
    request = unicodedata.normalize("NFKC", text).casefold()
    request = re.sub(r"[\s、,]+", "", request).rstrip("?!。.!〜~")
    request = re.sub(r"^(?:angela|アンジェラ|安吉拉|安潔拉)", "", request)
    return bool(_ZH.fullmatch(request.translate(_ZH_CHARS)) or _JA.fullmatch(request))


_STATUS = {
    "not_shared": "今は画面を見られないわ。見せてくれるなら、「感知」から共有する範囲を選んでね。",
    "sensitive": "今の画面はプライバシー保護の対象だから、内容は確認していないわ。",
    "unavailable": "今は共有画面を読み取れなかったわ。何をしているかは分からないわ。",
    "unconfirmed": "画面を見てみたけれど、何が映っているかはっきり分からなかったわ。",
}
_REGIONS = {"chart":"グラフ", "code_editor":"コードエディター", "document":"文書のページ",
            "image":"画像", "panel":"操作パネル"}
_DETAILS = {("chart", "bars"):"棒グラフ", ("chart", "line_plot"):"折れ線グラフ",
            ("image", "photo"):"写真", ("image", "diagram"):"図解"}


async def inspect_activity(autonomy) -> str:
    if autonomy is None:
        return _STATUS["not_shared"]
    try:
        result = await autonomy.screen.inspect_now()
    except Exception:
        # A failed local inspection must never send the request to a remote model.
        return _STATUS["unavailable"]
    if result.state != "confirmed":
        return _STATUS.get(result.state, _STATUS["unavailable"])
    # Do not interpolate captured text, model descriptions, or application names.
    labels = []
    for region in sorted(result.objects, key=lambda item: item.confidence, reverse=True):
        label = _DETAILS.get((region.kind, region.appearance)) or _REGIONS.get(region.kind)
        if label and label not in labels:
            labels.append(label)
        if len(labels) == 2:
            break
    if not labels:
        return _STATUS["unconfirmed"]
    return "今の共有画面には、" + "と".join(labels) + "が見えるわ。どんな作業をしているかまでは分からないわ。"
