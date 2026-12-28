import unittest
from tempfile import TemporaryDirectory
from pathlib import Path
from threading import Lock
from persistent_guard import Journal,guarded_topup

class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"state.json"
        self.j=Journal(self.path)
        self.j.save({"pending":None})
        self.n=0
        self.calls=0
        self.messages=[]
    def run_guard(self,submit):
        return guarded_topup(Journal(self.path),"mock-session",lambda:self.n,lambda:4,submit,self.messages.append,Lock(),4)
    def success(self):
        self.assertIsNotNone(self.j.load()["pending"])
        self.calls+=1
        self.n+=1
        return "SUCCESS"
    def test_normal(self):
        self.assertEqual(self.run_guard(self.success),"DONE")
        self.assertEqual(self.calls,4)
        self.assertIsNone(self.j.load()["pending"])
        self.assertEqual(self.run_guard(self.success),"DONE")
        self.assertEqual(self.calls,4)
    def test_unknown_restart(self):
        def unknown():
            self.calls+=1
            return "UNKNOWN"
        self.assertEqual(self.run_guard(unknown),"STOP_UNVERIFIED")
        self.assertEqual(self.run_guard(self.success),"STOP_LOCKED")
        self.n=1
        self.assertEqual(self.run_guard(self.success),"STOP_LOCKED")
        self.assertEqual(self.calls,1)
        self.assertIn("禁止重试",self.messages[-1])
    def test_missing(self):
        self.path.unlink()
        self.assertEqual(self.run_guard(self.success),"STOP_LOCKED")
        self.assertEqual(self.calls,0)
    def test_corrupt(self):
        self.path.write_text("bad")
        self.assertEqual(self.run_guard(self.success),"STOP_LOCKED")
        self.assertEqual(self.calls,0)
    def test_interrupted_submission_is_not_replayed(self):
        def stop():
            raise SystemExit("interrupted")
        self.assertEqual(self.run_guard(stop),"STOP_UNVERIFIED")
        self.assertFalse(self.j.load()["pending"]["ack"])
        self.assertEqual(self.run_guard(self.success),"STOP_LOCKED")
        self.assertEqual(self.calls,0)

    def test_crash(self):
        class AbruptExit(BaseException):
            pass
        def crash():
            raise AbruptExit()
        with self.assertRaises(AbruptExit):
            self.run_guard(crash)
        self.assertEqual(self.run_guard(self.success),"STOP_LOCKED")
    def test_mismatch(self):
        self.assertEqual(self.run_guard(lambda:"SUCCESS"),"STOP_UNVERIFIED")
        self.assertEqual(self.run_guard(self.success),"STOP_LOCKED")

if __name__=="__main__":
    unittest.main()
