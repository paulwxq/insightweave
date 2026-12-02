#!/usr/bin/env bash
# deploy.sh —— 本地发布编排（doc 13 §6/§7/§8.1；任务 4；后端 env 随发布同步见 doc 16 §3；
#              七服务按变更替换与恢复见 Doc 17.1 §3.1–§3.3）
# 用法：
#   deploy.sh bootstrap <release_id>   首次安装/重试（§6）
#   deploy.sh release   <release_id>   日常发布（§7.1/§7.4）；必须提供 CANDIDATE_APP_CONFIG_DIR，
#                                      且 release_id 不能是当前 current（doc 16 §3.1）。只替换镜像或
#                                      配置有变化的服务；都不变时不进入维护，只做只读验收
#   deploy.sh rollback  <release_id>   仅 current/previous；按快照差异或 started_services 恢复
#   deploy.sh handoff   <数据库>       单个数据库手工恢复后，原子登记剩余消费者恢复工作
# 仅在本机执行；与 GitHub Actions 调同一脚本。测试经 DOCKER_BIN/CURL_BIN/
# PYTHON_BIN/COMPOSE_FILE/DEPLOY_ROOT 注入替身。
set -euo pipefail

DEPLOY_ROOT="${DEPLOY_ROOT:?需要 DEPLOY_ROOT（部署目录，§7.3）}"
COMPOSE_FILE="${COMPOSE_FILE:-$(cd "$(dirname "$BASH_SOURCE")/.." && pwd)/compose.yaml}"
ENV_FILE="${ENV_FILE:?需要 ENV_FILE（deploy.env 实值）}"
PROJECT="${PROJECT:-insightweave-local}"
DRAIN_TIMEOUT="${DEPLOY_DRAIN_TIMEOUT:-900}"
DOCKER_BIN="${DOCKER_BIN:-docker --context default}"
CURL_BIN="${CURL_BIN:-curl}"
PYTHON_BIN="${PYTHON_BIN:-${INSIGHTWEAVE_CI_PYTHON:-python3}}"
BACKENDS="metaweave nl2sql"
DATABASES="postgres milvus neo4j"
SERVICES="postgres milvus neo4j attu metaweave nl2sql frontend"
# doc 17.1 §3.2：数据库、消费者、实测镜像 ID、healthy 后等待秒数、首读时限、读取入口。
# 没有匹配行的直接消费者一律联动重建；镜像 ID 不匹配时也不能保留。
RETENTION_RULES='postgres|metaweave|sha256:c0b4a6d0a296ef3be4f00cc784dc21f5ad9d8567d2f030d2f345300d3e06f91c|3|30|mw-pg
neo4j|nl2sql|sha256:2796cffcfb93644be9fe2ff62d93c9247b37db7eb8eaaab5e25d72b69583fa6e|13|60|n2-neo4j
milvus|nl2sql|sha256:2796cffcfb93644be9fe2ff62d93c9247b37db7eb8eaaab5e25d72b69583fa6e|3|60|n2-milvus
milvus|attu|sha256:709bb38bf5cb5a5be0dbb372c7ad9792bebd6251ff957c31ac7b5d25ce76c5b4|3|60|attu-milvus'
# doc 16：正式配置是部署根目录 config/ 里的两份文件；本脚本的 Compose 调用、受保护变量比较、
# 正式文件的更新与恢复共用这一组路径（见 use_formal_app_config），不取 deploy.env 或调用方环境里的取值。
# release 只在目标配置预检、创建候选容器和验收时临时切到候选配置。
CANDIDATE_APP_CONFIG_DIR="${CANDIDATE_APP_CONFIG_DIR:-}"
CANDIDATE_RID=""
MANIFEST_TOOL="$(cd "$(dirname "$BASH_SOURCE")" && pwd)/release_manifest.py"

STATE_DIR="$DEPLOY_ROOT/state"; STATE_FILE="$STATE_DIR/deployment.json"
RELEASES_DIR="$DEPLOY_ROOT/releases"; CONTROL_DIR="$DEPLOY_ROOT/control"
LOCK_FILE="$STATE_DIR/.lock"
LOG_DIR="$DEPLOY_ROOT/logs"
OPERATION_STARTED=0
declare -a RETAINED_READS=()
declare -A DB_HEALTHY_AFTER=()
# 保留的 NL2SQL 只能经它自己的 readiness 证明读取，而成功的完整检查结果在进程里按数据源缓存 30 秒
# （nl2sql/src/api/v2/readiness.py 的 FULL_CHECK_TTL_SECONDS），命中时返回原来的 checked_at，缓存不区分数据库。
# 维护开始后只有带控制令牌的读取能触发它：首次读取以下限“排空完成”等缓存过期；同一批依次重建多个数据库时，
# 上一次读取若 ready 会重新写这份缓存，所以之后的下限取“上一次成功读取保留 NL2SQL 的完成时点”，只等剩余的时间。
READINESS_CACHE_SECONDS=31
MAINTENANCE_DONE_AT=0
NL2SQL_READ_DONE_AT=0  # 本次运行里上一次成功读取保留的 NL2SQL 的完成时点（只在内存里，不写入状态文件）
ATTU_BASELINE_STATE=""  # prepare_retained_attu 之后为 empty 时：旧 Attu 的连接无法由列表证明，须并入本次联动

log() { printf '[deploy] %s %s\n' "$(date '+%H:%M:%S')" "$*"; }
die() { printf '[deploy] 错误：%s\n' "$*" >&2; exit 1; }
compose() { $DOCKER_BIN compose --project-directory "$(dirname "$COMPOSE_FILE")" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" --project-name "$PROJECT" "$@"; }

mkdir -p "$STATE_DIR" "$RELEASES_DIR" "$CONTROL_DIR" "$LOG_DIR"

# ---------------------------------------------------------------- 状态（原子）

state_write() {  # state_write <phase> <current> <previous> <op> [--pending <id>|--clear-pending|--fresh-services]
  local pending="keep" started="keep"
  case "${5-}" in
    "") ;;
    --pending) pending="set:$6" ;;
    --clear-pending) pending="clear" ;;
    --fresh-services) started="empty" ;;
    *) die "state_write 未知参数：$5" ;;
  esac
  $PYTHON_BIN - "$STATE_FILE" "$1" "$2" "$3" "$4" "$pending" "$started" <<'PY' || return 1
import json, os, sys, tempfile
path, phase, current, previous, op, pending, started = sys.argv[1:8]
data = {"phase": phase, "current": current or None, "previous": previous or None,
        "last_operation": op, "updated_at": __import__("datetime").datetime.now().isoformat(timespec="seconds")}
try:
    with open(path, encoding="utf-8") as existing:
        old = json.load(existing)
except (OSError, ValueError, TypeError):
    old = {}
if pending == "keep":
    pending = "set:" + old["pending_config_release_id"] if old.get("pending_config_release_id") else "clear"
if pending.startswith("set:"):
    data["pending_config_release_id"] = pending[4:]
if phase != "ready":
    if started == "empty":
        data["started_services"] = []
    elif isinstance(old.get("started_services"), list):
        data["started_services"] = old["started_services"]
    # 手工恢复后交接来的数据库：续跑时仍要核对新消费者读取它们，随服务列表一起保留，写回 ready 时一并清除
    if isinstance(old.get("handed_over_databases"), list):
        data["handed_over_databases"] = old["handed_over_databases"]
d = os.path.dirname(path)
fd, tmp = tempfile.mkstemp(dir=d)
with os.fdopen(fd, "w") as f:
    json.dump(data, f, ensure_ascii=False, indent=1); f.flush(); os.fsync(f.fileno())
os.replace(tmp, path)
PY
  if [ "$1" = deploying ]; then OPERATION_STARTED=1; fi
}
state_get() {  # state_get <field>
  $PYTHON_BIN - "$STATE_FILE" "$1" <<'PY'
import json, sys
try:
    value = json.load(open(sys.argv[1]))[sys.argv[2]]
    print(",".join(value) if isinstance(value, list) else value or "")
except Exception:
    print("")
PY
}

state_has_started() {
  $PYTHON_BIN - "$STATE_FILE" <<'PY'
import json, sys
try:
    sys.exit(0 if "started_services" in json.load(open(sys.argv[1])) else 1)
except Exception:
    sys.exit(1)
PY
}

services_add() {  # 每批 up 之前，在同一把外层部署锁内原子并入待恢复列表
  [ "$#" -gt 0 ] || return 0
  $PYTHON_BIN - "$STATE_FILE" "$@" <<'PY'
import json, os, sys, tempfile
path = sys.argv[1]
data = json.load(open(path, encoding="utf-8"))
started = data.setdefault("started_services", [])
if not isinstance(started, list):
    raise SystemExit("started_services 不是列表")
for service in sys.argv[2:]:
    if service not in started:
        started.append(service)
data["updated_at"] = __import__("datetime").datetime.now().isoformat(timespec="seconds")
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
with os.fdopen(fd, "w") as handle:
    json.dump(data, handle, ensure_ascii=False, indent=1); handle.flush(); os.fsync(handle.fileno())
os.replace(tmp, path)
PY
}

lock_run() { exec 9>"$LOCK_FILE"; flock -n 9 || die "另一发布进程持有锁（§8.1）"; }

