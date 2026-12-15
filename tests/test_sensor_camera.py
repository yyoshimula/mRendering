"""sensor_camera（カメラゲイン表・ゲイン × 露光掃引）と sensor_electrons の ADC 段の検査。

Run with: python -m unittest tests.test_sensor_camera
"""
from __future__ import annotations

import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import sensor_camera as sc  # noqa: E402

TABLE = {
    'name': 'test cam', 'gain_unit': 'G', 'adc_bits': 16, 'saturation_adu': 62000,
    'full_well_e': 65000,
    'points': [
        {'gain': 0, 'mode': 'LGC', 'e_per_adu': 4.0, 'read_noise_e': 6.0},
        {'gain': 1600, 'mode': 'HGC', 'e_per_adu': 0.25, 'read_noise_e': 1.5},
        {'gain': 1700, 'mode': 'HGC', 'e_per_adu': 0.2, 'read_noise_e': 2.0,
         'full_well_e': 12000},
    ],
}


def _write_table(d=TABLE) -> Path:
    tmp = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False, encoding='utf-8')
    json.dump(d, tmp)
    tmp.close()
    return Path(tmp.name)


class GainTableTests(unittest.TestCase):
    def setUp(self):
        self.t = sc.CameraGainTable.load(_write_table())

    def test_exact_point_and_full_well_caps(self):
        g0 = self.t.resolve(0)
        self.assertEqual(g0.e_per_adu, 4.0)
        self.assertEqual(g0.full_well_e, 65000)            # 画素フルウェル < 62000×4
        g1 = self.t.resolve(1600)
        self.assertAlmostEqual(g1.full_well_e, 62000 * 0.25)  # ADC 飽和が先
        g2 = self.t.resolve(1700)
        self.assertEqual(g2.full_well_e, 12000)            # 点の実測値
        self.assertAlmostEqual(g2.read_noise_adu, 10.0)

    def test_interpolation_within_mode_is_log_linear(self):
        g = self.t.resolve(1650)
        self.assertTrue(g.interpolated)
        self.assertAlmostEqual(math.log10(g.e_per_adu),
                               0.5 * (math.log10(0.25) + math.log10(0.2)))
        self.assertAlmostEqual(g.read_noise_e, 1.75)

    def test_no_interpolation_across_mode_switch_or_outside(self):
        with self.assertRaises(ValueError):
            self.t.resolve(800)
        with self.assertRaises(ValueError):
            self.t.resolve(5000)

    def test_apply_overrides_args(self):
        import argparse
        a = argparse.Namespace(gain_e_per_adu=1.0, read_noise_e=3.0, full_well_e=60000.0)
        self.t.resolve(1700).apply(a)
        self.assertEqual((a.gain_e_per_adu, a.read_noise_e, a.full_well_e,
                          a.saturation_adu, a.adc_bits), (0.2, 2.0, 12000.0, 62000.0, 16))

    def test_parse_sweep_list(self):
        self.assertEqual(sc.parse_sweep_list('0, 1600;1700'), [0.0, 1600.0, 1700.0])
        self.assertEqual(sc.parse_sweep_list('table', self.t), [0.0, 1600.0, 1700.0])
        self.assertEqual(sc.parse_sweep_list(None), [])
        with self.assertRaises(ValueError):
            sc.parse_sweep_list('table')


