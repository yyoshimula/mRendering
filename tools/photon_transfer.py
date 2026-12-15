#!/usr/bin/env python
"""Photon transfer 解析: バイアス対 + フラット対の FITS からゲイン表の 1 点を出す。

    σ²(S) = σ_read² + S / g        （S: バイアス引き後の信号 [ADU]、g: e⁻/ADU）

同じ露光の 2 枚の差を使うので固定パターンノイズと照明ムラは消える:
    S  = (mean(f1) + mean(f2)) / 2 − bias
    σ² = var(f1 − f2) / 2
σ² を S に対して直線フィットし、傾きの逆数がゲイン [e⁻/ADU]、バイアス対の
差の分散が読み出しノイズ、分散が直線から落ち始める点（折れ点）がフルウェル。

使い方:
    # 1 ディレクトリに bias と flat が混在（露光時間ヘッダで自動分類）
    python tools/photon_transfer.py data/ptc_gain56/ --gain-setting 56 --mode HGC \\
        --append-to presets/cameras/my_camera.local.json --plot ptc_gain56.png

    # bias と flat を別指定
    python tools/photon_transfer.py --flats data/flats/*.fits --bias data/bias/*.fits \\
        --gain-setting 0 --mode LGC

出力: JSON の点 {gain, mode, e_per_adu, read_noise_e, full_well_e, source} を標準出力に
出し、--append-to で表に追加/置換する（sensor_camera.CameraGainTable の形式）。

注意:
  - 中央 ROI（--roi、既定 512 px 角）だけ使う。周辺減光の強い光学系では小さくする。
  - ADU の刻み（QHY294 11M モードは 14 bit×4 で 4 刻み）はヒストグラムから自動検出し、
    量子化ノイズ step²/12 を読み出しノイズから差し引く（--quant-step で上書き）。
  - 露光時間はヘッダ EXPTIME（無ければ EXPOSURE）。--exptime-key で変更可。
  - フラットの光源が露光対の間で変動すると分散が増え，gを過小評価する．
    光量が安定したパネル光源を使い，対の2枚を連続で撮影する．
"""
from __future__ import annotations

import argparse
import glob
import json
import math
import sys
from dataclasses import dataclass, asdict
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np


# ---------------------------------------------------------------------------
# 画素統計（純 numpy、テスト可能）
# ---------------------------------------------------------------------------
def central_roi(img: np.ndarray, size: int) -> np.ndarray:
    """中央 size×size（画像より大きければ全体）を float64 で返す。"""
    h, w = img.shape[-2:]
    s = int(min(size, h, w))
    y0 = (h - s) // 2
    x0 = (w - s) // 2
    return np.asarray(img[..., y0:y0 + s, x0:x0 + s], dtype=np.float64)


def quantization_step(frames: Sequence[np.ndarray], max_values: int = 200000) -> int:
    """ADU の刻み幅（ユニーク値の差の GCD）。16 bit に 14 bit を 4 倍して載せる機種で 4 になる。"""
    vals = np.concatenate([np.asarray(f).ravel()[:max_values] for f in frames])
    vals = np.unique(np.round(vals).astype(np.int64))
    if len(vals) < 2:
        return 1
    step = 0
    for d in np.diff(vals):
        step = math.gcd(step, int(d))
        if step == 1:
            break
    return max(step, 1)


def pair_statistics(f1: np.ndarray, f2: np.ndarray, bias_level: float,
                    clip_sigma: float = 5.0) -> Tuple[float, float]:
    """同露光の 2 枚 → (S [ADU, bias 引き後], σ² [ADU²])。差分はシグマクリップで外れ値除去。"""
    a = np.asarray(f1, dtype=np.float64)
    b = np.asarray(f2, dtype=np.float64)
    d = (a - b).ravel()
    med = np.median(d)
    mad = 1.4826 * np.median(np.abs(d - med))
    if mad > 0.0:
        d = d[np.abs(d - med) < clip_sigma * mad]
    var = float(np.var(d)) / 2.0
    s = 0.5 * (float(a.mean()) + float(b.mean())) - float(bias_level)
    return s, var