on_exit() {  # 只收尾本次已经开始的变更，不修改预检拒绝时的成功状态
  local status=$?
  trap - EXIT
  rm -f "$STATE_DIR/.attu-milvus-baseline.json" || log "无法清理 Attu 临时基线"
  use_formal_app_config  # doc 16 §3.3：异常收尾如需调用容器控制接口，使用正式 env 路径
  if [ "$status" -ne 0 ] && [ "$OPERATION_STARTED" = 1 ] && [ "$(state_get phase)" = deploying ]; then
    # 失败可能发生在 leave/普通冒烟之后，保留重启时可见的标记并尽力关闭存活入口。
    mkdir -p "$CONTROL_DIR" && : > "$CONTROL_DIR/maintenance" || log "无法重建维护标记"
    local svc
    for svc in $BACKENDS; do
      if backend_running "$svc"; then
        control_call "$svc" enter >/dev/null 2>&1 || log "$svc 入口关闭未确认，请人工核验"
      fi
    done
    state_write recovery_required "$(state_get current)" "$(state_get previous)" \
      "$(state_get last_operation)：失败，需核验恢复" || log "无法记录恢复状态，请人工核对 $STATE_FILE"
  fi
  exit "$status"
}

# ---------------------------------------------------------------- 预检

check_release_snapshot() {
  $PYTHON_BIN "$MANIFEST_TOOL" load --snapshot "$RELEASES_DIR/$1" --env-file "$ENV_FILE" >/dev/null
}

load_release_snapshot() {  # 三应用身份和 Compose 同时切换，保留当前密钥/项目名
  local selected
  selected=$($PYTHON_BIN "$MANIFEST_TOOL" load --snapshot "$RELEASES_DIR/$1" --env-file "$ENV_FILE") || return 1
  local -a settings
  mapfile -t settings <<< "$selected"
  [ "${#settings[@]}" = 4 ] || return 1
  export METAWEAVE_IMAGE="${settings[0]}" NL2SQL_IMAGE="${settings[1]}" FRONTEND_IMAGE="${settings[2]}"
  COMPOSE_FILE="${settings[3]}"
}

verify_running_images() {  # verify_running_images <release_id> [--backends-only]
  $PYTHON_BIN "$MANIFEST_TOOL" verify-running --snapshot "$RELEASES_DIR/$1" \
    --env-file "$ENV_FILE" --project "$PROJECT" "${@:2}"
}

# ---------------------------------------------------------------- 基线与替换范围（doc 17 §3.3）

candidate_manifest_path() {  # 候选清单：CANDIDATE_MANIFEST，或 Compose 所在目录下的 candidate-<release_id>.json
  printf '%s' "${CANDIDATE_MANIFEST:-$(dirname "$COMPOSE_FILE")/candidate-$1.json}"
}

check_candidate() {  # check_candidate <release_id> <current>：候选结构、基线与复用镜像（§3.3、§4.1）
  # 每个应用一行：<应用> TAB <build|reuse> TAB <镜像引用>
  local rid="$1" current="$2" source_sha candidate
  source_sha=$(git -C "$(dirname "$MANIFEST_TOOL")/../.." rev-parse HEAD) || return 1
  candidate="$(candidate_manifest_path "$rid")"
  $PYTHON_BIN "$MANIFEST_TOOL" check-candidate --candidate "$candidate" --release-id "$rid" \
    --source-sha "$source_sha" --base-snapshot "$RELEASES_DIR/$current" --env-file "$ENV_FILE"
}

check_bootstrap_candidate() {  # check_bootstrap_candidate <release_id>：首次安装只接受首次安装模式的候选（§4.1）
  # bootstrap 使用三应用全量构建的候选：没有发布基线，三个镜像都是本次构建的
  local rid="$1" source_sha candidate
  source_sha=$(git -C "$(dirname "$MANIFEST_TOOL")/../.." rev-parse HEAD) || return 1
  candidate="$(candidate_manifest_path "$rid")"
  $PYTHON_BIN "$MANIFEST_TOOL" check-candidate --candidate "$candidate" --release-id "$rid" \
    --source-sha "$source_sha" --bootstrap
}

verify_running_backends() {  # verify_running_backends <release_id>：两个后端须以该快照记录的镜像在运行
  if ! verify_running_images "$1" --backends-only; then
    log "运行中的后端与 current=$1 的镜像不符、已停止、缺失或无法确认：未创建候选快照、未排空。请按现有恢复流程执行 rollback $1"
    return 1
  fi
}

compose_diff() {  # compose_diff <current>：输出 {changed,mount_files,blocked} JSON；被禁止的变化非零退出
  $PYTHON_BIN "$MANIFEST_TOOL" compose-diff --current "$RELEASES_DIR/$1" \
    --candidate "$COMPOSE_FILE" --env-file "$ENV_FILE" --project "$PROJECT"
}

preflight_existing_services() {
  local rid="$1"; shift
  $PYTHON_BIN "$MANIFEST_TOOL" preflight --snapshot "$RELEASES_DIR/$rid" \
    --env-file "$ENV_FILE" --project "$PROJECT" "$@"
}

infra_check() {  # infra_check <release_id> [数据库]：应用网络上的只读检查器（复用 smoke.py）；省略数据库时三项都查
  local rid="$1"
  local -a only=()
  [ -z "${2-}" ] || only=(--only "$2")
  $PYTHON_BIN "$MANIFEST_TOOL" infra --snapshot "$RELEASES_DIR/$rid" \
    --env-file "$ENV_FILE" --project "$PROJECT" "${only[@]}"
}

verify_mounts() {
  local rid="$1"
  $PYTHON_BIN "$MANIFEST_TOOL" mounts --snapshot "$RELEASES_DIR/$rid" \
    --env-file "$ENV_FILE" --project "$PROJECT"
}

verify_current_release() {  # 同版本只读核验：镜像、开放状态和普通请求都必须成立
  [ ! -e "$CONTROL_DIR/maintenance" ] || { log "存在维护标记"; return 1; }
  precheck_ports || return 1
  preflight_existing_services "$1" --require-open-backends || return 1
  verify_running_images "$1" || return 1
  apps_smoke public
}

check_same_version() {  # bootstrap/release 同版本不替换；失败明确提示恢复入口
  local op="$1" rid="$2" previous="$3"
  if load_release_snapshot "$rid" && verify_current_release "$rid"; then
    if [ "$op" != bootstrap ] || prepare_neo4j_plugin "$rid" check; then
      log "$op 同版本核验通过，版本引用不变"
      return 0
    fi
  fi
  state_write recovery_required "$rid" "$previous" "$op $rid 核验失败" || return 1
  log "现场核验失败，请执行 rollback $rid 恢复"
  return 1
}

precheck_ports() {
  $PYTHON_BIN "$MANIFEST_TOOL" ports --project "$PROJECT"
}

snapshot_release() {  # CI 身份 + 非敏感配置；全部核验后原子发布目录
  local rid="$1" source_sha candidate
  source_sha=$(git -C "$(dirname "$MANIFEST_TOOL")/../.." rev-parse HEAD) || return 1
  candidate="${CANDIDATE_MANIFEST:-$(dirname "$COMPOSE_FILE")/candidate-$rid.json}"
  $PYTHON_BIN "$MANIFEST_TOOL" snapshot --release-id "$rid" --source-sha "$source_sha" \
    --candidate "$candidate" --compose-file "$COMPOSE_FILE" --env-file "$ENV_FILE" \
    --project "$PROJECT" --releases-dir "$RELEASES_DIR"
}

# ---------------------------------------------------------------- 后端 env（doc 16 §3）

