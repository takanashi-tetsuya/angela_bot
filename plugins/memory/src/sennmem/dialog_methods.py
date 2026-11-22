"""Project attributed routine and purpose statements without creating profile facts."""
from .implicit_preference import implicit_assertions, implicit_scope_keys


def method_markers(assertion):
    if not assertion.key:
        return ()
    goal, setting = implicit_scope_keys(assertion)
    keys = [(assertion.kind, assertion.key, goal, setting)]
    if assertion.supersedes_topic and (goal or setting):
        keys.append(("replacement", goal, setting))
    return keys


def _barriers(assertion):
    goal, setting = implicit_scope_keys(assertion)
    keys = {("report", assertion.key, goal, setting), ("withdraw", assertion.key, "", "")}
    for narrowed_goal, narrowed_setting in ((goal, ""), ("", setting), (goal, setting)):
        if narrowed_goal or narrowed_setting:
            keys.add(("withdraw", assertion.key, narrowed_goal, narrowed_setting))
            keys.add(("replacement", narrowed_goal, narrowed_setting))
    return keys


def current_methods(rows, erased_order):
    """Rows newest first. Retractions and explicit replacements bar earlier reports only."""
    live = set()
    for row in rows:
        placed = row["recorded_at"], row["seq"]
        for item in reversed(implicit_assertions(row["text"])):
            if not item.key or item.start < 0 or item.start >= item.end or row["text"][item.start:item.end] != item.quote:
                continue
            if item.kind == "report":
                keys = _barriers(item)
                if live.isdisjoint(keys) and all(placed > erased_order(key) for key in keys):
                    yield row, item
            live.update(method_markers(item))
