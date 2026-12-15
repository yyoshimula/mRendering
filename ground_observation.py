#!/usr/bin/env python3
"""
地上望遠鏡からの宇宙物体光学観測シミュレーション (groundobs verb)。

地上局 (緯度/経度/標高) から軌道上物体を光学望遠鏡で観測したときの
  1. 明るさ  — 見かけ等級（大気圏外 mag_app / 減光込み mag_obs）
  2. 見え方  — 望遠鏡センサ面の画像（点像〜分解像を同一パイプラインで扱う）
を物理ベースで計算する。

render/lightcurve 系との違い（このモジュールが新規に持つ物理）:
  - 地球自転: 観測地は WGS-84 楕円体上の ECEF 点で、GMST で ECI へ回転する
    （Vallado eq. 3-7 の site 幾何。SatCap satcap/tle/frames.py から移植）
  - 実時刻: UTC エポック (ISO 8601) → ユリウス日。太陽位置は yoshimulib の
    VSOP87 暦、GMST は `orbit.sidereal.gmst`
  - 軌道入力: ケプラー要素 / CSV ephemeris / **TLE (SGP4 伝播)** の 3 系統。
    TLE は sgp4 パッケージで伝播し、TEME ≈ ECI（平均分点 of date）と近似する
    （TEME と MOD の差は分点方程式 ≲1′。太陽・Hipparcos 恒星は J2000 から歳差補正
    して同じ of-date 系に揃えるので、星野は 2026 年でも ≲1′ で整合する）
  - 本影/半影: yoshimulib `shadow()`（Montenbruck & Gill 円錐影）の照射率
    ν∈[0,1] をそのまま太陽放射照度に掛ける（半影で滑らかに減光）
  - 絶対測光: 太陽 directional emitter の放射照度を物理値 S0 [W/m²] で与え、
    レンダ画像（リニア放射輝度）を立体角積分して開口面照度 E [W/m²] を得る。
      m_app = m_sun − 2.5·log10(E / S0)      （m_sun = −26.74, V バンド近似）
    RGB→輝度は Rec.709 係数で重み付けし、太陽 RGB も同じ輝度が S0 になる
    よう正規化してあるので、等級はスペクトル形状の取り方に依存しない
  - 大気: 減光 k·X（X = sec z 平面平行 airmass）とシーイング（ガウス PSF、
    FWHM 指定 [arcsec]）、大気屈折（Sæmundsson 式で幾何仰角→視仰角。
    airmass・可視判定は視仰角で評価）
  - 恒星背景: Hipparcos カタログ (SatCap 由来の npz、固有運動込み) を
    視野内へ投影する。追尾モードに応じて露光中の恒星トレイルも描く
  - 追尾モード: target（物体追尾、既定）= 物体は静止・恒星が流れる /
    sidereal（恒星時追尾）= 恒星は点・物体が露光中にストリークになる
  - センサ: ピクセルスケール [arcsec/px] のセンサ格子に flux 保存で再標本化。
    オプションで CCD ノイズモデル（ショット + 読み出し、SatCap
    satcap/sim/camera.py のノイズ式を物理単位で再実装）

シーン構成（float32 精度対策が本質）:
  - ターゲットを原点に置き、軸は ECI に平行、単位は km
  - カメラは真のレンジ d ではなく代理距離 d_r = min(d, 1000·R_bound) に置く
    （真距離だと GEO で「レイ原点 4e4 km ↔ 物体 1e-3 km」の交差判定が
    float32 の桁落ちで壊れる。太陽は directional なので放射輝度 L は
    距離に不変で、画像・測光とも d_r の取り方に依存しない）
  - レンダ窓の「真の角スケール」は観測者レンジ d で換算し、ピクセルごとの
    放射照度 E_ij = L_ij·ΔΩ_ij をセンサ格子に積み上げる。物体がセンサ
    ピクセルより小さければ全 flux が 1 点に落ち、PSF 畳み込みで自然に
    点像（シーイング円盤）になる。大きければ形が分解される
  - 画像座標系: Mitsuba look_at の実測（列+ = f×up 方向、行+ = −up 方向）に
    合わせて恒星・ストリークを同一基底で投影する（camera_basis 参照）

出力（runs/<ts>_groundobs_<name>/）:
  - frames/frame_%04d.png : センサ像（ストレッチ済み。非可視フレームは暗黒）
  - observation.csv       : frame, time_s, jd_utc, az/el（幾何・視位置）,
                            range, phase angle, airmass, sun_el, ν, visible,
                            視直径, E [W/m²], mag_app, mag_obs
  - --save-linear 指定時は frames/frame_%04d_linear.npy（センサ面照度 W/m²/px）

使い方:
  python mrender.py groundobs --config presets/groundobs_hubble.yaml
  python ground_observation.py --altitude-km 500 --start-overhead --frames 30
  python ground_observation.py --tle input/iss_sample.tle --frames 10

GUI ライブプレビュー: live_worker.build_groundobs_frame が build_context /
render_observation_frame を再利用する（レンダ済み画像を FrameBuild.image01 で
返す特殊経路）。この 2 関数のシグネチャを変えるときは live_worker も追随させること。
"""

import argparse
import csv as _csv
import math
import sys
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

import numpy as np
from scipy.ndimage import gaussian_filter, zoom as ndi_zoom
from scipy.signal import fftconvolve

# プロジェクトルートを sys.path に追加（yoshimulib のため）
sys.path.insert(0, str(Path(__file__).resolve().parent))

import mitsuba as mi

from mi_variant import init_variant
init_variant(mi)

from yoshimulib.conversion.calendar import gc2jd                      # noqa: E402
from yoshimulib.orbit.sidereal import gmst                            # noqa: E402
from yoshimulib.orbit.transforms import shadow as earth_shadow        # noqa: E402

from orbit_mechanics import (                                         # noqa: E402
    EARTH_RADIUS_KM, EARTH_MU,
    OrbitalElements, CsvEphemeris,
    compute_orbital_position, compute_attitude_matrix,
)
from scene_common import (                                            # noqa: E402
    SCALAR, frame_interval_s, inertia_matrices, load_model_with_parts, propagate_attitude,
)
from sensor_camera import CameraSettings, adc_limits, configure_camera
from config_loader import load_flat_yaml_config as load_yaml_config   # noqa: E402
from verb_parsers import build_groundobs_parser as build_parser       # noqa: E402


# ---------------------------------------------------------------------------
# 定数
# ---------------------------------------------------------------------------
# WGS-84 楕円体（SatCap satcap/tle/frames.py と同値。Vallado 4th ed.）
WGS84_A_KM = 6378.137
WGS84_F = 1.0 / 298.257223563
WGS84_E2 = WGS84_F * (2.0 - WGS84_F)

SUN_RADIUS_KM = 695700.0        # 太陽半径（食判定用、satellite_orbit.py と同値）
SUN_APPARENT_MAG = -26.74       # 太陽の見かけ等級（V バンド）
ARCSEC_TO_RAD = math.pi / (180.0 * 3600.0)
MAS_TO_RAD = ARCSEC_TO_RAD / 1000.0
FWHM_TO_SIGMA = 1.0 / (2.0 * math.sqrt(2.0 * math.log(2.0)))  # ≈ 1/2.3548

# Rec.709 輝度係数（scene_builder.compute_image_flux と同じ重み）
LUM_WEIGHTS = np.array([0.2126, 0.7152, 0.0722])

# 光電子換算（V バンド）
# 等級→照度は E = S0·10^(−0.4(m − m_sun)) の「ボロメトリック換算」なので、その E を
# 550 nm の光子エネルギーで割ると全波長 1361 W/m² 分の光子を数えてしまい V バンド
# 検出器の実カウントより ≈8.6 倍多くなる。光子数は V=0 の標準光子流束から直接求める:
#   F_ph(V=0) = 3.63e-9 erg/s/cm²/Å × 880 Å ÷ (hc/550 nm) ≈ 8.84e9 photons/s/m²
#   （Bessell 1979 / Johnson V、Δλ_eff ≈ 880 Å）
# 物体・空背景とも同じ換算を通すので SNR の比は一貫する。
PLANCK_H = 6.62607015e-34       # [J·s]
LIGHT_C = 2.99792458e8          # [m/s]
LAMBDA_EFF_M = 550e-9           # V バンド実効波長 [m]
V_BAND_PHOTON_FLUX_M0 = 3.63e-9 * 1e-7 * 1e4 * 880.0 / (PLANCK_H * LIGHT_C / LAMBDA_EFF_M)
V_BAND_SOLAR_IRRADIANCE_WM2 = V_BAND_PHOTON_FLUX_M0 * 10.0 ** (-0.4 * SUN_APPARENT_MAG) \
    * (PLANCK_H * LIGHT_C / LAMBDA_EFF_M)   # ≈ 159 W/m²: 太陽の V バンド帯域内照度

# 代理カメラ距離の上限倍率: d_r = min(range, R_bound × この値)。
# 球レイ交差の判別式は (R/d)² が float32 eps (1.2e-7) を割ると桁落ちで壊れる
# ため、d/R ≤ 1000（(R/d)² = 1e-6）に制限する。directional 光源のみの
# シーンなので放射輝度は距離不変、結果は d_r の取り方に依存しない。
SURROGATE_RANGE_FACTOR = 1000.0
FOV_MARGIN = 1.5                # レンダ窓 = バウンディング半径 × この係数

# Hipparcos カタログの元期 [ユリウス年]（SatCap catalog.py と同値）
STAR_CATALOG_EPOCH_JYEAR = 1991.25
# トレイル描画の分割数上限（1 分割 = flux/K の点置き）
TRAIL_MAX_STEPS = 1024
# sidereal ストリークの shift-and-add 分割数上限
STREAK_MAX_STEPS = 192


def _luminance(rgb: np.ndarray) -> np.ndarray:
    """RGB (…,3) → Rec.709 輝度。"""
    return rgb @ LUM_WEIGHTS


# ---------------------------------------------------------------------------
# 時刻・太陽
# ---------------------------------------------------------------------------
# 時刻・太陽は orbit_mechanics に集約（render 系 / relative absolute と共用）。
# 座標系: 太陽・恒星は J2000 → 平均分点 of date へ歳差補正し、GMST（of date）で回す
# 観測者・TLE(TEME) と同じ系に揃える（2026 年で J2000 との差 ≈ 0.37° = 22′）。
from orbit_mechanics import (  # noqa: E402,F401  (re-export: 旧 import 互換)
    parse_epoch_jd, sun_position_eci_km, precession_j2000_to_date,
)


# ---------------------------------------------------------------------------
# 地上局幾何（WGS-84 / GMST / ENU。SatCap satcap/tle/frames.py 移植）
# ---------------------------------------------------------------------------
def site_ecef_km(lat_deg: float, lon_deg: float, alt_m: float) -> np.ndarray:
    """測地緯度/経度/楕円体高 → WGS-84 ECEF 位置 [km]（Vallado eq. 3-7）。"""
    lat = math.radians(lat_deg)
    lon = math.radians(lon_deg)
    h_km = alt_m / 1000.0
    sin_lat = math.sin(lat)
    c = WGS84_A_KM / math.sqrt(1.0 - WGS84_E2 * sin_lat * sin_lat)
    s = c * (1.0 - WGS84_E2)
    return np.array([
        (c + h_km) * math.cos(lat) * math.cos(lon),
        (c + h_km) * math.cos(lat) * math.sin(lon),
        (s + h_km) * sin_lat,
    ])