def read_noise_from_bias(bias_frames: Sequence[np.ndarray]) -> Tuple[float, float]:
    """バイアス列 → (bias 水準 [ADU], 読み出しノイズ [ADU rms])。隣接対の差から推定。"""
    frames = [np.asarray(f, dtype=np.float64) for f in bias_frames]
    if len(frames) < 2:
        raise ValueError('バイアスは 2 枚以上必要')
    level = float(np.mean([f.mean() for f in frames]))
    sig = []
    for a, b in zip(frames[:-1], frames[1:]):
        _, var = pair_statistics(a, b, 0.0)
        sig.append(math.sqrt(var))
    return level, float(np.median(sig))


@dataclass
class PtcFit:
    e_per_adu: float
    read_noise_adu: float          # 量子化込みの実測
    read_noise_e: float            # 量子化分 step²/12 を除いた e⁻
    full_well_adu: float           # 折れ点の S（bias 引き後）
    full_well_e: float
    saturation_adu: float          # 観測した最大生 ADU
    quant_step: int
    n_points_fit: int
    slope: float
    intercept: float
    rms_residual_frac: float
    knee_detected: bool


def find_knee(s: np.ndarray, var: np.ndarray, slope: float, intercept: float,
              drop: float = 0.8) -> int:
    """直線予測の drop 倍を下回る最初の点のインデックス（無ければ len）。"""
    pred = intercept + slope * s
    below = np.where(var < drop * pred)[0]
    # 低信号側のノイズ点は除く: 予測の半分以上の S がある領域だけ見る
    for i in below:
        if s[i] > 0.2 * s.max():
            return int(i)
    return len(s)


def fit_photon_transfer(s: Sequence[float], var: Sequence[float],
                        read_noise_adu: float, quant_step: int = 1,
                        saturation_adu: Optional[float] = None,
                        min_snr_points: float = 5.0) -> PtcFit:
    """S・σ² 列から PTC を当てる。

    1. S昇順に並べ，ショットノイズ分散S/gと読み出しノイズ分散をADU²で比較する
    2. 候補の下位 60% で仮直線 → 折れ点（分散が予測の 80% を割る点）を探す
    3. 折れ点より下の点で最小二乗（σ² = a + b·S）。g = 1/b
    """
    s_arr = np.asarray(s, dtype=np.float64)
    v_arr = np.asarray(var, dtype=np.float64)
    if (s_arr.ndim != 1 or v_arr.shape != s_arr.shape or not np.isfinite(s_arr).all()
            or not np.isfinite(v_arr).all() or (v_arr < 0).any()):
        raise ValueError('PTC requires finite signal and nonnegative variance pairs')
    if quant_step < 1 or not math.isfinite(read_noise_adu) or read_noise_adu < 0:
        raise ValueError('invalid quantization step or read noise')
    order = np.argsort(s_arr)
    s_arr, v_arr = s_arr[order], v_arr[order]
    rv = read_noise_adu ** 2
    cand = (s_arr > 0) & (v_arr - rv > min_snr_points * rv)
    if np.unique(s_arr[cand]).size < 3:
        raise ValueError(f'フィットに使える点が {int(cand.sum())} 個しかない（露光を増やす）')
    sc, vc = s_arr[cand], v_arr[cand]
    k = max(3, int(0.6 * len(sc)))
    b0, a0 = np.polyfit(sc[:k], vc[:k], 1)
    knee = find_knee(sc, vc, b0, a0)
    sf, vf = sc[:knee], vc[:knee]
    if len(sf) < 3:
        raise ValueError('飽和前のフラット対が3組未満')
    b, a = np.polyfit(sf, vf, 1)
    if b <= 0.0:
        raise ValueError('分散が信号と共に増えていない（光源変動か飽和データ）')
    g = 1.0 / b
    resid = (vf - (a + b * sf)) / np.maximum(a + b * sf, 1e-9)
    rn_adu = float(read_noise_adu)
    rn_e = math.sqrt(max(rn_adu ** 2 - quant_step ** 2 / 12.0, 0.0)) * g
    # 飽和後の分散は読み出しノイズまで低下するため，折れ点は全点から再検出する．
    knee = find_knee(s_arr, v_arr, b, a)
    if 0 < knee < len(s_arr):
        fw_adu = float(s_arr[knee - 1])
        # 折れ点の直前と直後の中点を採る（データの刻みより細かくはならない）
        fw_adu = 0.5 * (fw_adu + float(s_arr[knee]))
    else:
        fw_adu = float(sc[-1])   # 飽和まで届いていない: 下限値
    sat = float(saturation_adu) if saturation_adu is not None else float('nan')
    return PtcFit(e_per_adu=g, read_noise_adu=rn_adu, read_noise_e=rn_e,
                  full_well_adu=fw_adu, full_well_e=fw_adu * g, saturation_adu=sat,
                  quant_step=int(quant_step), n_points_fit=int(len(sf)),
                  slope=float(b), intercept=float(a),
                  rms_residual_frac=float(np.sqrt(np.mean(resid ** 2))),
                  knee_detected=0 < knee < len(s_arr))


