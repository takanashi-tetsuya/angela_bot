"""Local desktop questions about the character's own choices and recorded wishes."""
import re
import unicodedata

from services.mind.capabilities import motion_label


_ZH_ABILITY = (
    r"(?:你|妳)(?:自己)?(?:現在|现在|目前)?(?:都|還|还)?(?:能|可以|會|会)(?:做|用)?(?:些)?(?:什[麼么]|甚麼|哪些)(?:事|事情|功能)?|"
    r"(?:你|妳)(?:自己)?(?:現在|现在|目前)?有(?:什[麼么]|哪些)(?:選項|选项|能力|功能)(?:可以選|可以选)?"
)
_ZH_WANT = (
    r"(?:(?:如果|要是)我(?:可以|能)?(?:幫|帮)(?:你|妳)(?:加|新增)(?:一[個个項项])?功能[,， ]*)?"
    r"(?:那)?(?:你|妳)(?:自己)?(?:現在|现在|目前)?(?:還|还|最|比較|比较|更)?(?:最)?"
    r"(?:想要?|希望|會選|会选|想選|想选)(?:我(?:幫|帮)(?:你|妳))?"
    r"(?:擁有|拥有|能夠|能够|學會|学会|試試|试试|試|试|增加|新增|添加|加上|加|用)?"
    r"(?:哪一?[個个項项種种]|哪些|什[麼么]|甚麼)(?:樣的|样的)?(?:新)?(?:功能|能力|本領|本领|選項|选项)?"
)
_ABILITIES = re.compile(
    rf"(?:{_ZH_ABILITY})(?:呢|呀|啊)?|"
    r"(?:(?:あなた|君)(?:に|は)?(?:今)?|今(?:のあなたに|は)?)?(?:何ができる|できることは何|どんな機能がある)(?:の|かな)?|"
    r"(?:what (?:can you do|are your (?:options|capabilities|features))|which (?:features|options) do you have)(?: right now| now)?", re.I)
_WANTS = re.compile(
    rf"(?:{_ZH_WANT})(?:呢|呀|啊)?|"
    r"(?:(?:あなた|君)(?:は)?|今(?:は)?|自分で)?(?:どんな|どの|何の)(?:新しい)?(?:機能|能力)(?:を|が)?"
    r"(?:いちばん|一番)?(?:使いたい|欲しい|ほしい|試したい|追加したい)(?:の|かな)?|"
    r"(?:what|which) (?:new )?(?:features?|abilit(?:y|ies)|options?) (?:do|would) you "
    r"(?:want|like|choose|prefer)(?: me to add| to (?:have|add|try|use))?(?: most| next)?|"
    r"what would you like to be able to do", re.I)
_EXTENSION = re.compile(r"新增|添加|加上|增加|幫[你妳]加|帮[你妳]加|新功能|新しい|追加|\b(?:new|add)\b|to be able to", re.I)
_WHY = re.compile(r"(?:那)?(?:你|妳)?(?:為什麼|为什么)(?:想要這個(?:功能)?|想要这个(?:功能)?)?|"
                  r"(?:どうして|なぜ)(?:それがいい|その機能が欲しい)?(?:の)?|why(?: that one| do you want that)?", re.I)

