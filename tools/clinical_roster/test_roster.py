import unittest
from replay import Stream, at, sample, event, key, binding, experiment, case


def rows(s, h=0):
    return {case(r): r for r in s.snapshot(at(h))["rows"]}


class TestRoster(unittest.TestCase):
    def setUp(self):
        self.s = Stream()
        self.addCleanup(self.s.db.close)

    def test_six_states(self):
        self.s.append(sample())
        result = rows(self.s)
        self.assertEqual(
            [result[tuple(key(i))]["status"] for i in range(1, 7)],
            ["HIGH", "POSSIBLE", "NEW", "LEAVING", "OUT", "CONFLICT"],
        )
        self.assertFalse(any(r["verified_inpatient"] for r in result.values()))
        self.assertEqual(result[tuple(key(8))]["admission_at"], None)
        self.assertNotIn(tuple(key(13)), result)

    def test_long_stay_and_reactivation(self):
        self.s.append([binding(1), event(1, "admit", -2300), event(1, "note", 1)])
        self.assertEqual(rows(self.s)[tuple(key(1))]["status"], "LEAVING")
        self.assertEqual(self.s.changes(at(0), at(1))[0]["status"], "HIGH")

    def test_late_discharge(self):
        self.s.append(sample())
        self.assertEqual(rows(self.s, 3)[tuple(key(7))]["status"], "HIGH")
        self.assertEqual(rows(self.s, 4)[tuple(key(7))]["status"], "OUT")
        self.assertFalse(rows(self.s, 4)[tuple(key(7))]["materials"])

    def test_no_reopening(self):
        self.s.append(
            [
                binding(1),
                event(1, "discharge", -36),
                event(1, "note", -40, 0),
                event(1, "exam", -2),
            ]
        )
        self.assertEqual(rows(self.s)[tuple(key(1))]["status"], "OUT")

    def test_reused_patient_and_cross_org(self):
        for field in [0, 2]:
            other = key(2)
            other[1] = key(1)[1]
            other[field] = "DEMO_OTHER"
            self.s.append(
                [
                    binding(1),
                    binding(2, other),
                    event(1, "admit", -1),
                    event(2, "discharge", -1),
                ]
            )
            self.assertEqual(rows(self.s)[tuple(key(1))]["status"], "NEW")
            self.assertEqual(rows(self.s)[tuple(other)]["status"], "OUT")
            self.s.db.close()
            self.s = Stream()
            self.addCleanup(self.s.db.close)

    def test_duplicate_and_binding_conflict(self):
        self.s.append(sample() * 2)
        self.assertEqual(
            self.s.db.execute("select count(*) from ledger").fetchone()[0],
            len(sample()),
        )
        self.s.append([dict(binding(2, key(1)), seen=at(1))])
        self.assertTrue(
            all(rows(self.s, 1)[tuple(key(i))]["status"] == "CONFLICT" for i in (1, 2))
        )

    def test_versions(self):
        first = event(1, "note", -5, body="初版")
        latest = dict(event(1, "note", -5, 1, body="修订"), version=2)
        self.s.append([binding(1), first, latest, dict(first, seen=at(2))])
        self.assertEqual(
            rows(self.s)[tuple(key(1))]["materials"][0]["data"]["body"], "初版"
        )
        self.assertEqual(
            rows(self.s, 1)[tuple(key(1))]["materials"][0]["data"]["body"], "修订"
        )
        self.assertEqual(rows(self.s, 2)[tuple(key(1))]["status"], "CONFLICT")

    def test_terminal_and_conflict(self):
        self.s.append(
            [
                binding(1),
                event(1, "order", -1, order_status="取消"),
                dict(event(1, "order", 0, order_status="执行"), version=2),
                binding(2),
                event(2, "note", -2),
                event(2, "note", -2, body="其他"),
                binding(3),
                dict(event(3, "note", -1), state="deleted"),
            ]
        )
        self.assertEqual(
            [r["reasons"][0] for r in rows(self.s).values()],
            ["order_conflict", "same_version_conflict", "lifecycle_review"],
        )

    def test_temporal_guards(self):
        self.s.append(
            [
                binding(1),
                dict(event(1, "order", -4), immutable=False),
                dict(event(1, "admit", -1), seen=None),
            ]
        )
        self.assertEqual(self.s.unreplayable, 2)
        self.assertFalse(rows(self.s))
        self.assertRaises(
            ValueError, self.s.append, [event(1, "note", -1, submit_time=at(1))]
        )
        self.s.append([event(1, "admit", -1)])
        self.assertRaises(ValueError, rows, self.s)

    def test_wrong_target_atomic(self):
        self.assertRaises(
            ValueError,
            self.s.append,
            [binding(1), dict(binding(2), host=["hospital", "x", "y"])],
        )
        self.assertEqual(
            self.s.db.execute("select count(*) from ledger").fetchone()[0], 0
        )

    def test_incremental_and_cache_revision(self):
        from run import run

        first = event(1, "exam", -2, 0, report_id="DEMO_R", result="甲")
        second = dict(
            event(1, "exam", -2, 1, report_id="DEMO_R", result="乙"), version=2
        )
        conflict = dict(
            event(1, "exam", -2, 2, report_id="DEMO_X", result="丙"), version=3
        )
        batches = [
            dict(as_of=at(h), events=group)
            for h, group in enumerate(
                [[binding(1), event(1, "admit", -12), first], [second], [conflict]]
            )
        ]
        views = list(run(batches))
        self.assertEqual([v["changed"] for v in views], [1, 1, 1])
        for view, expected in zip(views[:2], ["甲", "乙"]):
            materials = view["snapshot"]["rows"][0]["materials"]
            self.assertEqual(
                [r["data"]["result"] for r in materials if r["kind"] == "exam"],
                [expected],
            )
        self.assertEqual(views[-1]["snapshot"]["rows"][0]["status"], "CONFLICT")

    def test_late_binding(self):
        self.s.append([event(1, "admit", -30), dict(binding(1), seen=at(2))])
        self.assertFalse(rows(self.s))
        self.assertEqual(rows(self.s, 2)[tuple(key(1))]["status"], "POSSIBLE")

    def test_fixed_cohort(self):
        out = experiment()
        self.assertEqual(out["metrics"]["outside_old_missed"], 2)
        self.assertEqual(out["exit_delay_hours"], 5)
        seq = out["sequence"]
        self.assertEqual({v["cache"]["cache_lab"]["denominator"] for v in seq}, {9})
        self.assertEqual(seq[0]["cache"]["cache_exam"]["received"], 0)
        self.assertEqual(seq[2]["cache"]["cache_exam"]["median_seconds"], 14400)
        self.assertEqual(seq[0]["cache"]["cache_lab"]["median_seconds"], 7200)


if __name__ == "__main__":
    unittest.main()
