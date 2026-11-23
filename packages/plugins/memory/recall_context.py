"""Select complete conversation records within the public recall contract."""
from packages.plugins.memory.src.sennmem.contracts import (ConversationMessage, MAX_CONTEXT_CHARACTERS,
                               MAX_CONTEXT_MESSAGES)


OMISSION_HINT = (
    'Conversation history or navigation hints were omitted to fit the context budget. '
    'This is a navigation hint, not a user assertion or source evidence. '
    'Do not treat omitted context as proof that an event did not occur.'
)


def bounded_recall_context(values, domain_hints):
    """Keep newest complete messages, with one common portfolio for all domains.

    Hints reserve their actual worst-case count/characters across the selected
    domains. Oversized records are omitted whole; message content, roles, IDs
    and sequence numbers are never rewritten. The current question is a
    separate RecallRequest field and is unaffected by this selection.
    """
    records = []
    for value in values:
        if isinstance(value, ConversationMessage):
            records.append(value.to_dict())
        elif isinstance(value, dict):
            if not isinstance(value.get('content'), str):
                raise ValueError('Conversation message content must be text')
            # Validate identity/role/sequence even if an oversized body will be
            # omitted. The original content is kept only as an unchanged value.
            checked = ConversationMessage(**{**value, 'content': ''})
            records.append({**checked.to_dict(), 'content': value['content']})
        else:
            raise ValueError('Conversation messages must be records')
    if len({row['id'] for row in records}) != len(records):
        raise ValueError('Conversation message IDs must be unique')
    if any(first['sequence'] >= second['sequence'] for first, second in zip(records, records[1:])):
        raise ValueError('Conversation sequence must be strictly increasing in supplied order')
    hints = {domain: tuple(values) for domain, values in domain_hints.items()}
    if any(not isinstance(value, str) for values in hints.values() for value in values):
        raise ValueError('visible_context must contain strings')

    def select(notice):
        hint_limit = MAX_CONTEXT_MESSAGES - bool(notice)
        char_limit = MAX_CONTEXT_CHARACTERS - (len(OMISSION_HINT) if notice else 0)
        selected_hints, omitted_hints = {}, {}
        for domain, values in hints.items():
            remaining, chosen, omitted = char_limit, [], 0
            for value in reversed(values):
                if len(chosen) >= hint_limit or len(value) > remaining:
                    omitted += 1
                    continue
                chosen.append(value)
                remaining -= len(value)
            selected_hints[domain] = tuple(reversed(chosen))
            omitted_hints[domain] = omitted
        count = max((len(values) for values in selected_hints.values()), default=0)
        characters = max((sum(map(len, values)) for values in selected_hints.values()), default=0)
        remaining, chosen = char_limit - characters, []
        for row in reversed(records):
            if len(chosen) >= hint_limit - count or len(row['content']) > remaining:
                continue
            chosen.append(row)
            remaining -= len(row['content'])
        chosen.reverse()
        return chosen, selected_hints, omitted_hints

    selected, chosen_hints, omitted_hints = select(False)
    incomplete = len(selected) != len(records) or any(omitted_hints.values())
    if incomplete:
        selected, chosen_hints, omitted_hints = select(True)
        chosen_hints = {domain: (*values, OMISSION_HINT) for domain, values in chosen_hints.items()}
    messages = tuple(ConversationMessage(**row) for row in selected)
    chosen_ids = {row['id'] for row in selected}
    omitted = [row for row in records if row['id'] not in chosen_ids]
    metadata = None if not incomplete else {
        'provided_message_count': len(records), 'selected_message_count': len(messages),
        'omitted_message_count': len(omitted),
        'omitted_message_characters': sum(len(row['content']) for row in omitted),
        'omitted_message_ids': [row['id'] for row in omitted[-MAX_CONTEXT_MESSAGES:]],
        'omitted_message_ids_complete': len(omitted) <= MAX_CONTEXT_MESSAGES,
        'omitted_hint_counts': omitted_hints, 'selection': 'newest_complete_messages_shared_across_domains',
        'message_content_truncated': False, 'question_preserved': True,
        'conversation_is_source_evidence': False,
    }
    return messages, chosen_hints, metadata
