/* 入力値と選択中の計算方法から，必要な入力・出力・修正箇所を組み立てる．
 * DOMと独立させ，プリセットも手入力も同じ規則で確認する． */
(function (root) {
  'use strict';
  const orbitVerbs = ['render', 'onboard', 'lightcurve', 'preview'];

  function inactiveFields(verb, f) {
    const inactive = new Set();
    const hide = (...keys) => keys.forEach(k => inactive.add(k));
    const dynamics = ['Ix','Iy','Iz','wx','wy','wz'];
    if (verb === 'relative') {
      const absolute = f.mode === 'absolute';
      if (f.mode !== 'csv') hide('rel_csv');
      if (f.mode === 'csv') hide('rel_position','rel_quat');
      if (absolute) {
        hide('rel_position','relative_frame','sun_direction','earth_direction','earth_altitude_km','earth_rotation_deg');
        if (f.deputy_attitude === 'csv') hide('rel_quat');
      } else hide('chief_oe','deputy_oe','chief_orbit_csv','deputy_orbit_csv','deputy_attitude','epoch_utc');
      if (f.mode !== 'tumble' && !(absolute && f.deputy_attitude === 'tumble')) hide(...dynamics);
      if (f.camera_mode === 'manual') hide('camera_offset','camera_direction','camera_body_up');
      else {
        hide('camera_origin','camera_target','camera_up');
        if (!f.camera_mode?.endsWith('_fixed')) hide('camera_direction');
      }
    }
    if (verb === 'groundobs') {
      if (f.attitude_mode !== 'tumble') hide(...dynamics);
      if (!f.show_stars) hide('star_catalog','star_mag_limit');
      if (f.model_path) hide('sphere_radius_m','sphere_albedo');
      if (f.tle || f.orbit_csv) hide('altitude_km','semi_major_axis_km','eccentricity',
        'inclination_deg','raan_deg','arg_periapsis_deg','mean_anomaly_deg','start_overhead');
      if (!f.sensor_noise || f.camera_table)
        hide('read_noise_e','gain_e_per_adu','full_well_e','adc_bits','saturation_adu','quant_step_adu');
      if (!f.sensor_noise) hide('throughput','quantum_efficiency','sky_mag_arcsec2','noise_seed','adc_quantize');
    }
    if (verb === 'preview' || verb === 'lightcurve') hide('make_video','video_fps');
    return inactive;
  }

  function csvKind(path, files) {
    const cols = files.csv_columns?.[path];
    if (!cols) return '';
    if (files.relative_columns.every(c => cols.includes(c))) return 'relative';
    if (files.orbit_columns.every(c => cols.includes(c))) return 'orbit';
    return 'unknown';
  }

  function setup(verb, f, files, tr) {
    const issues = [], notices = [], links = [], outputs = [];
    const error = (key, message) => issues.push({key, message});
    const note = (key, message) => notices.push({key, message});
    const jump = (key, label) => links.push({key, label});
    const pos = k => f[k] != null && f[k] > 0;
    const ground = verb === 'groundobs', relative = verb === 'relative';
    const orbit = orbitVerbs.includes(verb);
    const lightcurve = verb === 'lightcurve';
    const pv = f.pv_panel_size || f.pv_parts || f.pv_panels;
    const abs = relative && f.mode === 'absolute';
    let example = '', hint = '', format = '', exampleLabel = '';
    if (verb === 'modelview') {
      hint = tr('モデルをmodels/に置き，画面を再読み込みする．サンプルキューブなら準備は不要．');
      format = 'OBJ / PLY / GLB / glTF';
      return {hint, format, links, issues, notices, outputs};
    }
    if (ground) {
      example = 'groundobs_geo_point.yaml';
      exampleLabel = tr('GEOの例を読み込む');
      hint = f.tle ? tr('TLEの衛星名と観測開始時刻を確認．時刻が空欄ならTLEの元期を使う．')
        : f.orbit_csv ? tr('軌道CSVの時刻とUTCの対応を確認．姿勢列があればCSVの姿勢を使う．')
        : tr('球と軌道要素だけで観測可能．実際のパスには観測地，UTC，TLEまたは軌道CSVを指定．');
      format = tr('TLEはinput/に置く．3DモデルはOBJをmodels/に置く．m単位のモデルは倍率0.001．') + '\n'
        + tr('カメラを比較する場合はCCDノイズを有効にし，ゲイン表と露光時間を指定．');
      jump('site_lat', tr('観測地')); jump('epoch_utc', tr('時刻'));
      jump(f.orbit_csv && !f.tle ? 'orbit_csv' : 'tle', tr('軌道・TLE'));
      jump('model_path', tr('対象')); jump('exposure_s', tr('露光')); jump('camera_table', tr('ゲイン表'));
      outputs.push('PNG', 'observation.csv');
      if (f.save_linear) outputs.push('NPY');
      if (f.tle && f.orbit_csv) note('orbit_csv', tr('TLEが優先され，軌道CSVは使われない．'));
      if (f.tle_name && !f.tle) error('tle', tr('衛星名で検索するTLEファイルを指定．'));
      if (f.start_overhead && !f.orbit_csv && !f.tle)
        note('start_overhead', tr('天頂への自動調整が有効．ΩとM₀は自動で決まる．'));
      const table = files.camera_info?.[f.camera_table];
      const sweep = f.gain_sweep || f.exposure_sweep;
      if (sweep) outputs.push('gain_sweep.csv');
      if (!f.sensor_noise && (f.camera_table || f.camera_gain != null || sweep))
        error('sensor_noise', tr('ゲイン表と掃引にはCCDノイズを有効にする．'));
      if (!f.camera_table && (f.camera_gain != null || /^table$/i.test(f.gain_sweep)))
        error('camera_table', tr('実機のゲイン設定値またはtableを使うにはゲイン表を選択．'));
      if (f.camera_table && f.camera_gain == null && !f.gain_sweep)
        error('camera_gain', tr('表の設定値を1つ選ぶか，ゲイン掃引にtableを指定．'));
      if (!sweep && (f.plan_brightest_mag != null || f.plan_headroom > 1))
        note('exposure_sweep', tr('想定最大光度と余裕は掃引時だけ適用．'));
      const checkSetting = (key, value) => {
        if (!table) return;
        const p = table.points;
        const i = p.findIndex(a => a.gain >= value);
        if (i >= 0 && (p[i].gain === value || (i > 0 && p[i-1].mode === p[i].mode))) return;
        error(key, tr('表の範囲外またはモード切替区間．候補は{values}．', {values: p.map(a => a.gain).join(', ')}));
      };
      if (f.camera_gain != null) checkSetting('camera_gain', f.camera_gain);
      for (const key of ['gain_sweep','exposure_sweep']) {
        if (!f[key] || (key === 'gain_sweep' && /^table$/i.test(f[key]))) continue;
        const tokens = String(f[key]).split(/[,;]/);
        const hardware = key === 'gain_sweep' && f.camera_table;
        if (tokens.some(s => !s.trim() || !Number.isFinite(Number(s)) || (!hardware && Number(s) <= 0)))
          error(key, tr('数値をカンマで区切る．露光時間とe⁻/ADUには正の値を指定．'));
        else if (hardware) tokens.forEach(v => checkSetting(key, Number(v)));
      }
      if (f.sensor_noise && !f.camera_table) {
        if (f.adc_bits > 53) error('adc_bits', tr('ビット深度は1–53の整数．'));
        const sat = f.saturation_adu ?? 2 ** f.adc_bits - 1;
        if (!Number.isInteger(sat) || sat > 2 ** f.adc_bits - 1)
          error('saturation_adu', tr('飽和値は2^bits−1以下の正の整数．'));
        if (f.quant_step_adu > sat) error('quant_step_adu', tr('刻み幅は飽和値以下にする．'));
      }
      const dt = f.duration_sec != null ? f.duration_sec / f.frames : 1 / f.fps;
      if (f.frames > 1 && f.exposure_sweep && String(f.exposure_sweep).split(/[,;]/).some(t => Number(t) > dt))
        note('exposure_sweep', tr('連続撮影の推奨は露光{dt} s以下．長い候補もCSVに記録．', {dt: Number(dt.toPrecision(4))}));
      if (f.frames > 1 && f.exposure_s > dt)
        note('exposure_s', tr('露光がフレーム間隔{dt} sを超えるため，隣の露光と重なる．', {dt: Number(dt.toPrecision(4))}));
    } else if (relative) {
      example = 'relative_static.yaml';
      exampleLabel = tr('2機の例を読み込む');
      hint = abs ? tr('chiefとdeputyに軌道要素または軌道CSVを1組ずつ指定．CSVの角度はrad，手入力はdeg．')
        : f.mode === 'csv' ? tr('相対状態CSVをinput/に置く．位置はkm，姿勢はスカラーを最後に置く．')
        : tr('簡易衛星ならファイル不要．chiefを原点とし，deputyの相対位置をkmで指定．');
      format = tr('モデルはmodels/に置く．m単位のモデルは倍率0.001．太陽電池の計測にはパネル寸法またはパーツ名を指定．');
      jump('mode', tr('モード')); jump(abs ? 'chief_oe' : f.mode === 'csv' ? 'rel_csv' : 'rel_position',
        abs ? tr('2機の軌道') : f.mode === 'csv' ? tr('相対状態CSV') : tr('相対位置'));
      jump('camera_mode', tr('カメラ')); jump('pv_panel_size', tr('発電量'));
      if (f.mode === 'csv' && !f.rel_csv) error('rel_csv', tr('相対状態CSVを指定．例はinput/rel_state_hcw.csv．'));
      if (abs) {
        for (const role of ['chief', 'deputy']) {
          const oe = f[role + '_oe'];
          if (!f[role + '_orbit_csv'] && !oe)
            error(role + '_oe', tr('{role}の軌道要素または軌道CSVを指定．', {role}));
          if (!f[role + '_orbit_csv'] && oe && (oe[0] <= 0 || oe[1] < 0 || oe[1] >= 1))
            error(role + '_oe', tr('長半径は正，離心率は0以上1未満．'));
        }
        if (f.deputy_attitude === 'csv') {
          const header = files.csv_columns?.[f.deputy_orbit_csv];
          if (!f.deputy_orbit_csv || (header && !['q1','q2','q3','q4'].every(c => header.includes(c))))
            error('deputy_orbit_csv', tr('姿勢列q1–q4を含むdeputyの軌道CSVを指定．'));
        }
      }
    } else if (orbit) {
      example = lightcurve ? 'lightcurve_pass.yaml' : verb === 'onboard' ? 'relative_view.yaml' : 'iss.yaml';
      exampleLabel = lightcurve ? tr('通過の例を読み込む') : verb === 'onboard' ? tr('機載カメラの例') : tr('ISSの例を読み込む');
      hint = f.objects ? tr('物体リストを使用中．先頭が主物体．カメラの搭載先と注視先にはリスト内の名前を指定．')
        : lightcurve ? tr('観測地と衛星の軌道を指定．相対等級の基準は計算区間の最大光度．')
        : tr('簡易衛星ならファイル不要．高度と傾斜角を指定するか，軌道CSVを選択．');
      format = tr('3Dモデルはmodels/に置く．地球半径が1のため，m単位のモデルの実寸倍率は約1.568×10⁻⁷．');
      if (lightcurve) jump('observer_lat', tr('観測地'));
      if (f.objects) jump('objects', tr('物体リスト'));
      else { jump('altitude', tr('軌道要素')); jump('csv_path', tr('軌道CSV')); jump('satellite_model', tr('モデル')); }
      if (!lightcurve) jump('view_mode', tr('視点'));
      if (f.view_mode === 'satellite' && f.view_camera_name && f.view_camera_name === f.view_target_name)
        error('view_target_name', tr('搭載先と異なる物体を指定．地球中心を見る場合は空欄．'));
      if (f.csv_path && !f.objects) note('csv_path', tr('軌道CSVを優先．姿勢列があれば姿勢モードも使われない．'));
      if (f.earth_only && !lightcurve) note('earth_only', tr('地球のみ描画が有効．衛星を表示するには解除．'));
      if (f.start_frame < 0 || f.start_frame >= f.frames)
        error('start_frame', tr('開始フレームは0以上，フレーム数未満．'));
    } else {
      example = 'rotation_hubble.yaml';
      exampleLabel = tr('Hubbleの例を読み込む');
      hint = tr('簡易衛星ならファイル不要．慣性モーメントと初期角速度を機体の各軸に指定．');
      format = tr('外部モデルはOBJをmodels/に置く．モデルの大きさに合わせて倍率とカメラ位置を調整．');
      jump('model_path', tr('モデル')); jump('wx', tr('角速度')); jump('camera_origin', tr('カメラ'));
    }
    jump('frames', tr('フレーム数'));
    if (!ground) outputs.push(lightcurve ? 'light_curve.csv' : 'PNG');
    if (pv && (ground || relative)) outputs.push(f.pv_csv_name || 'pv_irradiance.csv');
    if (f.make_video && !lightcurve && verb !== 'preview') outputs.push('MP4');
    for (const key of ['csv_path','orbit_csv','rel_csv','chief_orbit_csv','deputy_orbit_csv']) {
      if (!f[key] || (key === 'rel_csv' && f.mode !== 'csv') || (key === 'orbit_csv' && f.tle)
          || (key.endsWith('_orbit_csv') && !abs) || (key === 'csv_path' && f.objects)) continue;
      const kind = csvKind(f[key], files);
      const needed = key === 'rel_csv' ? 'relative' : 'orbit';
      if (kind && kind !== needed && (kind !== 'unknown' || needed === 'orbit'))
        error(key, tr('CSVの列を確認．必要な列は{columns}．', {columns: files[needed + '_columns'].join(', ')}));
    }
    for (const key of ['frames','samples','width','height','duration_sec','jobs','video_fps',
      'light_curve_samples','sensor_px','supersample','max_depth','pixel_scale_arcsec','exposure_s',
      'aperture_m','sphere_radius_m','gamma','sun_irradiance_wm2','Ix','Iy','Iz',
      'model_scale','satellite_scale','chief_scale','deputy_scale',
      'adc_bits','saturation_adu','gain_e_per_adu','full_well_e','quant_step_adu','semi_major_axis_km',
      'pv_sun_irradiance_wm2','pv_samples','pv_direct_samples','fps']) {
      if (f[key] != null && !pos(key)) error(key, tr('0より大きい値を指定．'));
    }
    for (const key of ['read_noise_e','noise_seed','seeing_arcsec'])
      if (f[key] < 0) error(key, tr('0以上の値を指定．'));
    for (const key of ['sphere_albedo','pv_efficiency','quantum_efficiency','throughput','cloud_opacity'])
      if (f[key] != null && !(0 <= f[key] && f[key] <= 1)) error(key, tr('0から1の範囲で指定．'));
    for (const key of ['observer_lat', 'site_lat', 'min_elevation_deg'])
      if (Math.abs(f[key]) > 90) error(key, tr('−90°から90°の範囲で指定．'));
    for (const key of ['camera_fov','light_curve_fov'])
      if (f[key] != null && !(f[key] > 0 && f[key] < 180)) error(key, tr('画角は0°より大きく180°未満．'));
    for (const key of ['rel_quat','chief_quat','camera_up','sun_direction','pv_panel_normal'])
      if (Array.isArray(f[key]) && f[key].every(x => x === 0)) error(key, tr('ゼロ以外のベクトルを指定．'));
    if (f.epoch_utc && !Number.isFinite(Date.parse(f.epoch_utc))) error('epoch_utc', tr('ISO 8601で指定．例は2026-08-19T15:00:00Z．'));
    if (f.camera_origin && f.camera_target && f.camera_origin.every((v,i) => v === f.camera_target[i]))
      error('camera_target', tr('カメラ位置と異なる注視点を指定．'));
    if (f.camera_direction && f.camera_direction.every(v => v === 0))
      error('camera_direction', tr('ゼロ以外のベクトルを指定．'));
    if (f.turbulence && !pos('seeing_arcsec')) error('seeing_arcsec', tr('0より大きい値を指定．'));
    if (f.stretch_percentile != null && !(f.stretch_percentile > 0 && f.stretch_percentile <= 100))
      error('stretch_percentile', tr('0より大きく100以下で指定．'));
    if (f.pv_panel_size?.some(v => v <= 0)) error('pv_panel_size', tr('幅と高さをm単位で指定．'));
    if (f.plan_headroom != null && f.plan_headroom < 1) error('plan_headroom', tr('余裕は1以上で指定．'));
    if (f.eccentricity < 0 || f.eccentricity >= 1) error('eccentricity', tr('離心率は0以上1未満．'));
    if (f.model_path && (ground || verb === 'rotation') && !/\.obj$/i.test(f.model_path))
      error('model_path', tr('このモードではOBJファイルを指定．'));
    return {hint, format, links, issues, notices, outputs, example, exampleLabel};
  }

  // mRenderの測光CSVはコメント行と数値列のみ．空欄を0 magに変換しない．
  function photometry(csv, column) {
    const lines = csv.split(/\r?\n/).filter(s => s.trim() && !s.startsWith('#'));
    if (lines.length < 3) return null;
    const columns = lines.shift().split(',');
    const i = columns.indexOf('time_s'), j = columns.indexOf(column);
    if (i < 0 || j < 0) return null;
    const points = [];
    let t0, duration = 0, bright = Infinity, faint = -Infinity;
    for (const line of lines) {
      const row = line.split(',');
      const t = Number(row[i]);
      if (!Number.isFinite(t)) continue;
      if (t0 == null) t0 = t;
      const elapsed = Math.abs(t - t0);
      duration = Math.max(duration,elapsed);
      const m = row[j]?.trim() ? Number(row[j]) : NaN;
      if (Number.isFinite(m)) { bright = Math.min(bright,m); faint = Math.max(faint,m); }
      points.push([elapsed,Number.isFinite(m) ? m : null]);
    }
    return duration && Number.isFinite(bright) ? {points,duration,bright,faint} : null;
  }
  const api = {setup, csvKind, inactiveFields, photometry};
  if (typeof module !== 'undefined') module.exports = api;
  else root.Setup = api;
})(globalThis);
