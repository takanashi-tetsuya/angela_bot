import asyncio
import html
from urllib.parse import urlencode

import httpx
import pytest

from services.core.chatbot import web_search as web


def anchor(url, text, kind="a"):
    wrapped = "https://duckduckgo.com/l/?" + urlencode({"uddg": url, "rut": "unused"})
    return f'<a class="result__{kind}" href="{html.escape(wrapped, quote=True)}">{text}</a>'


def run(query, handler):
    return asyncio.run(web.search_web(query, transport=httpx.MockTransport(handler)))


def test_duck_results_match_title_excerpt_to_same_unwrapped_url_and_keep_unicode():
    a, b = "https://www.python.org/about/", "https://docs.python.org/3/"
    page = (anchor(a, " Python <b>官方</b> 網站 &amp; tools ") + anchor(b, "Python docs") +
            anchor(b, "Language information", "snippet") + anchor(a, "\nPython\t<b>homepage</b>", "snippet") +
            anchor(a, "Duplicate title"))
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(200, headers={"Content-Type": "text/html;charset=UTF-8"}, text=page)
    rows = run("  Python  文件  ", handle)
    assert [(r.url, r.title, r.excerpt) for r in rows] == [
        (a, "Python 官方 網站 & tools", "Python homepage"), (b, "Python docs", "Language information")]
    request, = calls
    assert request.url.host == "html.duckduckgo.com" and dict(request.url.params) == {"q":"Python 文件"}
    assert "Cookie" not in request.headers and "Authorization" not in request.headers


def test_challenge_uses_api_with_distinct_public_citations():
    calls = []
    def handle(req):
        calls.append(req.url.host)
        if len(calls) == 1:
            return httpx.Response(202)
        return httpx.Response(200, json={"results": [
            {"url":"http://127.0.0.1","title":"internal"},
            {"url":"https://docs.python.org/3/","title":"Python","content":"Docs"},
            {"url":"https://docs.python.org/3/","title":"duplicate"},
            {"url":"https://example.org/p","title":"Example","content":None}]})
    rows = run("Python",handle)
    assert calls == ["html.duckduckgo.com", "api.mwmbl.org"]
    assert [(r.url, r.excerpt) for r in rows] == [("https://docs.python.org/3/", "Docs"), ("https://example.org/p", "")]


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "javascript:bad", "https://name:password@example.com", "http://127.0.0.1/x",
    "http://10.2.3.4/x", "https://[::1]/", "http://169.254.169.254/", "http://localhost", "http://machine.local",
    "http://intranet", "http://127.1", "http://0x7f.0x00.0.1", "https://8.8.8.8:65599",
    "https://example.org/path\r\nInjected", "https://example.com/\u202epdf", "https://example.com\\weird",
    "/relative", None])
def test_invalid_urls_discarded(url):
    assert web.public_url(url) is None


def test_two_explicit_empty_pages_return_empty():
    def handle(req):
        if req.url.host.startswith("html."):
            return httpx.Response(200, headers={"content-type":"text/html"}, text='<div class="no-results"></div>')
        return httpx.Response(200, json={"results":[]})
    assert run("nonexistent search",handle) == []


@pytest.mark.parametrize("status,headers,body", [
    (200,{"content-type":"text/html"},"<html>unexpected</html>"),
    (200,{"content-type":"text/html"},'<div id="challenge-form"></div>'),
    (200,{"content-type":"text/html","content-length":"2000000"},"X"),
    (200,{"content-type":"text/html","content-length":"n/a"},"X"),
    (200,{"content-type":"text/html"},"x"*(web.MAX_RESPONSE_BYTES+1)),
    (302,{"location":"http://localhost"},""), (429,{},"")],
    ids=["changed","challenge","oversize-header","bad-size","oversize-body","redirect","rate-limit"])
def test_unavailable_providers_do_not_follow_redirects_or_disclose_query(status,headers,body):
    seen = []
    def handle(req):
        seen.append(req.url.host)
        if len(seen)==1:
            return httpx.Response(status,headers=headers,text=body)
        return httpx.Response(200,headers={"content-type":"application/json"},text="invalid json")
    with pytest.raises(web.WebSearchError) as exc:
        run("private-query-marker",handle)
    assert seen == ["html.duckduckgo.com","api.mwmbl.org"]
    assert "private-query-marker" not in str(exc.value)


@pytest.mark.parametrize("query", ["  ","12345678"*50,"query\x00hidden",None])
def test_bad_queries_do_not_leave_bot(query):
    with pytest.raises(web.WebSearchError):
        run(query,lambda req:pytest.fail("invalid input left bot"))


def test_result_count_and_field_widths():
    items = [{"url":f"https://example.org/{n}","title":str(n)+"t"*200,"content":str(n)+"s"*550} for n in range(9)]
    rows = web._mwmbl_results(httpx.Response(200,json={"results":items}).content)
    assert len(rows)==5 and len(rows[0].title)==160 and len(rows[0].excerpt)==420


def test_caller_cancellation_stops_without_second_request():
    async def simulation():
        started = asyncio.Event()
        calls = []
        async def slow(request):
            calls.append(request.url.host)
            started.set()
            await asyncio.Event().wait()
        task = asyncio.create_task(web.search_web("example",transport=httpx.MockTransport(slow)))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert calls == ["html.duckduckgo.com"]
    asyncio.run(simulation())


