"""Match and account records packed into bundles (build_data.RecordBundles)."""
import gzip
import json
import tempfile
import unittest
from pathlib import Path

import build_data as bd


def read(path: Path) -> dict:
    return json.loads(gzip.decompress(path.read_bytes()))


class Bundles(unittest.TestCase):
    def test_a_record_lands_in_the_bundle_its_id_points_to(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = bd.RecordBundles(Path(tmp), 4)
            b.add(8653966498, {"match_id": 8653966498, "name": "Слабый игрок"})
            b.add(8653966502, {"match_id": 8653966502})
            b.add(7, {"match_id": 7})
            self.assertEqual(b.close(), 2)
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), ["2.json.gz", "3.json.gz"])
            two = read(Path(tmp) / "2.json.gz")
            self.assertEqual(sorted(two), ["8653966498", "8653966502"])
            self.assertEqual(two["8653966498"]["name"], "Слабый игрок")
            self.assertEqual(read(Path(tmp) / "3.json.gz"), {"7": {"match_id": 7}})

    def test_closing_replaces_the_bundles_of_an_older_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = bd.RecordBundles(Path(tmp), 4)
            old.add(1, {"gone": True})
            old.close()
            new = bd.RecordBundles(Path(tmp), 4)
            new.add(2, {"kept": True})
            new.close()
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["2.json.gz"])

    def test_the_same_records_give_the_same_bytes(self):
        with tempfile.TemporaryDirectory() as one, tempfile.TemporaryDirectory() as two:
            for tmp in (one, two):
                b = bd.RecordBundles(Path(tmp), 4)
                b.add(5, {"a": 1})
                b.close()
            self.assertEqual((Path(one) / "1.json.gz").read_bytes(), (Path(two) / "1.json.gz").read_bytes())


if __name__ == "__main__":
    unittest.main()