def rot_z(theta: float) -> np.ndarray:
    """+z 軸まわりの能動回転行列。r_eci = rot_z(GMST) @ r_ecef。"""
    c, s = math.cos(theta), math.sin(theta)
    return np.array([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]])


def enu_matrix(lat_deg: float, lon_deg: float) -> np.ndarray:
    """ECEF ベクトル → 観測地 ENU 成分への変換行列（行 = E, N, U）。"""
    lat = math.radians(lat_deg)
    lon = math.radians(lon_deg)
    sin_lat, cos_lat = math.sin(lat), math.cos(lat)
    sin_lon, cos_lon = math.sin(lon), math.cos(lon)
    return np.array([
        [-sin_lon, cos_lon, 0.0],
        [-sin_lat * cos_lon, -sin_lat * sin_lon, cos_lat],
        [cos_lat * cos_lon, cos_lat * sin_lon, sin_lat],
    ])


def azel_from_enu(enu: np.ndarray) -> Tuple[float, float]:
    """ENU ベクトル → (方位角 [deg, 北=0 東回り], 仰角 [deg])。"""
    e, n, u = float(enu[0]), float(enu[1]), float(enu[2])
    az = math.degrees(math.atan2(e, n)) % 360.0
    el = math.degrees(math.atan2(u, math.hypot(e, n)))
    return az, el


def airmass_plane_parallel(el_deg: float) -> float:
    """平面平行 airmass X = sec z = 1/sin(el)。地平線下は nan。

    誤差は 60° で 0.1%、20° で 1%（SatCap lightcurve.py と同式）。
    """
    if not math.isfinite(el_deg) or el_deg <= 0.0:
        return math.nan
    return 1.0 / math.sin(math.radians(el_deg))


def apparent_elevation(el_deg: float) -> float:
    """幾何仰角 → 大気屈折込みの視仰角 [deg]（Sæmundsson 式）。

        R [arcmin] = 1.02 / tan(h + 10.3/(h + 5.11))    (h [deg])

    地平線で ~0.48°、仰角 45° で ~0.017° 持ち上がる。h < -1° では屈折を
    適用しない（式の適用域外。どのみち非可視）。
    """
    if not math.isfinite(el_deg) or el_deg < -1.0:
        return el_deg
    r_arcmin = 1.02 / math.tan(math.radians(el_deg + 10.3 / (el_deg + 5.11)))
    return el_deg + r_arcmin / 60.0


# ---------------------------------------------------------------------------
# 恒星カタログ（SatCap satcap/astro/catalog.py 移植、npz は同プロジェクト由来）
# ---------------------------------------------------------------------------
_STAR_CATALOGS: Dict[tuple, Dict[str, np.ndarray]] = {}


def load_star_catalog(path: str) -> Optional[Dict[str, np.ndarray]]:
    """npz カタログ（ra_deg/dec_deg/pm_ra_cosdec/pm_dec/mag）をロードして
    単位ベクトル込みでキャッシュする。見つからなければ None（警告 1 回）。"""
    key = (str(path), Path(path).stat().st_mtime_ns if Path(path).exists() else None)
    if key in _STAR_CATALOGS:
        return _STAR_CATALOGS[key] or None
    if not Path(path).exists():
        print(f'⚠ groundobs: 恒星カタログが見つかりません: {path}（恒星背景なしで続行）',
              file=sys.stderr)
        _STAR_CATALOGS[key] = {}
        return None
    data = np.load(path, allow_pickle=False)
    ra = np.radians(np.asarray(data['ra_deg'], dtype=np.float64))
    dec = np.radians(np.asarray(data['dec_deg'], dtype=np.float64))
    cat = {
        'unit': np.column_stack([
            np.cos(dec) * np.cos(ra),
            np.cos(dec) * np.sin(ra),
            np.sin(dec),
        ]),
        'ra': ra,
        'dec': dec,
        'pm_ra_cosdec': np.asarray(data['pm_ra_cosdec'], dtype=np.float64),  # mas/yr
        'pm_dec': np.asarray(data['pm_dec'], dtype=np.float64),              # mas/yr
        'mag': np.asarray(data['mag'], dtype=np.float64),
    }
    _STAR_CATALOGS[key] = cat
    if len(_STAR_CATALOGS) > 4:
        _STAR_CATALOGS.pop(next(iter(_STAR_CATALOGS)))
    return cat


def stars_in_field(cat: Dict[str, np.ndarray], boresight: np.ndarray,
                   radius_rad: float, mag_limit: float,
                   jd: float) -> Tuple[np.ndarray, np.ndarray]:
    """視野コーン内の恒星の (単位ベクトル (N,3), 等級 (N,)) を返す。

    固有運動は単位球上で伝播する（SatCap catalog.propagate_proper_motion と
    同式。pm_ra_cosdec は cosδ 込みの mas/yr）。カタログ座標 ICRS ≈ J2000 を
    歳差行列で平均分点 of date（本プロジェクトの ECI）へ回して返す
    （フレームバイアス 23 mas・章動 ~17″・光行差 ~20″ は無視）。
    """
    mask = cat['mag'] <= mag_limit
    unit = cat['unit'][mask]
    ra = cat['ra'][mask]
    dec = cat['dec'][mask]
    pm_a = cat['pm_ra_cosdec'][mask]
    pm_d = cat['pm_dec'][mask]

    years = (jd - 2451545.0) / 365.25 + 2000.0 - STAR_CATALOG_EPOCH_JYEAR
    e_alpha = np.column_stack([-np.sin(ra), np.cos(ra), np.zeros_like(ra)])
    e_delta = np.column_stack([-np.sin(dec) * np.cos(ra),
                               -np.sin(dec) * np.sin(ra),
                               np.cos(dec)])
    shift = (pm_a[:, None] * e_alpha + pm_d[:, None] * e_delta) * (years * MAS_TO_RAD)
    moved = unit + shift
    moved /= np.linalg.norm(moved, axis=1, keepdims=True)
    # ICRS(≈J2000) → 平均分点 of date（観測者の GMST 回転と同じ系へ）。
    # 歳差は 50.3″/yr なので 2026 年で 22′、狭視野では省略できない。
    # 固有運動を適用してからJ2000系で選別する．観測日の視線をそのまま
    # カタログと比較すると，狭い視野では歳差だけで対象星が全て落ちる．
    rotation = precession_j2000_to_date(jd)
    sel = moved @ (rotation.T @ boresight) >= math.cos(min(radius_rad, math.pi))
    return moved[sel] @ rotation.T, cat['mag'][mask][sel]


# ---------------------------------------------------------------------------
# ターゲットモデル
# ---------------------------------------------------------------------------
def obj_bounding_radius(model_path: str, scale: float) -> float:
    """OBJ の頂点から原点基準のバウンディング半径 [km] を求める（scale 適用後）。"""
    r_max_sq = 0.0
    with open(model_path) as fh:
        for line in fh:
            if line.startswith('v '):
                parts = line.split()
                x, y, z = float(parts[1]), float(parts[2]), float(parts[3])
                r_max_sq = max(r_max_sq, x * x + y * y + z * z)
    return math.sqrt(r_max_sq) * scale


def build_target_objects(args: argparse.Namespace,
                         body_to_world: mi.ScalarTransform4f) -> dict:
    """ターゲット形状の Mitsuba 辞書を返す。

    - model_path 指定時: OBJ をパーツ分割して読み込み（relative verb と同じ
      load_model_with_parts）。YAML の model_parts / model_bsdf 辞書に対応
    - 未指定時: 拡散球（半径 sphere_radius_m、アルベド sphere_albedo）。
      解析解 E = (2/3)·ρ·(r/d)²·S0·位相関数 と比較できる測光検証用の既定
    """
    if args.model_path:
        parts = getattr(args, 'model_parts', None)
        default_bsdf = getattr(args, 'model_bsdf', None)
        return load_model_with_parts(
            str(args.model_path), parts or {}, default_bsdf or {},
            body_to_world, float(args.model_scale), prefix='target',
        )
    radius_km = float(args.sphere_radius_m) / 1000.0
    albedo = float(args.sphere_albedo)
    return {
        'target_sphere': {
            'type': 'sphere',
            'to_world': body_to_world @ mi.ScalarTransform4f.scale([radius_km] * 3),
            'bsdf': {
                'type': 'diffuse',
                'reflectance': {'type': 'rgb', 'value': [albedo] * 3},
            },
        },
    }


# ---------------------------------------------------------------------------
# カメラ基底と画像座標系
# ---------------------------------------------------------------------------
class CameraBasis(NamedTuple):
    """ボアサイトまわりの画像座標基底（すべて ECI 単位ベクトル）。

    Mitsuba look_at の実測（本ファイル冒頭コメント）に一致させてある:
      画像の列+  ↔ e_x = normalize(f × up_param)
      画像の行+  ↔ −u_cam（u_cam = e_x × f、画像は y 下向き）
    """
    forward: np.ndarray   # ボアサイト（観測者→物体）
    e_x: np.ndarray       # 画像 x+ 方向
    u_cam: np.ndarray     # 画像 y− 方向（カメラの up）
    up_param: np.ndarray  # look_at に渡した up


def camera_basis(boresight: np.ndarray) -> CameraBasis:
    """ボアサイト方向から画像座標基底を作る（up は +Z、縮退時 +Y）。"""
    f = boresight / np.linalg.norm(boresight)
    up = np.array([0.0, 0.0, 1.0])
    if abs(float(np.dot(f, up))) > 0.95:
        up = np.array([0.0, 1.0, 0.0])
    e_x = np.cross(f, up)
    e_x = e_x / np.linalg.norm(e_x)
    u_cam = np.cross(e_x, f)
    return CameraBasis(f, e_x, u_cam, up)


def project_to_grid(direction: np.ndarray, basis: CameraBasis,
                    n_pristine: int, pristine_rad: float) -> Optional[Tuple[float, float]]:
    """ECI 方向単位ベクトル → スーパーサンプルセンサ格子の (row, col) 浮動小数。

    ボアサイト後方（dot ≤ 0）は None。タンジェント平面座標
    θx = (d·e_x)/(d·f)、θy = (d·u_cam)/(d·f) を使う（perspective カメラの
    ピクセルは tan 等間隔だが、arcmin 級の視野では角度等間隔との差は
    サブミリ秒角で無視できる）。
    """
    denom = float(direction @ basis.forward)
    if denom <= 1e-9:
        return None
    tx = float(direction @ basis.e_x) / denom
    ty = float(direction @ basis.u_cam) / denom
    col = n_pristine / 2.0 + tx / pristine_rad
    row = n_pristine / 2.0 - ty / pristine_rad
    return row, col


