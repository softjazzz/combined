import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from copy import deepcopy
from ward import build, fixture, at, manage, read, verify


class Demo(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.src = fixture()
        self.case = self.src["cases"][0]

    def test_ward(self):
        for day, expected in enumerate([14, 15, 16, 14, 2, 1], 1):
            cutoff = at(day, 12)
            m, t, _ = build(self.src, cutoff)
            self.assertEqual(len(t["inpat_registration"]), expected)
            self.assertNotIn("discharge_record", t)
            self.assertTrue(
                all(not r["anchor_discharge_time"] for r in m["wards"][0]["cases"])
            )
            for rows in t.values():
                for r in rows:
                    self.assertTrue(
                        all(
                            not v or v <= cutoff
                            for k, v in r.items()
                            if k.endswith(("_time", "_datetime", "_at"))
                        )
                    )

    def test_visibility(self):
        self.assertNotIn("exam_item_report", build(self.src, at(2, 9))[1])
        self.assertEqual(len(build(self.src, at(2, 10))[1]["exam_item_report"]), 2)
        self.assertNotIn("pathology_exam_report", build(self.src, at(3, 8))[1])
        self.assertIn("pathology_exam_report", build(self.src, at(3, 9))[1])
        self.assertNotIn("consultation_record", build(self.src, at(2, 9))[1])
        self.assertIn("consultation_record", build(self.src, at(2, 11))[1])
        self.assertNotIn("surgery_record", build(self.src, at(2, 11))[1])
        self.assertIn("surgery_record", build(self.src, at(2, 12))[1])

    def test_revision(self):
        event = deepcopy(self.case["events"][0])
        event["data"].update(available_at=at(2, 13), record_content="修订后")
        self.case["events"].append(event)
        self.assertNotEqual(
            build(self.src, at(2, 12))[1]["admission_record"][0]["record_content"],
            "修订后",
        )
        self.assertEqual(
            build(self.src, at(2, 13))[1]["admission_record"][0]["record_content"],
            "修订后",
        )
        event["data"]["available_at"] = at(1, 4)
        self.assertRaises(ValueError, build, self.src, at(2, 13))

    def test_unknown(self):
        self.case["events"][0].pop("audit")
        self.case["events"][1]["data"].pop("available_at")
        self.assertEqual(build(self.src, at(1, 12))[2], 2)

    def test_identity(self):
        self.case["events"][0]["identity"] = self.src["cases"][1]["identity"]
        self.assertRaises(ValueError, build, self.src, at(2, 12))
        self.case["events"].clear()
        self.case["discharge_identity"] = {}
        self.assertRaises(ValueError, build, self.src, at(2, 12))

    def test_links(self):
        report = next(
            e for e in self.case["events"] if e["table"] == "labtest_item_report"
        )
        report["data"]["test_id"] = "DEMO_L2_0"
        self.assertRaises(ValueError, build, self.src, at(2, 12))

    def test_protected_target(self):
        path = self.root / "demo_standard"
        path.mkdir()
        db = path / "demo_cdm.sqlite"
        db.write_bytes(b"foreign")
        for op in ["init", "reset", "uninstall"]:
            self.assertRaises(ValueError, manage, self.root, op, "standard", build())
        self.assertEqual(db.read_bytes(), b"foreign")
        self.assertRaises(ValueError, manage, self.root, "init", "production", build())

    def test_cycle(self):
        for mode, b in [
            ("standard", build()),
            ("historical", build(self.src, at(2, 10))),
        ]:
            path = self.root / ("demo_" + mode)
            manage(self.root, "init", mode, b)
            self.assertEqual(manage(self.root, "init", mode, b), "unchanged")
            self.assertEqual(
                read(path)["daily_course_record"][0]["record_content"],
                b[1]["daily_course_record"][0]["record_content"],
            )
            manage(self.root, "reset", mode, b)
            verify(path)
            manage(self.root, "uninstall", mode)
            self.assertFalse(path.exists())

    def test_tamper(self):
        manage(self.root, "init", "standard", build())
        (self.root / "demo_standard/manifest.json").write_bytes(b"{}")
        self.assertRaises(ValueError, manage, self.root, "reset", "standard", build())


if __name__ == "__main__":
    unittest.main()
