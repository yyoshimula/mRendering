"""カメラのゲイン表と、ゲイン × 露光時間の掃引評価（groundobs 用）。

背景:
  `ground_observation.sensor_electrons` のゲイン [e⁻/ADU] は「電子数を ADU に
  直す目盛り」でしかなく、実機の「Gain 設定値」（QHY294 の Gain=1678 など）とは
  別物。実機ではゲイン設定を変えると e⁻/ADU・読み出しノイズ・実効フルウェルが
  同時に動くので、その対応表（本モジュールの JSON）を介して初めて
  「どのゲイン設定が最適か」を問える。

JSON の形式（`presets/cameras/*.json`）:
  {
    "name": "QHY294PRO-M 11M bin1",
    "gain_unit": "QHY Gain",            # 設定値の単位（表示用）
    "adc_bits": 16,                     # 出力 ADU のビット深度
    "saturation_adu": 62000,            # ADC 側の飽和 [ADU]（省略時 2^adc_bits − 1）
    "points": [
      {"gain": 1678, "e_per_adu": 0.206, "read_noise_e": 2.0,
       "full_well_e": 12800, "mode": "HGC", "source": "photon transfer 実測"},
      ...
    ]
  }
  - quant_step_aduは出力の量子化刻み幅（既定1 ADU）．
  - 点の間は同じ `mode`（LGC/HGC など、省略時は全部同じ扱い）のときだけ補間する
    （e⁻/ADU は log 線形、読み出しノイズは線形）。モードをまたぐ区間は
    変換利得が不連続なので補間しない（エラー）。
  - 点の `full_well_e` 省略時は min(saturation_adu × e_per_adu, 表全体の full_well_e)
    （ADC 飽和と画素フルウェルの小さい方）。指定時はさらにその値との min。

掃引の評価量（`evaluate_sweep`）:
  開口 = ノイズ無し物体像でピーク値の 1% 以上の画素。
  S = 開口内の物体電子数（画素ごとに実効フルウェルでクリップ）
  N² = S + N_pix·(空 e⁻/px + σ_read² + (g ΔADU)²/12)   # 量子化なしでは最終項を除く
  peak_adu = min(ピーク電子数 + 空, フルウェル) / g を ADC 飽和でクリップ
  連続撮影の推奨 = 露光がフレーム間隔以内で，対象が映った全フレームで
  非飽和かつ指定した余裕を満たす組のうちmin SNRが最大のもの．
  計画用の明るさマージン（`--plan-brightest-mag`）: 姿勢位相が不明でグリントを
  再現できない分、各フレームの物体像を「想定最大光度」まで持ち上げた像
  （bright_scale = 10^(−0.4(m_plan − m_frame)) ≥ 1）で飽和・peak ADU・余裕を評価し、
  SNR は持ち上げ前の像（暗い側の保証）で評価する。
"""
from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import numpy as np


APERTURE_FRACTION_OF_PEAK = 0.01


def _number(name: str, value, *, minimum=None, inclusive=False) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f'{name}: a number is required') from None
    if not math.isfinite(v):
        raise ValueError(f'{name}: a finite number is required')
    if minimum is not None and (v < minimum if inclusive else v <= minimum):
        raise ValueError(f'{name} must be {">=" if inclusive else ">"} {minimum}')
    return v


def adc_limits(adc_bits, saturation_adu=None, quant_step_adu=1):
    bits = _number('adc_bits', adc_bits, minimum=0)
    if not bits.is_integer() or bits > 53:
        raise ValueError('adc_bits must be an integer in [1, 53]')
    maximum = 2 ** int(bits) - 1
    sat = maximum if saturation_adu is None else _number('saturation_adu', saturation_adu, minimum=0)
    step = _number('quant_step_adu', quant_step_adu, minimum=0)
    if sat > maximum or not float(sat).is_integer():
        raise ValueError(f'saturation_adu must be an integer in [1, {maximum}]')
    if not step.is_integer() or step > sat:
        raise ValueError(f'quant_step_adu must be an integer in [1, {sat:g}]')
    return int(bits), float(sat), int(step)