# ---------------------------------------------------------------------------
# レンダリング（代理距離 + flux 保存の再標本化）
# ---------------------------------------------------------------------------
def earth_backdrop_at(args: argparse.Namespace, g: 'FrameGeometry') -> dict:
    """物体（原点）から見た地球球体の Mitsuba 辞書（ECI 系 [km]、GMST 姿勢）。

    relative の create_earth_backdrop を流用: 地心方向 = −r̂_obj、高度 =
    |r_obj| − R、ECEF→ECI = Rz(GMST)。--earth-texture 指定時はテクスチャ地球
    （可視域クロップ）、未指定なら一様ランバート球（earth_uniform_albedo）。
    PV 計測の地球照の光源、および --earthshine 時の観測像の照り返しに使う。
    """
    from relative_motion import create_earth_backdrop
    from earth_albedo_map import resolve_albedo_map
    dist = float(np.linalg.norm(g.r_obj))
    direction = (-g.r_obj / dist).tolist()
    texture = getattr(args, 'earth_texture', None)
    albedo = getattr(args, 'earth_uniform_albedo', None)
    if not texture and albedo is None:
        albedo = 0.3
    return create_earth_backdrop(
        [0.0, 0.0, 0.0], direction, dist - EARTH_RADIUS_KM,
        str(texture or 'earth_texture.jpg'),
        orientation=rot_z(g.theta),
        uniform_albedo=None if texture else float(albedo),
        albedo_map=resolve_albedo_map(args, g.jd),
    )


def render_target_irradiance(args: argparse.Namespace,
                             basis: CameraBasis,
                             range_km: float,
                             sun_travel_dir: np.ndarray,
                             sun_rgb: np.ndarray,
                             body_to_world: mi.ScalarTransform4f,
                             bound_radius_km: float,
                             pristine_rad: float,
                             samples: int,
                             extra_objects: Optional[dict] = None
                             ) -> Tuple[np.ndarray, int, float]:
    """ターゲットをレンダし、ピクセルごとの開口面照度 E_ij [W/m²] を返す。

    extra_objects は追加シェイプ（--earthshine の地球球体など）。カメラの
    far_clip は代理距離基準なので地球は画に写らないが、物体→地球→太陽の
    パスは far_clip と無関係に辿られ、照り返しだけが測光に乗る。

    Returns:
        (E_img (N,N,3) [W/m²], N, theta_span_rad):
        E_img は各レンダピクセルが開口面に運ぶ放射照度、theta_span_rad は
        レンダ窓の真の角スケール（観測者から見た全幅）
    """
    # 代理カメラ距離（float32 のレイ交差桁落ち対策。モジュール冒頭コメント参照）
    d_r = min(range_km, max(bound_radius_km * SURROGATE_RANGE_FACTOR, 1e-3))
    half_extent = bound_radius_km * FOV_MARGIN
    fov_deg = 2.0 * math.degrees(math.atan(half_extent / d_r))

    # 真の角スケール（観測者レンジ換算）とレンダ解像度。
    # 内部センサ格子（pixel_scale/supersample）より細かく刻む。
    theta_span = 2.0 * math.atan(half_extent / range_km)
    n_render = int(np.clip(math.ceil(theta_span / pristine_rad) * 2, 48, 1024))

    cam_pos = (-basis.forward * d_r).tolist()

    scene_dict = {
        'type': 'scene',
        'integrator': {'type': 'path', 'max_depth': int(args.max_depth)},
        'camera': {
            'type': 'perspective',
            'fov': fov_deg,
            'near_clip': d_r * 0.01,
            'far_clip': d_r * 100.0,
            'to_world': mi.ScalarTransform4f.look_at(
                origin=cam_pos, target=[0.0, 0.0, 0.0],
                up=basis.up_param.tolist()),
            'film': {
                'type': 'hdrfilm',
                'width': n_render,
                'height': n_render,
                # box フィルタ: ピクセル間で flux を再配分しない（測光保存）
                'rfilter': {'type': 'box'},
            },
            'sampler': {'type': 'independent', 'sample_count': int(samples)},
        },
        'sun': {
            'type': 'directional',
            'direction': sun_travel_dir.tolist(),
            'irradiance': {'type': 'rgb', 'value': sun_rgb.tolist()},
        },
        # envmap なし: 深宇宙背景は 0（測光のゼロ点を汚さない）
    }
    scene_dict.update(build_target_objects(args, body_to_world))
    if extra_objects:
        scene_dict.update(extra_objects)

    from asset_cache import preload_bitmaps, share_bsdf_textures
    scene = mi.load_dict(preload_bitmaps(share_bsdf_textures(scene_dict)))
    image = np.array(mi.render(scene), dtype=np.float64)[:, :, :3]

    # 放射輝度 L → 開口面照度: E_ij = L_ij · ΔΩ_ij（ΔΩ は真の角スケールで計算）
    d_omega = (theta_span / n_render) ** 2
    return image * d_omega, n_render, theta_span


def accumulate_on_sensor_grid(e_img: np.ndarray, theta_span: float,
                              n_pristine: int, pristine_rad: float) -> np.ndarray:
    """レンダピクセルの照度をスーパーサンプルセンサ格子へ積み上げる（flux 保存）。

    レンダ窓とセンサ格子は同一中心・同一向き（同じカメラ up）なので、
    角座標の 1 次元マッピングで足し込むだけでよい。センサ外に出た分は捨てる
    （視野からあふれた flux は実際に検出器に届かない）。
    """
    n_render = e_img.shape[0]
    delta = theta_span / n_render
    coords = (np.arange(n_render) + 0.5) * delta - theta_span / 2.0
    idx = np.floor(coords / pristine_rad + n_pristine / 2.0).astype(int)
    valid = (idx >= 0) & (idx < n_pristine)

    acc = np.zeros((n_pristine, n_pristine, 3), dtype=np.float64)
    if not np.any(valid):
        return acc
    iy = idx[valid]
    ix = idx[valid]
    sub = e_img[np.ix_(valid, valid)]
    np.add.at(acc, (iy[:, None], ix[None, :]), sub)
    return acc


def deposit_flux_segment(acc: np.ndarray, p0: Tuple[float, float],
                         p1: Tuple[float, float], flux_rgb: np.ndarray) -> bool:
    """点源の flux を (row,col) p0→p1 の線分に沿って積む（恒星トレイル用）。

    露光中に光源が画像上を動いた分だけ flux が引き伸ばされる。線分を視野
    矩形でクリップし、視野内に残った割合だけを K 分割して点置きする
    （PSF 畳み込み前の格子なので点置きで十分。σ_PSF ≫ 1 subpixel）。
    """
    n = acc.shape[0]
    r0, c0 = p0
    r1, c1 = p1
    length = math.hypot(r1 - r0, c1 - c0)
    if length < 1e-12:
        ir, ic = int(math.floor(r0)), int(math.floor(c0))
        if 0 <= ir < n and 0 <= ic < n:
            acc[ir, ic] += flux_rgb
            return True
        return False

    # Liang–Barsky で [0, n) 矩形へクリップ
    t_min, t_max = 0.0, 1.0
    dr, dc = r1 - r0, c1 - c0
    for p, q in ((-dr, r0), (dr, n - 1e-9 - r0), (-dc, c0), (dc, n - 1e-9 - c0)):
        if abs(p) < 1e-12:
            if q < 0:
                return False  # 線分全体が視野外
            continue
        t = q / p
        if p < 0:
            t_min = max(t_min, t)
        else:
            t_max = min(t_max, t)
        if t_min >= t_max:
            return False
    fraction = t_max - t_min
    clipped_len = length * fraction
    k = int(np.clip(math.ceil(clipped_len) + 1, 2, TRAIL_MAX_STEPS))
    ts = t_min + (np.arange(k) + 0.5) * (fraction / k)
    rows = np.floor(r0 + ts * dr).astype(int)
    cols = np.floor(c0 + ts * dc).astype(int)
    ok = (rows >= 0) & (rows < n) & (cols >= 0) & (cols < n)
    if not np.any(ok):
        return False
    np.add.at(acc, (rows[ok], cols[ok]), flux_rgb * (fraction / k))
    return True


def shift_add(dst: np.ndarray, src: np.ndarray, dy: int, dx: int,
              weight: float) -> None:
    """src を (dy, dx) だけずらして dst に weight 倍で加算する（境界クリップ）。"""
    n = dst.shape[0]
    y0d, y1d = max(0, dy), min(n, n + dy)
    x0d, x1d = max(0, dx), min(n, n + dx)
    if y0d >= y1d or x0d >= x1d:
        return
    dst[y0d:y1d, x0d:x1d] += weight * src[y0d - dy:y1d - dy, x0d - dx:x1d - dx]


def apply_seeing_psf(acc: np.ndarray, seeing_arcsec: float,
                     pristine_scale_arcsec: float) -> np.ndarray:
    """大気シーイングをガウス PSF（FWHM = seeing_arcsec）として畳み込む。

    gaussian_filter は正規化カーネルなので総 flux は保存される
    （境界は mode='constant' で外へ漏れた分だけ減る = 視野外へ逃げた光）。
    """
    if seeing_arcsec <= 0.0:
        return acc
    sigma_px = seeing_arcsec * FWHM_TO_SIGMA / pristine_scale_arcsec
    return gaussian_filter(acc, sigma=(sigma_px, sigma_px, 0.0), mode='constant')


# ---------------------------------------------------------------------------
# 大気揺らぎ（Kolmogorov 位相スクリーン → 瞬時スペックル PSF）
# ---------------------------------------------------------------------------
def kolmogorov_phase_screen(n: int, dx: float, r0: float, l0_outer: float,
                            rng: np.random.Generator) -> np.ndarray:
    """von Kármán 乱流の位相スクリーン [rad] を FFT 法 + サブハーモニクスで生成。

    PSD: Φ(f) = 0.023 r0^{-5/3} (f² + 1/L0²)^{-11/6} [rad²·m²]
    FFT 法はグリッド幅 L = n·dx より低い空間周波数（= tip-tilt の主成分）を
    落とすため、Lane/Johansson-Gavel 式の 3 レベル・サブハーモニクスで
    低周波を補う（像揺れの再現に必須）。
    構造関数 D(r) = 6.88(r/r0)^{5/3} との一致は
    internal/groundobs_validation/turbulence_validation.py で検証。
    """
    df = 1.0 / (n * dx)
    fx = np.fft.fftfreq(n, d=dx)
    fxx, fyy = np.meshgrid(fx, fx, indexing='ij')
    f0_sq = 1.0 / (l0_outer * l0_outer)
    psd = 0.023 * r0 ** (-5.0 / 3.0) * (fxx ** 2 + fyy ** 2 + f0_sq) ** (-11.0 / 6.0)
    psd[0, 0] = 0.0
    cn = ((rng.standard_normal((n, n)) + 1j * rng.standard_normal((n, n)))
          * np.sqrt(psd) * df)
    # ifft2 は 1/n² を含むので n² を掛けて Σ c(f)·e^{2πif·x} に戻す。
    # 一様ランダム位相の和の実部 → Var = Σ PSD·df²（= PSD の離散積分）
    screen = np.real(np.fft.ifft2(cn)) * n * n

    # サブハーモニクス: グリッド最低周波数 df を 3 分割ずつ 3 レベル掘り下げる
    coords = (np.arange(n) - n / 2.0) * dx
    xx, yy = np.meshgrid(coords, coords, indexing='ij')
    for p in range(1, 4):
        dfp = df / 3.0 ** p
        for m in (-1, 0, 1):
            for l in (-1, 0, 1):
                if m == 0 and l == 0:
                    continue
                f_x, f_y = m * dfp, l * dfp
                psd_p = (0.023 * r0 ** (-5.0 / 3.0)
                         * (f_x ** 2 + f_y ** 2 + f0_sq) ** (-11.0 / 6.0))
                a = ((rng.standard_normal() + 1j * rng.standard_normal())
                     * math.sqrt(psd_p) * dfp)
                screen += np.real(a * np.exp(2j * np.pi * (f_x * xx + f_y * yy)))
    return screen


