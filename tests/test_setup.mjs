import assert from 'node:assert/strict';
import {test} from 'node:test';
import setupModule from '../gui/setup.js';
import i18n from '../gui/i18n.js';

const {setup, inactiveFields, csvKind} = setupModule;
const files = {
  relative_columns: ['time_s','x','y','z','qx','qy','qz','qw'],
  orbit_columns: ['time_s','a_km','e','inc_rad','raan_rad','ome_rad','f_rad'],
  camera_info: {'cam.json': {points: [{gain:0,mode:'low'}, {gain:50,mode:'high'}, {gain:60,mode:'high'}]}},
};
files.csv_columns = {'rel.csv': files.relative_columns, 'orbit.csv': files.orbit_columns,
  'pose.csv': [...files.orbit_columns, 'q1','q2','q3','q4']};
const settings = (verb, fields) => setup(verb, fields, files, i18n.t);
const errors = (verb, fields) => settings(verb,fields).issues.map(i => i.key);
const ccd = {sensor_noise:true, adc_bits:16, fps:1, frames:2, exposure_s:1};
const camera = {...ccd, camera_table:'cam.json'};

test('examples and outputs match the selected calculation', () => {
  for (const [verb, example, output] of [
    ['render','iss.yaml','PNG'], ['onboard','relative_view.yaml','PNG'],
    ['rotation','rotation_hubble.yaml','PNG'], ['groundobs','groundobs_geo_point.yaml','observation.csv'],
    ['relative','relative_static.yaml','PNG'], ['lightcurve','lightcurve_pass.yaml','light_curve.csv']
  ]) {
    const view = settings(verb, {frames:5,make_video:true});
    assert.equal(view.example, example);
    assert(view.outputs.includes(output));
    if (verb === 'lightcurve') assert.deepEqual(view.outputs,['light_curve.csv']);
  }
  assert.deepEqual(settings('modelview',{}).outputs,[]);
});

test('orbit and relative CSV files have different units and header contracts', () => {
  assert.equal(csvKind('pose.csv',files),'orbit');
  assert.equal(csvKind('rel.csv',files),'relative');
  assert.deepEqual(errors('relative',{mode:'csv'}),['rel_csv']);
  assert.deepEqual(errors('relative',{mode:'csv',rel_csv:'orbit.csv'}),['rel_csv']);
  assert.deepEqual(errors('relative',{mode:'static',rel_csv:'orbit.csv'}),[]);
  assert.deepEqual(errors('groundobs',{orbit_csv:'rel.csv'}),['orbit_csv']);
  assert.deepEqual(errors('groundobs',{tle:'sat.tle',orbit_csv:'rel.csv'}),[]);
});

test('absolute deputy attitude requires a CSV containing quaternions', () => {
  const a = {mode:'absolute',chief_orbit_csv:'orbit.csv',deputy_attitude:'csv'};
  assert.deepEqual(errors('relative',{...a,deputy_orbit_csv:'orbit.csv'}),['deputy_orbit_csv']);
  assert.deepEqual(errors('relative',{...a,deputy_orbit_csv:'pose.csv'}),[]);
  assert.deepEqual(errors('relative',{mode:'absolute'}),['chief_oe','deputy_oe']);
});

test('hardware setting zero is valid and the mode switch is not interpolated', () => {
  assert.deepEqual(errors('groundobs',camera),['camera_gain']);
  for (const v of [0, 50, 54, 60]) assert.deepEqual(errors('groundobs',{...camera,camera_gain:v}),[]);
  for (const v of [-1, 25, 61]) assert.deepEqual(errors('groundobs',{...camera,camera_gain:v}),['camera_gain']);
  assert.deepEqual(errors('groundobs',{...ccd,camera_gain:0}),['camera_table']);
  assert.deepEqual(errors('groundobs',{...ccd,gain_sweep:'table'}),['camera_table']);
  assert.deepEqual(errors('groundobs',{...camera,gain_sweep:'0,25'}),['gain_sweep']);
});

test('sweep input, exposure overlap, ADC range and output files', () => {
  const sweep = {...camera,gain_sweep:'table',exposure_sweep:'0.1,0.5,2'};
  const result = settings('groundobs',sweep);
  assert.equal(result.issues.length,0);
  assert.deepEqual(result.notices.map(v=>v.key),['exposure_sweep']);
  assert(result.outputs.includes('gain_sweep.csv'));
  assert.deepEqual(errors('groundobs',{...sweep,sensor_noise:false}),['sensor_noise']);
  for (const v of ['0', 'nan','1,,2','-1','0.5,foo'])
    assert.deepEqual(errors('groundobs',{...ccd,exposure_sweep:v}),['exposure_sweep']);
  assert.deepEqual(errors('groundobs',{...ccd,adc_bits:12,saturation_adu:4096}),['saturation_adu']);
  assert.deepEqual(errors('groundobs',{...ccd,adc_bits:12,saturation_adu:4095}),[]);
  assert.deepEqual(errors('relative',{pv_efficiency:0,pv_panel_size:[1,2]}),[]);
  assert(settings('relative',{pv_panel_size:[1,2]}).outputs.includes('pv_irradiance.csv'));
});

test('mode-specific fields are hidden without erasing them', () => {
  const f = {mode:'csv',rel_position:[1,2,3],camera_mode:'chief_fixed'};
  assert(inactiveFields('relative',f).has('rel_position'));
  assert(!inactiveFields('relative',f).has('camera_direction'));
  assert(!inactiveFields('relative',{...f,mode:'static'}).has('rel_position'));
  assert(!inactiveFields('relative',{mode:'absolute',deputy_attitude:'tumble'}).has('Ix'));
  assert(inactiveFields('groundobs',camera).has('gain_e_per_adu'));
  assert(!inactiveFields('groundobs',ccd).has('gain_e_per_adu'));
  assert(inactiveFields('groundobs',{tle:'sat.tle'}).has('start_overhead'));
  assert.deepEqual(f.rel_position,[1,2,3]);
});

test('photometry keeps missing samples distinct from zero magnitude', () => {
  const chart = setupModule.photometry('# measurements\nframe,time_s,mag_obs\r\n0,-10,0\r\n1,0,\r\n2,10,1.4\r\n', 'mag_obs');
  assert.deepEqual(chart,{points:[[0,0],[10,null],[20,1.4]],duration:20,bright:0,faint:1.4});
  assert.equal(setupModule.photometry('time_s,rel_mag\n0,\n1,\n', 'rel_mag'), null);
});
