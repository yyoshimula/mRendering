"""Numerical invariants and agreement between live and batch workflows."""
import csv
import io
import json
import math
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import yaml

import ground_observation as go
import gui_server
import live_worker
import mitsuba as mi
import orbit_mechanics as om
import pv_irradiance as pv
import relative_motion as rm
import scene_common
import satellite_orbit as so
import sensor_camera as sc
from config_loader import build_parser, build_render_config, resolve_primary_object
from tools import photon_transfer as pt
from verbs import groundobs


class PhotometryTests(unittest.TestCase):
    def test_zenith_alignment_at_offset_with_oblate_earth(self):
        for latitude, start, e in [(35., -137., 0.), (-42., 325., .01), (0., 1., .02)]:
            a = go.parse_args(['--start-overhead', '--site-lat', str(latitude),
                               '--start-time', str(start), '--eccentricity', str(e),
                               '--arg-periapsis-deg', '52'])
            c = go.build_context(a)
            self.assertAlmostEqual(go.geometry_at(c, start).el, 90., delta=1e-5)

    def test_partial_eclipse_is_not_full_illumination(self):
        radius = om.EARTH_RADIUS_KM + 500.
        r = np.array([-math.sqrt(radius**2 - om.EARTH_RADIUS_KM**2), om.EARTH_RADIUS_KM, 0.])
        sun = np.array([1., 0., 0.])
        self.assertAlmostEqual(so.solar_illumination(r, sun), .5, delta=.02)
        self.assertFalse(so.is_in_earth_shadow(r, sun))

    def test_lightcurve_inverse_square_with_auto_fov_and_aspect(self):
        # A diffuse sphere illuminated at quadrature. All other scene geometry is absent.
        def sphere(pos, *args, **kwargs):
            transform = (mi.ScalarTransform4f.translate(pos)
                         @ mi.ScalarTransform4f.scale([2 * so.SCALE_FACTOR] * 3))
            return {'ball': {'type': 'sphere', 'to_world': transform,
                             'bsdf': {'type': 'diffuse', 'reflectance': 0.5}}}

        args = build_parser().parse_args([])
        args.inclination = args.raan = args.arg_periapsis = args.mean_anomaly = args.eccentricity = 0
        args.sun_angle = 90
        flux = []
        with tempfile.TemporaryDirectory() as tmp, patch.object(so, 'create_satellite', sphere):
            for distance, w, h in [(500, 128, 80), (1000, 128, 80), (500, 96, 144)]:
                args.altitude, args.width, args.height = distance, w, h
                path = so.render_light_curve(1, 0, 1, resolve_primary_object(args),
                                             build_render_config(args, None), Path(tmp),
                                             0., 0., 0., None, 64)
                with path.open() as f:
                    row = next(csv.DictReader(f))
                flux.append(float(row['flux_total']))
                self.assertAlmostEqual(float(row['flux_mean']) * w * h / flux[-1], 1., places=6)
        self.assertAlmostEqual(flux[0] / flux[1], 4, delta=0.08)
        self.assertAlmostEqual(flux[0] / flux[2], 1, delta=0.02)

    def test_field_selection_in_date_frame_includes_proper_motion(self):
        jd = om.parse_epoch_jd('2026-08-19')
        cat = dict(unit=np.array([[1., 0, 0], [1., 0, 0]]),
                   ra=np.zeros(2), dec=np.zeros(2), pm_ra_cosdec=np.array([1000., 0.]),
                   pm_dec=np.zeros(2), mag=np.array([3., 4.]))
        years = (jd - 2451545) / 365.25 + 2000 - go.STAR_CATALOG_EPOCH_JYEAR
        aim = om.precession_j2000_to_date(jd) @ np.array([1., years * go.ARCSEC_TO_RAD, 0])
        aim /= np.linalg.norm(aim)
        stars, mags = go.stars_in_field(cat, aim, 5 * go.ARCSEC_TO_RAD, 8, jd)
        np.testing.assert_allclose(stars, [aim], atol=1e-10)
        np.testing.assert_equal(mags, [3.])

    def test_trail_only_counts_flux_inside_detector(self):
        acc = np.zeros((10, 10, 3))
        self.assertFalse(go.deposit_flux_segment(acc, (-1, -1), (-2, 1), np.ones(3)))
        self.assertTrue(go.deposit_flux_segment(acc, (5, -5), (5, 5), np.ones(3)))
        np.testing.assert_allclose(acc.sum(axis=(0, 1)), [0.5] * 3)

    def test_tle_epoch_is_used_only_if_omitted(self):
        argv = ['--tle', 'input/iss_sample.tle']
        auto = go.build_context(go.parse_args(argv))
        self.assertEqual(auto.jd0, auto.orbit.tle_epoch_jd)
        self.assertAlmostEqual(om.parse_epoch_jd(auto.epoch_utc), auto.jd0, places=8)
        manual = go.build_context(go.parse_args(argv + ['--epoch-utc', go.DEFAULT_EPOCH_UTC]))
        self.assertEqual(manual.jd0, om.parse_epoch_jd(go.DEFAULT_EPOCH_UTC))

    def test_sidereal_pose_and_timestamps(self):
        a = go.parse_args(['--tracking-mode', 'sidereal', '--exposure-s', '2', '--frames', '2',
                           '--attitude-mode', 'tumble', '--wx', '0', '--wy', '0', '--wz', '1',
                           '--start-time', '10', '--sensor-px', '16', '--samples', '1'])
        c = go.build_context(a)
        res = go.render_observation_frame(a, c, 1)
        for prefix, offset in [('', 11), ('sample_', 12)]:
            self.assertEqual(float(res.row[prefix + 'time_s']), offset)
            self.assertAlmostEqual(float(res.row[prefix + 'jd_utc']), c.jd0 + offset / 86400., places=8)
        pose = go.attitude_at(c, a, 1, 12, go.geometry_at(c, 12))
        np.testing.assert_allclose(pose, go.rot_z(2.), atol=1e-10)

    def test_pv_zero_efficiency_is_preserved(self):
        args = rm.parse_args(['--pv-panel-size', '1', '2', '--pv-efficiency', '0'])
        self.assertEqual(pv.panels_from_args(args)[0].efficiency, 0)
        for key, value in [('pv_efficiency', 1.1), ('pv_panel_size', [1, -1]),
                           ('pv_panel_normal', [0, 0, 0])]:
            with self.subTest(key=key), patch.object(args, key, value), self.assertRaises(ValueError):
                pv.panels_from_args(args)