def r0_from_seeing(seeing_arcsec: float, wavelength_m: float = LAMBDA_EFF_M) -> float:
    """シーイング FWHM [arcsec] → Fried パラメータ r0 [m]（FWHM ≈ 0.98 λ/r0）。"""
    return 0.98 * wavelength_m / (seeing_arcsec * ARCSEC_TO_RAD)


# turbulence PSF の瞳サンプリング密度 [px/r0]。turbulence_psf_kernel 参照
TURB_PUPIL_SAMPLES_PER_R0 = 4.0


def _crop_kernel_energy(kernel: np.ndarray, keep: float = 0.9999) -> np.ndarray:
    """PSF カーネルを、エネルギー keep を含む中心対称の最小箱に切り詰める。"""
    n = kernel.shape[0]
    c = n // 2
    total = float(kernel.sum())
    if total <= 0.0:
        return kernel
    # 中心からの Chebyshev 距離ごとの累積エネルギーで半幅を決める
    idx = np.arange(n)
    cheb = np.maximum(np.abs(idx[:, None] - c), np.abs(idx[None, :] - c))
    order = np.argsort(cheb, axis=None)
    cum = np.cumsum(kernel.flat[order]) / total
    k = int(np.searchsorted(cum, keep)) if cum[-1] >= keep else len(cum) - 1
    half = int(cheb.flat[order[min(k, len(order) - 1)]]) + 1
    lo, hi = max(0, c - half), min(n, c + half + 1)
    return kernel[lo:hi, lo:hi]


def turbulence_psf_kernel(args: argparse.Namespace, pristine_scale_arcsec: float,
                          frame: int) -> np.ndarray:
    """1 フレームぶんの露光平均された大気揺らぎ PSF カーネル（総和 1）。

    瞬時 PSF = |FFT{P·exp(iφ)}|²（P=円形開口、φ=位相スクリーン）を
    サブ露光数 N = clip(exposure/τ0, 1, max_screens) 枚の独立スクリーンで
    平均する。N が小さい（短露光）ほどスペックル・像揺れが残り、
    大きいほど長露光ガウス（シーイング円盤）へ収束する。
    フレームごとに独立なスクリーン → フレーム間で像が揺れ動く。
    カーネルは総和 1 に正規化されるので絶対測光は不変。
    """
    d_ap = float(args.aperture_m)
    r0 = r0_from_seeing(float(args.seeing_arcsec))
    tau0 = max(float(args.turbulence_tau0_ms), 1e-3) * 1e-3
    n_screens = int(np.clip(round(float(args.exposure_s) / tau0), 1,
                            int(args.turbulence_max_screens)))

    # 瞳サンプリング: r0 あたり ≥TURB_PUPIL_SAMPLES_PER_R0 px（最低 64 px/口径）、
    # FFT パディング ≥2×。PSF 配列の全角幅は λ/dx で決まるため、係数を上げると
    # カーネルの裾のサポートが広がる（高ダイナミックレンジ画像で裾の打ち切りが
    # 見える場合に引き上げる。既定 4.0 は従来とビット同一）
    n_ap = int(np.clip(math.ceil(TURB_PUPIL_SAMPLES_PER_R0 * d_ap / r0), 64, 512))
    n_fft = 1 << (2 * n_ap - 1).bit_length()
    dx = d_ap / n_ap
    coords = (np.arange(n_fft) - n_fft / 2.0) * dx
    xx, yy = np.meshgrid(coords, coords, indexing='ij')
    pupil = (xx ** 2 + yy ** 2) <= (d_ap / 2.0) ** 2

    rng = np.random.default_rng(int(args.turbulence_seed) * 100003 + frame)
    psf = np.zeros((n_fft, n_fft), dtype=np.float64)
    for _ in range(n_screens):
        phi = kolmogorov_phase_screen(n_fft, dx, r0,
                                      float(args.turbulence_outer_scale_m), rng)
        field = np.where(pupil, np.exp(1j * phi), 0.0)
        psf += np.abs(np.fft.fftshift(np.fft.fft2(field))) ** 2
    # 自然サンプリング λ/(n_fft·dx) → 検出器の pristine スケールへ再標本化
    theta_nat_arcsec = LAMBDA_EFF_M / (n_fft * dx) / ARCSEC_TO_RAD
    factor = theta_nat_arcsec / pristine_scale_arcsec
    kernel = ndi_zoom(psf, factor, order=1, prefilter=False)
    kernel = np.clip(kernel, 0.0, None)
    kernel = _crop_kernel_energy(kernel)
    s = float(kernel.sum())
    return kernel / s if s > 0.0 else kernel


def apply_turbulence_psf(acc: np.ndarray, args: argparse.Namespace,
                         pristine_scale_arcsec: float, frame: int) -> np.ndarray:
    """大気揺らぎの瞬時 PSF を畳み込む（apply_seeing_psf の代替経路）。

    カーネル総和 1・mode='same' なので総 flux は保存される
    （境界からはみ出た分だけ減るのはガウス経路と同じ扱い）。
    """
    if float(args.seeing_arcsec) <= 0.0:
        return acc
    kernel = turbulence_psf_kernel(args, pristine_scale_arcsec, frame)
    return fftconvolve(acc, kernel[:, :, None], mode='same', axes=(0, 1))


# ---------------------------------------------------------------------------
# センサモデル（CCD 方程式。SatCap satcap/sim/camera.py のノイズ式を物理単位で）
# ---------------------------------------------------------------------------
def photons_per_wm2(s0_wm2: float) -> float:
    """ボロメトリック換算照度 E [W/m²]（E = S0·10^(−0.4(m−m_sun))）→ V バンド光子流束
    [photons/s/m²] の係数。E·係数 = F_ph(V=0)·10^(−0.4 m_V)。"""
    return V_BAND_PHOTON_FLUX_M0 * 10.0 ** (-0.4 * SUN_APPARENT_MAG) / float(s0_wm2)


def electron_scale(args: argparse.Namespace, exposure_s: Optional[float] = None) -> float:
    """ピクセル照度 [W/m²] → 光電子数 [e⁻] の係数（口径・τ・QE・露光・V バンド光子換算）。"""
    area = math.pi * (float(args.aperture_m) / 2.0) ** 2
    t_exp = float(args.exposure_s if exposure_s is None else exposure_s)
    return (area * float(args.throughput) * t_exp
            * float(args.quantum_efficiency)
            * photons_per_wm2(float(args.sun_irradiance_wm2)))


def adc_saturation_adu(args: argparse.Namespace) -> float:
    """ADC側の飽和値 [ADU]．ビット深度で表せる上限を超えない．"""
    return adc_limits(getattr(args, 'adc_bits', 16), getattr(args, 'saturation_adu', None),
                      getattr(args, 'quant_step_adu', 1))[1]


def sensor_electrons(e_px_lum: np.ndarray, args: argparse.Namespace,
                     rng: np.random.Generator) -> np.ndarray:
    """ピクセル照度 [W/m²] → ADU 画像（ショット + 読み出しノイズ、飽和クリップ、ADC 量子化）。

    光電子数: N_e = F_ph(V=0)·10^(−0.4 m_V)·A·τ·t_exp·QE、
              m_V = m_sun − 2.5 log10(E/S0) ⇔ N_e = E·(F_ph(V=0)·10^(0.4|m_sun|)/S0)·A·τ·t·QE
              （E を hc/λ で割る全波長換算は V バンドより ≈8.6 倍過大なので使わない）
    ショットノイズ: Poisson(N_e)（λ が大きい画素はガウス近似）
    画素のフルウェルでクリップした後に読み出しノイズを加え，gainでADUに換算する．
    ADC: 整数に丸め（量子化）、`saturation_adu`（既定 2^adc_bits − 1）でクリップ。
         ゲインはここで初めて像に効く（読み出しノイズの ADU 幅と飽和 ADU）。
    """
    electrons = np.clip(e_px_lum, 0.0, None) * electron_scale(args)

    # ショットノイズ（λ > 1e6 はガウス近似。np.random.poisson の λ 上限対策）
    small = electrons < 1e6
    noisy = np.empty_like(electrons)
    noisy[small] = rng.poisson(electrons[small]).astype(np.float64)
    big = ~small
    if np.any(big):
        noisy[big] = electrons[big] + rng.normal(0.0, np.sqrt(electrons[big]))

    noisy = np.clip(noisy, 0.0, float(args.full_well_e))
    noisy = noisy + rng.normal(0.0, float(args.read_noise_e), size=noisy.shape)
    adu = np.clip(noisy, 0.0, None) / float(args.gain_e_per_adu)
    if getattr(args, 'adc_quantize', True):
        step = getattr(args, 'quant_step_adu', 1)
        adu = np.floor(adu / step + 0.5) * step
    return np.minimum(adu, adc_saturation_adu(args))


def sky_irradiance_per_px(args: argparse.Namespace) -> float:
    """夜空背景輝度 [mag/arcsec²] → センサ 1 ピクセルあたりの照度 [W/m²]。

    等級→照度は物体と同じ V バンド近似スケール:
        E(m) = S0 · 10^(−0.4·(m − m_sun))
    を 1 arcsec² あたりに適用し、ピクセル立体角 (pixel_scale)² を掛ける。
    """
    s0 = float(args.sun_irradiance_wm2)
    m_sky = float(args.sky_mag_arcsec2)
    e_per_arcsec2 = s0 * 10.0 ** (-0.4 * (m_sky - SUN_APPARENT_MAG))
    return e_per_arcsec2 * float(args.pixel_scale_arcsec) ** 2


# ---------------------------------------------------------------------------
# 表示用ストレッチ・保存
# ---------------------------------------------------------------------------
def stretch_image(img: np.ndarray, mode: str, percentile: float,
                  noise_floor: float = 0.0) -> np.ndarray:
    """リニア画像 → 表示用 [0,1]。faint 側を持ち上げる天体画像風ストレッチ。

    noise_floor > 0 のとき正規化スケールの下限にする。ノイズ支配の画像で
    パーセンタイル値がノイズ裾に落ち、ノイズ画素が白に張り付いて実源が
    埋もれるのを防ぐ（σ の数倍を渡す。zscale の簡易版）。
    """
    positive = img[img > 0]
    if positive.size == 0:
        return np.zeros_like(img)
    vmax = max(float(np.percentile(positive, percentile)), float(noise_floor))
    if vmax <= 0.0:
        return np.zeros_like(img)
    x = np.clip(img / vmax, 0.0, None)
    if mode == 'linear':
        y = x
    elif mode == 'log':
        y = np.log1p(99.0 * x) / math.log(100.0)
    else:  # asinh
        y = np.arcsinh(10.0 * x) / math.asinh(10.0)
    return np.clip(y, 0.0, 1.0)


def save_png(path: Path, img01: np.ndarray) -> None:
    """[0,1] 画像を 8bit PNG で保存（ストレッチ済みなので追加ガンマなし）。"""
    if img01.ndim == 2:
        img01 = np.repeat(img01[:, :, None], 3, axis=2)
    bmp = mi.Bitmap(np.ascontiguousarray(img01.astype(np.float32)))
    bmp.convert(mi.Bitmap.PixelFormat.RGB, mi.Struct.Type.UInt8,
                srgb_gamma=False).write(str(path))


