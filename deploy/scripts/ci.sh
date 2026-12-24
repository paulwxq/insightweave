#!/usr/bin/env bash
# ci.sh —— 本地 CI（doc 13 §7.2；任务 4；doc 17 §4.3；doc 18 §3）：
# 基线核对 → 前端生产配置读取与校验 → 干净源码与离线检查 → 构建计划 → 按服务构建 → 候选预检
# 用法：ci.sh <release_id> --base-release <current 的 release_id>   日常发布：以现场 current 为基线，
#                                                                    只构建构建输入有变化的应用
#       ci.sh <release_id> --bootstrap                             首次安装：三个应用全部构建
# 两个模式必须二选一。与 GitHub Actions 调同一脚本；仅本机执行。
# 干净源码检查、版本要求、依赖准备和各套件测试由 check.sh all 执行（doc 15 §7.1，
# 与云端 CI 共用同一入口）；本脚本负责基线核对、构建计划、镜像构建与候选预检。
set -euo pipefail

RELEASE_ID="${1:?用法：ci.sh <release_id> --base-release <基线 release_id> | ci.sh <release_id> --bootstrap}"
REPO_ROOT="${REPO_ROOT:-$(cd "$(dirname "$BASH_SOURCE")/../.." && pwd)}"
PYTHON_BIN="${INSIGHTWEAVE_CI_PYTHON:?需要 INSIGHTWEAVE_CI_PYTHON（Python 3.12 绝对路径，§7.2）}"
BUILD_PROXY="${INSIGHTWEAVE_BUILD_PROXY_URL:-}"
export http_proxy="${INSIGHTWEAVE_WSL_PROXY_URL:-}" https_proxy="${INSIGHTWEAVE_WSL_PROXY_URL:-}"
export no_proxy="localhost,127.0.0.1,::1,postgres,neo4j,milvus,metaweave,nl2sql,attu,host.docker.internal"
export NO_PROXY="$no_proxy"
DOCKER_BIN="${DOCKER_BIN:-docker --context default}"
MANIFEST_OUT="${MANIFEST_OUT:-$REPO_ROOT/deploy/candidate-$RELEASE_ID.json}"
INPUTS_TOOL="$REPO_ROOT/deploy/scripts/release_inputs.py"
MANIFEST_TOOL="$REPO_ROOT/deploy/scripts/release_manifest.py"

log() { printf '[ci] %s %s\n' "$(date '+%H:%M:%S')" "$*"; }
die() { printf '[ci] 错误：%s\n' "$*" >&2; exit 1; }

# ---------------------------------------------------------------- 0) 参数与模式（doc 17 §4.3）
[[ "$RELEASE_ID" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || die "无效的 release_id：$RELEASE_ID"
BASE_RELEASE_ID=""
case "${2:-}" in
  --base-release)
    BASE_RELEASE_ID="${3:---base-release 需要基线 release_id（现场 current）}"
    [ "$#" -eq 3 ] || die "--base-release 只接受一个基线 release_id，多余参数：$*"
    ;;
  --bootstrap)
    [ "$#" -eq 2 ] || die "--bootstrap 不接受其他参数，多余参数：$*"
    ;;
  *)
    die "缺少或未知的模式（第二个参数 '${2:-}'）：日常发布用 --base-release <current 的 release_id>，首次安装用 --bootstrap" ;;
esac

# 构建计划和归档上下文只在本机临时存在；候选清单写在 MANIFEST_OUT
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/iw-ci-${RELEASE_ID}.XXXXXX")"
trap 'rm -rf -- "$WORK_DIR"' EXIT