@dataclass(frozen=True)
class SensorGain:
    """ある設定値での検出器定数（sensor_electrons に渡す形）。"""
    setting: float
    e_per_adu: float
    read_noise_e: float
    full_well_e: float
    saturation_adu: float
    adc_bits: int
    source: str = ''
    interpolated: bool = False
    quant_step_adu: int = 1
    # 読み出しノイズを加える前の画素容量．full_well_e は ADC 込みの実効上限．
    pixel_well_e: Optional[float] = None

    @property
    def read_noise_adu(self) -> float:
        return self.read_noise_e / self.e_per_adu

    @property
    def dynamic_range_db(self) -> float:
        return 20.0 * math.log10(self.full_well_e / max(self.read_noise_e, 1e-9))

    def apply(self, args) -> None:
        """argparse.Namespace の gain/read_noise/full_well/ADC を上書きする。"""
        args.gain_e_per_adu = float(self.e_per_adu)
        args.read_noise_e = float(self.read_noise_e)
        args.full_well_e = float(self.pixel_well_e if self.pixel_well_e is not None else self.full_well_e)
        args.saturation_adu = float(self.saturation_adu)
        args.adc_bits = int(self.adc_bits)
        args.quant_step_adu = self.quant_step_adu


@dataclass
class CameraGainTable:
    name: str
    gain_unit: str
    adc_bits: int
    saturation_adu: float
    points: List[Dict[str, Any]] = field(default_factory=list)
    path: Optional[Path] = None
    full_well_e: Optional[float] = None   # センサ画素のフルウェル上限（表全体）
    quant_step_adu: int = 1

    @classmethod
    def load(cls, path) -> 'CameraGainTable':
        p = Path(path)
        data = json.loads(p.read_text(encoding='utf-8'))
        if not isinstance(data, dict) or not isinstance(data.get('points'), list) or not data['points']:
            raise ValueError(f'{p}: points must be a non-empty list')
        bits, sat, step = adc_limits(data.get('adc_bits', 16), data.get('saturation_adu'),
                                     data.get('quant_step_adu', 1))
        pts = data['points']
        for i, d in enumerate(pts):
            if not isinstance(d, dict):
                raise ValueError(f'{p}: points[{i}] must be an object')
            d['gain'] = _number('gain', d.get('gain'))
            d['e_per_adu'] = _number('e_per_adu', d.get('e_per_adu'), minimum=0)
            d['read_noise_e'] = _number('read_noise_e', d.get('read_noise_e'), minimum=0, inclusive=True)
            if d.get('full_well_e') is not None:
                d['full_well_e'] = _number('full_well_e', d['full_well_e'], minimum=0)
            d['mode'] = str(d.get('mode', ''))
        pts.sort(key=lambda d: d['gain'])
        if any(b['gain'] - a['gain'] < 1e-9 for a, b in zip(pts, pts[1:])):
            raise ValueError(f'{p}: duplicate gain')
        fw = data.get('full_well_e')
        return cls(name=str(data.get('name', p.stem)),
                   gain_unit=str(data.get('gain_unit', 'gain')),
                   adc_bits=bits, saturation_adu=sat, points=pts, path=p,
                   full_well_e=_number('full_well_e', fw, minimum=0) if fw is not None else None,
                   quant_step_adu=step)

    @property
    def settings(self) -> List[float]:
        return [float(d['gain']) for d in self.points]

    def _make(self, setting: float, e_per_adu: float, read_noise_e: float,
              full_well: Optional[float], source: str, interpolated: bool) -> SensorGain:
        pixel_well = min((v for v in (self.full_well_e, full_well) if v is not None),
                         default=None)
        fw = self.saturation_adu * e_per_adu
        if pixel_well is not None:
            fw = min(fw, pixel_well)
        return SensorGain(setting=float(setting), e_per_adu=e_per_adu,
                          read_noise_e=read_noise_e, full_well_e=fw,
                          saturation_adu=self.saturation_adu, adc_bits=self.adc_bits,
                          source=source, interpolated=interpolated,
                          quant_step_adu=self.quant_step_adu, pixel_well_e=pixel_well)

    def resolve(self, setting: float) -> SensorGain:
        """設定値 → 検出器定数。表の点はそのまま、点の間は同モード内でのみ補間。"""
        s = _number('camera_gain', setting)
        for d in self.points:
            if abs(d['gain'] - s) < 1e-9:
                return self._make(s, d['e_per_adu'], d['read_noise_e'],
                                  d.get('full_well_e'), str(d.get('source', '')), False)
        lo = max((d for d in self.points if d['gain'] < s), key=lambda d: d['gain'], default=None)
        hi = min((d for d in self.points if d['gain'] > s), key=lambda d: d['gain'], default=None)
        if lo is None or hi is None:
            rng = f"{self.points[0]['gain']:g}–{self.points[-1]['gain']:g}"
            raise ValueError(f'{self.name}: ゲイン設定 {s:g} は表の範囲外（{rng}）')
        if lo['mode'] != hi['mode']:
            raise ValueError(f"{self.name}: ゲイン設定 {s:g} は {lo['mode']}/{hi['mode']} の"
                             f"切替区間（{lo['gain']:g}–{hi['gain']:g}）にあり補間できない。"
                             '表に点を追加するか、表にある設定値を使うこと')
        f = (s - lo['gain']) / (hi['gain'] - lo['gain'])
        e_per_adu = 10.0 ** ((1.0 - f) * math.log10(lo['e_per_adu'])
                             + f * math.log10(hi['e_per_adu']))
        rn = (1.0 - f) * lo['read_noise_e'] + f * hi['read_noise_e']
        fw = None
        if lo.get('full_well_e') is not None and hi.get('full_well_e') is not None:
            fw = (1.0 - f) * float(lo['full_well_e']) + f * float(hi['full_well_e'])
        return self._make(s, e_per_adu, rn, fw,
                          f"補間 {lo['gain']:g}–{hi['gain']:g}", True)

    def describe(self) -> str:
        lines = [f'{self.name}（{self.gain_unit}、{self.adc_bits} bit、ADC 飽和 '
                 f'{self.saturation_adu:g} ADU）']
        for d in self.points:
            g = self.resolve(d['gain'])
            lines.append(f"  {d['gain']:>7g} {d['mode'] or '':>4}: {g.e_per_adu:.4g} e⁻/ADU, "
                         f"RN {g.read_noise_e:.3g} e⁻ ({g.read_noise_adu:.2f} ADU), "
                         f"FW {g.full_well_e:.4g} e⁻, DR {g.dynamic_range_db:.1f} dB"
                         + (f"  [{d['source']}]" if d.get('source') else ''))
        return '\n'.join(lines)