# Match a complete modal question. A named ability in a translation request,
# a quotation, or a request for screen contents does not ask about Angela's state.
_TARGETS = {
    "screen.observe": (r"(?:看(?:得)?[見见到]|觀察|观察)(?:我(?:的)?)?(?:螢幕|屏幕|畫面|画面|桌面)",
                       r"(?:私の)?(?:共有)?(?:画面|デスクトップ)(?:が見える|を見られる|を観察できる)",
                       r"(?:see|observe|view) (?:my|the shared) (?:screen|desktop)"),
    "voice.share": (r"(?:主[動动])?(?:出[聲声]|用[語语]音|開口|开口)(?:跟我)?(?:說話|说话|分享)?",
                    r"(?:自分から)?(?:声で話せる|声を出せる|声で伝えられる)", r"(?:speak (?:to me )?(?:out loud|aloud)|share your thoughts aloud)"),
    "notebook": (r"(?:記下|记下|記住|记住)(?:自己|你自己|妳自己|你的|妳的)(?:的)?(?:想法|念頭|念头)",
                 r"(?:自分の)?(?:考え|思いつき)を(?:手帳に)?(?:残せる|書ける|覚えられる)",
                 r"(?:write down|record|remember) your (?:own )?thoughts"),
    "board.reorder": (r"(?:重排|重新排列|調整|调整)(?:展牆|展墙|展示)?(?:上)?(?:的)?(?:卡片|卡牌)(?:順序|顺序)?",
                      r"(?:展示の)?カード(?:の順番)?を並べ替えられる", r"(?:reorder|rearrange) (?:the |your )?(?:board |exhibition )?cards"),
    "chat": (r"(?:跟我|和我)?(?:聊天|對話|对话)", r"(?:私と)?(?:会話できる|おしゃべりできる)", r"chat with me"),
    "body.walk": (r"(?:走路|四處走動|四处走动|散步)", r"(?:歩ける|歩くことができる)", r"walk(?: (?:around|on the desktop))?"),
    "body.sit": (r"坐(?:下|著|着)?", r"(?:座れる|座ることができる)", r"sit(?: down)?"),
    "body.stretch": (r"(?:伸懶腰|伸懒腰|伸展)", r"(?:伸びができる|体を伸ばせる)", r"stretch"),
    "body.observe": (r"(?:環顧|环顾|看看)(?:四周|周圍|周围)", r"(?:辺り|周り)を見回せる", r"look around"),
    "body.rest": (r"休息", r"休める", r"rest"),
    "body.idle": (r"站著不動|站着不动", r"じっとしていられる", r"stand still"),
}
_TARGET_QUESTIONS = {
    key: re.compile(
        rf"(?:那)?[你妳](?:自己)?(?:現在|现在|目前)?(?:能不能|可不可以|能夠|能够|可以|能|會|会)(?:{zh})(?:[嗎吗呢呀])?"
        rf"|(?:今は?|いま)?(?:あなたは|君は)?(?:{ja})(?:の|かな|のかな|のですか)?"
        rf"|(?:can you|are you able to) (?:currently )?(?:{en})(?: right now| at the moment| now)?", re.I)
    for key, (zh, ja, en) in _TARGETS.items()
}
_CHOICE = re.compile(
    r"(?:那|所以)?(?:[你妳])?(?:自己)?(?:現在|现在)?(?:還|还|又|最|會|会)?(?:想要?|想選|想选|會選|会选|選|选)"
    r"(?:哪(?:一)?[個个項项種种]|什[麼么])(?:呢|呀)?|"
    r"(?:その中で|今は)?(?:どれ|どっち)(?:を|が)?(?:選ぶ|選びたい|欲しい|試したい)(?:の|かな)?|"
    r"(?:which|what)(?: one)? (?:do|would) you (?:want|choose|prefer|like)(?: most| now)?", re.I)
_ONE_NEW_FEATURE = re.compile(
    r"(?:如果|要是|假設|假设)(?:我|[你妳])?(?:只能|只可以|可以|能)(?:再)?(?:幫[你妳]|帮[你妳])?"
    r"(?:新增|增加|添加|加)(?:一[個个項项種种])(?:新)?(?:功能|能力)|"
    r"(?:もし)?(?:機能を一つだけ|一つだけ機能を|新しい機能を一つ)(?:追加できる|増やせる)(?:なら|としたら)|"
    r"if (?:you|i|we) could (?:only )?add (?:just )?one (?:new )?(?:feature|ability)", re.I)
_RETHINK = re.compile(
    r"(?:那)?(?:[你妳])?(?:現在|现在)?(?:請|请)?(?:重新(?:想(?:一)?想|選(?:一次)?|选(?:一次)?|考慮|考虑)|再想想看)|"
    r"(?:今)?(?:もう一度|改めて)(?:考えて|選ぶなら)|"
    r"(?:if you (?:reconsider|choose again)|reconsider(?: your choice)?|think (?:it over )?again)", re.I)
_CHANGE_CHOICE = re.compile(
    r"(?:那)?[你妳](?:現在|现在)?(?:會|会|想)?(?:改選|改选|重新選|重新选)(?:哪(?:一)?[個个項项])(?:新)?(?:功能|能力)(?:呢|呀)?|"
    r"(?:今なら)?(?:どの|どんな)(?:新しい)?(?:機能|能力)(?:を)?選び直す(?:の|かな)?|"
    r"(?:which|what) (?:new )?(?:feature|ability|option) would you choose (?:instead|if you could choose again)", re.I)
_FEATURE_WORD = re.compile(r"功能|能力|選項|选项|本領|本领|新しい|機能|features?|abilit|options?|to be able to|學會|学会", re.I)


