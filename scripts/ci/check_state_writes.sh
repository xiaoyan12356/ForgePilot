#!/usr/bin/env bash
# AC-02 静态状态写入扫描（proposal AC-02 / design §7.4）。
#
# 判定逻辑在同目录的 check_state_writes.py 里（单测直接调用那个纯函数）；
# 本脚本只是它的 shell 包装，方便在 CI 里按 design §7.4 的命令形式调用。
#
# 用法： bash scripts/ci/check_state_writes.sh
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd "${here}/../.." && pwd)"

cd "${repo_root}"
exec "${PYTHON:-python}" "${here}/check_state_writes.py" "$@"
