import pytest

from services.core.chatbot.self_report import question_kind


@pytest.mark.parametrize(("question", "expected"), [
    ("妳目前有哪些選項可以選，還想要哪個？", "preference"),
    ("你目前有哪些功能？你最想用什麼功能？", "preference"),
    ("如果只能增加一個功能，你會選哪個？", "extension"),
    ("妳想要我幫妳新增哪個功能？", "extension"),
    ("妳現在能看見我的畫面嗎？", "ability:screen.observe"),
    ("你可以用语音跟我说话吗？", "ability:voice.share"),
    ("妳能記下自己的想法嗎？", "ability:notebook"),
    ("你會重新排列展牆上的卡片嗎？", "ability:board.reorder"),
    ("你能走路嗎？", "ability:body.walk"),
    ("重新想想，你最想要什麼新功能？", "reconsider_extension"),
    ("妳現在會改選哪一個功能呢？", "reconsider"),
    ("今は何ができる？その中でどれを試したいの？", "preference"),
    ("もし機能を一つだけ追加できるなら、どれを選ぶ？", "extension"),
    ("今私の画面が見えるの？", "ability:screen.observe"),
    ("今ならどの機能を選び直す？", "reconsider"),
    ("What can you do right now, and which one would you choose?", "preference"),
    ("If you could only add one new feature, which one would you like?", "extension"),
    ("Are you able to speak aloud right now?", "ability:voice.share"),
    ("What feature would you choose instead?", "reconsider"),
])
def test_direct_questions_route_to_character(question, expected):
    assert question_kind(question) == expected


@pytest.mark.parametrize("ordinary", [
    "翻譯「妳現在能看見我的畫面嗎？」",
    "你可以告訴我『妳想要什麼功能』英文怎麼說嗎？",
    "幫我看一下螢幕有什麼",
    "如果我說『妳想要什麼功能』，妳應該怎麼回答？",
    "重新想想，你週末要吃什麼？",
    "『今何ができる？』を翻訳して。",
    "what new features would you like to add to my app?",
    "Can you walk me through this example?",
    "How do I configure screen sharing?",
])
def test_reported_or_unrelated_questions_stay_ordinary(ordinary):
    assert question_kind(ordinary, previous="preference") is None


def test_choice_without_named_subject_needs_feature_context():
    assert question_kind("那妳會選哪個？") is None
    assert question_kind("那妳會選哪個？", previous="abilities") == "preference"
    assert question_kind("重新想想，會選哪個？", previous="preference") == "reconsider"