def gain_from_args(args) -> SensorGain:
    """表を使わない場合: args の gain/read_noise/full_well/ADC をそのまま束ねる。"""
    bits, sat, step = adc_limits(getattr(args, 'adc_bits', 16), getattr(args, 'saturation_adu', None),
                                 getattr(args, 'quant_step_adu', 1))
    g = _number('gain_e_per_adu', args.gain_e_per_adu, minimum=0)
    rn = _number('read_noise_e', args.read_noise_e, minimum=0, inclusive=True)
    fw = _number('full_well_e', args.full_well_e, minimum=0)
    return SensorGain(setting=g, e_per_adu=g, read_noise_e=rn, full_well_e=min(fw, sat * g),
                      saturation_adu=sat, adc_bits=bits, source='args', quant_step_adu=step,
                      pixel_well_e=fw)


def parse_sweep_list(text, table: Optional[CameraGainTable] = None) -> List[float]:
    """`--gain-sweep` / `--exposure-sweep` の文字列をリストに。`table` は表の全点。"""
    if text is None:
        return []
    s = str(text).strip()
    if not s:
        return []
    if s.lower() == 'table':
        if table is None:
            raise ValueError("--gain-sweep table には --camera-table が必要")
        return table.settings
    tokens = text if isinstance(text, (list, tuple)) else s.replace(';', ',').split(',')
    return list(dict.fromkeys(_number('sweep', v) for v in tokens))


def resolve_sweep_gains(args, table: Optional[CameraGainTable]) -> List[SensorGain]:
    """掃引対象のゲイン列。表があれば設定値 → 表、無ければ e⁻/ADU 直指定（RN 固定）。"""
    values = parse_sweep_list(getattr(args, 'gain_sweep', None), table)
    if not values:
        return [table.resolve(float(args.camera_gain)) if table is not None
                and getattr(args, 'camera_gain', None) is not None else gain_from_args(args)]
    if table is not None:
        return [table.resolve(v) for v in values]
    base = gain_from_args(args)
    for v in values:
        _number('gain_sweep [e-/ADU]', v, minimum=0)
    return [SensorGain(setting=v, e_per_adu=v, read_noise_e=base.read_noise_e,
                       full_well_e=min(float(args.full_well_e), base.saturation_adu * v),
                       saturation_adu=base.saturation_adu, adc_bits=base.adc_bits,
                       quant_step_adu=base.quant_step_adu, pixel_well_e=base.pixel_well_e,
                       source='args (RN 固定)') for v in values]


