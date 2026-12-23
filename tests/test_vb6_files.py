"""VB6's sample, .rmg, .UP and .stat lines, and adding them beside the .sam file."""
from datetime import datetime
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from rapidpy_common.data_model import MeasurementStep, SpecimenMeta
from rapidpy_common.io import sample_files, vb6_format
from rapidpy_common.io.cit_sam import CitSamEntry, CitSamHeader, locality_fields, read_cit_sam, write_cit_sam
from rapidpy_common.io.magic_writer import append_measurement
from rapidpy_common.io.rmg_reader import read_rmg
from rapidpy_common.io.rmg_writer import RmgTreatment, describe_rmg_treatment
from rapidpy_common.io.sample_files import SampleFiles
from rapidpy_common.io.specimen_reader import read_specimen
from rapidpy_common.io.specimen_writer import specimen_row, write_header

WHEN = datetime(2026, 12, 16, 15, 7, 8)


def step(label='NRM', **changes):
    values = dict(demag_label=label, gdec=4.06, ginc=38.8, sdec=5.4, sinc=-8.25, moment=4.534e-3, error_angle=1.9,
                  crdec=359.96, crinc=70.7, sdx=1.4925e-3, sdy=-8.5411e-5, sdz=4.27677470803859e-3,
                  operator='YZ', timestamp=WHEN, axis_sd_raw=(11.435912, 9.2377065, .168926))
    return MeasurementStep(**(values | changes))


def block(is_up=True):
    return SimpleNamespace(is_up=is_up, zero_before=(.15651266, -.3302213, 0.), zero_after=(1e-12, 2., 3.),
                           positions=((107.58576,) * 3,) * 4, holder_positions=((-.0010074087,) * 3,) * 4)


STATISTICS = SimpleNamespace(sig_drift=4217.4, sig_holder=250000., sig_induced=216.7, sig_noise=51.7,
                             fischer_sd_deg=.4, error_horizontal_deg=-.5, up_to_down=1.)


