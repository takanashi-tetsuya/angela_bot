"""Map one canonical public issue URL to its anonymous GitHub API resource."""
import re

_ISSUE = re.compile(
    r"https://github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})/"
    r"([A-Za-z0-9_][A-Za-z0-9_.-]{0,99})/issues/([1-9][0-9]{0,11})"
)


def public_issue_path(url: object) -> str:
    match = _ISSUE.fullmatch(url) if isinstance(url, str) else None
    if match is None:
        raise ValueError("Expected one exact public GitHub issue URL")
    owner, repo, number = match.groups()
    return f"/repos/{owner}/{repo}/issues/{number}"
