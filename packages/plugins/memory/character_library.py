"""Install a source-attributed character profile as an independent SENNMEM L2–L1 library."""
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import tomllib

from .backend import AssociativeMemory
from .src.sennmem.domains import KnowledgeBase, MemoryDomains
from .src.sennmem.store import MemoryStore
from .src.sennmem.types import Association, Concept, Episode, ExplorationEdge, HardLink, IndexNode
from .system import MemorySystem, MemorySystemConfig


def character_memory(root: Path, profile: Path):
    config = MemorySystemConfig.from_env(root)
    data = root / "data/desktop"
    path = install_character_library(profile, data / "canon")
    # The desktop's default stories and common graph belong to this character.
    # DialogBackend keeps its existing delivery ledger and per-principal scope.
    domains = MemoryDomains(data / "users", data / "common.sqlite", (
        KnowledgeBase("angela-2014", path, readers=("desktop:local",)),
    ))
    return AssociativeMemory.from_env(root, graph=MemorySystem(config, domains=domains))


def install_character_library(profile: Path, directory: Path) -> Path:
    with profile.open("rb") as handle:
        catalog = tomllib.load(handle)
    graph_content = {key: catalog[key] for key in ("sources", "episode", "concept", "connection")}
    fingerprint = sha256(json.dumps(graph_content, sort_keys=True).encode("utf-8")).hexdigest()
    filename = f"angela-2014-{fingerprint}.sqlite"
    target = directory / filename
    if target.is_file() and not target.is_symlink():
        return target
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory) as work:
        staged = Path(work) / "source.sqlite"
        with MemoryStore(staged) as store:
            sources = catalog["sources"]
            episode_sources = {}
            for row in catalog["episode"]:
                episode_id = "angela2014:" + row["id"]
                url = sources[row["source"]]
                episode_sources[episode_id] = url
                store.put_episode(Episode(episode_id, row["summary"], source=url,
                    source_text="《樂園追放》電影資料庫編寫摘要。" + row["summary"]))
                for number, term in enumerate(row["terms"]):
                    index = f"{episode_id}:{number}"
                    store.put_index_node(IndexNode(index, term, "thing", row["summary"], "film-2014", url))
                    store.put_hardlink(HardLink("link:" + index, index, "episode", episode_id))
            for row in catalog["concept"]:
                name = "angela2014:" + row["id"]
                url = sources[row["source"]]
                store.put_index_node(IndexNode(name, row["label"], row["kind"], scope="film-2014", source=url))
                store.put_concept(Concept(name, row["label"], source=url))
                store.put_hardlink(HardLink("link:" + name, name, "concept", name))
                for identifier in row["episodes"]:
                    episode = "angela2014:" + identifier
                    store.put_association(Association(name + ":" + identifier, name, episode, source=episode_sources[episode]))
            for row in catalog["connection"]:
                start, end = ("angela2014:" + row[k] for k in ("start", "end"))
                store.put_exploration_edge(ExplorationEdge(start + "/" + end, start, end, row["relation"],
                                                          source=sources[row["source"]]))
        staged.chmod(0o444)
        # Publish a fully closed database once, including concurrent initial startups.
        try:
            os.link(staged, target)
        except FileExistsError:
            if target.is_symlink() or not target.is_file():
                raise
    return target