def test_end_to_end_provider_deadline_advances_to_next_provider(monkeypatch):
    monkeypatch.setattr(web, "_PROVIDER_SECONDS", 0.03)
    seen = []
    async def handle(req):
        seen.append(req.url.host)
        if req.url.host.startswith("html."):
            await asyncio.Event().wait()
        return httpx.Response(200, json={"results":[{"url":"https://example.org/", "title":"Source"}]})
    assert run("public example", handle)[0].url == "https://example.org/"
    assert seen == ["html.duckduckgo.com", "api.mwmbl.org"]


def test_api_prioritizes_real_matching_passages_over_repeated_title_only_pages():
    raw = [
        {"title":"Manual", "url":f"https://manual.example.org/lang{n}", "content":"", "content_highlights":[]}
        for n in range(6)]
    raw += [
        {"title":"Manual", "url":"https://manual.example.org/v2", "content":"The manual shows how to draw ink.", "content_highlights":["ink"]},
        {"title":"Other language", "url":"https://manual.example.org/v2dup", "content":"The manual shows how to draw ink.", "content_highlights":["ink"]},
        {"title":"Diagrams", "url":"https://diagrams.example.org/ink", "content":"Draw with ink.", "content_highlights":["ink"]},
        {"title":"Title only","url":"https://other.example.org/","content":"","content_highlights":["never invent this text"]},
    ]
    rows = web._mwmbl_results(httpx.Response(200,json={"query":"draw ink", "results":raw}).content)
    assert [r.url for r in rows[:2]] == ["https://manual.example.org/v2", "https://diagrams.example.org/ink"]
    assert not any(r.url.endswith("dup") for r in rows)
    assert next(r for r in rows if r.title=="Title only").excerpt==""


def test_automatic_lookup_recovers_passage_for_a_named_work():
    term = "蔚藍檔案"
    requests = []
    def handle(request):
        url = request.url
        requests.append(url)
        if url.host.startswith("html."):
            return httpx.Response(202)
        if url.host == "api.mwmbl.org":
            return httpx.Response(200, json={"results": [
                {"url": "https://example.com/1", "title": term},
                {"url": "https://example.com/2", "title": "Unrelated", "content": "Available now."}]})
        assert url.host == "zh.wikipedia.org" and url.params["gsrsearch"] == term
        pages = [
            {"title": term + "角色", "extract": "遊戲角色列表。", "fullurl": "https://zh.wikipedia.org/wiki/List"},
            {"title": "蔚蓝档案", "varianttitles": {"zh-hant": term},
             "extract": "這是一款手機遊戲。", "fullurl": "https://zh.wikipedia.org/wiki/BA"},
            {"title": term, "extract": "wrong site", "fullurl": "https://example.com/wiki/BA"}]
        return httpx.Response(200, json={"query": {"pages": pages}})
    rows = asyncio.run(web.search_public_term(term, transport=httpx.MockTransport(handle)))
    assert [r.excerpt for r in rows] == ["這是一款手機遊戲。", "遊戲角色列表。"]
    assert rows[0].title == term
    assert len(requests) == 3
    assert [u.params["q"] for u in requests[:2]] == [term, term]


@pytest.mark.parametrize("term, excerpt, title", [
    ("C++", "C is a language", "Other"), ("Go", "Eat a mango", "Other"),
    ("芙莉蓮", "這是另一部作品。", "測試")])
def test_automatic_lookup_ignores_unrelated_results_and_unavailable_encyclopedia(term, excerpt, title):
    def handle(request):
        if request.url.host == "api.mwmbl.org":
            return httpx.Response(200, json={"results": [
                {"url": "https://example.com/1", "title": title, "content": excerpt}]})
        return httpx.Response(429)
    assert asyncio.run(web.search_public_term(term, transport=httpx.MockTransport(handle))) == []


def test_automatic_lookup_finishes_on_a_matching_public_excerpt():
    def handle(request):
        assert request.url.host == "html.duckduckgo.com"
        url = "https://www.blender.org/"
        page = anchor(url, "Blender") + anchor(url, "Open source 3D graphics software.", "snippet")
        return httpx.Response(200, headers={"content-type": "text/html"}, text=page)
    rows = asyncio.run(web.search_public_term("Blender", transport=httpx.MockTransport(handle)))
    assert len(rows) == 1 and rows[0].url == "https://www.blender.org/"


def test_slow_primary_is_cancelled_once_another_provider_has_results(monkeypatch):
    async def run():
        monkeypatch.setattr(web, "_SECOND_PROVIDER_DELAY", 0.01)
        started, cancelled = asyncio.Event(), asyncio.Event()
        async def respond(req):
            if req.url.host.startswith("html."):
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            assert started.is_set()
            return httpx.Response(200, json={"results":[{"url":"https://example.org/", "title":"Source"}]})
        result = await asyncio.wait_for(web.search_web("public query", transport=httpx.MockTransport(respond)), 1)
        assert result[0].title == "Source" and cancelled.is_set()
    asyncio.run(run())