valid_release_id() { [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; }

formal_env_file() { printf '%s/config/%s.env' "$DEPLOY_ROOT" "$1"; }

raw_env_value() {  # raw_env_value <文件> <变量名>：每行按第一个 = 分隔，其后直到行末都是值
  awk -v key="$2" 'index($0, key "=") == 1 { print substr($0, length(key) + 2); exit }' "$1"
}

use_candidate_app_config() {  # 仅 release 的目标配置预检、创建候选容器与验收阶段
  export METAWEAVE_ENV_FILE="$CANDIDATE_APP_CONFIG_DIR/metaweave.env"
  export NL2SQL_ENV_FILE="$CANDIDATE_APP_CONFIG_DIR/nl2sql.env"
}

use_formal_app_config() {  # 排空旧容器、所有恢复分支与其余命令：Compose 与文件操作共用这一组路径
  export METAWEAVE_ENV_FILE="$(formal_env_file metaweave)"
  export NL2SQL_ENV_FILE="$(formal_env_file nl2sql)"
}

check_candidate_app_config() {  # 候选目录必须属于本次发布，并包含两份仅属主可读写的文件
  local rid="$1" want svc
  want="$DEPLOY_ROOT/config/.pending/$rid"
  [ -n "$CANDIDATE_APP_CONFIG_DIR" ] \
    || die "release 需要 CANDIDATE_APP_CONFIG_DIR（doc 16 §3.2）：缺少候选配置，不发布"
  [ "$CANDIDATE_APP_CONFIG_DIR" = "$want" ] \
    || die "候选配置目录不属于本次发布：需要 $want，实际为 $CANDIDATE_APP_CONFIG_DIR"
  for svc in $BACKENDS; do
    [ -f "$want/$svc.env" ] || die "候选配置缺少 $svc.env：$want"
    [ "$(stat -c %a "$want/$svc.env")" = 600 ] \
      || die "候选配置 $svc.env 必须仅属主可读写（0600）：$want"
  done
  CANDIDATE_RID="$rid"
}

check_raw_env_format() {  # 快照里的两个后端必须用 format: raw 读取 env_file（doc 16 §3.2、§3.3）
  local file="$1"
  $PYTHON_BIN - "$file" $BACKENDS <<'PY' || { log "Compose 快照未按 format: raw 读取后端 env_file，停止：$file"; return 1; }
import re, sys

path, *services = sys.argv[1:]
lines = open(path, encoding="utf-8").read().splitlines()


def uses_raw(service):
    start = next(
        (
            i
            for i, line in enumerate(lines)
            if re.match(rf"^  {re.escape(service)}:\s*(#.*)?$", line)
        ),
        None,
    )
    if start is None:
        return False
    block = []
    for line in lines[start + 1 :]:
        if (
            line.strip()
            and not line.startswith("    ")
            and not line.lstrip().startswith("#")
        ):
            break  # 下一个服务或顶级键
        block.append(line)
    for i, line in enumerate(block):
        if not re.match(r"    env_file:\s*(#.*)?$", line):
            continue
        entries = []
        for entry in block[i + 1 :]:
            if (
                entry.strip()
                and not entry.startswith("      ")
                and not entry.lstrip().startswith("#")
            ):
                break  # env_file 之后的下一个键
            entries.append(entry)
        text = "\n".join(entries)
        return len(re.findall(r"^\s*-\s", text, re.M)) == 1 and re.search(
            r"^\s*format:\s*raw\s*(#.*)?$", text, re.M
        ) is not None
    return False


bad = [service for service in services if not uses_raw(service)]
if bad:
    print("未使用 format: raw 的后端：" + "、".join(bad), file=sys.stderr)
sys.exit(1 if bad else 0)
PY
}

compare_protected_app_config() {  # 候选的控制令牌与数据源加密密钥必须与正式值一致（doc 16 §4）
  local svc key
  for svc in $BACKENDS; do
    for key in DEPLOY_CONTROL_TOKEN SOURCE_CREDENTIAL_KEY; do
      if [ -z "$(raw_env_value "$CANDIDATE_APP_CONFIG_DIR/$svc.env" "$key")" ] || [ "$(raw_env_value "$CANDIDATE_APP_CONFIG_DIR/$svc.env" "$key")" != "$(raw_env_value "$(formal_env_file "$svc")" "$key")" ]; then
        # 旧容器的排空和 apps_smoke 依赖正式令牌；密钥变了就解不开已登记的数据源凭据
        log "$svc 的 $key 与正式配置不一致或无法确认，拒绝发布"
        return 1
      fi
    done
  done
}

check_shared_credential_key() {  # check_shared_credential_key <metaweave.env> <nl2sql.env>
  # doc 16 §2、§4：两个服务使用同一把数据源加密密钥，否则 NL2SQL 解不开 MetaWeave 登记的数据源凭据。
  # 各服务在目标配置预检里只能看到自己的值，所以两个服务之间是否一致在这里比较；日志只报结果。
  local metaweave_key nl2sql_key
  metaweave_key=$(raw_env_value "$1" SOURCE_CREDENTIAL_KEY)
  nl2sql_key=$(raw_env_value "$2" SOURCE_CREDENTIAL_KEY)
  if [ -z "$metaweave_key" ] || [ "$metaweave_key" != "$nl2sql_key" ]; then
    log "两个服务的 SOURCE_CREDENTIAL_KEY 缺失或不一致，拒绝继续（doc 16 §2）"
    return 1
  fi
}

config_changes() {  # config_changes <service>：候选 raw env 相对正式 env 的变化，只含变量名；无变化时输出"无变化"
  # doc 17 §3.3：raw 规则按 KEY=VALUE 映射比较，值保留等号后的首尾空格；这份输出同时决定后端是否替换
  $PYTHON_BIN - "$1" "$CANDIDATE_APP_CONFIG_DIR/$1.env" "$(formal_env_file "$1")" <<'PY' || return 1
import sys

service, candidate, formal = sys.argv[1:4]


def load(path):
    values = {}
    for line in open(path, encoding="utf-8").read().split("\n"):
        key, sep, value = line.partition("=")  # raw 规则：第一个 = 之后直到行末都是值
        if sep and not key.startswith("#"):
            values[key] = value
    return values


new, old = load(candidate), load(formal)
added = sorted(key for key in new if key not in old)
changed = sorted(key for key in new if key in old and new[key] != old[key])
removed = sorted(key for key in old if key not in new)
parts = [
    f"{label} {'、'.join(names)}"
    for label, names in (("新增", added), ("修改", changed), ("删除", removed))
    if names
]
print("；".join(parts) if parts else "无变化")
PY
}

promote_app_config() {  # 验收通过后更新正式配置（doc 16 §3.2 第 4 步）；调用方负责失败后的恢复
  local rid="$1" svc backup tmp
  backup="$CANDIDATE_APP_CONFIG_DIR/previous"
  mkdir -m 0700 "$backup" || return 1
  for svc in $BACKENDS; do
    install -m 0600 "$(formal_env_file "$svc")" "$backup/$svc.env" || return 1
  done
  sync -f "$backup" || return 1  # 备份落盘之后才开始替换
  state_write deploying "$(state_get current)" "$(state_get previous)" \
    "$(state_get last_operation)" --pending "$rid" || return 1
  for svc in $BACKENDS; do
    tmp="$(formal_env_file "$svc").new-$rid"
    install -m 0600 "$CANDIDATE_APP_CONFIG_DIR/$svc.env" "$tmp" || return 1
    sync -f "$tmp" || return 1
    mv -f -- "$tmp" "$(formal_env_file "$svc")" || return 1  # 同目录改名：单文件原子替换
  done
  return 0
}

replace_formal_app_config() {  # 用登记的备份（<候选目录>/previous）整组替换两份正式 env
  local backup="$1" svc tmp rid="${1%/previous}"
  rid="${rid##*/}"
  # 先核对整组备份，通过后才开始改写：缺任何一份或读不了时，两份正式文件都保持原样（doc 16 §3.3）
  for svc in $BACKENDS; do
    { [ -f "$backup/$svc.env" ] && [ -r "$backup/$svc.env" ]; } \
      || { log "登记的备份不完整或不可读，缺 $svc.env；两份正式文件均未改动：$backup"; return 1; }
  done
  for svc in $BACKENDS; do
    tmp="$(formal_env_file "$svc").restore-$rid"
    install -m 0600 "$backup/$svc.env" "$tmp" || return 1
    mv -f -- "$tmp" "$(formal_env_file "$svc")" || return 1
  done
  return 0
}

remove_app_config_temps() {  # 只清理本脚本自己命名的临时文件（<服务>.env.new-*、.restore-*）
  local svc
  for svc in $BACKENDS; do
    rm -f -- "$(formal_env_file "$svc").new-"* "$(formal_env_file "$svc").restore-"*
  done
}

cleanup_candidate_app_config() {  # 候选目录通过归属核对（CANDIDATE_RID 非空）后才允许删除
  if [ -n "$CANDIDATE_RID" ] && valid_release_id "$CANDIDATE_RID" \
    && [ "$CANDIDATE_APP_CONFIG_DIR" = "$DEPLOY_ROOT/config/.pending/$CANDIDATE_RID" ]; then
    rm -rf -- "$CANDIDATE_APP_CONFIG_DIR"
  fi
}

# ---------------------------------------------------------------- 控制与排空（§7.5）

control_call() {  # control_call <service> <enter|state|leave>
  local svc="$1" op="$2" port path_prefix method=GET
  case "$svc" in metaweave) port=8001; path_prefix=/api/_deploy ;; nl2sql) port=8008; path_prefix=/api/v2/_deploy ;; *) die "未知服务 $svc" ;; esac
  [ "$op" = "enter" ] || [ "$op" = "leave" ] && method=POST
  compose exec -T "$svc" sh -eu -c "
    : \"\${DEPLOY_CONTROL_TOKEN:?容器缺少 DEPLOY_CONTROL_TOKEN}\"
    if [ '$method' = POST ]; then
      printf 'X-InsightWeave-Deploy-Token: %s\n' \"\$DEPLOY_CONTROL_TOKEN\" |
        $CURL_BIN --noproxy '*' --fail --silent --show-error --connect-timeout 3 --max-time 10 --header @- -X POST http://127.0.0.1:$port$path_prefix/$op
    else
      printf 'X-InsightWeave-Deploy-Token: %s\n' \"\$DEPLOY_CONTROL_TOKEN\" |
        $CURL_BIN --noproxy '*' --fail --silent --show-error --connect-timeout 3 --max-time 10 --header @- http://127.0.0.1:$port$path_prefix/$op
    fi"
}

backend_running() {  # 0=运行，1=Docker 确认不存在/退出，2=未知
  local cid status
  cid=$(compose ps --all -q "$1") || return 2
  [ -n "$cid" ] || return 1
  status=$($DOCKER_BIN inspect --format '{{.State.Running}}' "$cid") || return 2
  case "$status" in true) return 0 ;; false) return 1 ;; *) return 2 ;; esac
}

