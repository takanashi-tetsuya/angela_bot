"""SQLite persistence for exactly the two declared memory layers.

This implementation is independent of the reference project's code. IDs are
stable caller-provided identities: changing a name never replaces an identity,
and sharing a name never merges records. All graph links have checked endpoints.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, fields
from pathlib import Path
import sqlite3
from typing import Any, Iterator

from .types import (
    Association, Concept, Episode, ExplorationEdge, HardLink, IndexNode,
    STRUCTURED_INDEX_KINDS,
)


_RECORDS = {
    "index_nodes": IndexNode,
    "exploration_edges": ExplorationEdge,
    "concepts": Concept,
    "episodes": Episode,
    "associations": Association,
    "hardlinks": HardLink,
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS index_nodes (
    id TEXT PRIMARY KEY NOT NULL CHECK(length(trim(id)) > 0),
    label TEXT NOT NULL CHECK(length(trim(label)) > 0),
    kind TEXT NOT NULL CHECK(kind IN ('action', 'person', 'thing', 'relation', 'meta_relation', 'explanation_pattern')),
    description TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'manual' CHECK(length(trim(source)) > 0)
);
CREATE TABLE IF NOT EXISTS concepts (
    id TEXT PRIMARY KEY NOT NULL CHECK(length(trim(id)) > 0),
    name TEXT NOT NULL CHECK(length(trim(name)) > 0),
    description TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'manual' CHECK(length(trim(source)) > 0)
);
CREATE TABLE IF NOT EXISTS episodes (
    id TEXT PRIMARY KEY NOT NULL CHECK(length(trim(id)) > 0),
    summary TEXT NOT NULL CHECK(length(trim(summary)) > 0),
    source TEXT NOT NULL DEFAULT 'manual' CHECK(length(trim(source)) > 0),
    source_text TEXT NOT NULL DEFAULT '',
    sentence_count INTEGER NOT NULL DEFAULT 0 CHECK(sentence_count >= 0)
);
CREATE TABLE IF NOT EXISTS exploration_edges (
    id TEXT PRIMARY KEY NOT NULL CHECK(length(trim(id)) > 0),
    source_id TEXT NOT NULL REFERENCES index_nodes(id) ON DELETE RESTRICT ON UPDATE RESTRICT,
    target_id TEXT NOT NULL REFERENCES index_nodes(id) ON DELETE RESTRICT ON UPDATE RESTRICT,
    relation TEXT NOT NULL CHECK(relation IN ('equivalent', 'opposite', 'Who', 'When', 'Why', 'Where')),
    weight REAL NOT NULL DEFAULT 1 CHECK(weight >= 0 AND weight <= 1),
    confidence REAL NOT NULL DEFAULT 1 CHECK(confidence >= 0 AND confidence <= 1),
    source TEXT NOT NULL DEFAULT 'manual' CHECK(length(trim(source)) > 0),
    status TEXT NOT NULL DEFAULT 'asserted' CHECK(status IN ('asserted', 'belief', 'inferred'))
);
CREATE TABLE IF NOT EXISTS associations (
    id TEXT PRIMARY KEY NOT NULL CHECK(length(trim(id)) > 0),
    concept_id TEXT NOT NULL REFERENCES concepts(id) ON DELETE RESTRICT ON UPDATE RESTRICT,
    episode_id TEXT NOT NULL REFERENCES episodes(id) ON DELETE RESTRICT ON UPDATE RESTRICT,
    weight REAL NOT NULL DEFAULT 1 CHECK(weight >= 0 AND weight <= 1),
    confidence REAL NOT NULL DEFAULT 1 CHECK(confidence >= 0 AND confidence <= 1),
    relation TEXT NOT NULL DEFAULT 'involves' CHECK(length(trim(relation)) > 0),
    source TEXT NOT NULL DEFAULT 'manual' CHECK(length(trim(source)) > 0),
    status TEXT NOT NULL DEFAULT 'asserted' CHECK(status IN ('asserted', 'belief', 'inferred'))
);
CREATE TABLE IF NOT EXISTS hardlinks (
    id TEXT PRIMARY KEY NOT NULL CHECK(length(trim(id)) > 0),
    abstract_id TEXT NOT NULL REFERENCES index_nodes(id) ON DELETE RESTRICT ON UPDATE RESTRICT,
    target_kind TEXT NOT NULL CHECK(target_kind IN ('concept', 'episode')),
    target_id TEXT NOT NULL CHECK(length(trim(target_id)) > 0)
);
CREATE INDEX IF NOT EXISTS ix_exploration_source ON exploration_edges(source_id);
CREATE INDEX IF NOT EXISTS ix_exploration_target ON exploration_edges(target_id);
CREATE INDEX IF NOT EXISTS ix_index_kind ON index_nodes(kind);
CREATE INDEX IF NOT EXISTS ix_association_concept ON associations(concept_id);
CREATE INDEX IF NOT EXISTS ix_association_episode ON associations(episode_id);
CREATE INDEX IF NOT EXISTS ix_hardlink_abstract ON hardlinks(abstract_id);
CREATE INDEX IF NOT EXISTS ix_hardlink_target ON hardlinks(target_kind, target_id);
CREATE TRIGGER IF NOT EXISTS hardlink_target_insert
BEFORE INSERT ON hardlinks
BEGIN
    SELECT CASE
        WHEN NEW.target_kind = 'concept' AND NOT EXISTS(SELECT 1 FROM concepts WHERE id = NEW.target_id)
        THEN RAISE(ABORT, 'hardlink concept target does not exist')
        WHEN NEW.target_kind = 'episode' AND NOT EXISTS(SELECT 1 FROM episodes WHERE id = NEW.target_id)
        THEN RAISE(ABORT, 'hardlink episode target does not exist')
    END;
END;
CREATE TRIGGER IF NOT EXISTS hardlink_target_update
BEFORE UPDATE OF target_kind, target_id ON hardlinks
BEGIN
    SELECT CASE
        WHEN NEW.target_kind = 'concept' AND NOT EXISTS(SELECT 1 FROM concepts WHERE id = NEW.target_id)
        THEN RAISE(ABORT, 'hardlink concept target does not exist')
        WHEN NEW.target_kind = 'episode' AND NOT EXISTS(SELECT 1 FROM episodes WHERE id = NEW.target_id)
        THEN RAISE(ABORT, 'hardlink episode target does not exist')
    END;
END;
CREATE TRIGGER IF NOT EXISTS hardlink_concept_delete
BEFORE DELETE ON concepts
WHEN EXISTS(SELECT 1 FROM hardlinks WHERE target_kind = 'concept' AND target_id = OLD.id)
BEGIN SELECT RAISE(ABORT, 'concept is a hardlink target'); END;
CREATE TRIGGER IF NOT EXISTS hardlink_episode_delete
BEFORE DELETE ON episodes
WHEN EXISTS(SELECT 1 FROM hardlinks WHERE target_kind = 'episode' AND target_id = OLD.id)
BEGIN SELECT RAISE(ABORT, 'episode is a hardlink target'); END;
CREATE TRIGGER IF NOT EXISTS hardlink_concept_identity
BEFORE UPDATE OF id ON concepts
WHEN NEW.id != OLD.id AND EXISTS(SELECT 1 FROM hardlinks WHERE target_kind = 'concept' AND target_id = OLD.id)
BEGIN SELECT RAISE(ABORT, 'cannot change a hardlink target identity'); END;
CREATE TRIGGER IF NOT EXISTS hardlink_episode_identity
BEFORE UPDATE OF id ON episodes
WHEN NEW.id != OLD.id AND EXISTS(SELECT 1 FROM hardlinks WHERE target_kind = 'episode' AND target_id = OLD.id)
BEGIN SELECT RAISE(ABORT, 'cannot change a hardlink target identity'); END;
PRAGMA user_version = 1;
"""