# ---------------------------------------------------------------------------
# 軌道（ケプラー / CSV / TLE）
# ---------------------------------------------------------------------------
class _KeplerOrbit:
    def __init__(self, elements: OrbitalElements):
        self.elements = elements

    def state_at(self, t: float) -> Tuple[np.ndarray, np.ndarray]:
        return compute_orbital_position(self.elements, t)


class _TleOrbit:
    """TLE + SGP4 伝播。位置は TEME だが平均分点 of-date の ECI と近似して扱う
    （両分点差 ~20 分角。モジュール冒頭コメント参照）。"""

    def __init__(self, line1: str, line2: str, jd0: float, name: str = ''):
        from sgp4.api import Satrec
        self.sat = Satrec.twoline2rv(line1, line2)
        self.jd0 = jd0
        self.name = name

    @property
    def tle_epoch_jd(self) -> float:
        return float(self.sat.jdsatepoch) + float(self.sat.jdsatepochF)

    def state_at(self, t: float) -> Tuple[np.ndarray, np.ndarray]:
        jd = self.jd0 + t / 86400.0
        jd_base = math.floor(jd - 0.5) + 0.5
        err, r, v = self.sat.sgp4(jd_base, jd - jd_base)
        if err != 0:
            from sgp4.api import SGP4_ERRORS
            raise RuntimeError(f'SGP4 伝播エラー ({err}): {SGP4_ERRORS.get(err, "?")}')
        return np.asarray(r, dtype=float), np.asarray(v, dtype=float)


def read_tle_file(path: str, name_filter: Optional[str] = None
                  ) -> Tuple[str, str, str]:
    """TLE ファイルから (name, line1, line2) を読む。

    3 行形式（名前行あり）と 2 行形式の両方に対応。name_filter 指定時は
    名前行に部分一致する最初のエントリを返す。
    """
    with open(path, encoding='utf-8-sig') as handle:
        lines = [ln.rstrip() for ln in handle if ln.strip() and not ln.lstrip().startswith('#')]
    entries: List[Tuple[str, str, str]] = []
    i = 0
    while i < len(lines):
        if lines[i].startswith('1 ') and i + 1 < len(lines) and lines[i + 1].startswith('2 '):
            name = lines[i - 1].strip() if i > 0 and not lines[i - 1].startswith(('1 ', '2 ')) else ''
            entries.append((name, lines[i], lines[i + 1]))
            i += 2
        else:
            i += 1
    if not entries:
        raise ValueError(f'TLE が見つかりません: {path}')
    if name_filter:
        for name, l1, l2 in entries:
            if name_filter.lower() in name.lower():
                return name, l1, l2
        raise ValueError(f'TLE 名 "{name_filter}" が {path} に見つかりません')
    return entries[0]


def build_orbit(args: argparse.Namespace, jd0: float):
    """(state_at(t) を持つオブジェクト, CsvEphemeris or None) を返す。

    優先度: --tle > --orbit-csv > ケプラー要素。
    """
    if getattr(args, 'tle', None):
        name, l1, l2 = read_tle_file(str(args.tle), getattr(args, 'tle_name', None))
        return _TleOrbit(l1, l2, jd0, name=name), None
    if args.orbit_csv:
        eph = CsvEphemeris(str(args.orbit_csv))
        return eph, eph
    a = float(args.semi_major_axis_km) if args.semi_major_axis_km is not None \
        else EARTH_RADIUS_KM + float(args.altitude_km)
    elements = OrbitalElements(
        semi_major_axis=a,
        eccentricity=float(args.eccentricity),
        inclination=math.radians(float(args.inclination_deg)),
        raan=math.radians(float(args.raan_deg)),
        arg_periapsis=math.radians(float(args.arg_periapsis_deg)),
        mean_anomaly_0=math.radians(float(args.mean_anomaly_deg)),
    )
    return _KeplerOrbit(elements), None


def align_overhead(elements: OrbitalElements, site_dir_eci: np.ndarray,
                   t_start: float, *, site_eci_km: Optional[np.ndarray] = None) -> OrbitalElements:
    """開始時に仰角を最大化するΩとM₀を求める．site_dir_eciは測地天頂方向．

    緯度が軌道の到達範囲外でも同じ経度の軌道上で最も高い点を選ぶ．
    site_eci_kmを省略した従来の呼び出しでは地心方向の一致を最大化する．
    """
    from scipy.optimize import minimize_scalar
    from yoshimulib.orbit.kepler import mean_anomaly

    a, e, inc = elements.semi_major_axis, elements.eccentricity, elements.inclination
    argp = elements.arg_periapsis
    up = np.asarray(site_dir_eci, dtype=float)
    up = up / np.linalg.norm(up)
    site = np.zeros(3) if site_eci_km is None else np.asarray(site_eci_km, dtype=float)
    lon = math.atan2(up[1], up[0])
    radial = np.array([math.cos(lon), math.sin(lon), 0.])
    # Ωを調整して衛星と観測地の経度を合わせる．残る自由度は緯度引数uのみ．
    def zenith_distance(u):
        radius = a * (1 - e**2) / (1 + e * np.cos(u - argp))
        sin_lat = math.sin(inc) * np.sin(u)
        dr = radius * np.sqrt(np.maximum(0., 1 - sin_lat**2)) - site @ radial
        dz = radius * sin_lat - site[2]
        horizontal = dz * (up @ radial) - dr * up[2]
        vertical = dr * (up @ radial) + dz * up[2]
        return np.arctan2(np.abs(horizontal), vertical)

    step = math.pi / 360
    candidates = np.arange(720) * step
    seed = candidates[np.argmin(zenith_distance(candidates))]
    # 原点付近で微調整し，グリッド間隔によるLEOの数度の仰角誤差を取り除く．
    delta = minimize_scalar(lambda d: zenith_distance(seed + d), bounds=(-step, step),
                            method='bounded', options={'xatol': 1e-12}).x
    u = seed + delta
    raan = lon - math.atan2(math.cos(inc) * math.sin(u), math.cos(u))
    m0 = float(mean_anomaly(e, u - argp)) - math.sqrt(EARTH_MU / a**3) * t_start
    return replace(elements, raan=raan % math.tau, mean_anomaly_0=m0 % math.tau)


# ---------------------------------------------------------------------------
# 観測コンテキスト（フレーム間で不変な前計算。バッチ / ライブプレビュー共用）
# ---------------------------------------------------------------------------
@dataclass
class ObservationContext:
    jd0: float
    r_site_ecef: np.ndarray
    enu: np.ndarray
    dt: float
    t_start: float
    orbit: Any
    eph: Optional[CsvEphemeris]
    sun_rgb_base: np.ndarray
    bound_radius_km: float
    sensor_px: int
    supersample: int
    pixel_scale: float
    k_ext: float
    e_sky_px: float
    tracking_mode: str
    refraction: bool
    exposure_s: float
    camera: CameraSettings
    epoch_utc: str
    tumble_traj: Optional[List[Tuple[np.ndarray, np.ndarray]]] = None
    star_catalog: Optional[Dict[str, np.ndarray]] = None
    star_mag_limit: float = 9.0
    min_el: float = 0.0
    s0: float = 1361.0
    site_lat: float = 0.0
    site_lon: float = 0.0


class FrameGeometry(NamedTuple):
    """時刻 t の観測幾何一式。"""
    jd: float
    theta: float             # GMST [rad]
    r_site_eci: np.ndarray
    r_obj: np.ndarray
    v_obj: np.ndarray
    sun_pos: np.ndarray
    los: np.ndarray          # 観測者→物体 [km]
    range_km: float
    az: float
    el: float                # 幾何仰角 [deg]
    el_app: float            # 屈折込み視仰角 [deg]
    x_air: float
    sun_el: float
    nu: float
    phase_deg: float


class FrameResult(NamedTuple):
    png01: np.ndarray        # 表示用 [0,1] 画像（H,W,3）
    linear: np.ndarray       # リニアなセンサ面照度 or ADU
    row: Dict[str, Any]      # observation.csv の 1 行
    time_s: float
    visible: bool
    # 物体のみ（恒星・空なし）のセンサ面照度 [W/m²/px]（輝度、減光・PSF 適用後）。
    # ゲイン掃引（--gain-sweep / --exposure-sweep）のときだけ入る
    signal_px: Optional[np.ndarray] = None
    mag_obs: Optional[float] = None


DEFAULT_EPOCH_UTC = '2026-01-01T00:00:00'


