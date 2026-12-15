#!/usr/bin/env bash
# Mac → DGX Spark へリポジトリを rsync する（Mac 側で実行）。
#
#   tools/dgx/sync_to_dgx.sh              # DGX_HOST（既定 dgx）へ同期
#   DGX_HOST=user@10.0.0.5 tools/dgx/sync_to_dgx.sh
#   DGX_HOST=dgx tools/dgx/sync_to_dgx.sh --runtime [--dry-run]
#
# venv / runs / output / __pycache__ は同期しない（remote 側の runs/ は消さない）。
# assets/ と models/ は初回のみ重い（starfield.exr 274MB 等）が差分同期なので
# 2 回目以降は一瞬で終わる。
set -euo pipefail

DGX_HOST="${DGX_HOST:-dgx}"
DGX_DIR="${DGX_DIR:-mRendering}"
REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"

runtime=false
options=()
for opt in "$@"; do
    case "$opt" in
        --runtime) runtime=true ;;
        --dry-run) options+=(--dry-run) ;;
        *) echo "usage: $0 [--runtime] [--dry-run]" >&2; exit 2 ;;
    esac
done

echo "== rsync ${REPO_ROOT}/ -> ${DGX_HOST}:${DGX_DIR}/ =="
if "$runtime"; then
    # 既存環境の更新用．独自モデル・venv・計算結果には触れず，旧ファイルを退避する．
    backup="runs/_runtime_backup_$(date +%Y%m%d_%H%M%S)_$$"
    cd "$REPO_ROOT"
    options+=(-rtibc "--backup-dir=$backup" --files-from=-)
    {
        printf '%s\n' ./*.py requirements.txt tools/generate_starfield.py tools/hyg_catalog.csv \
            tools/convert_gltf_blender.py
        find verbs yoshimulib -type f -name '*.py' -print
        find gui -type f ! -name '.*' -print
        find presets -type f \( -name '*.yaml' -o -name '*.json' \) -print
    } | rsync "${options[@]}" ./ "${DGX_HOST}:${DGX_DIR}/"
    echo "== runtime sync (backup: ${DGX_DIR}/${backup}) =="
    exit 0
fi
# --copy-unsafe-links: リポジトリ外を指す symlink があれば実体をコピーする
# （yoshimulib は 2026-09 に同梱へ移行したので現状は該当なし。将来の保険）
# internal/ は除外しない — 研究室内配布はこの同期経路で行う
options+=(-avz --delete --copy-unsafe-links)
rsync "${options[@]}" \
    --exclude 'venv/' \
    --exclude 'runs/' \
    --exclude 'output/' \
    --exclude '__pycache__/' \
    --exclude '*.pyc' \
    --exclude '.git/' \
    --exclude '.DS_Store' \
    "${REPO_ROOT}/" "${DGX_HOST}:${DGX_DIR}/"

echo "== 完了。初回は続けて DGX 側で: cd ${DGX_DIR} && tools/dgx/setup_dgx.sh =="
