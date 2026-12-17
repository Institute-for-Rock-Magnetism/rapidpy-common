"""Adding a later run to a specimen's published steps."""
from pathlib import Path
import tempfile
import unittest

from rapidpy_common.data_model import SpecimenMeta
from rapidpy_common.io.measurement_bundle import read_published_series
from rapidpy_common.thermal import preheated_label, temperature_c


class MeasurementSeriesTests(unittest.TestCase):
    def test_nothing_published_starts_a_new_series_and_loose_files_are_refused(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.assertIsNone(read_published_series(folder, SpecimenMeta("S1"), simulated=False))
        (folder / "S1").write_text("from another program\n", encoding="ascii")
        with self.assertRaisesRegex(ValueError, "no complete RAPID bundle"):
            read_published_series(folder, SpecimenMeta("S1"), simulated=False)

    def test_thermal_step_comes_first_and_only_once(self):
        self.assertEqual(preheated_label(("TT250", "SUSC")), "TT250")
        self.assertIsNone(preheated_label(("NRM",)))
        self.assertEqual(temperature_c("TT250"), 250)
        for labels in (("NRM", "TT250"), ("TT250", "TT300")):
            with self.subTest(labels), self.assertRaises(ValueError):
                preheated_label(labels)


if __name__ == "__main__":
    unittest.main()