# ---------------------------------------------------------------------------
# FITS 入出力
# ---------------------------------------------------------------------------
def _fits():
    try:
        from astropy.io import fits
    except ImportError as exc:  # pragma: no cover
        raise SystemExit('astropy が必要: venv/bin/pip install astropy') from exc
    return fits


def load_frames(paths: Sequence[str], exptime_keys: Sequence[str]) -> List[Tuple[str, float, np.ndarray, dict]]:
    """FITS → [(path, exptime, data, header 抜粋)]。ヘッダに露光が無ければ nan。"""
    fits = _fits()
    out = []
    for p in paths:
        with fits.open(p, memmap=False) as hdul:   # uint16 (BZERO) は memmap 不可
            hdu = next(h for h in hdul if h.data is not None)
            data = np.asarray(hdu.data)
            if data.ndim == 3:            # (1, H, W) や RGB の先頭面
                data = data[0]
            hdr = hdu.header
            t = float('nan')
            for k in exptime_keys:
                if k in hdr:
                    t = float(hdr[k])
                    break
            meta = {k: hdr.get(k) for k in ('GAIN', 'OFFSET', 'XBINNING', 'CCD-TEMP',
                                              'READOUTM', 'INSTRUME', 'DATE-OBS')}
        out.append((str(p), t, data, meta))
    return out


def group_by_exposure(frames, tol: float = 1e-6) -> Dict[float, list]:
    groups: Dict[float, list] = {}
    for f in frames:
        t = f[1]
        key = next((k for k in groups if abs(k - t) <= tol * max(1.0, abs(k))), None)
        groups.setdefault(t if key is None else key, []).append(f)
    return dict(sorted(groups.items()))


def _expand(patterns: Sequence[str]) -> List[str]:
    paths: List[str] = []
    for pat in patterns:
        p = Path(pat)
        if p.is_dir():
            for ext in ('*.fit', '*.fits', '*.fts', '*.FIT', '*.FITS'):
                paths += sorted(str(x) for x in p.glob(ext))
        else:
            paths += sorted(glob.glob(pat)) or [pat]
    return paths