@dataclass
class CameraSettings:
    table: Optional[CameraGainTable]
    gains: List[SensorGain]
    exposures: List[float]


def configure_camera(args) -> CameraSettings:
    """本番とライブで同じゲイン表を解決し，掃引の入力を検証する．"""
    exposure = _number('exposure_s', args.exposure_s, minimum=0)
    path = getattr(args, 'camera_table', None)
    setting = getattr(args, 'camera_gain', None)
    raw_sweep = getattr(args, 'gain_sweep', None)
    # YAMLで数値0を指定した場合も，ゲイン表の0番を掃引する．
    sweep = raw_sweep is not None and raw_sweep not in ('', [], ())
    exposures = parse_sweep_list(getattr(args, 'exposure_sweep', None))
    for t in exposures:
        _number('exposure_sweep [s]', t, minimum=0)
    if not args.sensor_noise:
        if path or setting is not None or sweep or exposures:
            raise ValueError('camera_table / camera_gain / sweep require sensor_noise: true')
        return CameraSettings(None, [], [])
    if setting is not None and not path:
        raise ValueError('camera_gain requires camera_table')
    table = CameraGainTable.load(path) if path else None
    if sweep and not parse_sweep_list(raw_sweep, table):
        raise ValueError('gain_sweep requires at least one setting')
    if table and setting is None and not sweep:
        raise ValueError('camera_table requires camera_gain or gain_sweep')
    if table and setting is not None:
        table.resolve(setting).apply(args)
    if not table:
        gain_from_args(args)
    gains = resolve_sweep_gains(args, table) if sweep or exposures else []
    if table and setting is None:
        gains[0].apply(args)
        args.camera_gain = gains[0].setting
    _number('plan_headroom', getattr(args, 'plan_headroom', 1), minimum=1, inclusive=True)
    if getattr(args, 'plan_brightest_mag', None) is not None:
        _number('plan_brightest_mag', args.plan_brightest_mag)
    return CameraSettings(table, gains, exposures or [exposure])


# ---------------------------------------------------------------------------
# 掃引評価
# ---------------------------------------------------------------------------
@dataclass
class SweepRow:
    frame: int
    time_s: float
    gain_setting: float
    e_per_adu: float
    read_noise_e: float
    full_well_e: float
    exposure_s: float
    peak_e: float
    peak_adu: float
    saturated_px: int
    n_pix: int
    signal_e: float
    sky_e_px: float
    snr: float
    approx_streak: bool
    bright_scale: float = 1.0      # 飽和評価に使った明るさ倍率（計画マージン）
    headroom: float = math.inf     # フルウェル ÷ (持ち上げ後ピーク + 空)

    def as_dict(self) -> Dict[str, Any]:
        return {
            'frame': self.frame, 'time_s': f'{self.time_s:.6f}',
            'gain_setting': f'{self.gain_setting:.12g}', 'e_per_adu': f'{self.e_per_adu:.10g}',
            'read_noise_e': f'{self.read_noise_e:.4g}', 'full_well_e': f'{self.full_well_e:.6g}',
            'exposure_s': f'{self.exposure_s:.12g}', 'peak_e': f'{self.peak_e:.10g}',
            'peak_adu': f'{self.peak_adu:.10g}', 'saturated_px': self.saturated_px,
            'n_pix': self.n_pix, 'signal_e': f'{self.signal_e:.10g}',
            'sky_e_px': f'{self.sky_e_px:.10g}', 'snr': f'{self.snr:.6f}',
            'approx_streak': int(self.approx_streak),
            'bright_scale': f'{self.bright_scale:.4g}',
            'headroom': f'{self.headroom:.3g}' if math.isfinite(self.headroom) else '',
        }