class SweepTests(unittest.TestCase):
    def _gain(self, g, rn=2.0, fw=12000.0, sat=62000.0):
        return sc.SensorGain(setting=g, e_per_adu=g, read_noise_e=rn, full_well_e=fw,
                             saturation_adu=sat, adc_bits=16)

    def test_evaluate_frame_snr_and_saturation(self):
        sig = np.zeros((32, 32))
        sig[16, 16] = 10000.0          # ピーク
        sig[16, 17] = 5000.0
        sig[16, 18] = 50.0             # ピークの 0.5% → 開口外
        row = sc.evaluate_frame(sig, sky_e_px=100.0, gain=self._gain(0.5), exposure_s=1.0,
                                frame=0, time_s=0.0)
        self.assertEqual(row.n_pix, 2)
        self.assertEqual(row.saturated_px, 0)
        self.assertAlmostEqual(row.signal_e, 15000.0)
        expect = 15000.0 / math.sqrt(15000.0 + 2 * (100.0 + 4.0 + 0.25 / 12))
        self.assertAlmostEqual(row.snr, expect)
        self.assertAlmostEqual(row.peak_adu, (10000.0 + 100.0) / 0.5)

        sat = sc.evaluate_frame(sig, 100.0, self._gain(0.1, fw=6000.0), 1.0, frame=0, time_s=0.0)
        self.assertEqual(sat.saturated_px, 1)
        self.assertAlmostEqual(sat.peak_adu, 6000.0 / 0.1)
        self.assertLess(sat.signal_e, 15000.0)

    def test_bright_scale_affects_saturation_not_snr(self):
        sig = np.zeros((8, 8)); sig[4, 4] = 10000.0
        g = self._gain(0.5, rn=2.0, fw=30000.0)
        base = sc.evaluate_frame(sig, 10.0, g, 1.0, frame=0, time_s=0.0)
        up = sc.evaluate_frame(sig, 10.0, g, 1.0, frame=0, time_s=0.0, bright_scale=4.0)
        self.assertAlmostEqual(up.snr, base.snr)
        self.assertEqual(up.saturated_px, 1)
        self.assertEqual(base.saturated_px, 0)
        self.assertAlmostEqual(up.headroom, 30000.0 / (40000.0 + 10.0))
        self.assertAlmostEqual(base.headroom, 30000.0 / 10010.0)
        self.assertAlmostEqual(up.peak_adu, 30000.0 / 0.5)
        down = sc.evaluate_frame(sig, 10.0, g, 1.0, frame=0, time_s=0.0, bright_scale=0.1)
        self.assertEqual(down.bright_scale, 1.0)      # 1 未満は持ち上げない

    def test_recommend_prefers_unsaturated_max_min_snr(self):
        sig = np.zeros((8, 8)); sig[4, 4] = 10000.0
        gains = [self._gain(0.1, rn=1.0, fw=6000.0),    # 飽和
                 self._gain(0.5, rn=2.0, fw=30000.0),   # 非飽和・低 RN
                 self._gain(4.0, rn=6.0, fw=65000.0)]   # 非飽和・高 RN
        rows = [sc.evaluate_frame(sig, 10.0, g, 1.0, frame=0, time_s=0.0) for g in gains]
        summ = sc.summarize(rows, gains, [1.0])
        best = sc.recommend(summ)
        self.assertEqual(best.gain.setting, 0.5)
        self.assertTrue(best.ok)
        text = sc.format_report(summ, None, best)
        self.assertIn('推奨: gain 0.5', text)

    def test_recommend_min_headroom(self):
        sig = np.zeros((8, 8)); sig[4, 4] = 10000.0
        gains = [self._gain(0.5, rn=1.0, fw=12000.0),    # 余裕 ×1.2、SNR 高
                 self._gain(4.0, rn=6.0, fw=65000.0)]    # 余裕 ×6.5、SNR 低
        rows = [sc.evaluate_frame(sig, 10.0, g, 1.0, frame=0, time_s=0.0) for g in gains]
        summ = sc.summarize(rows, gains, [1.0])
        self.assertEqual(sc.recommend(summ).gain.setting, 0.5)
        self.assertEqual(sc.recommend(summ, min_headroom=2.0).gain.setting, 4.0)
        best = sc.recommend(summ, min_headroom=10.0)        # 該当なし → 条件付き
        self.assertIn('条件付き', sc.format_report(summ, None, best, None, 10.0))

    def test_recommend_when_everything_saturates(self):
        sig = np.zeros((8, 8)); sig[4, 4] = 1e6
        gains = [self._gain(0.1, fw=6000.0), self._gain(0.5, fw=30000.0)]
        rows = [sc.evaluate_frame(sig, 10.0, g, 1.0, frame=0, time_s=0.0) for g in gains]
        best = sc.recommend(sc.summarize(rows, gains, [1.0]))
        self.assertFalse(best.ok)
        self.assertIn('条件付き', sc.format_report(sc.summarize(rows, gains, [1.0]), None, best))


class AdcStageTests(unittest.TestCase):
    """sensor_electrons の ADC 段（量子化・飽和）。Mitsuba が無ければスキップ。"""

    def setUp(self):
        try:
            import ground_observation as go  # noqa: F401
        except Exception as exc:  # noqa: BLE001
            raise unittest.SkipTest(f'ground_observation を import できない: {exc}')
        self.go = go

    def _args(self, **over):
        a = self.go.parse_args([])
        a.aperture_m = 0.3; a.throughput = 0.7; a.exposure_s = 1.0
        a.quantum_efficiency = 0.8; a.read_noise_e = 0.0; a.sun_irradiance_wm2 = 1361.0
        for k, v in over.items():
            setattr(a, k, v)
        return a

    def test_quantized_and_clipped_at_adc_saturation(self):
        go = self.go
        a = self._args(gain_e_per_adu=0.1, full_well_e=1e9, adc_bits=16, saturation_adu=None)
        E = 1361.0 * 10 ** (-0.4 * (5 - go.SUN_APPARENT_MAG))   # 明るい → 飽和
        adu = go.sensor_electrons(np.full((8, 8), E), a, np.random.default_rng(0))
        self.assertTrue(np.all(adu == 65535.0))
        a.saturation_adu = 62000.0
        adu = go.sensor_electrons(np.full((8, 8), E), a, np.random.default_rng(0))
        self.assertTrue(np.all(adu == 62000.0))

        a = self._args(gain_e_per_adu=1.0, full_well_e=1e12)
        E = 1361.0 * 10 ** (-0.4 * (13 - go.SUN_APPARENT_MAG))
        adu = go.sensor_electrons(np.full((64, 64), E), a, np.random.default_rng(0))
        self.assertTrue(np.all(adu == np.round(adu)))
        self.assertAlmostEqual(adu.mean() / 2209, 1.0, delta=0.1)
        a.adc_quantize = False
        a.read_noise_e = 3.0      # RN 0 だとポアソン値そのものが整数なので RN を入れる
        adu = go.sensor_electrons(np.full((64, 64), E), a, np.random.default_rng(0))
        self.assertFalse(np.all(adu == np.round(adu)))

    def test_gain_changes_read_noise_in_adu_not_electrons(self):
        go = self.go
        a = self._args(read_noise_e=20.0, full_well_e=1e12, adc_bits=16)
        img = np.zeros((64, 64))
        a.gain_e_per_adu = 1.0
        s1 = go.sensor_electrons(img, a, np.random.default_rng(1)).std()
        a.gain_e_per_adu = 4.0
        s4 = go.sensor_electrons(img, a, np.random.default_rng(1)).std()
        self.assertAlmostEqual(s1 / s4, 4.0, delta=0.4)


if __name__ == '__main__':
    unittest.main()
