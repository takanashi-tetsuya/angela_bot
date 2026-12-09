import json
import unittest
from packages.protocol.contracts.memory import RetrievedMemory
from services.core.chatbot.native_memory_tool import compact_recall_context


class CompactContextTests(unittest.TestCase):
    def test_repeated_access_metadata_removed_but_date_and_source_remain(self):
        raw = {"events": [{"id":"id-1","speaker":"123","recorded_at":"2026-12-01",
                           "event_on":"2026-11-30","original":"私の話",
                           "recalled_at":"2026-12-10","previous_recalled_at":"2026-12-09"}],
               "claims": [{"kind":"preference","key":"a","value":"b","quote":"私の話","source_id":"id-1"}],
               "memories": [{"id":"id-1","memory":"私の話"}],
               "temporal_reference":{"as_of":"2026-12-10","observed_at":"2026-12-10","timezone":"Asia/Tokyo"}}
        result = RetrievedMemory("legacy long context", raw)
        compact = compact_recall_context(result)
        packet = json.loads(compact.split("\n",1)[1])
        self.assertEqual(packet["events"][0]["id"], "id-1")
        self.assertEqual(packet["events"][0]["event_on"], "2026-11-30")
        self.assertNotIn("recalled_at", compact)
        self.assertNotIn("observed_at", compact)
        self.assertNotIn("quote", packet["claims"][0])
        self.assertNotIn("memories", packet)
        self.assertIn("previous_recalled_at", raw["events"][0])
        self.assertEqual(result.context, "legacy long context")

    def test_budget_omits_whole_rows_and_marks_omissions(self):
        raw = {"events": [{"id":str(i),"original":"文"*500} for i in range(12)],
               "claims": [{"kind":"preference","value":"最新の修正","source_id":"correction"}]}
        compact = compact_recall_context(RetrievedMemory("old",raw))
        packet = json.loads(compact.split("\n",1)[1])
        self.assertLessEqual(len(compact.encode()),6000)
        self.assertGreater(packet["omitted"]["events"],0)
        self.assertEqual(packet["claims"][0]["value"],"最新の修正")
        self.assertEqual(len(raw["events"]),12)
