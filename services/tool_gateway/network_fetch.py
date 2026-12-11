"""One approved read-only HTTPS request; its parent enforces the process deadline."""
from http.client import HTTPException, HTTPSConnection
import ipaddress
import json
import signal
import socket
import ssl
import sys
from urllib.parse import urlsplit

from lxml import etree, html

from .documentation_urls import documentation_url
from .issue_urls import public_issue_path


class _PublicTLS(HTTPSConnection):
    """Connect to one resolved public IP and verify the allowlisted hostname with TLS."""
    def connect(self):
        addresses = socket.getaddrinfo(self.host, 443, type=socket.SOCK_STREAM)
        for family, socktype, protocol, _, address in addresses:
            ip = ipaddress.ip_address(address[0])
            if not ip.is_global or ip.is_multicast or ip.is_reserved:
                continue
            raw = socket.socket(family, socktype, protocol)
            try:
                raw.settimeout(self.timeout)
                raw.connect(address)
                self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
                return
            except OSError:
                raw.close()
        raise ConnectionError("Public HTTPS endpoint is unavailable")


HTML_LIMIT = 2 * 1024 * 1024
TEXT_LIMIT = 4096


def documentation_text(body: bytes) -> bytes:
    """Extract Sphinx's main content from a bounded response, without resolving external resources."""
    parser = html.HTMLParser(encoding="utf-8", no_network=True, remove_comments=True, huge_tree=False)
    tree = html.fromstring(body[:HTML_LIMIT], parser=parser)
    sections = tree.xpath("//main | //*[@role='main']")
    if not sections:
        raise ValueError("No documentation body in the response")
    section = sections[0]
    for element in section.xpath(".//script | .//style | .//nav | .//aside | .//a[@class='headerlink']"):
        element.drop_tree()
    for element in section.iter("h1", "h2", "h3", "h4", "p", "li", "dt", "dd", "pre", "tr"):
        element.tail = "\n" + (element.tail or "")
    lines = (line.rstrip() for line in section.text_content().splitlines())
    text = "\n".join(line for line in lines if line.strip()).strip()
    if not text:
        raise ValueError("No documentation text in the response")
    # Cut only between whole UTF-8 characters.
    return text.encode("utf-8")[:TEXT_LIMIT].decode("utf-8", errors="ignore").encode("utf-8")


def fetch(url: str) -> tuple[int, bytes]:
    parsed = urlsplit(documentation_url(url))
    connection = _PublicTLS(parsed.hostname, timeout=4, context=ssl.create_default_context())
    try:
        connection.request("GET", parsed.path, headers={"Accept": "text/html", "Connection": "close"})
        response = connection.getresponse()
        if response.status != 200:
            return 1, f"HTTPS response {response.status}; redirects are disabled".encode()
        if response.headers.get_content_type() != "text/html":
            return 1, b"Expected an HTML documentation page"
        return 0, documentation_text(response.read(HTML_LIMIT))
    finally:
        connection.close()


def fetch_issue(url: str) -> tuple[int, bytes]:
    path = public_issue_path(url)
    connection = _PublicTLS("api.github.com", timeout=4, context=ssl.create_default_context())
    try:
        connection.request("GET", path, headers={"Accept": "application/vnd.github+json",
                           "User-Agent": "Angela-issue-monitor", "Connection": "close"})
        response = connection.getresponse()
        if response.status != 200:
            return 1, f"Public GitHub issue HTTP response {response.status}".encode()
        data = response.read(128 * 1024 + 1)
        if len(data) > 128 * 1024:
            raise ValueError("Issue metadata exceeded the response limit")
        issue = json.loads(data)
        if ("pull_request" in issue or issue.get("state") not in ("open", "closed")
                or issue.get("number") != int(path.rsplit("/", 1)[1])
                or not isinstance(issue.get("html_url"), str) or issue["html_url"].lower() != url.lower()):
            raise ValueError("Expected metadata for this exact issue")
        metadata = {key: issue[key] for key in ("number", "state", "updated_at", "comments", "html_url")}
        metadata["title"] = str(issue["title"])[:256]
        return 0, json.dumps(metadata, ensure_ascii=False, sort_keys=True).encode()
    finally:
        connection.close()


if __name__ == "__main__":
    # Keep the absolute bound even if the Gateway parent dies mid-read.
    signal.alarm(12)
    try:
        code, data = fetch_issue(sys.argv[2]) if sys.argv[1:2] == ["--issue"] else fetch(sys.argv[1])
    except (OSError, KeyError, IndexError, TypeError, ValueError, HTTPException, etree.ParserError):
        code, data = 1, b"HTTPS endpoint unavailable"
    sys.stdout.buffer.write(data)
    sys.exit(code)
