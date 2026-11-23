"""Owner-scoped, explicitly selected operational experiences in the SENNMEM L2–L1 graph."""
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path

from .src.sennmem.store import MemoryStore
from .src.sennmem.types import Episode, HardLink, IndexNode


class TaskExperience:
    def __init__(self, directory: Path, owner: str):
        self._path = directory / (sha256(owner.encode()).hexdigest() + ".sqlite")

    def save(self, receipt: dict) -> str:
        identifier = "run:" + receipt["note_id"]
        source = "task:" + receipt["task_id"]
        summary = (f"{receipt['observed_at']}，{receipt['tool']} 已成功處理 {receipt['source']}。"
                   f"回執 SHA-256 {receipt['digest']}。")
        node = IndexNode("evidence:" + identifier, receipt["source"], "thing", summary, source, source)
        episode = Episode(identifier, summary, source=source, source_text=json.dumps(receipt, ensure_ascii=False))
        link = HardLink("link:" + identifier, node.id, "episode", episode.id)
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with MemoryStore(self._path) as store:
            store.import_document({"format_version": 1, "index_nodes": [asdict(node)], "episodes": [asdict(episode)],
                                   "hardlinks": [asdict(link)], "concepts": [], "associations": [], "exploration_edges": []})
        return identifier

    def recall(self, task_id: str, note_id: str) -> dict:
        if not self._path.is_file():
            raise ValueError("Experience does not exist")
        with MemoryStore(self._path) as store:
            try:
                episode = store.get_episode("run:" + note_id)
            except KeyError:
                raise ValueError("Experience does not exist") from None
            if episode.source != "task:" + task_id:
                raise ValueError("Experience does not exist")
            return {"id": episode.id, "summary": episode.summary, "receipt": json.loads(episode.source_text)}
