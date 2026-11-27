"""Read Angela's implemented choices from Core and the renderer that currently holds the lease."""
from dataclasses import asdict, dataclass

from services.autonomy.model import ACTIONS


@dataclass(frozen=True)
class Capability:
    label: str
    status: str
    condition: str = ""
    scope: str = ""


_MOTIONS = {"idle": "その場で佇む", "walk": "歩く", "observe": "辺りを見回す",
            "sit": "座る", "stretch": "伸びをする", "rest": "休む"}


def motion_label(key):
    return _MOTIONS.get(key.removeprefix("body.")) if key.startswith("body.") else None


def general_conditions(options):
    """The screen grant and audio switch stay on the private local question path."""
    public = {key: dict(value) for key, value in options.items()}
    for key in ("screen.observe", "voice.share"):
        public[key].update(status="conditional", condition="許可と端末の状態をローカルで確認する必要がある")
    return public


def inventory(settings, renderer, *, budget_available):
    """A permission or negotiated action describes an option, never an execution receipt."""
    paused = not settings["enabled"] or settings["busy"]
    if paused:
        thinking = "自主活動が一時停止中"
    elif not budget_available:
        thinking = "次の思考枠を待っている"
    else:
        thinking = ""
    autonomous = "paused" if thinking else "available"
    options = {
        "chat": Capability("ここであなたと言葉を交わす", "available", scope="このデスクトップの会話への返事"),
        "notebook": Capability("気になることを手帳に残して考え直す", autonomous, thinking,
                               "資料を引用して疑問や好みを記録し、あとで読み返す"),
        "board.reorder": Capability("共有展示のカードの順番を試す", autonomous, thinking,
                                    "既存の3枚を任意の順序に並べ替え、その配置を表示し、編集の履歴を保存する"),
    }
    connected = renderer is not None and not renderer.closed
    if connected:
        for action in ACTIONS:
            if action in renderer.capabilities:
                options["body." + action] = Capability(_MOTIONS[action], "paused" if paused else "conditional",
                                                       thinking if paused else "デスクトップが空いたとき")
    screen = renderer.screen if connected else None
    sharing = screen is not None and screen.state == "active" and getattr(screen.portal, "state", None) == "active"
    observing = sharing and getattr(screen.vision, "installed", False)
    condition = "デスクトップで画面の共有が必要"
    if sharing:
        condition = "共有中の範囲で保護対象を除いたとき" if observing else "画面を読み取るローカルモデルが必要"
    options["screen.observe"] = Capability(
        "共有された画面を観察する", "conditional" if observing else "unavailable", condition)
    voice_configured = connected and renderer.audio_allowed and renderer.speech.voice.enabled
    condition = "自主活動とデスクトップの音声出力が許可されているとき"
    can_speak = voice_configured and not paused and not settings["silent"]
    if can_speak:
        output = renderer.speech.voice.output_status()
        can_speak = bool(output["configured_backend"]) and output.get("plugin", {}).get("available", True)
        condition = ("静かな時間帯や再生間隔などの発声条件を満たすとき" if can_speak
                     else "ローカルの音声モデルと実行環境を用意する必要がある")
    options["voice.share"] = Capability("自分から考えを声で伝える", "conditional" if can_speak else "unavailable",
                                       condition)
    return {key: asdict(option) for key, option in options.items()}