def build_context(args: argparse.Namespace) -> ObservationContext:
    """本番とライブで共通の観測条件を解決する．"""
    camera = configure_camera(args)
    epoch = str(args.epoch_utc or DEFAULT_EPOCH_UTC)
    jd0 = parse_epoch_jd(epoch)
    for key in ('samples', 'sensor_px', 'supersample', 'max_depth'):
        value = float(getattr(args, key))
        if not value.is_integer() or value < 1:
            raise ValueError(f'{key} must be a positive integer')
    for key in ('pixel_scale_arcsec', 'sun_irradiance_wm2', 'aperture_m',
                'model_scale' if args.model_path else 'sphere_radius_m'):
        value = float(getattr(args, key))
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f'{key} must be finite and positive')
    for key in ('throughput', 'quantum_efficiency', 'sphere_albedo'):
        if not 0 <= float(getattr(args, key)) <= 1:
            raise ValueError(f'{key} must be in [0, 1]')
    if not -90 <= float(args.site_lat) <= 90:
        raise ValueError('site_lat must be in [-90, 90]')
    if not -90 <= float(args.min_elevation_deg) <= 90:
        raise ValueError('min_elevation_deg must be in [-90, 90]')
    if args.turbulence and (args.seeing_arcsec <= 0 or args.turbulence_tau0_ms <= 0
                            or args.turbulence_max_screens < 1 or args.turbulence_outer_scale_m <= 0):
        raise ValueError('Turbulence requires positive seeing, coherence time, screen count and outer scale')
    if not 0 < args.stretch_percentile <= 100:
        raise ValueError('stretch_percentile must be in (0, 100]')
    if args.seeing_arcsec < 0 or args.noise_seed < 0:
        raise ValueError('seeing_arcsec and noise_seed must be nonnegative')
    if args.pv_sun_irradiance_wm2 is not None and not args.pv_sun_irradiance_wm2 > 0:
        raise ValueError('pv_sun_irradiance_wm2 must be positive')
    if args.tracking_mode not in ('target', 'sidereal'):
        raise ValueError('tracking_mode must be target or sidereal')
    site_lat = float(args.site_lat)
    site_lon = float(args.site_lon)
    r_site_ecef = site_ecef_km(site_lat, site_lon, float(args.site_alt_m))
    enu = enu_matrix(site_lat, site_lon)

    dt = frame_interval_s(args.frames, args.fps, args.duration_sec)
    t_start = float(args.start_time or 0.0)

    orbit, eph = build_orbit(args, jd0)

    # TLE 指定時、エポック未指定（argparse 既定のまま）なら TLE エポックを使う
    if isinstance(orbit, _TleOrbit) and not args.epoch_utc:
        from sgp4.conveniences import sat_epoch_datetime
        epoch = sat_epoch_datetime(orbit.sat).isoformat()
        jd0 = orbit.tle_epoch_jd
        orbit.jd0 = jd0
        print(f"  TLE エポックを t=0 に採用: JD {jd0:.5f}")

    if args.start_overhead:
        if isinstance(orbit, _KeplerOrbit):
            theta0 = float(np.atleast_1d(gmst(jd0 + t_start / 86400.0))[0])
            orbit.elements = align_overhead(orbit.elements, rot_z(theta0) @ enu[2], t_start,
                                            site_eci_km=rot_z(theta0) @ r_site_ecef)
            print(f"  --start-overhead: Ω = {math.degrees(orbit.elements.raan):.2f}°, "
                  f"M₀ = {math.degrees(orbit.elements.mean_anomaly_0):.2f}° に調整")
        else:
            print('⚠ --start-overhead はケプラー軌道のみ対応（CSV/TLE では無視）',
                  file=sys.stderr)

    # 太陽 RGB: 黒体色を「Rec.709 輝度 = S0」となるよう正規化する。
    # 測光式 m = m_sun − 2.5·log10(E_lum / S0) がスペクトル形状に依存しない
    # ための規約（放射照度の輝度重み付き値が基準 S0 に一致する）。
    s0 = float(args.sun_irradiance_wm2)
    from optical_lighting import blackbody_to_rgb
    rgb = np.asarray(blackbody_to_rgb(float(args.sun_temperature)), dtype=float)
    sun_rgb_base = rgb * (s0 / max(float(_luminance(rgb)), 1e-12))

    if args.model_path:
        if Path(args.model_path).suffix.lower() != '.obj':
            raise ValueError('groundobs requires an OBJ model')
        bound_radius_km = obj_bounding_radius(str(args.model_path),
                                              float(args.model_scale))
    else:
        bound_radius_km = float(args.sphere_radius_m) / 1000.0

    if not math.isfinite(bound_radius_km) or bound_radius_km <= 0:
        raise ValueError('target radius must be positive (check OBJ vertices and model_scale)')
    # 各露光の開始時の姿勢と角速度を保持し，恒星時追尾では露光中心まで伝播する．
    tumble_traj = None
    if str(args.attitude_mode) == 'tumble' and not (eph and eph.has_attitude):
        matrices = inertia_matrices(float(args.Ix), float(args.Iy), float(args.Iz))
        q = np.array([0., 0., 0., 1.])
        w = np.array([args.wx, args.wy, args.wz], dtype=float)
        tumble_traj = [(q, w)]
        for _ in range(1, int(args.frames)):
            q, w = propagate_attitude(q, w, *matrices, dt)
            tumble_traj.append((q, w))

    star_catalog = None
    if getattr(args, 'show_stars', False):
        star_catalog = load_star_catalog(str(args.star_catalog))

    return ObservationContext(
        jd0=jd0, epoch_utc=epoch, camera=camera, r_site_ecef=r_site_ecef, enu=enu, dt=dt, t_start=t_start,
        orbit=orbit, eph=eph, sun_rgb_base=sun_rgb_base,
        bound_radius_km=bound_radius_km,
        sensor_px=int(args.sensor_px), supersample=max(1, int(args.supersample)),
        pixel_scale=float(args.pixel_scale_arcsec),
        k_ext=float(args.extinction_k),
        e_sky_px=sky_irradiance_per_px(args) if args.sensor_noise else 0.0,
        tracking_mode=str(getattr(args, 'tracking_mode', 'target')),
        refraction=bool(getattr(args, 'refraction', True)),
        exposure_s=float(args.exposure_s),
        tumble_traj=tumble_traj,
        star_catalog=star_catalog,
        star_mag_limit=float(getattr(args, 'star_mag_limit', 9.0)),
        min_el=float(args.min_elevation_deg), s0=s0,
        site_lat=site_lat, site_lon=site_lon,
    )


def los_at(ctx: ObservationContext, t: float) -> Tuple[np.ndarray, np.ndarray]:
    """時刻 t の (観測者 ECI 位置, 観測者→物体ベクトル [km])。軽量版。"""
    jd = ctx.jd0 + t / 86400.0
    theta = float(np.atleast_1d(gmst(jd))[0])
    r_site = rot_z(theta) @ ctx.r_site_ecef
    r_obj, _ = ctx.orbit.state_at(t)
    return r_site, r_obj - r_site


def geometry_at(ctx: ObservationContext, t: float) -> FrameGeometry:
    """時刻 t の観測幾何一式を計算する。"""
    jd = ctx.jd0 + t / 86400.0
    theta = float(np.atleast_1d(gmst(jd))[0])
    r_site_eci = rot_z(theta) @ ctx.r_site_ecef
    r_obj, v_obj = ctx.orbit.state_at(t)
    sun_pos = sun_position_eci_km(jd)

    los = r_obj - r_site_eci
    range_km = float(np.linalg.norm(los))
    los_ecef = rot_z(-theta) @ los
    az, el = azel_from_enu(ctx.enu @ los_ecef)
    el_app = apparent_elevation(el) if ctx.refraction else el
    sun_ecef = rot_z(-theta) @ sun_pos
    _, sun_el = azel_from_enu(ctx.enu @ sun_ecef)

    nu = float(np.atleast_1d(earth_shadow(
        r_obj.reshape(1, 3), sun_pos.reshape(1, 3),
        SUN_RADIUS_KM, EARTH_RADIUS_KM))[0])

    to_obs = r_site_eci - r_obj
    to_sun = sun_pos - r_obj
    phase_deg = math.degrees(math.acos(np.clip(
        float(np.dot(to_obs, to_sun))
        / (np.linalg.norm(to_obs) * np.linalg.norm(to_sun)), -1.0, 1.0)))
    return FrameGeometry(
        jd=jd, theta=theta, r_site_eci=r_site_eci, r_obj=r_obj, v_obj=v_obj,
        sun_pos=sun_pos, los=los, range_km=range_km, az=az, el=el,
        el_app=el_app, x_air=airmass_plane_parallel(el_app), sun_el=sun_el,
        nu=nu, phase_deg=phase_deg)


def attitude_at(ctx: ObservationContext, args: argparse.Namespace, frame: int,
                t: float, g: FrameGeometry) -> np.ndarray:
    """フレームの機体→ECI 回転行列。優先度: CSV 姿勢 > tumble 軌跡 > 指向則。

    tumbleでも観測幾何と同じ時刻tの姿勢を使う．
    """
    if ctx.eph is not None and ctx.eph.has_attitude:
        dcm = ctx.eph.attitude_at(t)
        if dcm is not None:
            return dcm
    if ctx.tumble_traj is not None:
        from yoshimulib.attitude.quaternion import q2dcm
        idx = int(np.clip(frame, 0, len(ctx.tumble_traj) - 1))
        # q は inertial→body（scene_common 規約）なので body→ECI は転置
        q, w = ctx.tumble_traj[idx]
        delta = t - (ctx.t_start + idx * ctx.dt)
        if delta:
            q, _ = propagate_attitude(q, w, *inertia_matrices(args.Ix, args.Iy, args.Iz), delta)
        return q2dcm(q, scalar=SCALAR).T
    sun_dir = g.sun_pos - g.r_obj
    sun_dir /= np.linalg.norm(sun_dir)
    return compute_attitude_matrix(g.r_obj, g.v_obj,
                                   mode=str(args.attitude_mode),
                                   sun_direction=sun_dir)


# ---------------------------------------------------------------------------
# フレーム生成（バッチ / ライブプレビュー共用）
# ---------------------------------------------------------------------------
def _deposit_stars(acc: np.ndarray, ctx: ObservationContext,
                   basis: CameraBasis, g: FrameGeometry, t: float,
                   n_pristine: int, pristine_rad: float) -> int:
    """視野内の恒星を積む。追尾モードに応じて露光中のトレイルも描く。

    target モード: 望遠鏡は物体を追うので、恒星は露光中に視野を流れる。
      露光開始・終了それぞれのボアサイト基底へ恒星を投影し、線分に flux を
      引き伸ばす（トレイル）。
    sidereal モード: 望遠鏡は恒星を追うので恒星は点像。

    Returns: 視野に積んだ恒星の数
    """
    cat = ctx.star_catalog
    if cat is None:
        return 0
    half_diag = (n_pristine / 2.0) * pristine_rad * math.sqrt(2.0)
    sweep_rad = 0.0
    basis_end: Optional[CameraBasis] = None
    if ctx.tracking_mode == 'target' and ctx.exposure_s > 0.0:
        # 露光終了時のボアサイト（物体を追い続けた望遠鏡の向き）
        _, los_end = los_at(ctx, t + ctx.exposure_s)
        basis_end = camera_basis(los_end / np.linalg.norm(los_end))
        sweep_rad = math.acos(float(np.clip(basis.forward @ basis_end.forward, -1., 1.)))

    # 露光中に視野へ入る星も候補に含め，実際に画素に入った星だけを数える．
    stars, mags = stars_in_field(cat, basis.forward, half_diag + sweep_rad,
                                 ctx.star_mag_limit, g.jd)
    count = 0
    for s_vec, mag in zip(stars, mags):
        e_star = ctx.s0 * 10.0 ** (-0.4 * (float(mag) - SUN_APPARENT_MAG))
        flux_rgb = np.full(3, e_star)  # 白色: [E,E,E] の Rec.709 輝度 = E（係数和 = 1）
        p0 = project_to_grid(s_vec, basis, n_pristine, pristine_rad)
        if p0 is None:
            continue
        if basis_end is not None:
            p1 = project_to_grid(s_vec, basis_end, n_pristine, pristine_rad)
            if p1 is None:
                p1 = p0
        else:
            p1 = p0
        if deposit_flux_segment(acc, p0, p1, flux_rgb):
            count += 1
    return count


def _streak_offsets(ctx: ObservationContext, basis: CameraBasis,
                    t0: float, t1: float, n_pristine: int,
                    pristine_rad: float) -> List[Tuple[int, int]]:
    """sidereal モードの物体ストリーク: 露光 [t0, t1] 中の物体位置を
    固定ボアサイト基底へ投影し、中心からの整数オフセット列を返す。"""
    # 端点間隔からステップ数を見積もる（パスはほぼ直線）
    ends = []
    for tt in (t0, t1):
        _, los = los_at(ctx, tt)
        p = project_to_grid(los / np.linalg.norm(los), basis,
                            n_pristine, pristine_rad)
        ends.append(p)
    if ends[0] is None or ends[1] is None:
        return [(0, 0)]
    est_len = math.hypot(ends[1][0] - ends[0][0], ends[1][1] - ends[0][1])
    k = int(np.clip(math.ceil(est_len) + 1, 2, STREAK_MAX_STEPS))
    center = n_pristine / 2.0
    offsets: List[Tuple[int, int]] = []
    for tt in np.linspace(t0, t1, k):
        _, los = los_at(ctx, float(tt))
        p = project_to_grid(los / np.linalg.norm(los), basis,
                            n_pristine, pristine_rad)
        if p is None:
            continue
        offsets.append((int(round(p[0] - center)), int(round(p[1] - center))))
    return offsets or [(0, 0)]


class OpticalFrame(NamedTuple):
    time_s: float
    sample_time_s: float
    geometry: FrameGeometry
    sensor_e: np.ndarray
    signal_px: Optional[np.ndarray]
    irradiance: float
    mag_app: Optional[float]
    mag_obs: Optional[float]
    n_stars: int