drain() {  # 写 marker → enter → 等 active==0；超时取消发布（不动容器）
  local waited=0 line active svc status had_marker=0 current previous
  local -a draining=()
  [ ! -e "$CONTROL_DIR/maintenance" ] || had_marker=1
  mkdir -p "$CONTROL_DIR"; : > "$CONTROL_DIR/maintenance"
  for svc in $BACKENDS; do
    if backend_running "$svc"; then
      control_call "$svc" enter >/dev/null || return 1
      draining+=("$svc")
    else
      status=$?
      [ "$status" = 1 ] || { log "无法确认 $svc 运行状态，取消替换"; return 1; }
    fi
  done
  while :; do
    local ok=1
    for svc in "${draining[@]}"; do
      line=$(control_call "$svc" state) || { log "$svc 控制状态读取失败"; return 1; }
      active=$(printf '%s' "$line" | $PYTHON_BIN "$MANIFEST_TOOL" active) || return 1
      [ "$active" = 0 ] || ok=0
    done
    [ "$ok" = 1 ] && { MAINTENANCE_DONE_AT=$(date -u +%s); log "排空完成（${waited}s）"; return 0; }
    waited=$((waited+2)); [ "$waited" -ge "$DRAIN_TIMEOUT" ] && break
    sleep 2
  done
  printf '[deploy] 排空超时（%ss）：未替换任何容器\n' "$DRAIN_TIMEOUT" >&2
  current=$(state_get current); previous=$(state_get previous)
  # 原先已经维护的未知现场继续保持关闭；正常发布取消后须核验旧版本才可恢复 ready。
  # （调用 drain 时一律已是正式 env，见 cmd_release、cmd_bootstrap、cmd_rollback）
  if [ "$had_marker" = 0 ] && [ -n "$current" ] \
     && [ -z "$(state_get started_services)" ] && [ -z "$(state_get pending_config_release_id)" ] \
     && undrain && load_release_snapshot "$current" && verify_current_release "$current"; then
    state_write ready "$current" "$previous" "排空超时，原版本已核验恢复" || return 1
  else
    : > "$CONTROL_DIR/maintenance"
    for svc in "${draining[@]}"; do control_call "$svc" enter >/dev/null 2>&1 || true; done
    state_write recovery_required "$current" "$previous" "排空超时，现场未确认恢复" || return 1
  fi
  return 1
}
undrain() {  # 成功路径收尾：移除 marker → 两个后端 leave（§7.4 成功边界）
  rm -f "$CONTROL_DIR/maintenance" || return 1
  for svc in $BACKENDS; do control_call "$svc" leave >/dev/null || return 1; done
}

# ---------------------------------------------------------------- 应用替换/恢复

frontend_image_state() {  # frontend_image_state <目标镜像引用>（doc 17 §3.3）
  # 0=容器在运行且镜像引用、实际 image ID 都是目标；1=已确认未运行或不一致；2=无法确认
  local want="$1" running image actual expected
  running=$(compose ps --status running -q frontend 2>/dev/null) || return 2
  [ -n "$running" ] || return 1
  image=$($DOCKER_BIN inspect --format '{{.Config.Image}}' "$running") || return 2
  actual=$($DOCKER_BIN inspect --format '{{.Image}}' "$running") || return 2
  expected=$($DOCKER_BIN image inspect --format '{{.Id}}' "$want") || return 2
  [ "$image" = "$want" ] && [ "$actual" = "$expected" ]
}

frontend_reload() {  # 保留容器时刷新代理解析（§4.1）
  compose exec -T frontend nginx -t >/dev/null 2>&1 || return 1
  compose exec -T frontend nginx -s reload >/dev/null 2>&1
}

contains_service() { local wanted="$1"; shift; [[ " $* " == *" $wanted "* ]]; }

direct_consumers() {
  case "$1" in
    postgres) printf '%s\n' metaweave nl2sql ;;
    neo4j) printf '%s\n' metaweave nl2sql ;;
    milvus) printf '%s\n' metaweave nl2sql attu ;;
  esac
}

running_image_id() {
  local cid
  cid=$(compose ps -q "$1") || return 1
  [ -n "$cid" ] || return 1
  $DOCKER_BIN inspect --format '{{.Image}}' "$cid"
}

