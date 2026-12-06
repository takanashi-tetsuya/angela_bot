"""Export a deployment configuration or read-only SENNMEM document release."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile
import tomllib

from dotenv import dotenv_values

from packages.protocol.contracts.paths import application_home
from services.core.chatbot.adapter_registry import ADAPTER_SPECS


def _legacy_values(home):
    values = dotenv_values(home / ".env", interpolate=False)
    for prefix in ("services/core/chatbot", "core/chatbot", "chatbot"):
        path = home / prefix / ".env"
        if path.is_file():
            values.update(dotenv_values(path, interpolate=False))
            break
    return values


def _line(key, value):
    return f"{key} = {json.dumps(value, ensure_ascii=False)}\n"


def _boolean(value, key):
    normalized = str(value).strip().casefold()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError(f"Invalid legacy flag {key}")


def _secret(name):
    return name.endswith(("_SECRET", "_TOKEN", "_PASSWORD", "_INVITE", "_API_KEY", "_PRIVATE_KEY"))


def config_lines(home):
    values = _legacy_values(home)
    yield "schema_version = 1\n\n[models]\n"
    yield _line("mode", "auto")
    if values.get("MODEL_CONFIG_PATH"):
        yield _line("profile", values["MODEL_CONFIG_PATH"])
    yield '\n[memory]\nembedding = "lexical"\n'
    for old, new in (("AEVNEMA_DIALOG_DIR", "dialog_directory"), ("AEVNEMA_DIALOG_TIMEZONE", "timezone")):
        if values.get(old):
            yield _line(new, values[old])
    if values.get("SENNMEM_KNOWLEDGE_DB") or values.get("SENNMEM_DOMAINS_CONFIG"):
        yield "# Export authorized documents separately, then register them under memory.libraries.\n"
    for spec in ADAPTER_SPECS:
        if spec.enable_env not in values:
            continue
        prefix = spec.name.upper() + "_"
        yield f"\n[platforms.{spec.name}]\n"
        yield _line("enabled", _boolean(values[spec.enable_env], spec.enable_env))
        emitted = set()
        for aliases in spec.required_env_groups:
            source = next((key for key in aliases if values.get(key)), None)
            if source and not source.startswith(prefix):
                field = aliases[0].removeprefix(prefix).lower() + "_env"
                emitted.add(aliases[0])
                yield _line(field, source)
        for name, value in sorted(values.items()):
            if not value or not name.startswith(prefix) or name in emitted:
                continue
            key = name.removeprefix(prefix).lower()
            if _secret(name):
                yield _line(key + "_env", name)
            elif name.endswith("_WHITELIST_ENABLED"):
                yield _line(key, _boolean(value, name))
            elif name in spec.allowlist_envs:
                yield _line(key, [item.strip() for item in value.split(",") if item.strip()])
            else:
                yield _line(key, value)
    voice_path = home / "local_assets/voice/profile.toml"
    if voice_path.is_file():
        with voice_path.open("rb") as stream:
            voice = tomllib.load(stream)
        selected = {key: value for key, value in voice.items()
                    if key == "backend" or key.startswith(("stellar_", "qwen_"))}
        if selected:
            yield "\n[voice]\n"
            for key, value in sorted(selected.items()):
                yield _line(key, value)


def document_lines(source):
    if source.is_dir():
        source = source / "memory.sqlite"
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT id, COALESCE(NULLIF(source_text, ''), summary), source FROM episodes ORDER BY id")
        for key, text, citation in rows:
            if not key or not text:
                raise ValueError("SENNMEM release contains an episode without a source ID or text")
            yield json.dumps({"id": key, "text": text, "source": citation or "sennmem:" + key}, ensure_ascii=False) + "\n"


def publish(path, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as staged:
        candidate = Path(staged.name)
        try:
            count = 0
            for count, line in enumerate(lines, 1):
                staged.write(line)
            staged.flush()
            os.link(candidate, path)
        finally:
            candidate.unlink()
    return count


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="new file, never overwritten")
    parser.add_argument("--export-knowledge", type=Path, help="existing read-only SENNMEM release or SQLite file")
    options = parser.parse_args(argv)
    try:
        lines = document_lines(options.export_knowledge) if options.export_knowledge else config_lines(application_home())
        count = publish(options.output, lines)
        print(f"Wrote {count} lines to {options.output}")
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f"Migration failed ({type(error).__name__}). Check paths and configuration.\n")


if __name__ == "__main__":
    raise SystemExit(main())
