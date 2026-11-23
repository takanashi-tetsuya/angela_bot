"""Validate canonical URLs for static pages on the two approved documentation sites."""
import re
from urllib.parse import urlsplit

RESOURCES = {"python_docs": "https://docs.python.org/3/library/unittest.html"}
_LOCALE = r"[a-z]{2}(?:[-_][A-Za-z]{2,4})?"
_PREFIX = {
    "docs.python.org": re.compile(rf"/(?:{_LOCALE}/)?3/"),
    "docs.godotengine.org": re.compile(rf"/{_LOCALE}/stable/"),
}
_DIRECTORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}")
_PAGE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\.html")


def documentation_url(value: object) -> str:
    if not isinstance(value, str) or len(value) > 1024 or not value.isascii():
        raise ValueError("Expected a canonical HTTPS documentation URL")
    # urlsplit strips some controls and collapses empty query/fragment markers.
    # Reject them in the original string so the approval displays exactly what is fetched.
    if not value.startswith("https://") or any(ord(c) < 33 or ord(c) > 126 or c in "?#%\\" for c in value):
        raise ValueError("Only plain HTTPS documentation URLs are permitted")
    parsed = urlsplit(value)
    host = parsed.hostname
    if host not in _PREFIX or parsed.netloc not in {host, host + ":443"}:
        raise ValueError("Documentation host or port is outside the allowlist")
    prefix = _PREFIX[host].match(parsed.path)
    if not prefix:
        raise ValueError("Choose a stable documentation page")
    directories = parsed.path[prefix.end():].split("/")
    page = directories.pop()
    if any(not _DIRECTORY.fullmatch(part) for part in directories) or (page and not _PAGE.fullmatch(page)):
        raise ValueError("Expected a static HTML page or a documentation directory index")
    return value