control_token() {  # 控制令牌：正式配置里的值，调试时取调用方环境
  local token
  token=$(grep -h '^DEPLOY_CONTROL_TOKEN=' "$DEPLOY_ROOT"/config/*.env 2>/dev/null | head -1 | cut -d= -f2-)
  [ -n "$token" ] || token="${DEPLOY_CONTROL_TOKEN:-}"
  printf '%s' "$token"
}

dependency_read() {  # dependency_read <数据库> <消费者> <时限秒> [healthy 后时点] [rebuilt]
  # 消费者已重建时传 rebuilt：没有已登记的数据源就改在它的新容器里用已有的只读检查器核对目标库。
  # 读取在消费者自己的容器里发出，不经过可能尚未启动的前端（见 dependency_read.py）。
  local db="$1" consumer="$2" limit="$3" healthy_after="${4-}"
  local -a rebuilt=()
  [ "${5-}" != rebuilt ] || rebuilt=(--rebuilt)
  DEPLOY_CONTROL_TOKEN="$(control_token)" $PYTHON_BIN "$(dirname "$BASH_SOURCE")/dependency_read.py" read \
    --compose-file "$COMPOSE_FILE" --env-file "$ENV_FILE" --project "$PROJECT" \
    --database "$db" --consumer "$consumer" --timeout "$limit" \
    --healthy-after "$healthy_after" --baseline "$STATE_DIR/.attu-milvus-baseline.json" "${rebuilt[@]}"
}

prepare_attu_baseline() {
  DEPLOY_CONTROL_TOKEN="$(control_token)" $PYTHON_BIN "$(dirname "$BASH_SOURCE")/dependency_read.py" prepare-attu \
    --compose-file "$COMPOSE_FILE" --env-file "$ENV_FILE" --project "$PROJECT" \
    --baseline "$STATE_DIR/.attu-milvus-baseline.json"
}

SOURCE_PROBE=""  # 进入维护前对保留的 NL2SQL 的一次探测结果：usable <数据源> / unusable <原因> / unknown
probe_readable_source() {  # 用保留的 NL2SQL 旧进程自己的 readiness 探测它现在读不读得到两个知识库；每次计划只探测一次
  # doc 17.1 §3.2：数据源列表里的字段只说明有过发布运行，readiness 对没有成功且当前发布记录的源会在读目标数据库
  # 之前返回。所以保留与否只看旧进程现在的 readiness 结果，它和切换后的首次读取是同一个判定，只是不要求结果新鲜。
  # 须直接调用（不能放在 $() 里，否则赋值留在子 shell）。
  local answer
  [ -n "$SOURCE_PROBE" ] || {
    answer=$(DEPLOY_CONTROL_TOKEN="$(control_token)" $PYTHON_BIN "$(dirname "$BASH_SOURCE")/dependency_read.py" usable-source \
      --compose-file "$COMPOSE_FILE" --env-file "$ENV_FILE" --project "$PROJECT" 2>/dev/null) || answer=unknown
    SOURCE_PROBE="${answer:-unknown}"
  }
}

wait_for_fresh_readiness() {  # 保留的 NL2SQL：等它进程里旧的 readiness 成功结果缓存必然过期之后再读取
  # 实测规则的等待秒数（Neo4j 13 秒、Milvus 3 秒）不一定覆盖 30 秒的缓存；不等的话可能拿回切换之前的旧结果，
  # 把证据不足当成依赖故障。维护开始后只有带控制令牌的读取能触发 readiness。
  # 下限取排空完成与上一次成功读取保留 NL2SQL 的完成时点中较晚的一个：同一批依次重建 Milvus、Neo4j 时，
  # 第二次读取若只按排空时点算，会读到第一次读取写入的缓存，它早于后一个数据库的切换。
  # 只等剩余的时间，不在各库重复固定等待。
  local elapsed remaining floor
  [ "$MAINTENANCE_DONE_AT" -gt 0 ] || { log "无法确认排空完成的时点，保留的 NL2SQL 的读取无法保证新鲜"; return 1; }
  floor="$MAINTENANCE_DONE_AT"
  [ "$floor" -ge "$NL2SQL_READ_DONE_AT" ] || floor="$NL2SQL_READ_DONE_AT"
  elapsed=$(( $(date -u +%s) - floor ))
  remaining=$((READINESS_CACHE_SECONDS - elapsed))
  [ "$remaining" -le 0 ] || { log "等待 ${remaining}s，让保留的 NL2SQL 进程里旧的 readiness 结果过期"; sleep "$remaining"; }
}

no_readable_source() {  # 保留的 NL2SQL 现在经 readiness 读不到知识库（或探测本身失败）：保留它就无法证明能读取
  probe_readable_source
  case "$SOURCE_PROBE" in usable\ *) return 1 ;; esac
  return 0
}

plan_consumer_links() {  # plan_consumer_links <replace 数组名>；维护前确定联动范围与保留读取
  local -n selected=$1
  local db consumer image rule_db rule_consumer rule_image wait limit entry actual found
  RETAINED_READS=()
  SOURCE_PROBE=""
  for db in $DATABASES; do
    contains_service "$db" "${selected[@]}" || continue
    while read -r consumer; do
      [ -n "$consumer" ] || continue
      contains_service "$consumer" "${selected[@]}" && continue
      found=0
      while IFS='|' read -r rule_db rule_consumer rule_image wait limit entry; do
        [ "$rule_db" = "$db" ] && [ "$rule_consumer" = "$consumer" ] || continue
        actual=$(running_image_id "$consumer" 2>/dev/null || true)
        if [ "$actual" != "$rule_image" ]; then
          selected+=("$consumer")
          log "计划 $consumer：联动重建；$db 保留规则的镜像 ID 不匹配（实际 ${actual:-缺失}）"
        elif [ "$consumer" = nl2sql ] && no_readable_source; then
          # doc 17.1 §3.2：NL2SQL 的首读走它自己的 readiness。进入维护前已经用同一个判定探测过：
          # 旧进程现在读不到知识库（没有已登记的数据源、源停用、只有失败的发布记录、目标数据库现在读不到，
          # 或探测本身失败），保留它就无法证明能读取。保守地联动重建，重建后在新容器里核对目标库。
          selected+=("$consumer")
          log "计划 $consumer：联动重建；保留的 $consumer 现在经 readiness 读不到知识库（${SOURCE_PROBE}），无法证明它能读取，重建后在新容器内核对 $db"
        else
          RETAINED_READS+=("$db|$consumer|$wait|$limit|$entry|$rule_image")
          log "计划 $consumer：在 $db 重建后保留，healthy 后等待 ${wait}s，首读时限 ${limit}s（$entry）"
        fi
        found=1
        break
      done <<< "$RETENTION_RULES"
      if [ "$found" = 0 ]; then
        selected+=("$consumer")
        log "计划 $consumer：联动重建；没有 $db / $consumer 的适用首读实测"
      fi
    done < <(direct_consumers "$db")
  done
}

prepare_retained_attu() {  # 为计划保留的 Attu 采集基线；结果记在 ATTU_BASELINE_STATE（empty 或 nonempty）
  local row consumer
  ATTU_BASELINE_STATE=""
  for row in "${RETAINED_READS[@]}"; do
    IFS='|' read -r _ consumer _ _ _ _ <<< "$row"
    [ "$consumer" = attu ] || continue
    ATTU_BASELINE_STATE=$(prepare_attu_baseline) || return 1
    return 0
  done
  return 0
}

link_attu_when_baseline_empty() {  # link_attu_when_baseline_empty <replace 数组名>：空基线证明不了旧 Attu 的连接，把它并入本次联动
  # doc 17.1 §3.2：Attu 对未知的 clientId 也返回空列表，空基线无法证明保留的旧连接仍读取目标库。
  # 在写 deploying 之前更新最终计划和日志；重建后的 Attu 重新建立连接，正常的空集合列表可以通过。
  local -n target=$1
  local row consumer
  local -a kept=()
  [ "$ATTU_BASELINE_STATE" = empty ] || return 0
  contains_service attu "${target[@]}" || target+=(attu)
  for row in "${RETAINED_READS[@]}"; do
    IFS='|' read -r _ consumer _ _ _ _ <<< "$row"
    [ "$consumer" = attu ] || kept+=("$row")
  done
  RETAINED_READS=("${kept[@]}")
  log "计划 attu：联动重建；Attu 基线是空列表，无法证明保留的旧连接仍读取目标库，重建后重新建立连接"
  log "最终替换范围：${target[*]}"
}

up_batch() {
  services_add "$@" || return 1
  compose up -d --no-deps --no-build --pull never --force-recreate "$@" >/dev/null
}

bring_up_database() {
  local svc="$1" target old timeout
  target=$($PYTHON_BIN "$MANIFEST_TOOL" stop-timeout --compose-file "$COMPOSE_FILE" \
    --env-file "$ENV_FILE" --project "$PROJECT" --service "$svc") || return 1
  local -a timeout_args=()
  if [ -n "$target" ]; then
    old=$($DOCKER_BIN inspect --format '{{.Config.StopTimeout}}' "$(compose ps --all -q "$svc")" 2>/dev/null || printf '1')
    [[ "$old" =~ ^[0-9]+$ ]] || old=1
    timeout=$((target > old ? target : old))
    timeout_args=(--timeout "$timeout")
  fi
  services_add "$svc" || return 1
  compose up -d --no-deps --no-build --pull never --force-recreate \
    "${timeout_args[@]}" "$svc" >/dev/null || return 1
  wait_healthy "$svc" || return 1
  DB_HEALTHY_AFTER["$svc"]=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
}

validate_database() {
  local rid="$1" db="$2" row consumer wait limit entry image
  infra_check "$rid" || return 1
  for row in "${RETAINED_READS[@]}"; do
    IFS='|' read -r _ consumer wait limit entry image <<< "$row"
    [[ "$row" == "$db|"* ]] || continue
    sleep "$wait"
    if [ "$consumer" = nl2sql ]; then
      wait_for_fresh_readiness || return 1
      dependency_read "$db" "$consumer" "$limit" "${DB_HEALTHY_AFTER[$db]}" || {
        log "$db / $consumer 首次依赖读取失败（镜像 $image，入口 $entry）"
        return 1
      }
      # 这次读取若 ready，结果会被进程重新缓存 30 秒：后面再读保留的 NL2SQL，要等到它过期
      NL2SQL_READ_DONE_AT=$(date -u +%s)
    elif ! dependency_read "$db" "$consumer" "$limit" "${DB_HEALTHY_AFTER[$db]}"; then
      log "$db / $consumer 首次依赖读取失败（镜像 $image，入口 $entry）"
      return 1
    fi
  done
}

bring_up_services() {  # bring_up_services <目标 release_id> <服务...>
  local rid="$1"; shift
  local svc frontend_replace=0 backend_replaced=0
  local -a backends=()
  for svc in $DATABASES; do
    if contains_service "$svc" "$@"; then
      bring_up_database "$svc" || return 1
      validate_database "$rid" "$svc" || return 1
    fi
  done
  for svc in "$@"; do
    case "$svc" in
      metaweave|nl2sql|attu|postgres|milvus|neo4j) ;;
      frontend) frontend_replace=1 ;;
      *) log "未知服务：$svc"; return 1 ;;
    esac
  done
  for svc in metaweave nl2sql attu; do
    contains_service "$svc" "$@" && backends+=("$svc")
  done
  if [ "${#backends[@]}" -gt 0 ]; then
    up_batch "${backends[@]}" || return 1
    wait_healthy "${backends[@]}" || return 1
    [[ " ${backends[*]} " == *attu* && " ${backends[*]} " != *metaweave* && " ${backends[*]} " != *nl2sql* ]] || backend_replaced=1
  fi
  if [ "$frontend_replace" = 1 ]; then
    up_batch frontend || return 1
  elif [ "$backend_replaced" = 1 ]; then
    frontend_reload || return 1
    log "frontend 容器保留，已 nginx reload"
  fi
  wait_healthy frontend || return 1
  verify_mounts "$rid" || return 1
}

wait_healthy() {
  # return 1 而非 die：由调用侧决定是退出（bootstrap/set -e）还是恢复（release/||）
  local svc i
  for svc in "$@"; do
    for i in $(seq 1 60); do
      [ "$($DOCKER_BIN inspect --format '{{.State.Health.Status}}' "$(compose ps -q "$svc" | head -1)" 2>/dev/null || true)" = "healthy" ] && break
      sleep 3
    done
    [ "$($DOCKER_BIN inspect --format '{{.State.Health.Status}}' "$(compose ps -q "$svc" | head -1)" 2>/dev/null || true)" = "healthy" ] \
      || { log "$svc 未达 healthy"; return 1; }
  done
}

# ---------------------------------------------------------------- 冒烟（两阶段，§7.4）

apps_smoke() {  # apps_smoke <public|maintenance>
  local mode="$1" token
  token=$(grep -h '^DEPLOY_CONTROL_TOKEN=' "$DEPLOY_ROOT"/config/*.env 2>/dev/null | head -1 | cut -d= -f2-)
  [ -n "$token" ] || token="${DEPLOY_CONTROL_TOKEN:-}"
  if [ "$mode" = maintenance ]; then
    [ -n "$token" ] || die "maintenance 冒烟缺少令牌（config/*.env 或 DEPLOY_CONTROL_TOKEN）"
    DEPLOY_CONTROL_TOKEN="$token" $PYTHON_BIN "$(dirname "$BASH_SOURCE")/smoke.py" --scope apps --mode maintenance
  else
    env -u DEPLOY_CONTROL_TOKEN $PYTHON_BIN "$(dirname "$BASH_SOURCE")/smoke.py" --scope apps --mode public
  fi
}

# ---------------------------------------------------------------- bootstrap（§6）

prepare_neo4j_plugin() {  # prepare_neo4j_plugin <已核验的 release_id> [prepare|check]
  local rid="$1" mode="${2:-prepare}" img cid running mounted vol
  vol=$($PYTHON_BIN "$MANIFEST_TOOL" plugin-volume --compose-file "$COMPOSE_FILE" \
    --env-file "$ENV_FILE" --project "$PROJECT") || return 1
  local mount="type=volume,source=$vol,target=/plugins,volume-nocopy"
  local -a user_args=()
  # 快照已与当前 Compose/env 对齐，避免再次手工解析带引号或被环境覆盖的 env 值。
  img=$($PYTHON_BIN - "$RELEASES_DIR/$rid/manifest.json" <<'PY'
import json, sys
print(json.load(open(sys.argv[1]))["upstream_images"]["NEO4J_IMAGE"])
PY
  ) || return 1
  cid=$(compose ps --all -q neo4j) || return 1
  if [ -n "$cid" ]; then
    running=$($DOCKER_BIN inspect --format '{{.State.Running}}' "$cid") || return 1
    case "$running" in
      true)
        mounted=$($DOCKER_BIN inspect --format '{{range .Mounts}}{{if eq .Destination "/plugins"}}{{.Type}}:{{.Name}}{{end}}{{end}}' "$cid") || return 1
        [ "$mounted" = "volume:$vol" ] || { log "Neo4j /plugins 挂载与预期不符"; return 1; }
        mode=check ;;
      false) : ;;
      *) log "无法确认 Neo4j 运行状态，不准备插件"; return 1 ;;
    esac
  fi
  case "$mode" in
    check)
      $DOCKER_BIN volume inspect "$vol" >/dev/null || return 1
      mount+=",readonly"
      user_args=(--user 7474:7474) ;;
    prepare)
      $DOCKER_BIN volume create "$vol" >/dev/null || return 1 ;;
    *) log "未知 APOC 准备模式：$mode"; return 1 ;;
  esac
  $DOCKER_BIN run --rm --pull never --network none --entrypoint sh \
    "${user_args[@]}" --mount "$mount" "$img" -c '
      set -eu
      mode=$1; jar=/plugins/apoc.jar
      fail() { echo "[deploy] APOC: $*" >&2; exit 1; }
      set -- /var/lib/neo4j/labs/apoc-*-core.jar
      [ "$#" = 1 ] && [ -f "$1" ] && [ -r "$1" ] || fail "固定镜像中的源 JAR 缺失、不可读或不唯一"
      src=$1
      expected=$(sha256sum "$src"); expected=${expected%% *}
      count=0
      for candidate in /plugins/* /plugins/.[!.]* /plugins/..?*; do
        [ -e "$candidate" ] || [ -L "$candidate" ] || continue
        case "${candidate##*/}" in
          *[Aa][Pp][Oo][Cc]*.[Jj][Aa][Rr]) count=$((count+1)); found=$candidate ;;
        esac
      done
      if [ "$count" != 0 ]; then
        [ "$count" = 1 ] && [ "$found" = "$jar" ] && [ -f "$jar" ] && [ ! -L "$jar" ] && [ -r "$jar" ] \
          || fail "插件卷有重复或未知的 APOC JAR，保留原文件"
        actual=$(sha256sum "$jar"); actual=${actual%% *}
        [ "$actual" = "$expected" ] || fail "已有 apoc.jar SHA256 不一致，保留原文件"
        echo "[deploy] APOC 已核验，保留原文件 SHA256=$expected"
        exit 0
      fi
      [ "$mode" = prepare ] || fail "运行中或只读核验的插件卷缺少 apoc.jar"
      tmp=$(mktemp /plugins/.apoc.XXXXXX)
      trap '\''rm -f "$tmp"'\'' EXIT
      trap '\''exit 1'\'' HUP INT TERM
      cp "$src" "$tmp"
      chmod 0644 "$tmp"
      actual=$(sha256sum "$tmp"); actual=${actual%% *}
      [ "$actual" = "$expected" ] || fail "临时 JAR SHA256 不一致"
      [ ! -e "$jar" ] && [ ! -L "$jar" ] || fail "目标文件已出现，拒绝覆盖"
      mv "$tmp" "$jar"
      trap - EXIT
      echo "[deploy] APOC 已离线准备 SHA256=$expected"
    ' apoc-plugin "$mode" || { log "APOC 插件准备/核验失败（13.1 §2.2）"; return 1; }
}

