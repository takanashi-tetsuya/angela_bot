"""Project explicit current-source actor metadata as data, never as speech.

The source adapter owns annotation verification. This projection preserves its
literal names and role while excluding archival evidence, decisions and raw
source fields from model requests. It never derives actors from body controls.
"""
from __future__ import annotations

from copy import deepcopy
import re

from .option_scope import project_option_scope, validate_option_scope


PROVENANCE_FIELDS = (
    "patch_id", "plan_path", "plan_sha256", "record_id", "group_id",
    "baseline_group_sha256", "enriched_group_sha256",
)
_HASH_FIELDS = {"plan_sha256", "baseline_group_sha256", "enriched_group_sha256"}


def source_actor_context(document: dict, language: str | None = None) -> dict | None:
    """Return current-record annotations, or None when none apply.

    A language request selects the annotation's explicit language, or another
    language only when exact current-body option boundaries verify that scope.
    Only an already supplied name in that language survives; foreign aliases
    are never a fallback. No other records or evidence archives are read.
    """
    if language is not None and (not isinstance(language, str) or not language):
        raise ValueError("Actor context language must be an explicit language or None")
    selected = []
    for record in document["records"]:
        if record.get("metadata", {}).get("teacher_reply_mode") == "linear":
            # The canonical body already names the teacher's linear utterance.
            # Historical actor patches must not turn it back into an option.
            if (record.get("kind") != "speech"
                    or set(record.get("speakers", {})) != set(record["languages"])):
                raise ValueError("Canonical teacher-linear context requires named speech in every language")
            continue
        annotations = record.get("metadata", {}).get("source_actor_annotations", [])
        if not isinstance(annotations, list):
            raise ValueError("Source actor annotations must be a list")
        for annotation in annotations:
            if not isinstance(annotation, dict):
                raise ValueError("Source actor annotation must be an object")
            code = annotation.get("language")
            if not isinstance(code, str) or not code or code not in record["languages"]:
                raise ValueError("Source actor annotation language must belong to its current record")
            option_scope = annotation.get("source_option_scope")
            if option_scope is not None:
                validate_option_scope(option_scope, record["languages"])
            scoped_language = (language if language is not None and option_scope is not None
                               and language in option_scope["languages"] else code)
            if language is not None and scoped_language != language:
                continue
            identifier, index = record["id"], record["index"]
            if not isinstance(identifier, str) or not identifier or type(index) is not int or index < 0:
                raise ValueError("Source actor annotation requires a current record ID and index")
            role, names = annotation.get("role"), annotation.get("names")
            if (not isinstance(role, str) or not role or not isinstance(names, dict)
                    or any(not isinstance(key, str) or not key or not isinstance(value, str)
                           or not value for key, value in names.items())):
                raise ValueError("Source actor annotation requires a literal role and language-name map")
            if (annotation.get("display_is_speech") is not False
                    or annotation.get("original_record_type_retained") is not True):
                raise ValueError("Source actor context must retain record type without claiming speech")
            if "action_not_spoken" in annotation and annotation["action_not_spoken"] is not True:
                raise ValueError("Source actor action_not_spoken must be the literal boolean true")
            provenance = annotation.get("provenance")
            if (not isinstance(provenance, dict) or provenance.get("record_id") != identifier
                    or not isinstance(provenance.get("patch_id"), str) or not provenance["patch_id"]
                    or not isinstance(provenance.get("plan_sha256"), str)):
                raise ValueError("Source actor provenance must identify its exact record, patch and plan")
            safe_provenance = {}
            for key in PROVENANCE_FIELDS:
                if key not in provenance:
                    continue
                value = provenance[key]
                if key == "group_id":
                    valid = type(value) is int and value >= 0
                elif key in _HASH_FIELDS:
                    valid = isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None
                else:
                    valid = isinstance(value, str) and bool(value)
                if not valid:
                    raise ValueError("Source actor provenance contains an invalid " + key)
                safe_provenance[key] = value
            projected = {
                "record": index, "record_id": identifier, "language": scoped_language, "role": role,
                "names": deepcopy(names if language is None else
                                  {language: names[language]} if language in names else {}),
                "display_is_speech": False, "original_record_type_retained": True,
                "provenance": safe_provenance,
            }
            if option_scope is not None:
                projected["source_annotation_language"] = code
                projected["source_option_scope"] = project_option_scope(option_scope, record["languages"], language)
            if "action_not_spoken" in annotation:
                projected["action_not_spoken"] = True
            selected.append(projected)
    return {"scope": "current_source_records_only", "annotations": selected} if selected else None