def analyse(flat_paths: Sequence[str], bias_paths: Sequence[str], *, roi: int,
            exptime_keys: Sequence[str], quant_step: Optional[int] = None,
            bias_max_exptime: Optional[float] = None, verbose: bool = True):
    """ファイル群 → (PtcFit, 点列 [(exptime, S, var)], メタ情報)。"""
    frames = load_frames(flat_paths, exptime_keys)
    biases = load_frames(bias_paths, exptime_keys) if bias_paths else []
    if not frames or any(not math.isfinite(f[1]) or f[1] < 0 for f in frames):
        raise ValueError('フラットの露光時間を確認すること（EXPTIME）')
    for key in ('GAIN', 'OFFSET', 'XBINNING', 'READOUTM', 'INSTRUME'):
        settings = {f[3].get(key) for f in frames + biases} - {None}
        if len(settings) > 1:
            raise ValueError(f'{key}: バイアスとフラットに異なる撮影設定が混在')
    if not biases:
        # 同一ディレクトリ運用: 最短露光群（または bias_max_exptime 以下）をバイアスにする
        groups = group_by_exposure(frames)
        if bias_max_exptime is None:
            t_min = min(groups)
            biases = groups.pop(t_min)
        else:
            for t in [t for t in groups if t <= bias_max_exptime]:
                biases += groups.pop(t)
        frames = [f for g in groups.values() for f in g]
    if len(biases) < 2:
        raise SystemExit('バイアスが 2 枚未満。--bias で指定するか最短露光を 2 枚以上撮ること')
    rois_b = [central_roi(f[2], roi) for f in biases]
    bias_level, rn_adu = read_noise_from_bias(rois_b)
    if not frames:
        raise ValueError('フラットがない')
    step = quant_step if quant_step is not None else quantization_step(rois_b + [central_roi(frames[0][2], roi)])
    sat_adu = max(float(np.max(f[2])) for f in frames) if frames else float('nan')

    points: List[Tuple[float, float, float]] = []
    for t, grp in group_by_exposure(frames).items():
        rs = [central_roi(f[2], roi) for f in grp]
        for a, b in zip(rs[0::2], rs[1::2]):
            s, var = pair_statistics(a, b, bias_level)
            points.append((t, s, var))
        if len(rs) % 2 == 1 and verbose:
            print(f'  露光 {t:g} s: 奇数枚なので最後の 1 枚は未使用', file=sys.stderr)
    if len({p[0] for p in points}) < 3:
        raise SystemExit(f'フラット対が {len(points)} 組しかない（露光 3 段階以上 × 2 枚）')
    fit = fit_photon_transfer([p[1] for p in points], [p[2] for p in points],
                              rn_adu, step, saturation_adu=sat_adu)
    meta = {'bias_level_adu': bias_level, 'n_bias': len(biases), 'n_pairs': len(points),
            'roi': roi, 'header': frames[0][3] if frames else {}}
    return fit, points, meta


def table_point(fit: PtcFit, gain_setting: float, mode: str, source: str) -> dict:
    well = 'full_well_e' if fit.knee_detected else 'full_well_lower_bound_e'
    return {'gain': gain_setting, 'mode': mode,
            'e_per_adu': round(fit.e_per_adu, 5),
            'read_noise_e': round(fit.read_noise_e, 3),
            well: round(fit.full_well_e, 0),
            'source': source}