cmd_bootstrap() {
  local rid="$1" phase current previous
  phase=$(state_get phase); current=$(state_get current)
  previous=$(state_get previous)
  if [ -n "$current" ]; then
    [ "$phase" = ready ] || die "非 ready 且已有 current：请用 rollback 恢复（§7.3.1）"
    if [ "$current" = "$rid" ]; then
      check_same_version bootstrap "$rid" "$previous"; return $?
    fi
    die "已有 current=$current：新版本请用 release（§7.3.1）"
  fi
  # doc 17 §4.1：首次安装用三应用全量构建的候选。普通发布的候选带着基线和复用的镜像，不能借 bootstrap
  # 绕过 release 的基线核验；在创建快照、初始化和维护之前拒绝。
  check_bootstrap_candidate "$rid" || return 1
  snapshot_release "$rid" || return 1
  load_release_snapshot "$rid" || return 1
  # doc 16 §3.2：bootstrap 登记的快照就是此后每次 release 的 current 基线，必须按 format: raw 读取后端 env，
  # 否则基线一旦登记，之后的 release 全部被拒绝。
  check_raw_env_format "$COMPOSE_FILE" || return 1
  precheck_ports || return 1
  # doc 16 §2、§4：全新开发栈和重新初始化都在这里经过（§4.1 第 3 步已把候选文件装到正式路径），
  # 两个后端的数据源加密密钥必须非空且一致，在任何变更之前核对。
  check_shared_credential_key "$(formal_env_file metaweave)" "$(formal_env_file nl2sql)" || return 1
  state_write deploying "" "" "bootstrap $rid"        # §7.3.1：任何变更前记录
  # 首次启动也先写维护标记；重试只排空 Docker 确认仍在运行的后端。
  drain
  prepare_neo4j_plugin "$rid"
  compose up -d postgres neo4j milvus >/dev/null
  wait_healthy postgres neo4j milvus
  compose exec -T postgres bash /docker-entrypoint-initdb.d/01-create-databases.sh >/dev/null  # 幂等重入（§6.1）
  compose up -d --no-deps metaweave nl2sql >/dev/null; wait_healthy metaweave nl2sql
  compose exec -T metaweave python /app/deploy/scripts/init_platform.py metaweave --mode initialize
  compose exec -T nl2sql   python /app/deploy/scripts/init_platform.py nl2sql   --mode initialize
  compose exec -T metaweave python /app/deploy/scripts/init_platform.py milvus   --mode initialize
  compose up -d attu >/dev/null; wait_healthy attu
  # 首次安装此时才有目标库/表和四项上游，初始化前不执行完整依赖检查。
  preflight_existing_services "$rid" || return 1
  compose up -d --no-deps frontend >/dev/null; wait_healthy frontend
  apps_smoke maintenance
  undrain
  apps_smoke public
  verify_running_images "$rid" || return 1
  state_write ready "$rid" "" "bootstrap $rid"
  log "bootstrap 完成：current=$rid"
}

# ---------------------------------------------------------------- release（§7.1/§7.4）

release_without_replacement() {  # release_without_replacement <release_id> <current> <previous>（doc 17 §3.3）
  # 没有容器需要替换的发布：不进入维护、不排空、不改正式配置，只做只读验收后登记新版本。
  # 验收失败时不推进版本引用，现场与进入发布之前完全相同。
  local rid="$1" current="$2" previous="$3"
  log "没有容器需要替换：只读验收后登记新版本"
  if ! verify_running_images "$rid" || ! apps_smoke public; then
    log "零变更发布的验收失败：current 保持 $current，现场未改动"
    return 1
  fi
  state_write ready "$rid" "$previous" "release $rid（无容器替换）" || return 1
  cleanup_candidate_app_config
  log "发布完成（无容器替换）：current=$rid previous=${previous:-无}"
  return 0
}

validate_rebuilt_reads() {  # validate_rebuilt_reads <本轮重建的服务...>；也覆盖手工恢复后交接来的数据库
  # 消费者在本次切换中都已重建：读取由新进程发出，在开放入口之前完成。
  local db consumer handed
  handed="$(state_get handed_over_databases)"; handed="${handed//,/ }"
  for db in $DATABASES; do
    contains_service "$db" "$@" || contains_service "$db" $handed || continue
    while read -r consumer; do
      [ -n "$consumer" ] || continue
      contains_service "$consumer" "$@" || continue
      case "$db/$consumer" in
        milvus/attu) prepare_attu_baseline || return 1 ;;
      esac
      dependency_read "$db" "$consumer" 60 "${DB_HEALTHY_AFTER[$db]}" rebuilt || return 1
    done < <(direct_consumers "$db")
  done
}

recovery_services() {
  local started="$1" svc consumer
  local -a selected=()
  IFS=',' read -r -a started_array <<< "$started"
  for svc in "${started_array[@]}"; do
    [ -n "$svc" ] || continue
    contains_service "$svc" "${selected[@]}" || selected+=("$svc")
    case "$svc" in
      postgres|neo4j|milvus)
        while read -r consumer; do
          [ -n "$consumer" ] || continue
          contains_service "$consumer" "${selected[@]}" || selected+=("$consumer")
        done < <(direct_consumers "$svc")
        ;;
    esac
  done
  printf '%s\n' "${selected[@]}"
}

drifted_apps() {  # drifted_apps <release_id>：运行身份与该快照不符、缺失或无法确认的应用
  # 复用清单工具的按服务核验，与发布前的运行身份检查是同一套判断，不在脚本里另写一份
  local app
  for app in metaweave nl2sql frontend; do
    verify_running_images "$1" --only "$app" || printf '%s\n' "$app"
  done
}

