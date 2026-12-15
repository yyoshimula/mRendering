"""tools/photon_transfer.py の検査（合成フレーム。Mitsuba 不要、FITS は astropy）。

Run with: python -m unittest tests.test_photon_transfer
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))

import photon_transfer as pt  # noqa: E402

G = 0.33          # e⁻/ADU
RN_E = 1.2        # e⁻
FW_E = 21800.0    # e⁻
BIAS = 300.0      # ADU
STEP = 4          # ADU 刻み（14 bit → 16 bit）
RATE_E = 2.0e5    # e⁻/s/px
SAT_ADU = 65535


def synth(t: float, rng: np.random.Generator, shape=(256, 256)) -> np.ndarray:
    """露光 t の合成フレーム: Poisson(rate·t) を FW でクリップ → /g + RN + bias → 刻み量子化。"""
    e = rng.poisson(RATE_E * t, size=shape).astype(np.float64)
    e = np.minimum(e, FW_E)
    adu = e / G + rng.normal(0.0, RN_E / G, size=shape) + BIAS
    adu = np.floor(adu / STEP + 0.5) * STEP
    return np.clip(adu, 0, SAT_ADU)


def dataset(rng, exposures):
    bias = [synth(0.0, rng) for _ in range(6)]
    flats = []
    for t in exposures:
        flats += [(t, synth(t, rng)), (t, synth(t, rng))]
    return bias, flats


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.rng = np.random.default_rng(42)
        self.exposures = [0.0005, 0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.08, 0.1, 0.15, 0.2]
        self.bias, self.flats = dataset(self.rng, self.exposures)

    def test_quantization_step_and_bias_noise(self):
        self.assertEqual(pt.quantization_step(self.bias), STEP)
        level, rn_adu = pt.read_noise_from_bias(self.bias)
        self.assertAlmostEqual(level, BIAS, delta=1.0)
        expect = np.hypot(RN_E / G, STEP / np.sqrt(12.0))
        self.assertAlmostEqual(rn_adu / expect, 1.0, delta=0.1)

    def test_fit_recovers_gain_read_noise_full_well(self):
        level, rn_adu = pt.read_noise_from_bias(self.bias)
        pts = [pt.pair_statistics(a[1], b[1], level) for a, b in zip(self.flats[0::2], self.flats[1::2])]
        fit = pt.fit_photon_transfer([p[0] for p in pts], [p[1] for p in pts], rn_adu, STEP, SAT_ADU)
        self.assertAlmostEqual(fit.e_per_adu / G, 1.0, delta=0.03)
        self.assertAlmostEqual(fit.read_noise_e / RN_E, 1.0, delta=0.15)
        self.assertAlmostEqual(fit.full_well_e / FW_E, 1.0, delta=0.15)
        self.assertLess(fit.rms_residual_frac, 0.05)

    def test_fit_without_saturation_reports_lower_bound(self):
        level, rn_adu = pt.read_noise_from_bias(self.bias)
        short = [f for f in self.flats if f[0] <= 0.02]
        pts = [pt.pair_statistics(a[1], b[1], level) for a, b in zip(short[0::2], short[1::2])]
        fit = pt.fit_photon_transfer([p[0] for p in pts], [p[1] for p in pts], rn_adu, STEP)
        self.assertAlmostEqual(fit.e_per_adu / G, 1.0, delta=0.05)
        self.assertLess(fit.full_well_e, FW_E)          # 下限値
        self.assertAlmostEqual(fit.full_well_adu, max(p[0] for p in pts))


class CliTests(unittest.TestCase):
    def test_fits_directory_to_table(self):
        try:
            from astropy.io import fits
        except ImportError:
            raise unittest.SkipTest('astropy が無い')
        rng = np.random.default_rng(7)
        exposures = [0.001, 0.003, 0.01, 0.03, 0.06, 0.1, 0.15, 0.2]
        bias, flats = dataset(rng, exposures)
        with tempfile.TemporaryDirectory() as d:
            dd = Path(d)
            for i, b in enumerate(bias):
                fits.PrimaryHDU(b.astype(np.uint16), header=fits.Header({'EXPTIME': 0.0, 'GAIN': 56})) \
                    .writeto(dd / f'bias_{i}.fits')
            for i, (t, f) in enumerate(flats):
                fits.PrimaryHDU(f.astype(np.uint16), header=fits.Header({'EXPTIME': t, 'GAIN': 56})) \
                    .writeto(dd / f'flat_{i:02d}.fits')
            table = dd / 'cam.json'
            table.write_text(json.dumps({'name': 't', 'adc_bits': 16, 'points': [
                {'gain': 56, 'mode': 'HGC', 'e_per_adu': 0.5, 'read_noise_e': 9.0}]}))
            rc = pt.main([str(dd), '--gain-setting', '56', '--mode', 'HGC', '--roi', '128',
                          '--append-to', str(table), '--plot', str(dd / 'ptc.png')])
            self.assertEqual(rc, 0)
            data = json.loads(table.read_text())
            self.assertEqual(len(data['points']), 1)         # 同 gain は置換
            p = data['points'][0]
            self.assertAlmostEqual(p['e_per_adu'] / G, 1.0, delta=0.05)
            self.assertAlmostEqual(p['read_noise_e'] / RN_E, 1.0, delta=0.25)
            self.assertEqual(data['saturation_adu'], SAT_ADU)
            self.assertTrue((dd / 'ptc.png').exists())
            # sensor_camera がそのまま読める
            import sensor_camera as sc
            g = sc.CameraGainTable.load(table).resolve(56)
            self.assertAlmostEqual(g.e_per_adu, p['e_per_adu'])


if __name__ == '__main__':
    unittest.main()
