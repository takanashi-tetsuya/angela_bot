"""Derive non-executable follow-up proposals from a verified receipt or failure."""

def suggest(finding: str, change: str) -> str:
    if change == "unchanged":
        return ""
    return {
        "mutable_default": "檢閱將可變預設參數改為每次呼叫建立的修改草案，並比較連續兩次呼叫的測試結果。",
        "syntax_error": "檢查標示位置的語法，提出修訂後再執行該檔案的測試。",
        "test_failure": "檢查失敗項目的斷言與最近的修改，修訂後重新申請執行同一組測試。",
        "issue_observed": "比較議題狀態和最後更新時間，確認是否需要調整追蹤計畫。" if change == "changed" else "",
        "document_observed": "核對有變動的段落是否影響原目標，再決定是否建立後續任務。" if change == "changed" else "",
        "observation": "檢查本次變動與目標的關聯，再決定是否建立後續任務。" if change == "changed" else "",
    }.get(finding, "")