class MemoryStore:
    def __init__(self, path: str | Path):
        if not isinstance(path, (str, Path)) or not str(path).strip():
            raise ValueError("MemoryStore path must be nonempty")
        if str(path) == ":memory:":
            self.path: str | Path = ":memory:"
        else:
            self.path = Path(path).expanduser()
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._connection: sqlite3.Connection | None = sqlite3.connect(str(self.path), isolation_level=None)
        self._connection.row_factory = sqlite3.Row
        self._savepoint = 0
        try:
            self._db.execute("PRAGMA foreign_keys = ON")
            # Readers must see one schema version and its tables from the same snapshot.
            self._db.execute("BEGIN")
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise ValueError(f"Unsupported two-layer memory schema version: {version}")
            tables = {row[0] for row in self._db.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")}
            if version == 0:
                if tables:
                    raise ValueError("Unversioned database contains user tables; an empty database is required")
                self._db.commit()
                self._db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + "\nCOMMIT;")
            else:
                # Opening an existing store must not execute schema DDL or
                # assign user_version: even assigning its current value can
                # change database bytes during an otherwise read-only query.
                if tables != set(_RECORDS):
                    raise ValueError("Broken version-1 two-layer memory schema: table set does not match the contract")
                for table, record_type in _RECORDS.items():
                    columns = {row[1] for row in self._db.execute(f"PRAGMA table_info({table})")}
                    expected = {field.name for field in fields(record_type)}
                    if columns != expected:
                        raise ValueError(f"Broken version-1 two-layer memory schema: {table} columns do not match the contract")
                self._db.commit()
        except Exception:
            self.close()
            raise

    @property
    def _db(self) -> sqlite3.Connection:
        if self._connection is None:
            raise RuntimeError("MemoryStore is closed")
        return self._connection

    def __enter__(self) -> MemoryStore:
        self._db  # Fail immediately when re-entering a closed store.
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        connection = self._db
        nested = connection.in_transaction
        self._savepoint += 1
        savepoint = f"memory_write_{self._savepoint}"
        connection.execute(f"SAVEPOINT {savepoint}" if nested else "BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if nested:
                connection.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                connection.execute(f"RELEASE SAVEPOINT {savepoint}")
            else:
                connection.rollback()
            raise
        else:
            connection.execute(f"RELEASE SAVEPOINT {savepoint}" if nested else "COMMIT")

    def _put(self, table: str, record: Any, *, validate_structure: bool = True) -> None:
        if not isinstance(record, _RECORDS[table]):
            raise TypeError(f"{table} requires {_RECORDS[table].__name__}")
        # Revalidate frozen records, including values reconstructed by callers
        # through lower-level serialization mechanisms.
        record.__post_init__()
        columns = [field.name for field in fields(record)]
        assignments = ", ".join(f"{column}=excluded.{column}" for column in columns if column != "id")
        query = f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)}) ON CONFLICT(id) DO UPDATE SET {assignments}"
        try:
            with self._transaction():
                self._db.execute(query, [getattr(record, column) for column in columns])
                if table == "index_nodes" and validate_structure:
                    self._validate_index_structure()
        except sqlite3.IntegrityError as error:
            if (table == "index_nodes" and record.kind in (*STRUCTURED_INDEX_KINDS, "explanation_pattern")
                    and "CHECK constraint failed" in str(error)):
                raise ValueError("This existing store does not support the new abstract kinds; "
                                 "import its snapshot into a new MemoryStore instead") from error
            raise ValueError(f"Invalid {table} record {record.id!r}: {error}") from error

    def _validate_index_structure(self) -> None:
        """Check structural references after all pending nodes are available.

        This runs within the enclosing write transaction; opening or reading
        old stores remains byte-preserving and never upgrades their schema.
        """
        structured = [IndexNode(**dict(row)) for row in self._db.execute(
            "SELECT * FROM index_nodes WHERE kind IN ('relation', 'meta_relation')")]
        if not structured:
            return
        kinds = {row["id"]: row["kind"] for row in self._db.execute("SELECT id, kind FROM index_nodes")}
        dependencies = {}
        for node in structured:
            structure = node.structure
            if structure is None:
                continue
            references = {item["node_id"] for item in structure["participants"]}
            absent = references - kinds.keys()
            if absent:
                raise ValueError(f"Abstract node {node.id!r} references missing participants: {sorted(absent)}")
            if node.kind == "meta_relation" and any(kinds[key] not in STRUCTURED_INDEX_KINDS for key in references):
                raise ValueError("A meta_relation must reference relation or meta_relation participants")
            dependencies[node.id] = {key for key in references if kinds[key] in STRUCTURED_INDEX_KINDS}
        # Remove leaves until no structural dependencies remain. Unlike a
        # recursive walk this also handles long, valid relation chains.
        parents = {identifier: set() for identifier in dependencies}
        for identifier, children in dependencies.items():
            for child in children:
                parents[child].add(identifier)
        pending = [identifier for identifier, children in dependencies.items() if not children]
        resolved = set()
        while pending:
            identifier = pending.pop()
            if identifier in resolved:
                continue
            resolved.add(identifier)
            for parent in parents[identifier]:
                dependencies[parent].discard(identifier)
                if not dependencies[parent]:
                    pending.append(parent)
        cyclic = dependencies.keys() - resolved
        if cyclic:
            raise ValueError(f"Abstract-node structural references contain a cycle: {sorted(cyclic)}")

    def put_index_node(self, node: IndexNode) -> None:
        self._put("index_nodes", node)

    def put_exploration_edge(self, edge: ExplorationEdge) -> None:
        self._put("exploration_edges", edge)

    def put_concept(self, concept: Concept) -> None:
        self._put("concepts", concept)

    def put_episode(self, episode: Episode) -> None:
        self._put("episodes", episode)

    def put_association(self, association: Association) -> None:
        self._put("associations", association)

    def put_hardlink(self, link: HardLink) -> None:
        self._put("hardlinks", link)

    def _get(self, table: str, record_id: str):
        row = self._db.execute(f"SELECT * FROM {table} WHERE id = ?", (record_id,)).fetchone()
        if row is None:
            raise KeyError(record_id)
        return _RECORDS[table](**dict(row))

    def get_index_node(self, record_id: str) -> IndexNode:
        return self._get("index_nodes", record_id)

    def get_concept(self, record_id: str) -> Concept:
        return self._get("concepts", record_id)

    def get_episode(self, record_id: str) -> Episode:
        return self._get("episodes", record_id)

    def _all(self, table: str):
        return [_RECORDS[table](**dict(row)) for row in self._db.execute(f"SELECT * FROM {table} ORDER BY id")]

    def index_nodes(self) -> list[IndexNode]:
        return self._all("index_nodes")

    def exploration_edges(self) -> list[ExplorationEdge]:
        return self._all("exploration_edges")

    def concepts(self) -> list[Concept]:
        return self._all("concepts")

    def episodes(self) -> list[Episode]:
        return self._all("episodes")

    def associations(self) -> list[Association]:
        return self._all("associations")

    def hardlinks(self, abstract_id: str | None = None) -> list[HardLink]:
        """Return every stored L1-to-L2 link; there is no per-node count cap."""
        if abstract_id is None:
            return self._all("hardlinks")
        return [HardLink(**dict(row)) for row in self._db.execute("SELECT * FROM hardlinks WHERE abstract_id = ? ORDER BY id", (abstract_id,))]

    def statistics(self) -> dict[str, int]:
        return {table: self._db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in _RECORDS}

    def export_document(self) -> dict[str, Any]:
        return {"format_version": 1, **{table: [asdict(record) for record in self._all(table)] for table in _RECORDS}}

    def import_document(self, document: dict[str, Any]) -> None:
        """Atomically upsert a complete version-1 document, preserving IDs.

        Each of the six arrays is required, even when empty. Node records are
        inserted before links so JSON array ordering does not affect references.
        Unknown fields, including third-layer collections, are rejected.
        """
        expected = {"format_version", *_RECORDS}
        if not isinstance(document, dict):
            raise ValueError("Memory document must be an object")
        unknown, missing = set(document) - expected, expected - set(document)
        if unknown:
            raise ValueError(f"Unknown memory document fields outside the two-layer contract: {sorted(unknown)}")
        if missing:
            raise ValueError(f"Memory document is missing fields: {sorted(missing)}")
        if type(document["format_version"]) is not int or document["format_version"] != 1:
            raise ValueError("Memory document format_version must be 1")
        records = {}
        for table, record_type in _RECORDS.items():
            values = document[table]
            if not isinstance(values, list):
                raise ValueError(f"Memory document {table} must be an array")
            try:
                if any(not isinstance(value, dict) for value in values):
                    raise ValueError(f"Every {table} entry must be an object")
                records[table] = [record_type(**value) for value in values]
            except TypeError as error:
                raise ValueError(f"Malformed {table} record: {error}") from error
            ids = [record.id for record in records[table]]
            if len(ids) != len(set(ids)):
                raise ValueError(f"Duplicate IDs in {table}")
        with self._transaction():
            for table in ("index_nodes", "concepts", "episodes", "exploration_edges", "associations", "hardlinks"):
                for record in records[table]:
                    self._put(table, record, validate_structure=False)
            self._validate_index_structure()