def question_kind(text, previous=None):
    if len(text) > 220 or "\n" in text:
        return None
    text = unicodedata.normalize("NFKC", text.strip()).rstrip("?!.。").strip()
    if previous and _WHY.fullmatch(text):
        return "reason"
    if _ABILITIES.fullmatch(text):
        return "abilities"
    for capability, pattern in _TARGET_QUESTIONS.items():
        if pattern.fullmatch(text):
            return "ability:" + capability
    parts = [part.strip() for part in re.split(r"[?!。!、,]+|\band\b", text, flags=re.I) if part.strip()]
    contextual = bool(previous)
    direct_change = bool(_CHANGE_CHOICE.fullmatch(text))
    reconsider = direct_change
    new_feature = False
    if len(parts) == 2:
        antecedent, choice = parts
        if _ABILITIES.fullmatch(antecedent):
            contextual = True
        elif _ONE_NEW_FEATURE.fullmatch(antecedent):
            contextual = new_feature = True
        elif _RETHINK.fullmatch(antecedent):
            reconsider = True
        else:
            choice = text  # A conditional might itself be part of the full direct question.
    else:
        choice = text
    if direct_change or (_WANTS.fullmatch(choice) and (contextual or _FEATURE_WORD.search(choice))) or (
            contextual and _CHOICE.fullmatch(choice)):
        extension = bool(new_feature or _EXTENSION.search(text))
        if reconsider:
            return "reconsider_extension" if extension else "reconsider"
        return "extension" if extension else "preference"
    return None


def describe_options(options, *, detail):
    available = [option["label"] for option in options.values() if option["status"] == "available"]
    lines = ["今の私が選べるのは、" + "、".join(available) + "ことよ。"] if available else []
    motions = [option["label"] for key, option in options.items()
               if key.startswith("body.") and option["status"] == "conditional"]
    if motions:
        lines.append("デスクトップが空いたら、" + "、".join(motions) + "といった動きもできるわ。")
    if detail:
        if options["notebook"]["status"] == "paused":
            lines.append(options["notebook"]["condition"] + "ので、新しい考えや展示案は今は保留ね。")
        for key in ("screen.observe", "voice.share"):
            option = options[key]
            if option["status"] == "unavailable":
                lines.append("今は「" + option["label"] + "」は使えないわ。")
            else:
                lines.append("「" + option["label"] + "」を選べるのは、" + option["condition"] + "よ。")
    return "".join(lines)


def describe_ability(key, options):
    option = options.get(key)
    if not option:
        return "今のデスクトップから、その動きが使えるという知らせは来ていないわ。"
    name = option["label"]
    if option["status"] == "available":
        return f"ええ、「{name}」は今の私にできることよ。"
    if option["status"] == "conditional":
        return f"「{name}」を選べるのは、{option['condition']}よ。"
    return f"今は「{name}」は使えないわ。条件は「{option['condition']}」よ。"


def describe_preference(note, options, basis, *, historical=False):
    if note is None:
        return "どれを一番試したいか、まだ自分の中で決まっていないわ。"
    preference = note.feature_preference
    option = options.get(preference.capability)
    label = option["label"] if option else motion_label(preference.capability)
    if historical or (not option and not preference.extension):
        earlier = preference.extension or label
        if not earlier:
            return "前に試したかった機能は、今のデスクトップでは選べないわ。"
        return f"以前の手帳には「{earlier}」を試したいと書いてあるわ。"
    answer = preference.expression(label)
    if preference.extension and option:
        if option["status"] == "available":
            answer += f"今の私にも「{option['label']}」はできるから、そこから広げてみたいの。"
        else:
            answer += f"「{option['label']}」から広げてみたいアイデアなの。"
    if option and option["status"] in {"unavailable", "paused"}:
        answer += "もとになる機能は今は使えないわ。"
    # State what actually informed the preference. Free-form rationale is a thought,
    # and cannot attest additional powers, permissions or completed actions.
    report = next((e for e in basis if e.producer == "desktop.dialogue" and e.kind == "dialogue.delivered"), None)
    if report:
        excerpt = " ".join(report.text.split())
        excerpt = excerpt[:72] + ("…" if len(excerpt) > 72 else "")
        answer += f"手がかりにしたのは、あなたが『{excerpt}』と話してくれたことよ。"
    elif any(e.producer == "mind.board" for e in basis):
        answer += "この案を手帳に書いたとき、共有展示にあるカードの並びを手がかりにしたの。"
    elif any(e.producer == "mind.renderer" for e in basis):
        answer += "手帳には、デスクトップから実際に届いた動作の記録を手がかりにしたと残っているわ。"
    elif any(e.producer == "character.profile" for e in basis):
        answer += "考えるときに読み返したのは、私のプロフィールに書かれたことよ。"
    return answer