def evaluate_frame(signal_e: np.ndarray, sky_e_px: float, gain: SensorGain,
                   exposure_s: float, *, frame: int, time_s: float,
                   approx_streak: bool = False, bright_scale: float = 1.0,
                   adc_quantize: bool = True) -> SweepRow:
    """ノイズ無し物体電子像 [e⁻/px]（露光込み）から 1 フレームの評価量を出す。

    bright_scale > 1 のとき、飽和・peak ADU・余裕は像を bright_scale 倍した
    「想定最大光度」で評価し、SNR は元の像で評価する（計画用マージン）。
    """
    sig = np.clip(np.asarray(signal_e, dtype=np.float64), 0.0, None)
    peak = float(sig.max()) if sig.size else 0.0
    mask = (peak > 0) & (sig >= APERTURE_FRACTION_OF_PEAK * peak)
    n_pix = int(mask.sum())
    # SNR: 元の像（暗い側の保証）
    total_px = sig + sky_e_px
    clipped = np.minimum(total_px, gain.full_well_e)
    signal = float(np.sum(np.clip(clipped[mask] - sky_e_px, 0.0, None)))
    q_var = (gain.e_per_adu * gain.quant_step_adu) ** 2 / 12.0 if adc_quantize else 0.0
    noise = math.sqrt(max(signal, 0.0)
                      + n_pix * (sky_e_px + gain.read_noise_e ** 2 + q_var))
    snr = signal / noise if noise > 0.0 else 0.0
    # 飽和・peak・余裕: 想定最大光度まで持ち上げた像
    b = max(1.0, float(bright_scale))
    bright_px = sig * b + sky_e_px
    # ADC最上位コードへ丸められる画素も飽和とする．
    threshold = gain.full_well_e
    if adc_quantize:
        last_code = math.ceil(gain.saturation_adu / gain.quant_step_adu)
        threshold = min(threshold, (last_code - 0.5) * gain.quant_step_adu * gain.e_per_adu)
    sat_px = int(np.count_nonzero(bright_px >= threshold))
    peak_bright = peak * b + sky_e_px
    peak_adu = min(peak_bright, gain.full_well_e) / gain.e_per_adu
    if adc_quantize:
        peak_adu = math.floor(peak_adu / gain.quant_step_adu + 0.5) * gain.quant_step_adu
    peak_adu = min(peak_adu, gain.saturation_adu)
    headroom = gain.full_well_e / peak_bright if peak_bright > 0.0 else math.inf
    return SweepRow(frame, time_s, gain.setting, gain.e_per_adu, gain.read_noise_e,
                    gain.full_well_e, exposure_s, peak * b, peak_adu, sat_px, n_pix,
                    signal, sky_e_px, snr, approx_streak, b, headroom)


@dataclass
class SweepSummary:
    gain: SensorGain
    exposure_s: float
    n_frames: int
    n_saturated_frames: int
    peak_adu_max: float
    snr_min: float
    snr_median: float
    approx_streak: bool
    headroom_min: float = math.inf
    bright_scale_max: float = 1.0
    overlaps: bool = False

    @property
    def ok(self) -> bool:
        return self.n_frames > 0 and self.n_saturated_frames == 0 and not self.overlaps


def summarize(rows: Sequence[SweepRow], gains: Sequence[SensorGain],
              exposures: Sequence[float], *, frame_interval_s: Optional[float] = None) -> List[SweepSummary]:
    out: List[SweepSummary] = []
    groups = {}
    for row in rows:
        if row.n_pix > 0:
            groups.setdefault((row.gain_setting, row.exposure_s), []).append(row)
    for g in gains:
        for t in exposures:
            sel = groups.get((g.setting, t), [])
            if not sel:
                out.append(SweepSummary(g, t, 0, 0, 0.0, 0.0, 0.0, False))
                continue
            snrs = np.array([r.snr for r in sel])
            out.append(SweepSummary(
                g, t, len(sel), sum(1 for r in sel if r.saturated_px > 0),
                max(r.peak_adu for r in sel), float(snrs.min()), float(np.median(snrs)),
                any(r.approx_streak for r in sel),
                min(r.headroom for r in sel), max(r.bright_scale for r in sel),
                frame_interval_s is not None and t > frame_interval_s + 1e-12))
    return out


def recommend(summaries: Sequence[SweepSummary],
              min_headroom: float = 1.0) -> Optional[SweepSummary]:
    """飽和せず余裕 ≥ min_headroom の組のうち min SNR 最大。
    該当なしなら露光重複なし → 飽和フレーム数最少 → 余裕最大 → min SNR 最大（条件付き推奨）．"""
    valid = [s for s in summaries if s.n_frames > 0]
    if not valid:
        return None
    ok = [s for s in valid if s.ok and s.headroom_min >= float(min_headroom)]
    if ok:
        return max(ok, key=lambda s: (s.snr_min, s.snr_median))
    return min(valid, key=lambda s: (s.overlaps, s.n_saturated_frames, -s.headroom_min, -s.snr_min))


