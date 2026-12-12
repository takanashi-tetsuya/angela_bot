"""Versions, lengths, and SHA-256 digests for the public setup assets."""

UV_VERSION = "0.13.9"
# SHA-256 values from the official, versioned release assets.
UV_HASHES = {
    "x86_64": "a7fbaff2b9a271d85c1bdb540941090fd1ce011797b4abeb48e4dcd39c2471d5",
    "aarch64": "0797542018e541a9288855df555c8077eed06f7a47d206362030480e8ecc9f3d",
}
GODOT_HASHES = {
    "x86_64": "cadd3204e728a35d3f13adb7fd0d7902636b79f6b95c40c265eb73b6c35329e4",
    "arm64": "5dd0d86405cf7e8adf79fb6377b38ba682a2846cb378ffe5364f38c01ad29b9d",
}

GODOT_VERSION = "4.7.2"

VISION_MODEL = "Qwen3VL-4B-Instruct-Q4_K_M.gguf"
VISION_PROJECTOR = "mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf"
LLAMA_VERSION = "b11387"

VISION_REVISION = "1cd86afb9a95c410a6038ab3b40d8b578c892266"
VISION_FILES = {
    "Qwen3VL-4B-Instruct-Q4_K_M.gguf": (2497281664, "66358cb18bb6b3b1b6675aa412c7a88ef01d228f481184d13668e5201c730a0a"),
    "mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf": (453974304, "30ba2c7dd3127a4561b6cba9d13d0f711c91bdb38742e2f56d73c8cb596bd06d"),
}

LLAMA_RELEASES = {
    "x86_64": ("x64", "1bd4c897884fa67a3b729653801872b15a1b48e6dff90ab194399c9d4a013dee"),
    "aarch64": ("arm64", "07982c591a440430076bbffb6cffb58f5241e239d4d1d57561128f86bf910025"),
}
QWEN_TTS_VERSION = "v0.23.0"
QWEN_SOURCE_HASH = "b110a88bcb5f8d7a04d6f4f291de61aa97c441d6e2be4c6addef206cfa56970b"
QWEN_RELEASES = {
    "x86_64": "2bc83de6f424752de50d359306be0649eedf1ce392256552fa63bcef8c6b2775",
    "aarch64": "7c3a6a6844f4a3a5896d3ef3a486a960f3da16596d6c9aff13e53f3b11dab8bb",
}
QWEN_PRESETS = "ef339be58a778b062e1c14382347964552eae007"
QWEN_PRESET_HASHES = {
    "dir_ang.bin": "014b9298fb7638339da07db47dd4c700d25a8d81b42f31ce608418ea2eba1b68",
    "dir_disgust.bin": "3fe47d27e9d0d23c4d87af46d6519e747dd8fe01b8d919299d9e820ca2ebedb5",
    "dir_fear.bin": "0f730b18cf3e27d5c16aaf822364232626de696ca96bb653ff3da6e5ac8a2c90",
    "dir_joy.bin": "7923f56f61b367c22883791d34900c6e9e984da6a890a9772c757d09b42851a0",
    "dir_sad.bin": "f3c87d8fd9ac6b54b1682c6df8e28ba4d0d8a0fcb744257ed337483ee3da36a3",
    "dir_surprise.bin": "7228cd9d2e11e2b54ed41a7b648a7a61f7cd4aafd381de9b030474c522299e05",
    "ono_anna_ang.bin": "3b42ae61ea03a125a3b0c26c84e38d23771cf26f67a811e397b3b56a0ba2855d",
    "ono_anna_disgust.bin": "6479287e354c01c1e3a0e20850e1c01d71b5d7beebb4bbf3f47b809a31b99ef7",
    "ono_anna_fear.bin": "e8cf233298ccf147cdd5c7e8c60a3a3b8993a2dabf4acf8fdea85106b22911c6",
    "ono_anna_joy.bin": "891e30766cd17bbe6c450c95bdcf732c753cc4c37be9cc2a929dc2c3e698b286",
    "ono_anna_sad.bin": "b74a317111b5080e3094de560ba9d7b22ec7abfcef3769901b51a1b78ad2ff7d",
    "ono_anna_surprise.bin": "dd8a53e267517acd2ff64d2a8360a601ed9a8fc5b609ab3139e2478501c0f1bb",
}
QWEN_REVISION = "85e237c12c027371202489a0ec509ded67b5e4b5"
QWEN_FILES = {
    "config.json": (4908, "81aca2b6fac304944d8acf345272d8a9a727d5fc2e2e66b222ab4729340c7455"),
    "merges.txt": (1671839, "599bab54075088774b1733fde865d5bd747cbcc7a547c5bc12610e874e26f5e3"),
    "vocab.json": (2776833, "ca10d7e9fb3ed18575dd1e277a2579c16d108e32f27439684afa0e10b1440910"),
    "model.safetensors": (1811626576, "bc3c7e785eb961179c25450d1acff03f839e0002f2f3a5aeb67b5735c0fa2adb"),
    "speech_tokenizer/config.json": (2336, "ee65bb901c876664ab8707c487157aa1a6ee57c65969b28fb5ec9dc211e68167"),
    "speech_tokenizer/model.safetensors": (682293092, "836b7b357f5ea43e889936a3709af68dfe3751881acefe4ecf0dbd30ba571258"),
}
WHISPER_VERSION = "1.9.6"
WHISPER_SOURCE_HASH = "7ab15dc88022d2425ad94dcffd8abbf1b6d7018089b4e48d6b40780738e0b445"
WHISPER_REVISION = "f281eb45af861ab5e5297d23694b7d46e090c02c"
WHISPER_FILES = {
    "ggml-small-q5_1.bin": (190085487, "ae85e4a935d7a567bd102fe55afc16bb595bdb618e11b2fc7591bc08120411bb"),
    "ggml-tiny-q5_1.bin": (32152673, "818710568da3ca15689e31a743197b520007872ff9576237bda97bd1b469c3d7"),
}

EMBED_REVISION = "370f27d7550e0def9b39c1f16d3fbaa13aa67728"
EMBED_MODEL = "Qwen3-Embedding-0.6B-Q8_0.gguf"
EMBED_FILES = {EMBED_MODEL: (639150592, "06507c7b42688469c4e7298b0a1e16deff06caf291cf0a5b278c308249c3e439")}
