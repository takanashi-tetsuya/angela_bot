"""Project a character's current intention onto the renderer's bounded capabilities."""
from services.autonomy.behavior import BEHAVIORS
from services.autonomy.model import Decision


class MindPresentation:
    def __init__(self, runtime):
        self.runtime = runtime

    def preference(self, eligible):
        note = self.runtime.store.presentation_note()
        if note is None or note.activity not in eligible:
            return None, None
        rule = BEHAVIORS[note.activity]
        # The renderer receives a capability, never private note text. The director
        # independently enforces target, duration, cooldown and interruption rules.
        decision = Decision(action=note.activity, attention=rule.targets[0],
                            goal="reflect", reason="current character intention",
                            duration=sum(rule.duration) / 2, priority=rule.priority,
                            interruptible=True, speak=False, next_evaluation=60.)
        return note.id, decision

    def record_result(self, execution_id, action, status):
        self.runtime.store.record_execution_result(execution_id, action, status)
