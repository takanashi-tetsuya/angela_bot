from angela.conversation.commands import run
from angela.tools import ToolContext

from .conftest import FakeLLM, make_config
from .helpers import build_app


async def test_no_library_has_no_prompt_cost(config):
    app = build_app(config, FakeLLM())
    assert "search_knowledge" not in app.assistant.s.tools.tools
    await app.close()


async def test_search_returns_bounded_excerpts_with_original_references(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "poem.tei").write_text("""
        <TEI xmlns="http://www.tei-c.org/ns/1.0"><teiHeader>春 HEADER</teiHeader>
        <text><body><div><p xml:id="p1">春は<hi>あけぼの</hi>。</p></div></body></text></TEI>""")
    (docs / "book.jsonl").write_text('bad\n{"id":"3","source":"古典","text":"春風"}\n')
    md = docs / "readme.md"
    md.write_text("title\n春の ＢＯＯＫ")
    config = make_config(tmp_path, memory={"libraries": {"books": {"path": "docs"}}})
    app = build_app(config, FakeLLM())
    try:
        s = app.assistant.s
        answer = await run(app.assistant, "/knowledge 春", "desktop")
        assert "[books/poem.tei#p1] 春はあけぼの。" in answer and "HEADER" not in answer
        assert "book.jsonl#3 古典" in answer
        assert "readme.md#L2" in await run(app.assistant, "/knowledge 春 book", "desktop")
        md.write_text("秋の本\n" * 25)
        assert "readme.md" not in await run(app.assistant, "/knowledge 春", "desktop")
        assert (await run(app.assistant, "/knowledge 秋", "desktop")).count("readme.md") == 4
        reply = await s.tools.call("search_knowledge", {"query": "春"}, ToolContext("mind", "", background=True))
        assert "not available" in reply.content and not s.llm.requests
    finally:
        await app.close()


async def test_library_ignores_symlinks_headers_dtd_and_malformed_xml(tmp_path):
    library = tmp_path / "library"
    library.mkdir()
    private = tmp_path / "private.txt"
    private.write_text("hidden")
    (library / "linked.txt").symlink_to(private)
    (library / "linked_dir").symlink_to(tmp_path, target_is_directory=True)
    (library / ".private.md").write_text("hidden")
    (library / "broken.xml").write_text("<TEI>hidden")
    (library / "external.xml").write_text(
        f'<!DOCTYPE TEI [<!ENTITY secret SYSTEM "{private.as_uri()}">]>'
        '<TEI><text><body><p>hidden &secret;</p></body></text></TEI>')
    app = build_app(make_config(tmp_path, memory={"libraries": {"docs": {"path": "library"}}}), FakeLLM())
    assert "hidden" not in await run(app.assistant, "/knowledge hidden", "desktop")
    await app.close()