class SensorWorkflowTests(unittest.TestCase):
    def test_adc_rounding_to_highest_code_is_not_recommended(self):
        g = sc.SensorGain(0, 1, 0, 1000, 1000, 10, quant_step_adu=4)
        row = sc.evaluate_frame(np.array([[998.1]]), 0., g, 1., frame=0, time_s=0.)
        self.assertEqual(row.peak_adu, 1000)
        self.assertEqual(row.saturated_px, 1)

    def test_cadence_and_resolved_run_config(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            args = go.parse_args(['--config','presets/groundobs_geo_point.yaml',
                                  '--camera-table','presets/cameras/qhy294pro_m_11m_bin1.json',
                                  '--gain-sweep','1678,1678', '--exposure-sweep','.5,2',
                                  '--frames','2','--samples','2','--output-dir',tmp])
            run = groundobs.run(args)
            resolved = yaml.safe_load((run.path / 'config.resolved.yaml').read_text())
            manifest = json.loads((run.path / 'manifest.json').read_text())
            for k in ['camera_gain','gain_e_per_adu','quant_step_adu','read_noise_e','full_well_e']:
                self.assertEqual(resolved[k], manifest['args'][k])
            self.assertEqual(resolved['camera_gain'], 1678.)
            self.assertEqual(resolved['gain_e_per_adu'], .206)
            best = manifest['observation_summary']['sweep']
            self.assertTrue(best['recommended'])
            self.assertEqual(best['exposure_s'], .5)
            self.assertEqual(best['frames'], 2)

    def test_kupt_preserves_photon_rate_from_legacy_scale(self):
        a = go.parse_args(['--config','presets/groundobs_geo_point.yaml','presets/groundobs_kupt.yaml'])
        legacy = (math.pi * .2**2 * .081 * .8 * a.exposure_s
                  / (go.PLANCK_H * go.LIGHT_C / go.LAMBDA_EFF_M))
        self.assertAlmostEqual(go.electron_scale(a) / legacy, 1., delta=1e-6)
        c = go.build_context(a)
        self.assertGreater(go.geometry_at(c, 0.).el, c.min_el)

    def test_invalid_table_and_zero_setting_from_yaml(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'cam.json'
            pt0 = {'gain':0, 'e_per_adu':1., 'read_noise_e':0.}
            for points in [[], [pt0, pt0], [{**pt0, 'e_per_adu':0}],
                           [{**pt0, 'full_well_e':-1}], [{**pt0, 'read_noise_e':'NaN'}]]:
                path.write_text(json.dumps({'points':points}))
                with self.assertRaises(ValueError):
                    sc.CameraGainTable.load(path)
        a = go.parse_args(['--sensor-noise','--camera-table','presets/cameras/qhy294pro_m_11m_bin1.json'])
        a.gain_sweep = 0
        self.assertEqual(sc.configure_camera(a).gains[0].setting, 0)

    def test_live_uses_same_table_as_batch(self):
        fields = dict(camera_table='presets/cameras/qhy294pro_m_11m_bin1.json',
                      camera_gain=1678, sensor_noise=True, sensor_px=32, samples=4, frames=1,
                      start_overhead=True)
        batch = go.parse_args([])
        vars(batch).update(fields)
        ctx = go.build_context(batch)
        live, cached = live_worker.groundobs_setup(fields)
        for a in (batch, live):
            self.assertEqual((a.gain_e_per_adu, a.read_noise_e, a.saturation_adu, a.quant_step_adu),
                             (0.206, 2., 62000, 4))
        image = go.render_observation_frame(batch, ctx, 0).linear
        np.testing.assert_equal(image % 4, 0.)
        np.testing.assert_equal(image, go.render_observation_frame(live, cached, 0).linear)

    def test_sidereal_sweep_matches_standalone_exposure(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            argv = ['--config', 'presets/groundobs_geo_point.yaml', '--frames', '1', '--samples', '16',
                    '--tracking-mode', 'sidereal', '--output-dir', tmp, '--exposure-sweep', '0.1,1,1',
                    '--plan-headroom', '1000000']
            a = go.parse_args(argv)
            go._run(a)
            lines = Path(a.gain_sweep_csv).read_text().splitlines()
            self.assertTrue(any(line.startswith('# conditional:') for line in lines))
            rows = list(csv.DictReader(line for line in lines if not line.startswith('#')))
            self.assertEqual(len(rows), 2)
            short = go.parse_args(argv + ['--exposure-s', '0.1'])
            res = go.render_observation_frame(short, go.build_context(short), 0)
            self.assertAlmostEqual(float(rows[0]['peak_e']),
                                   res.signal_px.max() * go.electron_scale(short), delta=.01)
            self.assertGreater(float(rows[0]['peak_e']) * 10, 2 * float(rows[1]['peak_e']))
            self.assertEqual(rows[0]['approx_streak'], '0')

    def test_quantization_noise_switch(self):
        g = sc.SensorGain(0, 1, 0, 1000, 1023, 10, quant_step_adu=4)
        args = (np.array([[9.]]), 0., g, 1.)
        on = sc.evaluate_frame(*args, frame=0, time_s=0.)
        off = sc.evaluate_frame(*args, frame=0, time_s=0., adc_quantize=False)
        self.assertEqual((on.peak_adu, off.peak_adu), (8., 9.))
        self.assertAlmostEqual(on.snr, 9 / math.sqrt(9 + 16 / 12))
        self.assertEqual(off.snr, 3.)

    def test_invalid_sensor_inputs(self):
        for values in [dict(camera_gain=0), dict(gain_sweep='table'), dict(gain_sweep='0'),
                       dict(exposure_sweep='-1'), dict(exposure_sweep='nan'), dict(adc_bits=0),
                       dict(saturation_adu=65536), dict(read_noise_e=-1), dict(plan_headroom=0),
                       dict(camera_table='presets/cameras/qhy294pro_m_11m_bin1.json', exposure_sweep='1')]:
            a = go.parse_args(['--sensor-noise'])
            vars(a).update(values)
            with self.subTest(values=values), self.assertRaises(ValueError):
                go.build_context(a)

    def test_unsaturated_ptc_cannot_set_adc_limit(self):
        signals = np.arange(1., 9.) * 100
        fit = pt.fit_photon_transfer(signals, 2 * signals + 4, 2.)
        point = pt.table_point(fit, 56, 'HGC', 'test')
        self.assertNotIn('full_well_e', point)
        self.assertEqual(point['full_well_lower_bound_e'], 400)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'test.json'
            path.write_text(json.dumps({'points': [{'gain': 56, 'full_well_e': 9000}]}))
            pt.append_to_table(str(path), point, 810)
            gain = sc.CameraGainTable.load(path).resolve(56)
            self.assertEqual(gain.full_well_e, 9000)
            self.assertEqual(gain.saturation_adu, 65535)


class CsvInputTests(unittest.TestCase):
    def test_preflight_checks_only_the_selected_orbit_source(self):
        missing = 'input/missing_for_preflight.csv'
        self.assertIsNone(gui_server.missing_input('relative', {'mode':'static','rel_csv':missing}))
        self.assertEqual(gui_server.missing_input('relative', {'mode':'csv','rel_csv':missing}),
                         ('rel_csv', missing))
        self.assertIsNone(gui_server.missing_input('groundobs',
                          {'tle':'input/iss_sample.tle', 'orbit_csv':missing}))
        self.assertEqual(gui_server.missing_input('onboard', {'objects':[{'csv_path':missing}]}),
                         ('objects', missing))

    def test_batch_live_time_axis_and_invalid_states(self):
        self.assertEqual(scene_common.frame_interval_s(100, 30, 50), .5)
        self.assertEqual(scene_common.frame_interval_s(100, .5), 2.)
        a = rm.parse_args(['--frames','100','--fps','30','--duration-sec','50','--start-time','-2'])
        self.assertEqual(live_worker.relative_state_at(a, 6)[2], 1.)
        for values in [(0, 1, 1), (1, 0, None), (1, 1, -3), (1, 1, math.nan)]:
            with self.assertRaises(ValueError):
                scene_common.frame_interval_s(*values)
        with self.assertRaises(ValueError):
            scene_common.unit_quaternion([0.]*4, 'chief_quat')
        with self.assertRaises(ValueError):
            scene_common.inertia_matrices(0, 1, 1)

    def test_gui_file_choices_and_saved_materials(self):
        catalog = gui_server.input_catalog()
        self.assertIn('input/iss_sample.tle', catalog['tle'])
        self.assertIn('presets/cameras/qhy294pro_m_11m_bin1.json', catalog['camera'])
        self.assertEqual(catalog['csv_columns']['input/rel_state_hcw.csv'], catalog['relative_columns'])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'resolved.yaml'
            config = {'model_parts': {'wing': {'type':'diffuse'}},
                      'pv_panels': {'right': {'size':[.2, .4]}}}
            path.write_text(yaml.safe_dump(config))
            self.assertEqual(gui_server.load_preset_flat(path, 'groundobs'), config)

    def test_relative_csv_camera_covers_entire_sample(self):
        a = rm.parse_args(['--config','presets/relative_static.yaml'])
        points = np.array([r for t, r, q in rm.load_csv_relative_state(a.rel_csv)] + [np.zeros(3)])
        sight = np.array(a.camera_target) - a.camera_origin
        forward = sight / np.linalg.norm(sight)
        right = np.cross(forward, a.camera_up)
        right /= np.linalg.norm(right)
        up = np.cross(right, forward)
        delta = points - a.camera_origin
        xlim = (delta @ forward) * math.tan(math.radians(a.camera_fov) / 2)
        self.assertTrue(np.all(np.abs(delta @ right) < xlim))
        self.assertTrue(np.all(np.abs(delta @ up) < xlim * a.height / a.width))

    def test_wrong_schema_and_corrupt_rows(self):
        with self.assertRaises(ValueError):
            rm.load_csv_relative_state('input/attitudeOrbit.csv')
        with self.assertRaises(ValueError):
            om.CsvEphemeris('input/rel_state_hcw.csv')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'test.csv'
            for t, q in [('0', '1'), ('-1', '1'), ('1', 'nan'), ('1', '0')]:
                path.write_text('time_s,a_km,e,inc_rad,raan_rad,ome_rad,f_rad,q1,q2,q3,q4\n'
                                '0,7000,0,0,0,0,0,0,0,0,1\n'
                                f'{t},7000,0,0,0,0,0,0,0,0,{q}\n')
                with self.assertRaises(ValueError):
                    om.CsvEphemeris(str(path))

    def test_normalize_before_interpolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'test.csv'
            path.write_text('time_s,a_km,e,inc_rad,raan_rad,ome_rad,f_rad,q1,q2,q3,q4,note\n'
                            '0,7000,0,0,0,0,0,0,0,0,1,first\n'
                            '1,7000,0,0,0,0,0,0,0,10,10,last\n')
            np.testing.assert_allclose(om.CsvEphemeris(str(path)).attitude_at(.5),
                                       go.rot_z(math.pi / 4), atol=1e-10)