class Vb6FormatTests(unittest.TestCase):
    def test_numbers_follow_vb6(self):
        cases = {
            vb6_format.write_num: [(4.1, '004.1'), (359.96, '360.0'), (-5.25, '-05.3'), (-.01, '00.0'), (1234.5, '01235'),
                                   (-150, '-0150'), (2.5e5, '99999')],
            vb6_format.write_inc: [(38.8, ' 38.8'), (-8.25, '-08.3'), (-.01, '-00.0'), (123.4, '123.4')],
            vb6_format.format_number: [(11.435912, '11.43591'), (.0410184, '0.041018'), (123.45678, '123.4568')],
            vb6_format.print_number: [(0, ' 0 '), (None, ' 0 '), (4.27677470803859e-3, ' 4.27677470803859E-03 '),
                                      (.001492491088998, ' 0.001492491088998 '), (-1.0000000000000100e-9, '-1.00000000000001E-09 '),
                                      (200., ' 200 ')],
        }
        for convert, pairs in cases.items():
            for value, text in pairs:
                with self.subTest(convert.__name__, value=value):
                    self.assertEqual(convert(value), text)
        self.assertEqual(vb6_format.scientific(107.58576, 7, 1), '1.0758576E+2')
        self.assertEqual(vb6_format.scientific(9.999e-4, 2, 2), '1.00E-03')

    def test_labels_keep_six_columns_and_repeat_what_vb6_cut(self):
        cases = [('NRM', ('NRM   ', '')), ('AF20', ('AF 200', '')), ('TT250', ('TT 250', '')), ('AF120', ('AF1200', '')),
                 ('AFmax100', ('AFmax0', 'AFmax1000')), ('IRMz100', ('IRMz00', 'IRMz1000')), ('AF2.55', ('AF  26', 'AF25.5')),
                 ('ARM100_0.05', ('ARM   ', 'ARM1000_0.5'))]
        for label, expected in cases:
            with self.subTest(label):
                treatment = describe_rmg_treatment(label)
                got = vb6_format.step_label(treatment.step_type, treatment.level, treatment.bias_field_g)
                self.assertEqual(got, expected)

    def test_sam_locations_keep_every_decimal(self):
        cases = ((44.1, -93.2, 8.2, None, 12.), (44.97399, -93.2327712345, .5, None, 30.), (-8.5, -103.5, -12.5, 10., None),
                 (0.00001, 179.123456789, 0., None, None))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'set.sam'
            for latitude, longitude, declination, fold, bedding in cases:
                with self.subTest(latitude=latitude, longitude=longitude):
                    write_cit_sam(path, CitSamHeader(latitude_n=latitude, longitude_e=longitude,
                        magnetic_declination_e=declination, fold_axis_azimuth=fold, bedding_strike=bedding),
                        [CitSamEntry('A-1')])
                    header, entries = read_cit_sam(path)
                    self.assertEqual((header.latitude_n, header.longitude_e, header.magnetic_declination_e,
                                      header.fold_axis_azimuth, header.bedding_strike),
                                     (latitude, longitude, declination, fold, bedding))
                    self.assertEqual(entries[0].specimen_name, 'A-1')
            write_cit_sam(path, CitSamHeader(latitude_n=44.1, longitude_e=-93.2, magnetic_declination_e=8.2), [])
            self.assertEqual(path.read_text().splitlines()[2], ' 44.1 -93.2   8.2', 'one decimal keeps VB6 columns')
            write_cit_sam(path, CitSamHeader(magnetic_declination_e=-120.), [])
            self.assertEqual(read_cit_sam(path)[0].magnetic_declination_e, 240.)

    def test_hand_typed_sam_locations(self):
        for line, expected in ((' 44.1 -103.5   8.2', ['44.1', '-103.5', '8.2']), ('47.2 -122.1', ['47.2', '-122.1', '']),
                               ('44.97399 -93.23277 0.5', ['44.97399', '-93.23277', '0.5']),
                               ('44.97399\t-93.23277\t10.5\t20', ['44.97399', '-93.23277', '10.5'])):
            self.assertEqual(locality_fields(line)[:3], expected, line)

    def test_sample_line_and_reading_it_back(self):
        row = specimen_row(step('AF20'), describe_rmg_treatment('AF20'), 'Hargraves Magnetometer')
        self.assertEqual(row, 'AF 200 004.1  38.8 005.4 -08.3 4.53E-03 001.9 360.0  70.7 11.43591 9.237707 0.168926 '
                              'hargrave 2026-12-16 15:07:08 \r\n')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'S1'
            write_header(path, SpecimenMeta('S1', comment='c' * 120, core_plate_strike=28.5, volume=.125))
            with path.open('ab') as stream:
                for label in ('NRM', 'AF0', 'AF20', 'AFmax100', 'TT250'):
                    stream.write(specimen_row(step(label), describe_rmg_treatment(label)).encode())
            meta, steps = read_specimen(path)
        self.assertEqual((len(meta.comment), meta.core_plate_strike, meta.volume), (120, 28.5, .125))
        self.assertEqual([item.demag_label for item in steps], ['NRM', 'AF', 'AF200', 'AFmax1000', 'TT250'])
        self.assertEqual([item.gdec for item in steps], [4.1] * 5)
        self.assertEqual(steps[2].treat_ac_field_mT(), 20.)
        self.assertEqual(steps[2].timestamp, WHEN)

    def test_magic_fields_come_from_the_treatment(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'measurements.txt'
            for label in ('AF20', 'ARM100_0.05', 'IRM100'):
                append_measurement(path, SpecimenMeta('S1'), step(label), treatment=describe_rmg_treatment(label))
            rows = [line.split('\t') for line in path.read_text().splitlines()[2:]]
        self.assertEqual([row[6:8] for row in rows], [['0.02', ''], ['0.1', '5e-05'], ['', '0.1']])

    def test_long_names_survive_a_sam_file(self):
        name = 'a-specimen-name-well-past-22-columns'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'set.sam'
            write_cit_sam(path, CitSamHeader(), [CitSamEntry('short', 12.3, 'aa'), CitSamEntry(name)])
            _, entries = read_cit_sam(path)
            self.assertEqual([entry.specimen_name for entry in entries], ['short', name])
            with self.assertRaisesRegex(ValueError, 'longer than 22'):
                write_cit_sam(path, CitSamHeader(), [CitSamEntry(name, 1.)])


class SampleFilesTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.set, self.pending = root / 'KL07', root / 'data' / '.rapidpy-sample-files'
        self.set.mkdir()
        self.original = b'drill core\r\n          28.5  32.0  22.2   9.5   1.0\r\nNRM    from VB6 \r\n'
        (self.set / 'S1').write_bytes(self.original)
        self.files = SampleFiles(self.set, self.pending, instrument='Hargraves Magnetometer')

    def add(self, label='NRM', **changes):
        values = dict(blocks=(block(False), block(True)), statistics=STATISTICS, holder_emu=(3.00000000000001e-9, 4e-9, 0.))
        return self.files.add_step(SpecimenMeta('S1', comment='drill core'), step(label),
                                   describe_rmg_treatment(label), **(values | changes))

    def test_each_result_is_added_after_everything_already_there(self):
        self.assertEqual(self.add(), '')
        self.assertEqual(self.add('AF20', holder_emu=None), '')
        data = (self.set / 'S1').read_bytes()
        self.assertTrue(data.startswith(self.original))
        self.assertEqual(data.count(b'\r\n'), 5)
        rmg = (self.set / 'S1.rmg').read_bytes().decode().split('\r\n')
        self.assertEqual(rmg[0], 'S1,drill core,Vol: 1, ')
        self.assertTrue(rmg[2].startswith('Instrument: Hargraves Magnetometer, 0 , 0 , 0 , 0 , 0 , 0 , 0 , 0 , 0 , 3.00000000000001E-09 '))
        self.assertTrue(rmg[2].endswith(',12/16/2026 03:07:08 PM  '))
        self.assertTrue(rmg[3].startswith('Time: 2026-12-16 15:07,'))
        self.assertTrue(rmg[5].startswith('AF, 200 , 0 , 0 , 0 , 4.27677470803859E-03 ,'))
        records = read_rmg(self.set / 'S1.rmg')
        self.assertEqual([(item.step_type, item.step_value) for item in records], [('NRM', 0.), ('AF', 200.)])
        self.assertEqual(records[0].timestamp, '2026-12-16 15:07:08')
        up = (self.set / 'NRM   .UP').read_bytes().decode().split('\r\n')
        self.assertEqual(len(up), 22)
        self.assertEqual(up[1], 'S1|D|2|Z|1|1|1.5651266E-1,-3.3022130E-1,0.0000000E+0|2026-12-16 15:07:08')
        self.assertEqual((self.set / 'AF 200.stat').read_bytes().decode().split('\r\n')[1],
                         'S1     04217     99999     216.7     051.7     000.4     -00.5     1.000')
        self.assertEqual(list(self.pending.iterdir()), [])

    def test_a_busy_file_keeps_the_result_and_adds_it_later_in_order(self):
        real_open = Path.open

        def busy(path, mode='r', *args, **kwargs):
            if path.name == 'S1' and '+' in mode:
                raise PermissionError(13, 'in use')
            return real_open(path, mode, *args, **kwargs)

        # Both results waiting in one tick of the clock must still be added in order.
        with (patch.object(Path, 'open', busy), patch.object(sample_files, '_BUSY_SECONDS', 0),
              patch.object(sample_files.time, 'time_ns', return_value=1)):
            self.assertIn("isn't in", self.add())
            self.assertIn("isn't in", self.add('AF20'))
            with self.assertRaisesRegex(ValueError, 'Close any program'):
                self.files.check('S1')
        self.assertEqual((self.set / 'S1').read_bytes(), self.original)
        self.assertEqual(len(list(self.pending.iterdir())), 2)
        self.assertEqual(self.files.check('S1'), [])
        lines = (self.set / 'S1').read_bytes().decode().split('\r\n')
        self.assertEqual([line[:6] for line in lines[3:5]], ['NRM   ', 'AF 200'])

    def test_an_interrupted_addition_is_finished_once(self):
        for done in (0, 10, 1000):
            with self.subTest(done=done):
                (self.set / 'S1').write_bytes(self.original)
                with patch.object(SampleFiles, '_add_waiting', return_value=[]):
                    self.add(blocks=())
                row = specimen_row(step(), describe_rmg_treatment('NRM'), 'Hargraves Magnetometer').encode()
                with (self.set / 'S1').open('ab') as stream:
                    stream.write(row[:done])
                self.files.check('S1')
                self.assertEqual((self.set / 'S1').read_bytes(), self.original + row)

    def test_missing_files_start_as_vb6_started_them(self):
        (self.set / 'S1').unlink()
        self.files.add_step(SpecimenMeta('S1'), step(), RmgTreatment('NRM', 'NRM', 0.))
        self.assertTrue((self.set / 'S1').read_bytes().startswith(
            b'original spec file not found\r\n        000.0 000.0 000.0 000.0 001.0\r\nNRM   '))
        with (self.set / 'S1').open('ab') as stream:
            stream.write(b'note without a line ending')
        self.files.add_step(SpecimenMeta('S1'), step(), RmgTreatment('NRM', 'NRM', 0.))
        self.assertIn(b'line ending\r\nNRM   ', (self.set / 'S1').read_bytes())

    def test_up_side_adds_only_the_raw_readings(self):
        self.files.add_up('S1', RmgTreatment('NRM', 'NRM', 0.), [block()], STATISTICS, WHEN)
        self.assertEqual((self.set / 'S1').read_bytes(), self.original)
        self.assertEqual(sorted(path.name for path in self.set.iterdir()), ['NRM   .UP', 'NRM   .stat', 'S1'])


if __name__ == '__main__':
    unittest.main()