# ---------------------------------------------------------------- 1) 基线核对（doc 17 §4.3）：测试和构建之前
# 手动与自动发布共用这一处检查，运行目录和 ENV_FILE 的规则与 deploy.sh 相同。
check_base_release() {
  local deploy_root="${DEPLOY_ROOT:?--base-release 需要 DEPLOY_ROOT（部署目录，与 deploy.sh 相同）}"
  local env_file="${ENV_FILE:?--base-release 需要 ENV_FILE（deploy.env 实值）}"
  local base="$BASE_RELEASE_ID"
  [[ "$base" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || die "无效的基线 release_id：$base"
  "$PYTHON_BIN" - "$deploy_root/state/deployment.json" "$base" <<'PY' || die "基线核对失败，未开始测试或构建"
import json, sys

path, base = sys.argv[1:3]
try:
    with open(path, encoding="utf-8") as handle:
        state = json.load(handle)
except (OSError, ValueError) as exc:
    sys.exit(f"部署状态无法读取：{path}（{type(exc).__name__}）")
if not isinstance(state, dict):
    sys.exit(f"部署状态无法读取：{path}")
phase, current = state.get("phase"), state.get("current")
if phase != "ready":
    sys.exit(f"部署状态不是 ready（当前：{phase or '无状态'}）")
if not current:
    sys.exit("部署状态没有 current：首次安装请用 --bootstrap")
if current != base:
    sys.exit(f"基线不符：传入 {base}，现场 current 是 {current}")
if state.get("pending_config_release_id"):
    sys.exit("有待恢复的配置发布（pending_config_release_id 非空）：先按部署手册恢复")
PY
  [ ! -e "$deploy_root/control/maintenance" ] || die "存在维护标记：先按部署手册恢复，未开始测试或构建"
  "$PYTHON_BIN" "$MANIFEST_TOOL" load --snapshot "$deploy_root/releases/$base" --env-file "$env_file" >/dev/null \
    || die "基线快照核验失败（清单、快照文件或本地镜像不符），未开始测试或构建"
  log "基线核对通过：current=$base"
}
if [ -n "$BASE_RELEASE_ID" ]; then check_base_release; fi

# ---------------------------------------------------------------- 2) 前端生产构建配置（doc 18 §3）：离线测试与镜像构建之前校验
# 只读 $INSIGHTWEAVE_PROD_CONFIG_ROOT/frontend.env，不读开发目录或本地 dist/。两个地址读一次、校验一次，
# 结果同时供构建输入摘要和 Docker build-arg 使用。
cd "$REPO_ROOT"
prod_config_root="${INSIGHTWEAVE_PROD_CONFIG_ROOT:?需要 INSIGHTWEAVE_PROD_CONFIG_ROOT（生产配置目录绝对路径）}"
[[ "$prod_config_root" = /* ]] || die "INSIGHTWEAVE_PROD_CONFIG_ROOT 必须是绝对路径"
env_sync_python="${INSIGHTWEAVE_ENV_SYNC_PYTHON:?需要 INSIGHTWEAVE_ENV_SYNC_PYTHON}"
frontend_env_file="$prod_config_root/frontend.env"

frontend_raw_json=$("$env_sync_python" -B - "$frontend_env_file" <<'PY'
import json, sys
from pathlib import Path

from deploy.scripts.prepare_app_env import SyncError, load_parser, read_env_file

path = Path(sys.argv[1])
names = ("VITE_API_BASE_URL", "VITE_NL2SQL_API_BASE_URL")
try:
    values = read_env_file(load_parser(), "frontend", path, "生产前端配置")
    for name in names:
        if not values.get(name, "").strip():
            raise SyncError(f"{path} 缺少非空的 {name}")
except SyncError as exc:
    sys.exit(str(exc))
print(json.dumps([values[name] for name in names], ensure_ascii=False))
PY
) || die "无法读取前端生产构建配置：$frontend_env_file"

frontend_validated=$(printf '%s\n' "$frontend_raw_json" | node --input-type=module -e '
import { pathToFileURL } from "node:url";

let input = "";
for await (const chunk of process.stdin) input += chunk;
let values;
try {
  values = JSON.parse(input);
} catch {
  console.error("前端生产地址输入不是合法 JSON");
  process.exit(1);
}
if (!Array.isArray(values) || values.length !== 2 || !values.every((v) => typeof v === "string")) {
  console.error("前端生产地址输入格式不正确");
  process.exit(1);
}

const { validateApiBaseUrl } = await import(
  pathToFileURL(process.argv[1]).href
).catch(() => {
  console.error("无法加载前端地址校验模块 apiBaseUrl.ts");
  process.exit(1);
});
const names = ["VITE_API_BASE_URL", "VITE_NL2SQL_API_BASE_URL"];
const validated = values.map((value, index) => {
  try {
    return validateApiBaseUrl(value);
  } catch (err) {
    console.error(`${names[index]} 地址格式无效：${err instanceof Error ? err.message : "不合法"}`);
    process.exit(1);
  }
});
process.stdout.write(validated.join("\n"));
' "$REPO_ROOT/frontend/src/api/apiBaseUrl.ts"
) || die "前端生产地址校验失败：$frontend_env_file"
mapfile -t frontend_origins <<< "$frontend_validated"
[ "${#frontend_origins[@]}" -eq 2 ] || die "前端生产地址校验结果不完整"

# ---------------------------------------------------------------- 3) 干净源码与离线检查（§7.2）
# 干净源码检查、版本要求和五个套件统一由 check.sh 执行；失败即停止，不进入构建。
bash deploy/scripts/check.sh all
GIT_SHA=$(git rev-parse HEAD)
log "源码提交：$GIT_SHA"

# ---------------------------------------------------------------- 4) 构建计划（doc 17 §3.2）
# 前端只传上面已校验的两个生产 API 地址，不传递 env 文件；同一组值供构建输入摘要和 Docker build-arg 使用。

base_args=()
[ -z "$BASE_RELEASE_ID" ] || base_args=(--base-snapshot "$DEPLOY_ROOT/releases/$BASE_RELEASE_ID")
# -B：构建输入工具会导入同目录的清单模块，不在源码检出里留下 __pycache__
plan_text=$("$PYTHON_BIN" -B "$INPUTS_TOOL" plan \
    --repo "$REPO_ROOT" --source-sha "$GIT_SHA" --release-id "$RELEASE_ID" \
    --frontend-api-url "${frontend_origins[0]}" --frontend-nl2sql-api-url "${frontend_origins[1]}" \
    --output "$WORK_DIR/plan.json" "${base_args[@]}") || die "生成构建计划失败"
declare -A SELECTED_IMAGE=()
build_apps=()
while IFS=$'\t' read -r app action image reason; do
  [ -n "$app" ] || continue
  SELECTED_IMAGE["$app"]="$image"
  case "$action" in
    build) build_apps+=("$app") ;;
    reuse) ;;
    *) die "构建计划含未知动作：$action" ;;
  esac
  log "计划 $app：$action $image（$reason）"
done <<< "$plan_text"
[ "${#SELECTED_IMAGE[@]}" -eq 3 ] || die "构建计划不完整"

# ---------------------------------------------------------------- 5) 按服务构建（doc 17 §3.2）
# 有镜像需要构建时才导出构建上下文：整棵提交树的归档，不传路径清单。Docker 的 COPY 和
# 构建摘要因此取自同一 Git 提交，本机测试生成的文件和被忽略的本地文件不会混进镜像。
build_args=()
[ -z "$BUILD_PROXY" ] || build_args=(--build-arg HTTP_PROXY="$BUILD_PROXY" --build-arg HTTPS_PROXY="$BUILD_PROXY" --build-arg NO_PROXY="$no_proxy")
if [ "${#build_apps[@]}" -gt 0 ]; then
  context_dir="$WORK_DIR/context"
  "$PYTHON_BIN" -B "$INPUTS_TOOL" export --repo "$REPO_ROOT" --source-sha "$GIT_SHA" \
    --destination "$context_dir" --build "$(IFS=,; printf '%s' "${build_apps[*]}")" \
    || die "准备构建上下文失败"
  for app in "${build_apps[@]}"; do
    app_build_args=("${build_args[@]}")
    if [ "$app" = frontend ]; then
      # APP_GIT_SHA 只在前端实际构建时注入：它描述前端产物的版本，复用前端镜像时保持原值
      app_build_args+=(
        --build-arg "APP_GIT_SHA=$GIT_SHA"
        --build-arg "VITE_API_BASE_URL=${frontend_origins[0]}"
        --build-arg "VITE_NL2SQL_API_BASE_URL=${frontend_origins[1]}"
      )
    fi
    log "构建 ${SELECTED_IMAGE[$app]}"
    $DOCKER_BIN buildx build --builder default --platform linux/amd64 --load \
      "${app_build_args[@]}" -f "$context_dir/$app/Dockerfile" -t "${SELECTED_IMAGE[$app]}" "$context_dir" \
      || die "镜像构建失败：$app"
  done
else
  log "三个应用的构建输入都没有变化，本次不构建镜像"
fi

# ---------------------------------------------------------------- 6) 候选预检（§7.2）
# 首版仍预检三个服务，使用计划选出的实际镜像（本次构建或复用的）。短时探测容器与现场应用容器无关。
precheck_backend() {  # precheck_backend <应用> <镜像引用>；无端口/无数据卷/无外网；真实部署开关
  local app="$1" image="$2"
  local probe="ci-probe-$app-$RELEASE_ID"
  $DOCKER_BIN run --rm --network none -d --name "$probe" \
    -e DEPLOY_CONTROL_ENABLED=1 -e DEPLOY_CONTROL_TOKEN=probe-token \
    -e DEPLOY_CONTROL_DIR=/run/probe-control \
    -e METAWEAVE_DELETION_STARTUP_SCAN=0 \
    -e PLATFORM_DB_HOST=127.0.0.1 -e PLATFORM_DB_PORT=1 -e PLATFORM_DB_NAME=x \
    -e PLATFORM_DB_USER=x -e PLATFORM_DB_PASSWORD=x \
    -e PLATFORM_CORS_ORIGINS=http://localhost:18080 \
    -e SOURCE_CREDENTIAL_KEY=dummy -e DASHSCOPE_API_KEY=dummy \
    -e NEO4J_URI=bolt://127.0.0.1:1 -e NEO4J_USER=x -e NEO4J_PASSWORD=x -e NEO4J_DATABASE=neo4j \
    -e MILVUS_HOST=127.0.0.1 -e MILVUS_PORT=1 -e MILVUS_DATABASE=x \
    "$image" >/dev/null
  local state_url="http://127.0.0.1:$([ "$app" = metaweave ] && echo 8001/api/_deploy/state || echo 8008/api/v2/_deploy/state)"
  local probe_ok=0 waited=0
  while [ "$waited" -lt 60 ]; do
    if $DOCKER_BIN exec "$probe" curl -s --noproxy '*' --fail --max-time 5 \
        -H 'x-insightweave-deploy-token: probe-token' "$state_url" \
        | grep -q '"deployment_contract_version": *1'; then
      probe_ok=1; break
    fi
    waited=$((waited+3)); sleep 3
  done
  [ "$probe_ok" = 1 ] \
    && $DOCKER_BIN exec "$probe" python -c "import deploy.runtime.lifecycle, deploy.scripts.init_platform, deploy.scripts.smoke" \
    || { $DOCKER_BIN rm -f "$probe" >/dev/null 2>&1; die "候选预检失败：$app（控制状态/契约/脚本导入）"; }
  $DOCKER_BIN rm -f "$probe" >/dev/null
}
for app in metaweave nl2sql; do precheck_backend "$app" "${SELECTED_IMAGE[$app]}"; done
FE_PROBE="ci-probe-frontend-$RELEASE_ID"
$DOCKER_BIN run --rm --network none --add-host metaweave:127.0.0.1 --add-host nl2sql:127.0.0.1 \
  -d --name "$FE_PROBE" "${SELECTED_IMAGE[frontend]}" >/dev/null
$DOCKER_BIN exec "$FE_PROBE" nginx -t >/dev/null 2>&1 \
  && $DOCKER_BIN exec "$FE_PROBE" curl -s --noproxy '*' --fail http://127.0.0.1:80/ >/dev/null \
  && $DOCKER_BIN exec "$FE_PROBE" curl -s --noproxy '*' -o /dev/null -w '%{http_code}' http://127.0.0.1:80/query | grep -q 200 \
  || { $DOCKER_BIN rm -f "$FE_PROBE" >/dev/null 2>&1; die "前端候选预检失败（nginx -t/静态页/SPA 回退）"; }
$DOCKER_BIN rm -f "$FE_PROBE" >/dev/null

# ---------------------------------------------------------------- 7) 候选清单（doc 17 §4.1）
# 记录三个应用实际选中的镜像引用、image ID 和构建输入摘要；预检失败时不会走到这里。
export DOCKER_BIN
"$PYTHON_BIN" "$MANIFEST_TOOL" candidate \
  --release-id "$RELEASE_ID" --source-sha "$GIT_SHA" \
  --contract "$REPO_ROOT/deploy/contract.json" --plan "$WORK_DIR/plan.json" --output "$MANIFEST_OUT"
log "候选清单：$MANIFEST_OUT"
log "CI 完成：$RELEASE_ID"
