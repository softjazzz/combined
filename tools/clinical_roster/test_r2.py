import unittest
from replay import Stream, at, event, binding, case, evaluate, key


def order(h=0, **data):
    return event(1, "order", h, order_status="新开", order_class="nondrug", **data)


class R2(unittest.TestCase):
    def setUp(self):
        self.s = Stream()
        self.addCleanup(self.s.db.close)
        self.s.append([binding(1)])

    def row(self, h=0):
        r = self.s.snapshot(at(h))["rows"][0]
        self.assertFalse(r["verified_inpatient"])
        return r

    def test_first_order(self):
        self.s.append([order(), event(1, "admit", -1, seen=2)])
        self.assertEqual(self.row()["status"], "NEW")
        self.assertIsNone(self.row()["admission_at"])
        self.assertEqual(self.row(2)["status"], "HIGH")
        self.assertEqual(self.row(2)["admission_at"], at(-1))

    def test_prior_registration(self):
        self.s.append([event(1, "registration", -80), order()])
        self.assertEqual(self.row()["status"], "POSSIBLE")

    def test_no_discharge_medication(self):
        self.s.append([order(order_type="出院带药")])
        self.assertEqual(self.row()["tier"], "hold")

    def test_old_order_arrives_late(self):
        self.s.append([order(-180, seen=0)])
        self.assertEqual(self.row()["tier"], "hold")

    def test_clock_and_silence(self):
        self.s.append([event(1, "admit", -2500), order(), event(1, "lab", 80)])
        self.assertEqual(self.row(72)["tier"], "primary")
        self.assertEqual(self.row(81)["reasons"], ["recently_active_silent"])
        self.assertEqual(self.row(81)["last_activity_at"], at(0))
        self.assertEqual(self.row(721)["status"], "LEAVING")
        self.s.append([event(1, "round", 722, body="合成查房")])
        self.assertEqual(self.row(722)["status"], "HIGH")

    def test_exit_plan_persists(self):
        self.s.append(
            [event(1, "admit", -2), event(1, "exit_plan", -1), event(1, "exam", 80)]
        )
        self.assertEqual(self.row()["status"], "LEAVING")
        self.assertEqual(self.row(81)["status"], "LEAVING")
        self.s.append([order(82), event(1, "discharge", 84, seen=90)])
        self.assertEqual(self.row(83)["status"], "HIGH")
        self.assertEqual(self.row(90)["status"], "OUT")

    def test_revision_cannot_refresh(self):
        e = order(-100)
        self.s.append([e, dict(e, seen=at(0))])
        self.assertEqual(self.row()["tier"], "hold")

    def test_separate_labels(self):
        self.s.append([order(), event(1, "discharge", -1, seen=4)])
        snap = self.s.snapshot(at(0))
        truth = {
            tuple(key(i)): dict(replayable=True, inside=i == 2, old=False)
            for i in (1, 2)
        }
        score = evaluate(snap, truth)
        self.assertEqual((score["fp"], score["fn"]), (1, 1))
        self.assertEqual(self.row(4)["status"], "CONFLICT")
        self.assertEqual(self.s.snapshot(at(0)), snap)
        self.assertEqual(case(snap["rows"][0]), tuple(key(1)))

    def test_first_and_surgery(self):
        self.s.append(
            [
                event(1, "admit", -300),
                event(1, "first", -160, body="合成首程"),
                event(1, "surgery", 1, body="合成手术"),
            ]
        )
        self.assertEqual(self.row(-159)["status"], "HIGH")
        self.assertEqual(self.row(1)["status"], "HIGH")
        self.assertEqual(self.row(1)["last_activity_at"], at(1))