recover_current() {  # recover_current <current> <previous> <operation> [返回码] [验收失败时并入恢复列表的服务...]
  local current="$1" previous="$2" operation="$3" started handed db
  local -a selected=()
  log "$operation 失败：按 current=$current 恢复"
  use_formal_app_config
  drain || return 1
  precheck_ports || return 1
  started=$(state_get started_services)
  mapfile -t selected < <(recovery_services "$started")
  local -a skip=()
  for selected_service in "${selected[@]}"; do
    case "$selected_service" in postgres|neo4j|milvus|attu) skip+=("$selected_service") ;; esac
  done
  if [ "${#skip[@]}" -gt 0 ]; then
    local skip_csv
    skip_csv=$(IFS=,; printf '%s' "${skip[*]}")
    preflight_existing_services "$current" --allow-missing-backends \
      --skip-services "$skip_csv" || return 1
  else
    preflight_existing_services "$current" --allow-missing-backends || return 1
  fi
  load_release_snapshot "$current" || return 1
  RETAINED_READS=()
  # 手工恢复后交接来的数据库早已健康，不在本轮重建：以此刻作为新消费者读取它们的时间下限，
  # readiness 的 checked_at 不得早于这些消费者重建之前（doc 17.1 §3.3）。
  handed="$(state_get handed_over_databases)"
  for db in ${handed//,/ }; do DB_HEALTHY_AFTER["$db"]=$(date -u '+%Y-%m-%dT%H:%M:%SZ'); done
  if [ "${#selected[@]}" -gt 0 ]; then
    if contains_service neo4j "${selected[@]}"; then
      prepare_neo4j_plugin "$current" check || return 1
    fi
    bring_up_services "$current" "${selected[@]}" || return 1
    validate_rebuilt_reads "${selected[@]}" || return 1
  fi
  if ! apps_smoke maintenance || ! undrain || ! apps_smoke public; then
    # doc 17.1 §3.3：第 5 个参数起是调用方给出的“验收失败时并入恢复列表的服务”，只有按运行身份限定的窄范围恢复会给出。
    # 维护冒烟、解除维护或普通冒烟失败定位不到具体服务，故障就不只在身份漂移的应用上：仍在同一把部署锁内把这些服务
    # 原子并入 started_services，下一次 rollback current 照此恢复；版本引用、待恢复的正式 env 引用和维护状态不变。
    if [ "$#" -gt 4 ]; then
      log "验收未通过，故障不只在按身份选中的应用上：把 ${*:5} 并入恢复列表，再次执行 rollback $current"
      services_add "${@:5}" || log "无法扩大恢复列表，请人工核对 $STATE_FILE"
    fi
    return 1
  fi
  verify_running_images "$current" || return 1
  state_write ready "$current" "$previous" "$operation 失败已恢复" --clear-pending || return 1
  cleanup_candidate_app_config
  rm -f "$STATE_DIR/.attu-milvus-baseline.json"
  log "原版本已恢复：current=$current"
  return "${4:-1}"
}

cmd_release() {
  local rid="$1" phase current previous changes="" config_changed=0
  local candidate_plan="" diff="" svc app action image frontend_target="" frontend_state reason
  local -a replace=() plan=()
  local -A config_change=()
  phase=$(state_get phase); current=$(state_get current); previous=$(state_get previous)
  [ "$phase" = ready ] || die "release 只接受 ready 现场（当前：${phase:-无状态}）"
  [ "$current" != "$rid" ] || die "release $rid 与当前 current 相同：应用新配置必须使用新的 release_id"
  [ ! -e "$CONTROL_DIR/maintenance" ] || die "存在维护标记：先恢复（rollback）"
  [ -z "$(state_get pending_config_release_id)" ] || die "有待恢复的配置发布（pending_config_release_id 非空）：先执行 rollback $current"
  check_candidate_app_config "$rid"
  check_release_snapshot "$current" || return 1
  candidate_plan=$(check_candidate "$rid" "$current") || return 1
  verify_running_backends "$current" || return 1
  diff=$(compose_diff "$current") || return 1
  while IFS=$'\t' read -r svc reason; do
    [ -n "$svc" ] || continue
    replace+=("$svc")
    plan+=("$svc：Compose 或挂载文件变化（$reason）")
  done < <(DIFF_JSON="$diff" $PYTHON_BIN - <<'PY'
import json, os
for service, reasons in json.loads(os.environ["DIFF_JSON"])["changed"].items():
    print(service + "\t" + "；".join(reasons))
PY
  )
  snapshot_release "$rid" || return 1
  load_release_snapshot "$rid" || return 1
  check_raw_env_format "$RELEASES_DIR/$current/compose.yaml" || return 1
  check_raw_env_format "$RELEASES_DIR/$rid/compose.yaml" || return 1
  compare_protected_app_config || return 1
  check_shared_credential_key "$CANDIDATE_APP_CONFIG_DIR/metaweave.env" \
    "$CANDIDATE_APP_CONFIG_DIR/nl2sql.env" || return 1
  for svc in $BACKENDS; do
    config_change["$svc"]=$(config_changes "$svc") || return 1
    changes+="$svc：${config_change[$svc]}"$'\n'
    [ "${config_change[$svc]}" = 无变化 ] || config_changed=1
  done
  while IFS=$'\t' read -r app action image; do
    [ -n "$app" ] || continue
    [ "$app" != frontend ] || frontend_target="$image"
    if [ "$action" = build ]; then
      plan+=("$app：镜像变化（$image）")
      contains_service "$app" "${replace[@]}" || replace+=("$app")
    else
      plan+=("$app：复用镜像 $image")
    fi
  done <<< "$candidate_plan"
  [ -n "$frontend_target" ] || { log "候选清单没有 frontend 的计划"; return 1; }
  for svc in $BACKENDS; do
    [ "${config_change[$svc]}" = 无变化 ] || plan+=("$svc：配置变化（${config_change[$svc]}）")
    if [ "${config_change[$svc]}" != 无变化 ] && ! contains_service "$svc" "${replace[@]}"; then
      replace+=("$svc")
    fi
  done
  if ! contains_service frontend "${replace[@]}"; then
    frontend_state=0
    frontend_image_state "$frontend_target" || frontend_state=$?
    [ "$frontend_state" != 2 ] || { log "无法确认 frontend 的运行状态或镜像身份，停止发布"; return 1; }
    if [ "$frontend_state" = 1 ]; then
      replace+=(frontend)
      plan+=("frontend：未运行或镜像身份与目标不一致，补启动或替换（$frontend_target）")
    else
      plan+=("frontend：容器保留")
    fi
  fi
  local entry
  for entry in "${plan[@]}"; do log "计划 $entry"; done
  use_candidate_app_config
  precheck_ports || return 1
  preflight_existing_services "$rid" || return 1
  plan_consumer_links replace || return 1
  if [ "${#replace[@]}" -eq 0 ]; then
    release_without_replacement "$rid" "$current" "$previous" || return 1
    return 0
  fi
  log "替换范围：${replace[*]}"
  if contains_service neo4j "${replace[@]}"; then
    prepare_neo4j_plugin "$rid" check || return 1
  fi
  # 切回 current 快照的加载也会拒绝发布，是采集 Attu 基线之前的最后一道核验；此后才做带副作用的采集，再开始变更
  load_release_snapshot "$current" || return 1
  use_formal_app_config
  prepare_retained_attu || return 1
  link_attu_when_baseline_empty replace || return 1
  state_write deploying "$current" "$previous" "release $rid" --fresh-services
  local ok=1
  drain || return 1
  load_release_snapshot "$rid" || return 1
  use_candidate_app_config
  bring_up_services "$rid" "${replace[@]}" || ok=0
  if [ "$ok" = 1 ]; then validate_rebuilt_reads "${replace[@]}" || ok=0; fi
  if [ "$ok" = 1 ]; then
    apps_smoke maintenance || ok=0
    if [ "$ok" = 1 ]; then
      if undrain; then apps_smoke public || ok=0; else ok=0; fi
    fi
    if [ "$ok" = 1 ]; then verify_running_images "$rid" || ok=0; fi
    if [ "$ok" = 1 ] && [ "$config_changed" = 1 ] && ! promote_app_config "$rid"; then
      if [ "$(state_get pending_config_release_id)" = "$rid" ]; then
        log "更新正式配置失败：从登记的备份恢复两份正式文件"
        replace_formal_app_config "$CANDIDATE_APP_CONFIG_DIR/previous" || return 1
      else
        log "更新正式配置失败：正式文件尚未改动"
      fi
      remove_app_config_temps
      ok=0
    fi
  fi
  if [ "$ok" = 0 ]; then
    recover_current "$current" "$previous" "release $rid" || return 1
  fi
  state_write ready "$rid" "$current" "release $rid" --clear-pending
  cleanup_candidate_app_config
  rm -f "$STATE_DIR/.attu-milvus-baseline.json"
  while IFS= read -r line; do [ -n "$line" ] && log "配置变更 $line"; done <<< "$changes"
  log "发布完成：current=$rid previous=$current"
}

# ---------------------------------------------------------------- rollback（§7.3.1）

