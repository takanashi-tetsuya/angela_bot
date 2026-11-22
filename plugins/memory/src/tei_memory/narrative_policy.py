"""Program-owned narrative scope; language content remains a model judgment."""
from copy import deepcopy


PARALLEL_LANGUAGE_PROFILE = "parallel-language-v1"
JAPANESE_PRIMARY_PROFILE = "japanese-primary-v1"
DEFAULT_NARRATIVE_PROFILE = JAPANESE_PRIMARY_PROFILE
NARRATIVE_PROFILES = (PARALLEL_LANGUAGE_PROFILE, JAPANESE_PRIMARY_PROFILE)


def validate_narrative_profile(profile):
    if profile not in NARRATIVE_PROFILES:
        raise ValueError(f"Unknown narrative profile: {profile!r}")
    return profile


def require_primary_source(document):
    """Keep empty control records, but never replace a missing narrative."""
    rows = document["records"]
    missing = [row["index"] for row in rows
               if not isinstance(row["languages"].get("ja"), str)
               or (not row["languages"]["ja"].strip()
                   and any(isinstance(text, str) and text.strip()
                           for text in row["languages"].values()))]
    if not missing and not any(row["languages"].get("ja", "").strip() for row in rows):
        missing = [row["index"] for row in rows]
    if missing:
        error = ValueError(f"Japanese primary text is missing or empty at records {missing}; references cannot replace it")
        error.details = {"code": "missing_japanese_primary", "records": missing,
                         "primary_language": "ja", "reference_translation_performed": False}
        raise error


def narrative_languages(document, profile):
    validate_narrative_profile(profile)
    if profile == JAPANESE_PRIMARY_PROFILE:
        require_primary_source(document)
        return ["ja"]
    return sorted({language for row in document["records"] for language in row["languages"]})


def constrain_stage_schema(schema, profile):
    """Version comparisons are not part of the Japanese-primary output."""
    validate_narrative_profile(profile)
    result = deepcopy(schema)
    if profile == JAPANESE_PRIMARY_PROFILE:
        result["properties"]["stages"]["items"]["properties"]["version_notes"]["maxItems"] = 0
    return result