def append_to_table(path: str, point: dict, saturation_adu: Optional[float] = None,
                    quant_step_adu: Optional[int] = None) -> None:
    p = Path(path)
    data = json.loads(p.read_text(encoding='utf-8'))
    pts = []
    for d in data.get('points', []):
        if abs(float(d['gain']) - float(point['gain'])) > 1e-9:
            pts.append(d)
        elif 'full_well_lower_bound_e' in point and d.get('full_well_e') is not None:
            point = {**point, 'full_well_e': d['full_well_e']}
    pts.append(point)
    data['points'] = sorted(pts, key=lambda d: float(d['gain']))
    if 'full_well_lower_bound_e' not in point and saturation_adu is not None and math.isfinite(saturation_adu):
        data.setdefault('saturation_adu', saturation_adu)
    if quant_step_adu is not None:
        if data.setdefault('quant_step_adu', quant_step_adu) != quant_step_adu:
            raise ValueError('quant_step_adu: 表とFITSのADU刻み幅が異なる')
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def plot_ptc(points, fit: PtcFit, out: str, title: str = '') -> None:
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    s = np.array([p[1] for p in points]); v = np.array([p[2] for p in points])
    fig, ax = plt.subplots(figsize=(6, 4.5))
    ax.loglog(s, v, 'o', label='pairs')
    xs = np.logspace(math.log10(max(s.min(), 1e-3)), math.log10(s.max()), 100)
    ax.loglog(xs, fit.intercept + fit.slope * xs, '-',
              label=f'fit: g = {fit.e_per_adu:.4g} e⁻/ADU, RN = {fit.read_noise_e:.3g} e⁻')
    ax.axvline(fit.full_well_adu, ls='--', c='gray', label=f'full well {fit.full_well_e:.3g} e⁻')
    ax.set_xlabel('signal S [ADU]'); ax.set_ylabel('variance σ² [ADU²]')
    ax.set_title(title); ax.grid(True, which='both', alpha=0.3); ax.legend()
    fig.tight_layout(); fig.savefig(out, dpi=120); plt.close(fig)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('inputs', nargs='*', help='FITS ファイル / glob / ディレクトリ（bias 混在可）')
    ap.add_argument('--flats', nargs='*', default=[], help='フラット FITS（inputs の代わり）')
    ap.add_argument('--bias', nargs='*', default=[], help='バイアス FITS（未指定なら最短露光群）')
    ap.add_argument('--bias-max-exptime', type=float, default=None,
                    help='この露光以下の群を全てバイアス扱いにする [s]')
    ap.add_argument('--roi', type=int, default=512, help='中央 ROI の一辺 [px]')
    ap.add_argument('--exptime-key', nargs='*', default=['EXPTIME', 'EXPOSURE'],
                    help='露光時間のヘッダキー（順に探す）')
    ap.add_argument('--quant-step', type=int, default=None, help='ADU 刻み（既定: 自動検出）')
    ap.add_argument('--gain-setting', type=float, required=True, help='カメラのゲイン設定値')
    ap.add_argument('--mode', default='', help='LGC / HGC などの読み出しモード名（表の補間区分）')
    ap.add_argument('--source', default=None, help='JSON の source 欄（既定: 日付 + photon transfer）')
    ap.add_argument('--append-to', default=None, help='書き込む表 JSON（同じ gain の点は置換）')
    ap.add_argument('--plot', default=None, help='PTC 図の出力 PNG')
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    flat_paths = _expand(args.flats or args.inputs)
    bias_paths = _expand(args.bias) if args.bias else []
    if not flat_paths:
        raise SystemExit('入力 FITS が無い')
    fit, points, meta = analyse(flat_paths, bias_paths, roi=args.roi,
                                exptime_keys=args.exptime_key, quant_step=args.quant_step,
                                bias_max_exptime=args.bias_max_exptime)
    hdr = meta['header']
    print(f"photon transfer: bias {meta['n_bias']} 枚（水準 {meta['bias_level_adu']:.1f} ADU）, "
          f"フラット {meta['n_pairs']} 対, ROI {meta['roi']} px, ADU 刻み {fit.quant_step}")
    if hdr:
        print('  ヘッダ: ' + ', '.join(f'{k}={v}' for k, v in hdr.items() if v is not None))
    print(f"  {'exp[s]':>8} {'S[ADU]':>10} {'var[ADU²]':>11}")
    for t, s, v in sorted(points, key=lambda p: p[1]):
        print(f'  {t:>8g} {s:>10.1f} {v:>11.2f}')
    print(f'  ゲイン        : {fit.e_per_adu:.5g} e⁻/ADU（{fit.n_points_fit} 点、残差 rms '
          f'{100 * fit.rms_residual_frac:.1f}%）')
    print(f'  読み出しノイズ: {fit.read_noise_adu:.3g} ADU 実測 → {fit.read_noise_e:.3g} e⁻'
          f'（量子化 {fit.quant_step}²/12 を除く）')
    knee = '折れ点' if fit.knee_detected else '最大信号（飽和未到達、下限値）'
    print(f'  フルウェル    : {fit.full_well_e:.4g} e⁻（{knee} {fit.full_well_adu:.0f} ADU）, '
          f'観測最大 {fit.saturation_adu:.0f} ADU')
    source = args.source or (f'{date.today().isoformat()} photon transfer'
                             f'（bias {meta["n_bias"]}, pairs {meta["n_pairs"]}）')
    point = table_point(fit, args.gain_setting, args.mode, source)
    print(json.dumps(point, ensure_ascii=False))
    if args.append_to:
        if hdr.get('GAIN') is not None and float(hdr['GAIN']) != args.gain_setting:
            raise ValueError('GAIN: FITSと--gain-settingが一致しない')
        append_to_table(args.append_to, point, fit.saturation_adu, fit.quant_step)
        print(f'  表に書き込み: {args.append_to}')
    if args.plot:
        plot_ptc(points, fit, args.plot, title=f'gain {args.gain_setting:g} {args.mode}')
        print(f'  図: {args.plot}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