cmd_rollback() {
  local rid="$1" phase current previous pending started diff="" svc reason app image frontend_target="" frontend_state
  local -a replace=() drifted=()
  phase=$(state_get phase); current=$(state_get current); previous=$(state_get previous)
  [ "$rid" = "$current" ] || { [ -n "$previous" ] && [ "$rid" = "$previous" ]; } \
    || die "rollback 目标必须是 current($current) 或 previous($previous)（§7.3.1）"
  if [ "$rid" != "$current" ] && state_has_started; then
    die "存在 started_services：先执行 rollback $current 恢复原当前版本，再回退 previous"
  fi
  pending=$(state_get pending_config_release_id)
  if [ -n "$pending" ]; then
    valid_release_id "$pending" || { log "待恢复 ID 不合法：$pending"; return 1; }
    replace_formal_app_config "$DEPLOY_ROOT/config/.pending/$pending/previous" || return 1
  fi
  if [ "$rid" = "$current" ]; then
    load_release_snapshot "$current" || return 1
  fi
  if [ "$rid" = "$current" ] && state_has_started; then
    started=$(state_get started_services)
    load_release_snapshot "$current" || return 1
    check_raw_env_format "$COMPOSE_FILE" || return 1
    state_write deploying "$current" "$previous" "rollback $current"
    if [ -n "$started" ]; then
      recover_current "$current" "$previous" "rollback $current" 0 || return 1
    else
      use_formal_app_config
      undrain || return 1
      verify_current_release "$current" || return 1
      state_write ready "$current" "$previous" "rollback $current（空切换记录已清除）" --clear-pending || return 1
    fi
  elif [ "$rid" = "$current" ] && [ "$phase" != ready ]; then
    load_release_snapshot "$current" || return 1
    state_write deploying "$current" "$previous" "rollback $current" --fresh-services
    services_add metaweave nl2sql frontend || return 1
    recover_current "$current" "$previous" "rollback $current" 0 || return 1
  elif [ "$rid" = "$current" ]; then
    if ! precheck_ports; then
      state_write recovery_required "$current" "$previous" "rollback $current 端口预检失败"
      return 1
    fi
    if verify_current_release "$rid"; then
      log "rollback 同版本核验通过，引用不变"
      [ -z "$pending" ] || state_write ready "$current" "$previous" "rollback $current" --clear-pending
      return 0
    fi
    state_write recovery_required "$current" "$previous" "rollback $rid 现场不符，准备恢复"
    log "同版本现场不符，按目标快照实际恢复 $rid"
    preflight_existing_services "$current" --allow-missing-backends || return 1
    state_write deploying "$current" "$previous" "rollback $current" --fresh-services
    # doc 17.1 §3.3：没有切换记录时按运行身份限定恢复对象，身份不符或缺失的应用才重建，健康且匹配的应用保留。
    # 定位不到具体服务的故障（维护标记残留、门闩未开放、普通冒烟失败）沿用三个应用全部重建的既有处理。
    mapfile -t drifted < <(drifted_apps "$current")
    [ "${#drifted[@]}" -gt 0 ] || drifted=(metaweave nl2sql frontend)
    log "恢复范围：${drifted[*]}"
    services_add "${drifted[@]}" || return 1
    # 这条窄范围路径在验收阶段遇到定位不到服务的故障时，把三个应用并入恢复列表（见 recover_current），
    # 下一次 rollback current 按三个应用恢复；数据库发布和其他失败恢复的路径不传这组参数，范围不变。
    recover_current "$current" "$previous" "rollback $current" 0 metaweave nl2sql frontend || return 1
  else
    check_release_snapshot "$current" || return 1
    load_release_snapshot "$rid" || return 1
    check_raw_env_format "$COMPOSE_FILE" || return 1
    diff=$(compose_diff "$current") || return 1
    while IFS=$'\t' read -r svc reason; do
      [ -n "$svc" ] || continue
      replace+=("$svc")
      log "计划 $svc：目标快照 Compose 或挂载文件变化（$reason）"
    done < <(DIFF_JSON="$diff" $PYTHON_BIN - <<'PY'
import json, os
for service, reasons in json.loads(os.environ["DIFF_JSON"])["changed"].items():
    print(service + "\t" + "；".join(reasons))
PY
    )
    while read -r app; do
      [ -n "$app" ] || continue
      contains_service "$app" "${replace[@]}" || replace+=("$app")
      log "计划 $app：目标快照镜像变化"
    done < <($PYTHON_BIN - "$RELEASES_DIR/$current/manifest.json" "$RELEASES_DIR/$rid/manifest.json" <<'PY'
import json, sys
before, after = (json.load(open(path))["applications"] for path in sys.argv[1:])
for app in ("metaweave", "nl2sql", "frontend"):
    if any(before[app].get(key) != after[app].get(key) for key in ("image", "image_id")):
        print(app)
PY
    )
    frontend_target=$($PYTHON_BIN - "$RELEASES_DIR/$rid/manifest.json" <<'PY'
import json, sys
print(json.load(open(sys.argv[1]))["applications"]["frontend"]["image"])
PY
    )
    if ! contains_service frontend "${replace[@]}"; then
      frontend_state=0
      frontend_image_state "$frontend_target" || frontend_state=$?
      [ "$frontend_state" != 2 ] || { log "无法确认 frontend 状态"; return 1; }
      [ "$frontend_state" = 0 ] || replace+=(frontend)
    fi
    precheck_ports || return 1
    preflight_existing_services "$rid" --allow-missing-backends || return 1
    plan_consumer_links replace || return 1
    if contains_service neo4j "${replace[@]}"; then
      prepare_neo4j_plugin "$rid" check || return 1
    fi
    if [ "${#replace[@]}" -eq 0 ]; then
      verify_running_images "$rid" || return 1
      apps_smoke public || return 1
    else
      # 与 release 相同：切回 current 快照的加载是最后一道会拒绝的核验，排在采集 Attu 基线之前；零替换路径不采集基线
      load_release_snapshot "$current" || return 1
      use_formal_app_config
      prepare_retained_attu || return 1
      link_attu_when_baseline_empty replace || return 1
      state_write deploying "$current" "$previous" "rollback $rid" --fresh-services
      local ok=1
      drain || return 1
      load_release_snapshot "$rid" || return 1
      bring_up_services "$rid" "${replace[@]}" || ok=0
      if [ "$ok" = 1 ]; then validate_rebuilt_reads "${replace[@]}" || ok=0; fi
      if [ "$ok" = 1 ]; then
        apps_smoke maintenance || ok=0
        if [ "$ok" = 1 ]; then
          if undrain; then apps_smoke public || ok=0; else ok=0; fi
        fi
        if [ "$ok" = 1 ]; then verify_running_images "$rid" || ok=0; fi
      fi
      if [ "$ok" = 0 ]; then
        recover_current "$current" "$previous" "rollback $rid" || return 1
      fi
    fi
    state_write ready "$rid" "$current" "rollback $rid" --clear-pending
  fi
  remove_app_config_temps
  rm -f "$STATE_DIR/.attu-milvus-baseline.json"
  if [ -n "$pending" ]; then rm -rf -- "$DEPLOY_ROOT/config/.pending/$pending"; fi
  log "rollback 完成：current=$(state_get current) previous=$(state_get previous)"
}

services_handoff() {
  local svc="$1" current="$2"; shift 2
  $PYTHON_BIN - "$STATE_FILE" "$svc" "$current" "$@" <<'PY'
import json, os, sys, tempfile
path, service, current = sys.argv[1:4]
data = json.load(open(path, encoding="utf-8"))
if data.get("current") != current or service not in data.get("started_services", []):
    raise SystemExit("current 或 started_services 已变化，拒绝登记手工恢复")
data["started_services"].remove(service)
for consumer in sys.argv[4:]:
    if consumer not in data["started_services"]:
        data["started_services"].append(consumer)
# 续跑还要让新消费者读取这个已手工恢复的数据库：只记下它的名字，随服务列表一起保留和清除
handed = data.setdefault("handed_over_databases", [])
if service not in handed:
    handed.append(service)
data["updated_at"] = __import__("datetime").datetime.now().isoformat(timespec="seconds")
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
with os.fdopen(fd, "w") as handle:
    json.dump(data, handle, ensure_ascii=False, indent=1); handle.flush(); os.fsync(handle.fileno())
os.replace(tmp, path)
PY
}

cmd_handoff() {  # 维护者已用 current 手工恢复一个数据库后，登记剩余恢复工作
  local svc="$1" current started skip="" other
  case "$svc" in postgres|neo4j|milvus) ;; *) die "handoff 仅接受 postgres|neo4j|milvus" ;; esac
  current=$(state_get current); started=$(state_get started_services)
  [ -n "$current" ] || die "handoff 需要 current"
  contains_service "$svc" "${started//,/ }" || die "$svc 不在 started_services 中，拒绝登记"
  load_release_snapshot "$current" || return 1
  check_raw_env_format "$COMPOSE_FILE" || return 1
  for other in $SERVICES; do
    [ "$other" = "$svc" ] || skip+="${skip:+,}$other"
  done
  preflight_existing_services "$current" --allow-missing-backends --skip-services "$skip" || return 1
  wait_healthy "$svc" || return 1
  if [ "$svc" = neo4j ]; then
    prepare_neo4j_plugin "$current" check || return 1
  fi
  # doc 17.1 §3.3：登记前在应用网络上用独立检查器（复用 smoke.py 的一项）核对数据库，不经过接下来要重建的
  # 旧业务进程；新消费者对它的读取由续跑的 rollback current 在开放入口前完成。
  infra_check "$current" "$svc" || return 1
  # 同一外层锁内再次核对 current 和列表，原子移除已恢复服务、并入其全部直接消费者，并记下被交接的数据库。
  services_handoff "$svc" "$current" $(direct_consumers "$svc") || return 1
  log "$svc 手工恢复已登记；剩余 started_services=$(state_get started_services)"
  log "释放本次锁后，请执行 rollback $current 完成剩余恢复"
}

main() {
  lock_run
  # doc 16：三类命令都从正式配置出发，Compose 与正式文件的比对、更新、恢复由此共用同一组路径；
  # 只有 release 在预检后临时切到候选配置。
  use_formal_app_config
  trap on_exit EXIT
  local cmd="${1:-}"; shift || true
  case "$cmd" in
    bootstrap) cmd_bootstrap "${1:?用法：deploy.sh bootstrap <release_id>}" ;;
    release)   cmd_release   "${1:?用法：deploy.sh release <release_id>}" ;;
    rollback)  cmd_rollback  "${1:?用法：deploy.sh rollback <release_id>}" ;;
    handoff)   cmd_handoff   "${1:?用法：deploy.sh handoff <postgres|neo4j|milvus>}" ;;
    *) die "用法：deploy.sh bootstrap|release|rollback <release_id>；或 handoff <数据库>" ;;
  esac
}
main "$@"