def format_report(summaries: Sequence[SweepSummary], table: Optional[CameraGainTable],
                  best: Optional[SweepSummary], plan_mag: Optional[float] = None,
                  min_headroom: float = 1.0) -> str:
    unit = table.gain_unit if table is not None else 'e⁻/ADU'
    lines = ['ゲイン × 露光の掃引（開口 = ピークの 1% 以上の画素，SNR = S/√(S + N_pix(空+RN²+量子化分散))）']
    if plan_mag is not None:
        bmax = max((s.bright_scale_max for s in summaries), default=1.0)
        lines.append(f'  想定最大光度 {plan_mag:g} mag: 飽和・peak・余裕は各フレームをこの明るさまで'
                     f'持ち上げて評価（最大 ×{bmax:.3g}）、SNR はシミュレーション値のまま')
    lines.append(f"  {'gain(' + unit + ')':>16} {'e⁻/ADU':>8} {'RN e⁻':>6} {'FW e⁻':>8} {'t[s]':>7} "
                 f"{'peak ADU':>9} {'飽和fr':>7} {'余裕':>6} {'SNR min':>8} {'SNR med':>8}")
    for s in summaries:
        if s.n_frames == 0:
            lines.append(f"  {s.gain.setting:>16g} {s.gain.e_per_adu:>8.4g} "
                         f"{s.gain.read_noise_e:>6.3g} {s.gain.full_well_e:>8.4g} "
                         f"{s.exposure_s:>7g}  (物体が映ったフレーム無し)")
            continue
        mark = (' ←推奨' if s.ok and s.headroom_min >= min_headroom else ' ←条件付き') if best is s else ''
        flag = ' ~' if s.approx_streak else ''
        if s.overlaps:
            flag += ' 露光重複'
        head = f"×{s.headroom_min:.2g}" if math.isfinite(s.headroom_min) else '-'
        lines.append(f"  {s.gain.setting:>16g} {s.gain.e_per_adu:>8.4g} "
                     f"{s.gain.read_noise_e:>6.3g} {s.gain.full_well_e:>8.4g} "
                     f"{s.exposure_s:>7g} {s.peak_adu_max:>9.0f} "
                     f"{s.n_saturated_frames:>3d}/{s.n_frames:<3d} {head:>6} "
                     f"{s.snr_min:>8.2f} {s.snr_median:>8.2f}{flag}{mark}")
    if any(s.approx_streak for s in summaries):
        lines.append('  ~: ストリーク長を固定した露光近似')
    if any(s.overlaps for s in summaries):
        lines.append('  露光重複は露光時間がフレーム間隔を超える候補．読み出し時間は含まない．')
    if best is None:
        lines.append('  推奨: 評価できるフレームが無い（物体が視野外 / 本影）')
    elif best.overlaps:
        lines.append('  連続撮影の推奨なし．全候補で露光が重複するため，フレーム間隔を延ばすこと．')
    elif best.ok and best.headroom_min >= float(min_headroom):
        lines.append(f'  推奨: gain {best.gain.setting:g} ({best.gain.e_per_adu:.4g} e⁻/ADU), '
                     f'露光 {best.exposure_s:g} s — 測光対象の{best.n_frames}フレームで非飽和（余裕 ×{best.headroom_min:.2g}）'
                     f'で min SNR {best.snr_min:.2f}, RN {best.gain.read_noise_adu:.2f} ADU'
                     + ('（< 0.5 ADU: 読み出しノイズが量子化に埋もれる領域）'
                        if best.gain.read_noise_adu < 0.5 else ''))
    else:
        lines.append(f'  推奨（条件付き）: gain {best.gain.setting:g}, 露光 {best.exposure_s:g} s — '
                     f'余裕 ×{min_headroom:g} を満たす組が無い（この組は飽和 '
                     f'{best.n_saturated_frames}/{best.n_frames} フレーム、余裕 ×{best.headroom_min:.2g}）。'
                     '露光を短くするか低ゲイン点を表に追加すること')
    if min_headroom > 1.0 and best is not None:
        lines.append(f'  （推奨条件: 全フレーム非飽和かつ余裕 ≥ ×{min_headroom:g}）')
    return '\n'.join(lines)


def write_sweep_csv(path, rows: Sequence[SweepRow], header_lines: Sequence[str] = ()) -> Path:
    p = Path(path)
    with open(p, 'w', newline='', encoding='utf-8') as fh:
        for h in header_lines:
            fh.write(f'# {h}\n')
        if rows:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].as_dict().keys()))
            w.writeheader()
            w.writerows(r.as_dict() for r in rows)
    return p
