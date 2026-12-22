"""Offline tests. No credentials or network requests."""
import unittest
from unittest.mock import Mock, patch
import history_guard_status as audit


class StatusTests(unittest.TestCase):
    key = ("2027-01-11","試験SC","18:00-21:00")

    def test_order(self):
        events=[]
        def read():
            events.append("history")
            return {self.key:2},set()
        def transport(path,body):
            events.append(path)
            self.assertEqual(body["before"],2)
            self.assertEqual(set(body),{"before","id"})
            self.assertTrue(body["id"].startswith("test-"))
            return {"state":None}
        self.assertEqual(audit.check(read,transport),"CLEAR_REHEARSAL_ONLY")
        self.assertEqual(events,["history","/status","history"])

    def test_locked(self):
        for phase in ("pending","confirmed"):
            transport=Mock(return_value={"state":{"phase":phase,"before":1}})
            self.assertEqual(audit.check(lambda:({self.key:1},set()),transport),"BLOCKED")

    def test_changed(self):
        for changed in [({self.key:2},set()),({self.key:1},{self.key})]:
            read=Mock(side_effect=[({self.key:1},set()),changed])
            with self.assertRaisesRegex(RuntimeError,"HISTORY_CHANGED"):
                audit.check(read,Mock(return_value={"state":None}))

    def test_no_query(self):
        for sample in [({},set()),({self.key:4},set()),({self.key:1},{self.key}),({self.key:False},set())]:
            transport=Mock()
            with self.assertRaises(RuntimeError):
                audit.check(lambda:sample,transport)
            transport.assert_not_called()

    def test_expired(self):
        with self.assertRaisesRegex(RuntimeError,"STALE_HISTORY"):
            audit.check(lambda:({self.key:1},set()),Mock(return_value={"state":None}),Mock(side_effect=[0,1,121]))

    def test_status_scope(self):
        with patch.object(audit,"call") as call:
            with self.assertRaises(RuntimeError):
                audit.status_only("/begin",{})
            call.assert_not_called()
            for response in [{},{"state":None,"ok":False},{"state":{"before":True}}]:
                call.return_value=response
                with self.assertRaises(RuntimeError):
                    audit.status_only("/status",{})


if __name__=="__main__":
    unittest.main()