def _optical_frame(args: argparse.Namespace, ctx: ObservationContext, frame: int,
                   samples: Optional[int] = None, supersample: Optional[int] = None) -> OpticalFrame:
    """検出器ノイズを加える前の光学像．露光掃引でも同じ処理を使用する．"""
    t = ctx.t_start + frame * ctx.dt
    sidereal = ctx.tracking_mode == 'sidereal'
    # sidereal は露光中心でカメラを固定（ストリークが対称に伸びる）
    t_cam = t + 0.5 * ctx.exposure_s if sidereal else t
    g = geometry_at(ctx, t_cam)

    spp = int(samples if samples is not None else args.samples)
    ss = max(1, int(supersample if supersample is not None else ctx.supersample))
    n_pristine = ctx.sensor_px * ss
    pristine_scale = ctx.pixel_scale / ss
    pristine_rad = pristine_scale * ARCSEC_TO_RAD

    visible = g.el_app > ctx.min_el

    e_total_lum = 0.0
    mag_app = None
    mag_obs = None
    n_stars = 0
    acc = np.zeros((n_pristine, n_pristine, 3), dtype=np.float64)
    signal_px = None

    def to_sensor(image):
        if math.isfinite(g.x_air):
            image = image * 10.0 ** (-0.4 * ctx.k_ext * g.x_air)
        if getattr(args, 'turbulence', False):
            image = apply_turbulence_psf(image, args, pristine_scale, frame)
        else:
            image = apply_seeing_psf(image, float(args.seeing_arcsec), pristine_scale)
        return image.reshape(ctx.sensor_px, ss, ctx.sensor_px, ss, 3).sum(axis=(1, 3))

    if visible:
        basis = camera_basis(g.los / np.linalg.norm(g.los))

        if g.nu > 0.0:
            r_b2i = attitude_at(ctx, args, frame, t_cam, g)
            m4 = np.eye(4)
            m4[:3, :3] = r_b2i
            body_xform = mi.ScalarTransform4f(m4)
            sun_dir = (g.sun_pos - g.r_obj) / np.linalg.norm(g.sun_pos - g.r_obj)
            earth_objs = (earth_backdrop_at(args, g)
                          if getattr(args, 'earthshine', False) else None)
            e_img, n_render, theta_span = render_target_irradiance(
                args, basis, g.range_km, (-sun_dir).copy(),
                ctx.sun_rgb_base * g.nu, body_xform, ctx.bound_radius_km,
                pristine_rad, spp, extra_objects=earth_objs)

            # 測光: PSF・視野切り出しの前に全 flux を積分（大気圏外の値）
            e_total_lum = float(_luminance(e_img.sum(axis=(0, 1))))
            if e_total_lum > 0.0:
                mag_app = SUN_APPARENT_MAG - 2.5 * math.log10(e_total_lum / ctx.s0)
                if math.isfinite(g.x_air):
                    mag_obs = mag_app + ctx.k_ext * g.x_air

            obj_acc = accumulate_on_sensor_grid(e_img, theta_span,
                                                n_pristine, pristine_rad)
            if sidereal and ctx.exposure_s > 0.0:
                # 恒星時追尾: 露光中に物体が流れる → shift-and-add でストリーク化
                offsets = _streak_offsets(ctx, basis, t, t + ctx.exposure_s,
                                          n_pristine, pristine_rad)
                w = 1.0 / len(offsets)
                streaked = np.zeros_like(obj_acc)
                for dy, dx in offsets:
                    shift_add(streaked, obj_acc, dy, dx, w)
                acc = streaked
            else:
                acc = obj_acc

        # 掃引は物体のみで評価する．恒星がない場合は同じ光学像を再利用する．
        if ctx.star_catalog is not None:
            if ctx.camera.gains:
                signal_px = _luminance(to_sensor(acc))
            n_stars = _deposit_stars(acc, ctx, basis, g, t, n_pristine, pristine_rad)

    sensor_e = to_sensor(acc) if visible else np.zeros((ctx.sensor_px, ctx.sensor_px, 3))
    if ctx.camera.gains and signal_px is None:
        signal_px = _luminance(sensor_e)
    return OpticalFrame(t, t_cam, g, sensor_e, signal_px, e_total_lum, mag_app, mag_obs, n_stars)


def render_observation_frame(args: argparse.Namespace, ctx: ObservationContext,
                             frame: int, *, samples: Optional[int] = None,
                             supersample: Optional[int] = None) -> FrameResult:
    """1 フレーム分の観測像と CSV 行を作る（バッチ / ライブプレビュー共用）。

    samples / supersample はライブプレビュー用の品質オーバーライド
    （None ならフォーム/CLI の値）。
    """
    optical = _optical_frame(args, ctx, frame, samples, supersample)
    t, t_cam, g, sensor_e, signal_px, e_total_lum, mag_app, mag_obs, n_stars = optical
    visible = g.el_app > ctx.min_el
    ang_diam_arcsec = 2.0 * math.atan(ctx.bound_radius_km / g.range_km) / ARCSEC_TO_RAD

    # センサ出力（ノイズモデル ON ならモノクロ ADU、OFF ならリニア RGB）
    if args.sensor_noise:
        rng = np.random.default_rng(int(args.noise_seed) + frame)
        e_px_lum = _luminance(sensor_e) + ctx.e_sky_px
        adu = sensor_electrons(e_px_lum, args, rng)
        # 表示は背景（空）を中央値で差し引いてからストレッチする。
        # 空が支配的な画像を素のままストレッチすると全面が白に張り付く。
        # 正規化の下限は 8σ（1.4826·MAD のロバスト推定）にして、ノイズ画素が
        # 白点化して実源が埋もれるのを防ぐ。linear（npy 側）は生 ADU のまま。
        med = float(np.median(adu))
        sigma = 1.4826 * float(np.median(np.abs(adu - med)))
        display = np.clip(adu - med, 0.0, None)
        png01 = stretch_image(display, str(args.stretch),
                              float(args.stretch_percentile),
                              noise_floor=8.0 * sigma)
        linear_out: np.ndarray = adu
    else:
        if getattr(args, 'monochrome', False):
            # モノクロ検出器: Rec.709 輝度 [W/m²/px]（測光と同じ重み）
            sensor_out: np.ndarray = _luminance(sensor_e)
        else:
            sensor_out = sensor_e
        png01 = stretch_image(sensor_out, str(args.stretch),
                              float(args.stretch_percentile))
        linear_out = sensor_out
    if png01.ndim == 2:
        # ノイズモデル経路はモノクロ → 表示用に 3ch 化して返す
        #（save_png / live_worker の image01 経路の双方が RGB を前提にできる）
        png01 = np.repeat(png01[:, :, None], 3, axis=2)

    row = {
        'frame': frame,
        'time_s': f'{t:.6f}',
        'jd_utc': f'{ctx.jd0 + t / 86400.0:.10f}',
        'sample_time_s': f'{t_cam:.6f}',
        'sample_jd_utc': f'{g.jd:.10f}',
        'az_deg': f'{g.az:.4f}',
        'el_deg': f'{g.el:.4f}',
        'el_app_deg': f'{g.el_app:.4f}',
        'range_km': f'{g.range_km:.3f}',
        'phase_angle_deg': f'{g.phase_deg:.3f}',
        'airmass': f'{g.x_air:.4f}' if math.isfinite(g.x_air) else '',
        'sun_el_deg': f'{g.sun_el:.3f}',
        'illumination_nu': f'{g.nu:.4f}',
        'visible': int(bool(visible)),
        'n_stars': n_stars,
        'ang_diameter_arcsec': f'{ang_diam_arcsec:.4f}',
        'irradiance_wm2': f'{e_total_lum:.6e}' if e_total_lum > 0 else '',
        'mag_app': f'{mag_app:.3f}' if mag_app is not None else '',
        'mag_obs': f'{mag_obs:.3f}' if mag_obs is not None else '',
    }
    return FrameResult(png01=png01, linear=linear_out, row=row,
                       time_s=t, visible=visible, signal_px=signal_px, mag_obs=mag_obs)


# ---------------------------------------------------------------------------
# 太陽電池パネル入射照度（pv_irradiance と共用）
# ---------------------------------------------------------------------------
def measure_pv_frame(args: argparse.Namespace, ctx: ObservationContext,
                     frame: int, panels) -> list:
    """フレームの PV 計測（直達 / 地球照 / その他）。観測者の可視性とは無関係。

    シーン = ECI 系・物体原点 [km]。太陽は ν を掛けない物理値（地球の昼側は
    物体の食と無関係に照らされる。物体への直達は解析の ν、機体相互反射は
    シーン内の地球球体が幾何学的に遮る）。地球は earth_backdrop_at。
    """
    from pv_irradiance import add_pv_sensors, measure_panels, pv_scene_dicts
    from asset_cache import preload_bitmaps, share_bsdf_textures

    t = ctx.t_start + frame * ctx.dt
    g = geometry_at(ctx, t)
    r_b2i = attitude_at(ctx, args, frame, t, g)
    m4 = np.eye(4)
    m4[:3, :3] = r_b2i
    body_xform = mi.ScalarTransform4f(m4)
    sun_dir = (g.sun_pos - g.r_obj) / np.linalg.norm(g.sun_pos - g.r_obj)

    scene_dict = {
        'type': 'scene',
        'integrator': {'type': 'path', 'max_depth': int(args.max_depth)},
        'sun': {
            'type': 'directional',
            'direction': (-sun_dir).tolist(),
            'irradiance': {'type': 'rgb', 'value': ctx.sun_rgb_base.tolist()},
        },
    }
    scene_dict.update(build_target_objects(args, body_xform))
    scene_dict.update(earth_backdrop_at(args, g))
    add_pv_sensors(scene_dict, panels, {'target': body_xform}, int(args.pv_samples))
    scenes = [mi.load_dict(preload_bitmaps(share_bsdf_textures(d)))
              for d in pv_scene_dicts(scene_dict)]
    return measure_panels(
        scenes[0], scenes[1], scenes[2], panels,
        sun_dir_scene=sun_dir, sun_rgb_frame=ctx.sun_rgb_base * g.nu,
        sun_rgb_base=ctx.sun_rgb_base, nu=g.nu,
        s0_wm2=(ctx.s0 if args.pv_sun_irradiance_wm2 is None else float(args.pv_sun_irradiance_wm2)),
        spp=int(args.pv_samples), direct_samples=int(args.pv_direct_samples),
        seed=frame)


