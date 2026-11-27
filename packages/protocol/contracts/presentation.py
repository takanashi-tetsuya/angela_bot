"""Character emotions shared by the desktop planner, avatar and speech renderer."""
from typing import Literal, get_args


AvatarEmotion = Literal["neutral", "happy", "sad", "angry", "surprised", "confused", "curious", "relaxed",
                        "soft", "excited"]
AVATAR_EMOTIONS = get_args(AvatarEmotion)
