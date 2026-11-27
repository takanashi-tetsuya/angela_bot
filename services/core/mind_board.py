"""An authenticated view of the shared work. Exposes card order and edit history."""
import json


async def handle_board(mind, bus, kind, payload):
    if mind is None or not mind.active:
        await bus.publish("error", message="共有ボードは現在利用できないわ。")
        return
    store = mind.store
    conflict = False
    if kind == "mind.board.edit":
        try:
            store.edit_board(payload["version"], payload["order"], payload["request_id"])
        except ValueError:
            conflict = True
        else:
            mind.wake()
    board = store.board()
    await bus.publish("mind.board.state", current=dict(version=board.version, editor=board.last_editor,
                      order=[card.id for card in board.cards]),
                      history=[json.loads(event.text) for event in store.board_history(limit=6)],
                      colors={card.id: card.color for card in board.cards}, conflict=conflict)