# ---------------------------------------------------------------------------
# メインループ
# ---------------------------------------------------------------------------
def _run(args: argparse.Namespace, *, ctx: Optional[ObservationContext] = None) -> dict:
    output_dir = Path(args.output_dir or 'output/groundobs')
    output_dir.mkdir(parents=True, exist_ok=True)
    csv_path = Path(getattr(args, 'csv_path', None) or (output_dir / 'observation.csv'))

    from sensor_camera import evaluate_frame, summarize, recommend, format_report, write_sweep_csv
    if ctx is None:
        ctx = build_context(args)
    camera_table = ctx.camera.table
    sweep_gains = ctx.camera.gains
    sweep_exposures = ctx.camera.exposures
    plan_mag = float(args.plan_brightest_mag) if args.plan_brightest_mag is not None else None
    plan_headroom = float(args.plan_headroom)

    from pv_irradiance import PvCsvWriter, format_summary, panels_from_args
    pv_panels = panels_from_args(args, hosts=('target',))
    pv_writer = None
    if pv_panels:
        pv_csv = csv_path.parent / str(getattr(args, 'pv_csv_name', None) or 'pv_irradiance.csv')
        pv_writer = PvCsvWriter(pv_csv)

    print('地上望遠鏡観測シミュレーション (groundobs)')
    print(f"  エポック: JD {ctx.jd0:.5f} ({ctx.epoch_utc})")
    print(f"  観測地: lat={ctx.site_lat:.4f}° lon={ctx.site_lon:.4f}° "
          f"alt={float(args.site_alt_m):.0f} m")
    if isinstance(ctx.orbit, _TleOrbit):
        print(f"  軌道: TLE {args.tle}"
              + (f" ({ctx.orbit.name})" if ctx.orbit.name else '')
              + "（SGP4、TEME≈ECI(of-date) 近似）")
    elif ctx.eph is not None:
        print(f"  軌道: CSV ephemeris {args.orbit_csv}")
    else:
        el0 = ctx.orbit.elements
        print(f"  軌道: a={el0.semi_major_axis:.1f} km e={el0.eccentricity:.4f} "
              f"i={math.degrees(el0.inclination):.2f}° (周期 {el0.orbital_period:.0f} s)")
    print(f"  ターゲット: "
          + (f"{args.model_path} (scale {args.model_scale})" if args.model_path
             else f"拡散球 r={args.sphere_radius_m} m, albedo={args.sphere_albedo}")
          + f", バウンディング半径 {ctx.bound_radius_km * 1000:.2f} m")
    field_arcsec = ctx.sensor_px * ctx.pixel_scale
    print(f"  望遠鏡: {ctx.pixel_scale}\"/px × {ctx.sensor_px}px = 視野 "
          f"{field_arcsec:.1f}\" (シーイング {args.seeing_arcsec}\", 減光 k={ctx.k_ext}, "
          f"追尾 {ctx.tracking_mode}, 屈折 {'ON' if ctx.refraction else 'OFF'})")
    if getattr(args, 'turbulence', False):
        r0_cm = r0_from_seeing(float(args.seeing_arcsec)) * 100.0
        n_scr = int(np.clip(round(float(args.exposure_s)
                                  / (float(args.turbulence_tau0_ms) * 1e-3)),
                            1, int(args.turbulence_max_screens)))
        print(f"  大気揺らぎ: 瞬時 PSF（r0={r0_cm:.1f} cm, D/r0="
              f"{float(args.aperture_m) * 100.0 / r0_cm:.1f}, "
              f"τ0={args.turbulence_tau0_ms} ms → {n_scr} スクリーン/露光, "
              f"L0={args.turbulence_outer_scale_m} m）")
    if ctx.star_catalog is not None:
        print(f"  恒星背景: {args.star_catalog} (mag ≤ {ctx.star_mag_limit})")
    if args.sensor_noise:
        print(f"  センサ: D={args.aperture_m} m, t={args.exposure_s} s, "
              f"QE={args.quantum_efficiency}, 空 {args.sky_mag_arcsec2} mag/arcsec², "
              f"gain {float(args.gain_e_per_adu):.4g} e⁻/ADU, RN {float(args.read_noise_e):.3g} e⁻, "
              f"FW {float(args.full_well_e):.4g} e⁻, ADC 飽和 {adc_saturation_adu(args):g} ADU")
    if camera_table is not None:
        print('  カメラ表: ' + camera_table.describe().replace('\n', '\n           '))
    if sweep_gains:
        print(f"  掃引: gain {[g.setting for g in sweep_gains]} × 露光 {sweep_exposures} s"
              + (f"、想定最大光度 {plan_mag:g} mag" if plan_mag is not None else '')
              + ('（恒星時追尾では露光ごとに再描画）' if ctx.tracking_mode == 'sidereal' else ''))
    print(f"  時間軸: dt={ctx.dt:.3f} s × {args.frames} フレーム "
          f"(start={ctx.t_start:.1f} s, 露光 {ctx.exposure_s} s)")
    if getattr(args, 'earthshine', False):
        print("  地球照: 観測像に地球の照り返しを含める"
              + (f"（テクスチャ {args.earth_texture}）" if getattr(args, 'earth_texture', None)
                 else f"（一様アルベド {float(args.earth_uniform_albedo):.2f}）"))
    if pv_writer is not None:
        print(f"  PV 計測: {len(pv_panels)} 面 ({', '.join(p.name for p in pv_panels)}) "
              f"→ {pv_writer.path}")
    print(f"  出力: {output_dir}/")
    print()

    rows: List[Dict[str, Any]] = []
    sweep_rows = []
    for frame in range(int(args.frames)):
        res = render_observation_frame(args, ctx, frame)
        frame_path = output_dir / f'frame_{frame:04d}.png'
        save_png(frame_path, res.png01)
        if args.save_linear:
            np.save(output_dir / f'frame_{frame:04d}_linear.npy',
                    res.linear.astype(np.float32))
        rows.append(res.row)
        if sweep_gains and res.signal_px is not None:
            for t_exp in sweep_exposures:
                # 恒星時追尾では像の長さ・露光中心が，乱流モデルではPSFが露光で変わる．
                signal, magnitude = res.signal_px, res.mag_obs
                if t_exp != ctx.exposure_s and (ctx.tracking_mode == 'sidereal' or args.turbulence):
                    sweep_args = argparse.Namespace(**{**vars(args), 'exposure_s': t_exp})
                    alt = _optical_frame(sweep_args, replace(ctx, exposure_s=t_exp, star_catalog=None),
                                         frame)
                    signal, magnitude = alt.signal_px, alt.mag_obs
                k = electron_scale(args, t_exp)
                bscale = 1.0
                if plan_mag is not None and magnitude is not None:
                    bscale = max(1.0, 10.0 ** (-0.4 * (plan_mag - magnitude)))
                electrons = signal * k
                for gsel in sweep_gains:
                    sweep_rows.append(evaluate_frame(
                        electrons, ctx.e_sky_px * k, gsel, t_exp,
                        frame=frame, time_s=res.time_s, adc_quantize=args.adc_quantize,
                        bright_scale=bscale))

        r = res.row
        nu = float(r['illumination_nu'])
        status = ('本影' if nu <= 0.0 else ('半影' if nu < 1.0 else '日照')) \
            if res.visible else '地平線下'
        mag_txt = f"mag={r['mag_obs']}" if r['mag_obs'] else f'({status})'
        star_txt = f" ★{r['n_stars']}" if int(r['n_stars']) else ''
        pv_txt = ''
        if pv_writer is not None:
            ms = measure_pv_frame(args, ctx, frame, pv_panels)
            pv_writer.write(frame, res.time_s, ms)
            pv_txt = '\n        PV ' + format_summary(ms)
        print(f"  [{frame + 1:3d}/{args.frames}] t={res.time_s:8.1f}s "
              f"az={float(r['az_deg']):6.1f}° el={float(r['el_deg']):5.1f}° "
              f"d={float(r['range_km']):8.1f}km "
              f"θ={float(r['ang_diameter_arcsec']):7.2f}\" {mag_txt}{star_txt}{pv_txt}")
    if pv_writer is not None:
        pv_writer.close()

    fieldnames = list(rows[0].keys()) if rows else []
    with open(csv_path, 'w', newline='') as fh:
        fh.write("# groundobs observation log\n")
        fh.write(f"# epoch_utc={ctx.epoch_utc} jd0={ctx.jd0:.10f}\n")
        fh.write(f"# site lat={ctx.site_lat} lon={ctx.site_lon} "
                 f"alt_m={args.site_alt_m}\n")
        fh.write(f"# tracking={ctx.tracking_mode} refraction={ctx.refraction}\n")
        fh.write("# time_s and jd_utc: exposure start. sample_time_s and sample_jd_utc: "
                 "geometry and photometry (mid-exposure for sidereal tracking).\n")
        fh.write("# el_deg: geometric elevation / el_app_deg: with refraction "
                 "(Saemundsson). airmass and visibility use el_app.\n")
        fh.write(f"# mag_app: above-atmosphere apparent magnitude "
                 f"(V-band approx, m_sun={SUN_APPARENT_MAG})\n")
        fh.write(f"# mag_obs = mag_app + k*X, k={ctx.k_ext}\n")
        writer = _csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    n_vis = sum(r['visible'] for r in rows)
    mags = [float(r['mag_obs']) for r in rows if r['mag_obs']]
    summary = {'samples': len(rows), 'visible': n_vis, 'measured': len(mags)}
    print(f"\n完了: 可視 {n_vis}/{len(rows)} フレーム"
          + (f", 最大光度 mag {min(mags):.2f}" if mags else ''))
    print(f"  ライトカーブ: {csv_path}")
    if sweep_gains:
        summaries = summarize(sweep_rows, sweep_gains, sweep_exposures,
                              frame_interval_s=ctx.dt if args.frames > 1 else None)
        best = recommend(summaries, plan_headroom)
        print()
        print(format_report(summaries, camera_table, best, plan_mag, plan_headroom))
        sweep_csv = csv_path.parent / 'gain_sweep.csv'
        header = [
            'groundobs gain/exposure sweep (noise-free object electrons; see sensor_camera.py)',
            f'camera_table={camera_table.path if camera_table is not None else ""}',
            f'aperture_m={args.aperture_m} throughput={args.throughput} '
            f'qe={args.quantum_efficiency} sky_mag_arcsec2={args.sky_mag_arcsec2} '
            f'tracking={ctx.tracking_mode} adc_quantize={args.adc_quantize} '
            f'quant_step_adu={getattr(args, "quant_step_adu", 1)} frame_interval_s={ctx.dt:.12g}'
            + (f' plan_brightest_mag={plan_mag:g}' if plan_mag is not None else '')
            + f' plan_headroom={plan_headroom:g}',
        ]
        if best is not None:
            label = 'recommended' if best.ok and best.headroom_min >= plan_headroom else 'conditional'
            summary['sweep'] = {
                'recommended': label == 'recommended', 'gain': best.gain.setting,
                'unit': camera_table.gain_unit if camera_table else 'e⁻/ADU',
                'exposure_s': best.exposure_s, 'snr_min': best.snr_min,
                'overlaps': best.overlaps, 'headroom': best.headroom_min,
                'saturated_frames': best.n_saturated_frames, 'frames': best.n_frames,
                'source': best.gain.source,
            }
            header.append(f'{label}: gain={best.gain.setting:g} '
                          f'e_per_adu={best.gain.e_per_adu:.5g} exposure_s={best.exposure_s:g} '
                          f'saturated_frames={best.n_saturated_frames}/{best.n_frames} '
                          f'snr_min={best.snr_min:.3f} headroom_min={best.headroom_min:.6g} '
                          f'overlaps={int(best.overlaps)}')
        write_sweep_csv(sweep_csv, sweep_rows, header)
        args.gain_sweep_csv = str(sweep_csv)
        print(f"  掃引 CSV: {sweep_csv}")
    if pv_writer is not None:
        print(f"  PV 計測 CSV: {pv_writer.path}")
    return summary


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """CLI と YAML をマージ（CLI > YAML > argparse デフォルト。relative と同方式）。"""
    parser = build_parser()
    args_pre, _ = parser.parse_known_args(argv)
    if args_pre.config:
        parser.set_defaults(**load_yaml_config(args_pre.config))
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> None:
    args = parse_args(argv)
    _run(args)


if __name__ == '__main__':
    main()
