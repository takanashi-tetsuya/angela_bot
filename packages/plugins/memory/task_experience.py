"""Owner-scoped, explicitly selected operational experiences in the SENNMEM L2–L1 graph."""
from dataclasses import asdict
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path

from packages.protocol.contracts.screen_activity import ACTIVITY_LABELS, RECALL_WINDOW, ActivityObservation
from .src.sennmem.store import MemoryStore
from .src.sennmem.types import Episode, HardLink, IndexNode

_SCREEN_INDEX = "screen-activity:recent"
_SCREEN_SOURCE = "local:authorized_screen:repeat_detection"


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

    def remember_activity(self, observation: ActivityObservation) -> bool:
        """Keep one confirmed receipt per category and local calendar day."""
        if type(observation) is not ActivityObservation:
            raise ValueError("A typed local observation is required")
        day = datetime.fromtimestamp(observation.observed_at).date()
        cue = "screen-activity:" + day.isoformat()
        identifier = cue + ":" + observation.kind
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with MemoryStore(self._path) as store, store._transaction():
            try:
                previous = self._read_activity(store, identifier)
            except KeyError:
                previous = None
            if previous and previous.observed_at >= observation.observed_at:
                return False
            node = IndexNode(cue, f"{day}の共有画面で観察した活動", "action", source=_SCREEN_SOURCE)
            episode = Episode(identifier, observation.description(), source=_SCREEN_SOURCE,
                              source_text=json.dumps(asdict(observation), sort_keys=True))
            store.put_index_node(node)
            store.put_episode(episode)
            store.put_hardlink(HardLink("link:" + identifier, node.id, "episode", identifier))
            return True

    @staticmethod
    def _read_activity(store, identifier):
        episode = store.get_episode(identifier)
        if episode.source != _SCREEN_SOURCE:
            raise ValueError("Unexpected screen activity origin")
        observation = ActivityObservation(**json.loads(episode.source_text))
        day = datetime.fromtimestamp(observation.observed_at).date().isoformat()
        if identifier not in {"screen-activity:" + observation.kind, f"screen-activity:{day}:{observation.kind}"}:
            raise ValueError("Mismatched screen activity category")
        return observation

    def activity_on(self, day: date):
        """Follow one day's local L1 cue. Also read older undated receipts where their timestamp matches."""
        if not self._path.is_file():
            return []
        cue = "screen-activity:" + day.isoformat()
        found = {}
        with MemoryStore(self._path) as store:
            for node, prefix in ((cue, cue + ":"), (_SCREEN_INDEX, "screen-activity:")):
                expected = {prefix + kind for kind in ACTIVITY_LABELS}
                for link in store.hardlinks(node):
                    if link.target_kind != "episode" or link.target_id not in expected:
                        continue
                    observation = self._read_activity(store, link.target_id)
                    if datetime.fromtimestamp(observation.observed_at).date() == day:
                        found.setdefault(observation.kind, observation)
        return sorted(found.values(), key=lambda item: item.observed_at)

    def recent_activity(self, now) -> ActivityObservation | None:
        day = datetime.fromtimestamp(now).date()
        observations = self.activity_on(day)
        if datetime.fromtimestamp(now-RECALL_WINDOW).date() != day:
            observations += self.activity_on(day-timedelta(days=1))
        current = [item for item in observations if 0 <= now - item.observed_at <= RECALL_WINDOW]
        if not current:
            return None
        latest = max(item.observed_at for item in current)
        return max((item for item in current if latest - item.observed_at <= 60),
                   key=lambda item: (bool(item.changes), item.observed_at, item.confidence))
