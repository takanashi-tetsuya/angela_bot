from angela.conversation.safety import detect_sensitive_topic, qq_party_topic
from angela.tools.webpage import extract_page, page_url
from angela.tools.websearch import public_url

RESTRICTED = {"qq", "wecom", "dingtalk", "lark"}


def test_sensitive_topics_only_on_restricted_platforms():
    assert qq_party_topic("qq", "讲讲中国共产党")
    assert detect_sensitive_topic("qq", "讲讲中国共产党", RESTRICTED)
    assert detect_sensitive_topic("telegram", "讲讲中国共产党", RESTRICTED) is None
    assert detect_sensitive_topic("qq", "今天天气怎么样", RESTRICTED) is None
    assert detect_sensitive_topic("wecom", "今天股市怎么样", RESTRICTED) == "economics"


def test_page_urls_must_be_public_https():
    assert page_url("https://example.com/a")
    assert page_url("http://example.com/a") is None
    assert page_url("https://127.0.0.1/") is None
    assert public_url("https://user:pw@example.com/") is None


def test_extract_page_prefers_main_content():
    html = (b"<html><head><title>T</title></head><body><nav>menu</nav><main><h1>Head</h1>"
            b"<p>Body text</p><script>x()</script></main></body></html>")
    page = extract_page(html, "text/html", "utf-8")
    assert page["title"] == "T"
    assert page["text"] == "Head\nBody text"
    assert page["next_offset"] is None
