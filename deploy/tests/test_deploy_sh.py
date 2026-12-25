"""deploy.sh 编排测试（doc 13 §7/§8.1/§9.2；任务 4）。

只替换 Docker/curl/python 文件边界（stub 注入），断言真实编排脚本的
退出码、状态文件内容与关键命令序列。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "deploy" / "scripts" / "deploy.sh"
PREPARE_TOOL = REPO_ROOT / "deploy" / "scripts" / "prepare_app_env.py"
SOURCE_SHA = subprocess.check_output(
    ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True
).strip()
SNAPSHOT_FILES = (
    "compose.yaml",
    "contract.json",
    "postgres/01-create-databases.sh",
    "milvus/embedEtcd.yaml",
    "milvus/user.yaml",
)

DOCKER_STUB = r"""#!/usr/bin/env bash
# 记录全部调用；按全参数模式匹配实现 deploy.sh 用到的子集
# （compose 子命令前有 -f/--env-file 等全局 flags，不能按位置取子命令）
LOG="$DEPLOY_LOG"
echo "docker $*" >> "$LOG"
[ "$1" = "--context" ] && shift 2
ALL="$*"
_svc_of_cid() {
  local cid="$1" s
  for s in postgres neo4j milvus metaweave nl2sql attu frontend; do
    case "$cid" in *-"$s") printf '%s' "$s"; return 0 ;; esac
  done
  printf '%s' "${cid##*-}"
}
if [ -n "${DEPLOY_STOPPED_SERVICES:-}${DEPLOY_STOPPED_SERVICE:-}" ] && [ ! -f "$DEPLOY_ROOT/.stopped-set" ]; then
  printf '%s %s\n' "${DEPLOY_STOPPED_SERVICE:-}" "${DEPLOY_STOPPED_SERVICES:-}" > "$DEPLOY_ROOT/.stopped-set"
fi
_initially_stopped() {
  local svc="$1"
  if [ -f "$DEPLOY_ROOT/.stopped-set" ]; then
    grep -qw "$svc" "$DEPLOY_ROOT/.stopped-set"
    return $?
  fi
  return 1
}
_svc_status() {
  local svc="$1" pair
  if [ -n "${DEPLOY_STATUS_MAP:-}" ]; then
    IFS=',' read -r -a _pairs <<< "$DEPLOY_STATUS_MAP"
    for pair in "${_pairs[@]}"; do
      case "$pair" in
        "$svc="*)
          if [ ! -f "$DEPLOY_ROOT/.started-$svc" ] && [ ! -f "$DEPLOY_ROOT/.live-$svc" ]; then
            printf '%s' "${pair#*=}"; return 0
          fi ;;
      esac
    done
  fi
  if _initially_stopped "$svc" && [ ! -f "$DEPLOY_ROOT/.started-$svc" ] && [ ! -f "$DEPLOY_ROOT/.live-$svc" ]; then
    printf 'exited'
  else
    printf 'running'
  fi
}
_is_absent_svc() {
  local svc="$1"
  { [ ! -f "$DEPLOY_ROOT/.live-$svc" ] && [ ! -f "$DEPLOY_ROOT/.started-$svc" ]; } || return 1
  { [ -n "${DEPLOY_ABSENT_SERVICE:-}" ] && [ "$DEPLOY_ABSENT_SERVICE" = "$svc" ]; } \
    || [[ " ${DEPLOY_ABSENT_SERVICES:-} " == *" $svc "* ]]
}
case "$1" in
  ps)
    [ "$DEPLOY_PORT_QUERY_FAIL" = 1 ] && exit 8
    printf 'port-frontend\nport-attu\nport-neo4j\nport-postgres\n'; exit 0 ;;
  image)
    if [ "${@: -1}" = "insightweave/nl2sql:R0" ] && [ -n "${DEPLOY_IMAGE_ID_NL2SQL:-}" ]; then
      echo "$DEPLOY_IMAGE_ID_NL2SQL"; exit 0
    fi
    if [ "${@: -1}" = "a@1" ] && [ -n "${DEPLOY_IMAGE_ID_ATTU:-}" ]; then
      echo "$DEPLOY_IMAGE_ID_ATTU"; exit 0
    fi
    echo "sha256:$(printf '%s' "${@: -1}" | sha256sum | cut -d' ' -f1)"; exit 0 ;;
  inspect)
    if [ "$3" = "{{.Config.StopTimeout}}" ]; then
      echo "${DEPLOY_OLD_STOP_TIMEOUT:-1}"; exit 0
    fi
    if [[ "$3" == *".NetworkSettings.Ports"* ]]; then
      /usr/bin/python3 - <<'PY'
import json, os
ports = {"frontend": {"80/tcp": 18080}, "attu": {"3000/tcp": 3000},
         "neo4j": {"7474/tcp": 7474, "7687/tcp": 7687}, "postgres": {"5432/tcp": 6432}}
conflict_port = os.environ.get("DEPLOY_PORT_CONFLICT_PORT")
for service, mappings in ports.items():
    project = "other-project" if service == "postgres" and os.environ.get("DEPLOY_PORT_CONFLICT") else "insightweave-local"
    svc_out = "frontend" if (service == "postgres" and os.environ.get("DEPLOY_PORT_WRONG_SERVICE")) else service
    items = sorted(mappings.items(), key=lambda kv: 0 if conflict_port and str(kv[1]) == conflict_port else 1)
    if conflict_port in [str(v) for v in mappings.values()]:
        project = "other-project"
    print(json.dumps({"running": True, "project": project, "service": svc_out,
                      "ports": {k: [{"HostIp": "127.0.0.1", "HostPort": str(v)}] for k, v in items}}))
PY
      exit 0
    fi
    if [[ "$3" == *'{{range .Mounts}}{{.Type}}|'* ]]; then
      if [ -n "${DEPLOY_WRONG_MOUNTS_SERVICE:-}" ] && [[ "$4" == *-"$DEPLOY_WRONG_MOUNTS_SERVICE" ]]; then
        echo "volume|wrong-volume|/wrong-target;"; exit 0
      fi
      echo "${DEPLOY_NAMED_MOUNTS:-volume|insightweave-local_pg-data|/var/lib/postgresql;volume|insightweave-local_neo4j-data|/data;volume|insightweave-local_neo4j-logs|/logs;volume|insightweave-local_neo4j-plugins|/plugins;volume|insightweave-local_milvus-data|/var/lib/milvus;volume|insightweave-local_metaweave-output|/app/metaweave/output;volume|insightweave-local_metaweave-logs|/app/metaweave/logs;volume|insightweave-local_nl2sql-workspace|/app/nl2sql/var/db_deepagent;volume|insightweave-local_nl2sql-logs|/app/nl2sql/logs;}"; exit 0
    fi
    if [[ "$3" == *".Mounts"* ]]; then
      echo "${DEPLOY_PLUGIN_MOUNT:-volume:insightweave-local_neo4j-plugins}"; exit 0
    fi
    if [ "$3" = "{{json .Config.Labels}}" ]; then
      svc=$(_svc_of_cid "$4")
      printf '{"com.docker.compose.project":"%s","com.docker.compose.service":"%s"}\n' \
        "${DEPLOY_LABEL_PROJECT:-insightweave-local}" "${DEPLOY_LABEL_SERVICE:-$svc}"
      exit 0
    fi
    if [ "$3" = "{{.State.Status}}" ]; then
      if [ "${DEPLOY_FLIP_STATUS_SERVICE:-}" = "$(_svc_of_cid "$4")" ]; then
        cnt=$(( $(cat "$DEPLOY_ROOT/.status-calls-$(_svc_of_cid "$4")" 2>/dev/null || echo 0) + 1 ))
        echo "$cnt" > "$DEPLOY_ROOT/.status-calls-$(_svc_of_cid "$4")"
        if [ "$cnt" -ge "${DEPLOY_FLIP_STATUS_AFTER:-2}" ]; then
          echo "${DEPLOY_FLIP_TO_STATUS:-running}"; exit 0
        fi
      fi
      svc=$(_svc_of_cid "$4"); _svc_status "$svc"; echo ""; exit 0
    fi
    if [ "$3" = "{{.State.Running}}" ]; then
      if [ -n "$DEPLOY_NEO4J_STATE" ] && [[ "$4" == *-neo4j ]]; then echo "$DEPLOY_NEO4J_STATE"; exit 0; fi
      svc=$(_svc_of_cid "$4")
      [ "$(_svc_status "$svc")" = running ] && echo true || echo false
      exit 0
    fi
    if [ "$3" = "{{.Image}}" ]; then
      app="${4##*-}"
      case "$app" in
        postgres|neo4j|milvus|attu)
          [ "$app" != attu ] || [ -z "${DEPLOY_IMAGE_ID_ATTU:-}" ] || { echo "$DEPLOY_IMAGE_ID_ATTU"; exit 0; }
          case "$app" in postgres) ref=p@1 ;; neo4j) ref=n@1 ;; milvus) ref=m@1 ;; attu) ref=a@1 ;; esac
          [ "$DEPLOY_WRONG_UPSTREAM" = "$app" ] && ref=wrong
          echo "sha256:$(printf '%s' "$ref" | sha256sum | cut -d' ' -f1)"; exit 0 ;;
      esac
      case "$app" in
        metaweave) [ -z "${DEPLOY_IMAGE_ID_METAWEAVE:-}" ] || { echo "$DEPLOY_IMAGE_ID_METAWEAVE"; exit 0; } ;;
        nl2sql) [ -z "${DEPLOY_IMAGE_ID_NL2SQL:-}" ] || { echo "$DEPLOY_IMAGE_ID_NL2SQL"; exit 0; } ;;
        attu) [ -z "${DEPLOY_IMAGE_ID_ATTU:-}" ] || { echo "$DEPLOY_IMAGE_ID_ATTU"; exit 0; } ;;
      esac
      rid=$(cat "$DEPLOY_ROOT/.live-$app" 2>/dev/null || echo R0)
      if [ "$DEPLOY_WRONG_IMAGE" = 1 ] && [ "$app" = nl2sql ]; then
        echo "sha256:$(printf '%064d' 0)"; exit 0
      fi
      echo "sha256:$(printf '%s' "insightweave/$app:$rid" | sha256sum | cut -d' ' -f1)"; exit 0
    fi
    if [ "$2" = "--format" ] && [ "$3" = "{{.Config.Image}}" ]; then
      [ "$DEPLOY_FRONTEND_INSPECT_FAIL" != 1 ] || exit 8
      echo "$DEPLOY_FRONTEND_IMAGE"; exit 0
    fi
    if [ -n "${DEPLOY_UNHEALTHY_START_SERVICE:-}" ] && [[ "$4" == *-"$DEPLOY_UNHEALTHY_START_SERVICE" ]]; then
      echo "starting"; exit 0
    fi
    # 新版持续 unhealthy，恢复阶段的第二次后端 up 之后转为 healthy
    if [ -n "$DEPLOY_UNHEALTHY_NEW_RELEASE" ] && [ ! -f "$DEPLOY_ROOT/.rollback_up" ]; then
      echo "unhealthy"; exit 0
    fi
    echo healthy; exit 0
    ;;
  start)
    cid="${@: -1}"; svc=$(_svc_of_cid "$cid")
    echo "start $cid $svc" >> "$LOG"
    if [ "${DEPLOY_START_FAIL_SERVICE:-}" = "$svc" ] \
       && { [ "${DEPLOY_START_FAIL_ALWAYS:-0}" = 1 ] || [ ! -f "$DEPLOY_ROOT/.start-fail-hit" ]; }; then
      : > "$DEPLOY_ROOT/.start-fail-hit"; exit 7
    fi
    : > "$DEPLOY_ROOT/.started-$svc"; exit 0 ;;
  volume)
    [ "$2" = create ] && [ "$DEPLOY_VOLUME_FAIL" = 1 ] && exit 8
    [ "$2" = inspect ] && [ "$DEPLOY_VOLUME_MISSING" = 1 ] && exit 8
    [ "$2" = inspect ] && [ -n "${DEPLOY_MISSING_VOLUME:-}" ] && [ "$3" = "$DEPLOY_MISSING_VOLUME" ] && exit 8
    exit 0 ;;
  run)
    exec /usr/bin/python3 "$DEPLOY_PLUGIN_FIXTURE/driver.py" "$@" ;;
esac
if [ "$1" = "compose" ]; then
  # Doc 16：记录每次 Compose 调用实际使用的两个后端 env 文件（候选或正式），单独落盘不混进调用日志；
  # exec 的调用带多行脚本参数，压成一行才能按调用逐条解析
  printf 'ENVFILES %s :: METAWEAVE_ENV_FILE=%s NL2SQL_ENV_FILE=%s\n' "${ALL//$'\n'/ }" "${METAWEAVE_ENV_FILE--}" "${NL2SQL_ENV_FILE--}" >> "$DEPLOY_ROOT/envfiles.log"
  # 与真实 Compose 一致：config --no-interpolate 之外的子命令都先插值整份文件，三个应用镜像变量缺一不可。
  # deploy.sh 在加载快照之前就会经清单工具查询容器，那时 deploy.env 里可以没有这三项，须由清单工具按快照提供。
  if [[ " $ALL " != *" config "* ]] && { [ -z "${METAWEAVE_IMAGE:-}" ] || [ -z "${NL2SQL_IMAGE:-}" ] || [ -z "${FRONTEND_IMAGE:-}" ]; }; then
    echo 'required variable METAWEAVE_IMAGE is missing a value, check your deployment configuration' >&2; exit 15
  fi
  case "$ALL" in
    *" config "*)
      # doc 17：规范化渲染（compose config --no-interpolate … --format json）的替身。按 -f 指向的
      # Compose 文件为每个服务和每个顶层资源各给一个摘要，见 COMPOSE_RENDER
      file=""; prev=""
      for arg in "$@"; do [ "$prev" = -f ] && file="$arg"; prev="$arg"; done
      exec /usr/bin/python3 "$DEPLOY_COMPOSE_RENDER" "$file" ;;
    *" run "*)
      if [[ "$ALL" == *"--scope infra"* || "$ALL" == *"build_default_infra_checkers"* ]]; then echo "infra $ALL" >> "$LOG"; else echo "config $ALL" >> "$LOG"; fi
      # 应用网络上的独立数据库检查器（复用 smoke.py）：DEPLOY_DB_CHECK_FAIL=<数据库> 时该项失败
      if [[ "$ALL" == *"build_default_infra_checkers"* ]] && [ -n "${DEPLOY_DB_CHECK_FAIL:-}" ] \
         && [[ "$ALL" == *"$DEPLOY_DB_CHECK_FAIL']()"* ]]; then
        echo "$DEPLOY_DB_CHECK_FAIL: unavailable" >&2; exit 8
      fi
      if [ "$DEPLOY_TARGET_CONFIG_FAIL" = 1 ] && [[ "$ALL" == *"load_base_db_agent_config"* ]]; then
        echo 'private configuration details' >&2; exit 8
      fi
      if [ "$DEPLOY_INFRA_FAIL_ON_RECOVERY" = 1 ] && [ -f "$DEPLOY_ROOT/..fail_marker" ] && [[ "$ALL" == *"--scope infra"* ]]; then exit 8; fi
      if [ "$DEPLOY_INFRA_FAIL" = 1 ] && [[ "$ALL" == *"--scope infra"* ]]; then echo 'milvus: unavailable' >&2; exit 1; fi
      echo 'infra passed'; exit 0 ;;
    *" exec "*)
      echo "exec $ALL" >> "$LOG"
      # 与真实的 docker compose exec 一致：容器不存在时直接失败
      exec_service="${ALL#exec -T }"; exec_service="${exec_service%% *}"
      if _is_absent_svc "$exec_service" || [ "$(_svc_status "$exec_service")" != "running" ]; then
        echo "service \"$exec_service\" is not running" >&2; exit 1
      fi
      case "$ALL" in
        *"_deploy/state"*)
          if [ -n "$DEPLOY_CONTROL_FAIL_SERVICE" ] && [[ "$ALL" == *"exec -T $DEPLOY_CONTROL_FAIL_SERVICE "* ]]; then exit 8; fi
          maintaining="$DEPLOY_MAINTAINING"
          for app in metaweave nl2sql; do
            if [[ "$ALL" == *"exec -T $app "* ]] && [ -f "$DEPLOY_ROOT/.maintaining-$app" ]; then
              maintaining=$(cat "$DEPLOY_ROOT/.maintaining-$app")
            fi
          done
          if [ "$maintaining" = true ]; then
            case "$DEPLOY_DRAIN_STATE_FAULT" in
              truncated) printf '{"active":0'; exit 0 ;;
              not_maintaining) echo '{"deployment_contract_version":1,"maintaining":false,"active":0}'; exit 0 ;;
              failed_transport) echo '{"deployment_contract_version":1,"maintaining":true,"active":0}'; exit 8 ;;
            esac
          fi
          echo "{\"deployment_contract_version\":${DEPLOY_CONTRACT_VERSION:-1},\"maintaining\":$maintaining,\"active\":$DEPLOY_ACTIVE}" ;;
        *"_deploy/enter"*|*"_deploy/leave"*)
          for app in metaweave nl2sql; do
            if [[ "$ALL" == *"exec -T $app "* ]]; then
              if [[ "$ALL" == *"_deploy/leave"* ]]; then
                [ "$DEPLOY_LEAVE_FAIL_SERVICE" = "$app" ] && exit 8
                if [ "$DEPLOY_LEAVE_FAIL_ONCE" = 1 ] && [ "$app" = nl2sql ] && [ ! -f "$DEPLOY_ROOT/.leave-failure-hit" ]; then
                  : > "$DEPLOY_ROOT/.leave-failure-hit"; exit 8
                fi
                echo false > "$DEPLOY_ROOT/.maintaining-$app"
              else echo true > "$DEPLOY_ROOT/.maintaining-$app"; fi
            fi
          done ;;
        *"init_platform"*|*"smoke.py"*|*"nginx"*|*"01-create-databases"*) : ;;
        *)
          # docker compose exec -T 仍读取 stdin；继承管道会耗尽发布脚本的消费者列表。
          case "$ALL" in
            *" curl "*|*"node:http"*|*"build_default_infra_checkers"*|*"Neo4jConnectionManager"*|*"MilvusClient"*) cat >/dev/null ;;
          esac
          # 容器里发出的 HTTP 读取（curl，或 Attu 的 Node 脚本）：按 URL 给出响应，与在哪个容器里发无关
          if [[ "$ALL" == *" curl "* || "$ALL" == *"node:http"* ]]; then
            if [ "$DEPLOY_DEPENDENCY_FAIL" = 1 ]; then printf '{}\n500 0.01\n'; exit 0; fi
            case "$ALL" in
              *"/api/data-sources"*)
                # DEPLOY_NO_SOURCES=1：新栈没有登记业务源，成功返回空列表
                if [ "$DEPLOY_NO_SOURCES" = 1 ]; then printf '{"items":[]}\n200 0.01\n'; exit 0; fi
                # 登记表里的一项：活跃、有过发布运行（DEPLOY_SOURCE_INACTIVE=1 时是一条停用的源）
                if [ "$DEPLOY_SOURCE_INACTIVE" = 1 ]; then
                  printf '{"items":[{"source_id":"db_src_1","is_active":false,"last_published_at":"2098-01-01T00:00:00+00:00"}]}\n200 0.01\n'; exit 0
                fi
                body='{"items":[{"source_id":"db_src_1","is_active":true,"last_published_at":"2098-01-01T00:00:00+00:00"}]}' ;;
              *"/api/v2/sessions?limit=1"*) body='{"data":{"total_all":0}}' ;;
              *"/readiness"*)
                # DEPLOY_SOURCE_INACTIVE=1：与真实的 NL2SQL 一致，对停用的源以 409 拒绝，不读目标数据库
                if [ "$DEPLOY_SOURCE_INACTIVE" = 1 ]; then printf '{"code":409,"message":"登记源已停用"}\n409 0.01\n'; exit 0; fi
                # DEPLOY_SOURCE_FAILED_PUBLISH=1：源活跃、有过发布运行，但只有失败的发布。与真实的 NL2SQL 一致，
                # readiness 在读目标数据库之前就以 knowledge_missing 返回
                if [ "$DEPLOY_SOURCE_FAILED_PUBLISH" = 1 ]; then
                  printf '{"data":{"checked_at":"2099-01-01T00:00:00+00:00","checks":[{"name":"registry","required":true,"state":"pass"},{"name":"publish_records","required":true,"state":"fail","error_code":"knowledge_missing"}]}}\n503 0.01\n'; exit 0
                fi
                # DEPLOY_READINESS_CACHE=30（配合模拟时钟）：像真实的 NL2SQL 一样按数据源缓存 ready 的完整检查结果。
                # 没过期就返回上一次的 checked_at、不读目标数据库；过期才做真实检查并重新缓存。缓存不区分数据库。
                # “现在”与 date 替身同一个模拟时钟（固定起点 1796200000 + 偏移）。
                if [ -n "${DEPLOY_READINESS_CACHE:-}" ]; then
                  now=$(( 1796200000 + $(cat "$DEPLOY_CLOCK_FILE" 2>/dev/null || echo 0) ))
                  cached=$(cat "$DEPLOY_ROOT/.readiness-cache" 2>/dev/null || echo 0)
                  if [ "$cached" -gt 0 ] && [ $((now - cached)) -le "$DEPLOY_READINESS_CACHE" ]; then
                    echo "readiness cache hit age=$((now - cached))" >> "$LOG"
                    checked=$(/usr/bin/date -u -d "@$cached" '+%Y-%m-%dT%H:%M:%SZ')
                  else
                    echo "readiness real check" >> "$LOG"
                    echo "$now" > "$DEPLOY_ROOT/.readiness-cache"
                    checked=$(/usr/bin/date -u -d "@$now" '+%Y-%m-%dT%H:%M:%SZ')
                  fi
                  printf '{"data":{"checked_at":"%s","checks":[{"name":"rel_graph","state":"pass"},{"name":"table_schema","state":"pass"}]}}\n200 0.01\n' "$checked"
                  exit 0
                fi
                if [ "$DEPLOY_READINESS_FAIL" = 1 ]; then
                  printf '{"data":{"checked_at":"2099-01-01T00:00:00+00:00","checks":[{"name":"rel_graph","state":"fail"},{"name":"table_schema","state":"fail"}]}}\n200 0.01\n'; exit 0
                fi
                body='{"data":{"checked_at":"2099-01-01T00:00:00+00:00","checks":[{"name":"rel_graph","state":"pass"},{"name":"table_schema","state":"pass"}]}}' ;;
              *"/milvus/connect"*) body='{"data":{"clientId":"test-client"}}' ;;
              *"/collections/names"*)
                # DEPLOY_ATTU_EMPTY=1：没有写入过集合，成功返回空列表
                if [ "$DEPLOY_ATTU_EMPTY" = 1 ]; then printf '{"data":[]}\n200 0.01\n'; exit 0; fi
                # DEPLOY_ATTU_EMPTY_AFTER_UP=1：基线里有集合，第一次 up 之后读到的是空列表（与基线不符）
                if [ -f "$DEPLOY_ROOT/.attu-emptied" ]; then printf '{"data":[]}\n200 0.01\n'; exit 0; fi
                body='{"data":["known_collection"]}' ;;
              *) body='{}' ;;
            esac
            printf '%s\n200 0.01\n' "$body"; exit 0
          fi
          # 新容器里复用 smoke.py 的只读检查器：DEPLOY_DB_CHECK_FAIL=<数据库> 时失败
          if [[ "$ALL" == *"build_default_infra_checkers"* ]]; then
            if [ -n "${DEPLOY_DB_CHECK_FAIL:-}" ] && [[ "$ALL" == *"$DEPLOY_DB_CHECK_FAIL']()"* ]]; then
              echo "$DEPLOY_DB_CHECK_FAIL: unavailable" >&2; exit 8
            fi
            echo "ok"; exit 0
          fi ;;
      esac
      exit 0 ;;
    *" ps "*|*" ps")
      echo "ps $ALL" >> "$LOG"
      [ "${DEPLOY_FRONTEND_PS_FAIL:-}" = 1 ] && [ "${@: -1}" = "frontend" ] && exit 8
      [ "$DEPLOY_EMPTY_PROJECT" = 1 ] && [ ! -f "$DEPLOY_ROOT/.project-started" ] && exit 0
      case "$ALL" in
        *"-q"*)
          svc="${@: -1}"
          _is_absent_svc "$svc" && exit 0
          if [ "${DEPLOY_DUPLICATE_SERVICE:-}" = "$svc" ] && [[ " $ALL " == *" --all "* ]]; then
            echo "$DEPLOY_CID-$svc"; echo "${DEPLOY_CID}-dup-$svc"; exit 0
          fi
          # 与真实的 compose ps 一致：不带 --all 时已停止/暂停的容器不在列表里
          [ "$(_svc_status "$svc")" = "running" ] || [[ " $ALL " == *" --all "* ]] || exit 0
          case "${@: -1}" in
            metaweave|nl2sql|frontend|postgres|neo4j|milvus|attu) echo "$DEPLOY_CID-${@: -1}" ;;
            *) echo "$DEPLOY_CID" ;;
          esac ;;
        *) echo "NAME HEALTH" ;;
      esac
      exit 0 ;;
    *" up "*)
      echo "up $ALL" >> "$LOG"
      if [ -f "$DEPLOY_ROOT/state/deployment.json" ]; then
        /usr/bin/python3 -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1])).get("started_services", "absent")))' \
          "$DEPLOY_ROOT/state/deployment.json" >> "$DEPLOY_ROOT/up-states.log"
      fi
      : > "$DEPLOY_ROOT/.project-started"
      if [ -f "$DEPLOY_ROOT/control/maintenance" ]; then echo 'up-marker present' >> "$LOG"; else echo 'up-marker absent' >> "$LOG"; fi
      if [ -n "$DEPLOY_UNHEALTHY_NEW_RELEASE" ] && [[ "$ALL" == *"--force-recreate"* ]]; then
        if [ -f "$DEPLOY_ROOT/.new_release_up" ]; then
          : > "$DEPLOY_ROOT/.rollback_up"
        else
          : > "$DEPLOY_ROOT/.new_release_up"
        fi
      fi
      # 一次性失败：首次 --force-recreate 返回 42（模拟新版替换失败），恢复阶段成功
      if [ -n "$DEPLOY_UP_FAIL" ] && [[ "$ALL" == *"--force-recreate"* ]] \
         && [ ! -f "$DEPLOY_ROOT/.up_fail_hit" ]; then
        : > "$DEPLOY_ROOT/.up_fail_hit"
        exit 42
      fi
      for app in metaweave nl2sql frontend; do
        if [[ " $ALL " == *" $app "* ]]; then
          key="${app^^}_IMAGE"; value="${!key}"
          echo "${value##*:}" > "$DEPLOY_ROOT/.live-$app"
        fi
      done
      # 基础服务被 up 之后容器存在了（此前可能被 DEPLOY_ABSENT_SERVICE 标成缺失）
      for app in postgres neo4j milvus attu; do
        [[ " $ALL " != *" $app "* ]] || : > "$DEPLOY_ROOT/.live-$app"
      done
      # DEPLOY_DB_STARTUP=milvus=20,neo4j=8：数据库这次重建到 healthy 所用的模拟秒数，加到模拟时钟上
      startup_list=",$DEPLOY_DB_STARTUP,"
      for app in postgres milvus neo4j; do
        [[ " $ALL " == *" $app "* && "$startup_list" == *",$app="* ]] || continue
        [ -n "${DEPLOY_CLOCK_FILE:-}" ] || continue
        startup="${startup_list#*,$app=}"; startup="${startup%%,*}"; startup="${startup%.*}"
        echo $(( $(cat "$DEPLOY_CLOCK_FILE" 2>/dev/null || echo 0) + startup )) > "$DEPLOY_CLOCK_FILE"
      done
      [ "$DEPLOY_ATTU_EMPTY_AFTER_UP" != 1 ] || : > "$DEPLOY_ROOT/.attu-emptied"
      exit 0 ;;
  esac
fi
exit 0
"""

CURL_STUB = r"""#!/usr/bin/env bash
# 控制面 HTTP 由 Docker 替身接管；此替身不向外发送请求，端口检查使用 TCP。
exit 1
"""

SLEEP_STUB = """#!/usr/bin/env bash
# 立即返回，只记下时长：脚本用 sleep 等实测秒数，也用它等保留进程里的旧 readiness 结果过期。
# 设了 DEPLOY_CLOCK_FILE 时，把这些秒数加到模拟时钟上（配合 date 替身）。
echo "sleep $*" >> "$DEPLOY_LOG"
if [ -n "${DEPLOY_CLOCK_FILE:-}" ]; then
  offset=$(cat "$DEPLOY_CLOCK_FILE" 2>/dev/null || echo 0)
  for seconds in "$@"; do offset=$((offset + ${seconds%.*})); done
  echo "$offset" > "$DEPLOY_CLOCK_FILE"
fi
exit 0
"""

DATE_STUB = r"""#!/usr/bin/env bash
# 模拟时钟：DEPLOY_CLOCK_FILE 存在时，按“固定起点 1796200000 + 文件里的偏移秒数”报时，偏移由 sleep 替身和
# 数据库启动耗时推进（与 DOCKER_STUB 里 readiness 缓存用的是同一个起点）；不看真实时间，结果可以逐秒复现。
# 没有这个文件时就是真实的 date。
[ -n "${DEPLOY_CLOCK_FILE:-}" ] && [ -e "$DEPLOY_CLOCK_FILE" ] || exec /usr/bin/date "$@"
now=$(( 1796200000 + $(cat "$DEPLOY_CLOCK_FILE" 2>/dev/null || echo 0) ))
format="+%a %b %e %H:%M:%S %Z %Y"
while [ $# -gt 0 ]; do case "$1" in +*) format="$1" ;; esac; shift; done
TZ=UTC /usr/bin/date -d "@$now" "$format"
"""

PYTHON_STUB = r"""#!/usr/bin/env bash
# smoke.py 调用可控（FAIL_SMOKE_MODE 注入失败模式）；其余代理真 python3
# （deploy.sh 的 state_write heredoc 经 stdin 透传）
echo "python $*" >> "$DEPLOY_LOG"
if [ -n "${DEPLOY_FAIL_PY_CONTAINS:-}" ] && [[ "$*" == *"$DEPLOY_FAIL_PY_CONTAINS"* ]]; then
  echo "injected python helper failure" >&2; exit 17
fi
case "$*" in
  *smoke.py*)
    if [ -n "$FAIL_SMOKE_MODE" ] && [[ "$*" == *"$FAIL_SMOKE_MODE"* ]]; then
      # 一次性失败：首次命中即失败，其后成功（回退路径的冒烟可通过）
      if [ ! -f "$DEPLOY_ROOT/..fail_marker" ]; then
        : > "$DEPLOY_ROOT/..fail_marker"; exit 1
      fi
    fi
    exit 0
    ;;
  *" load --snapshot "*)
    # DEPLOY_FAIL_LOAD_OF=<release_id> 加 DEPLOY_FAIL_LOAD_AT=<第几次>：让对该快照的第 N 次加载失败，其余照常
    if [ -n "${DEPLOY_FAIL_LOAD_OF:-}" ] && [[ " $* " == *" load --snapshot $DEPLOY_ROOT/releases/$DEPLOY_FAIL_LOAD_OF --env-file "* ]]; then
      echo $(( $(cat "$DEPLOY_ROOT/.load-count" 2>/dev/null || echo 0) + 1 )) > "$DEPLOY_ROOT/.load-count"
      [ "$(cat "$DEPLOY_ROOT/.load-count")" != "${DEPLOY_FAIL_LOAD_AT:-1}" ] || exit 1
    fi
    exec /usr/bin/python3 "$@" ;;
  *) if [ "$DEPLOY_TEST_INTERRUPT" = register-fail ] && [ "${7-}" = "set:R1" ]; then exit 1; fi
     exec /usr/bin/python3 "$@" ;;
esac
"""

# 只在注入中断时介入：替换第二份正式 env（nl2sql.env）时打断 deploy.sh；其余情况执行真实 mv
#   fail        只让第一次失败：正式文件替换失败，但随后的备份恢复照常成功（可处理的错误）
#   fail-always 一直失败：连备份恢复也做不了（自动恢复失败）
#   KILL        在第一份已替换、第二份未替换之际杀掉 deploy.sh（进程被强制终止）
MV_STUB = r"""#!/usr/bin/env bash
if [ -n "$DEPLOY_TEST_INTERRUPT" ] && [ -n "$DEPLOY_ROOT" ] && [ "${@: -1}" = "$DEPLOY_ROOT/config/nl2sql.env" ]; then
  case "$DEPLOY_TEST_INTERRUPT" in
    fail) [ -f "$DEPLOY_ROOT/.mv_fail_hit" ] || { : > "$DEPLOY_ROOT/.mv_fail_hit"; exit 1; } ;;
    fail-always) exit 1 ;;
    KILL) kill -KILL "$PPID"; exit 0 ;;
  esac
fi
exec /bin/mv "$@"
"""

# 只在注入中断时介入：写登记的备份（<候选目录>/previous/）时失败；其余情况执行真实 install
INSTALL_STUB = r"""#!/usr/bin/env bash
if [ "$DEPLOY_TEST_INTERRUPT" = backup-fail ] && [[ "${@: -1}" = */config/.pending/*/previous/* ]]; then exit 1; fi
exec /usr/bin/install "$@"
"""

# doc 17：compose config --no-interpolate --no-env-resolution --no-path-resolution --format json 的替身。
# 真实的渲染把锚点合并进各服务；这里退一步，按 Compose 文件的文本为每个服务和每个顶层资源
# （services 之外，如 volumes、x-logging）各给一个摘要：改动哪一段，哪一项的摘要就变。
# 输出里没有任何 env 取值。锚点合并的真实语义由 test_release_manifest.py 用真实 Compose 渲染验证。
COMPOSE_RENDER = r'''import hashlib, json, sys

text = open(sys.argv[1], encoding="utf-8").read()
services, rendered_top, top, service, body = {}, {}, None, None, []
digest = lambda lines: {"h": hashlib.sha256("\n".join(lines).encode()).hexdigest()}
for line in text.splitlines():
    if not line.strip() or line.lstrip().startswith("#"):
        continue
    indent = len(line) - len(line.lstrip())
    if indent == 0:
        top, service, body = line.split(":", 1)[0].strip(), None, []
        continue
    if top == "services":
        if indent == 2:
            service, body = line.split(":", 1)[0].strip(), []
            services.setdefault(service, [])
        services[service].append(line)
    else:
        body.append(line)
        rendered_top[top] = ({"neo4j-plugins": {"external": True, "name": "insightweave-local_neo4j-plugins"}}
                             if top == "volumes" else digest(body))
import re as _re
NAMED_VOLUMES = {
    "postgres": [("pg-data", "/var/lib/postgresql")],
    "neo4j": [("neo4j-data", "/data"), ("neo4j-logs", "/logs"), ("neo4j-plugins", "/plugins")],
    "milvus": [("milvus-data", "/var/lib/milvus")],
    "metaweave": [("metaweave-output", "/app/metaweave/output"), ("metaweave-logs", "/app/metaweave/logs")],
    "nl2sql": [("nl2sql-workspace", "/app/nl2sql/var/db_deepagent"), ("nl2sql-logs", "/app/nl2sql/logs")],
}
def service_render(name, lines):
    data = digest(lines)
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("stop_grace_period:"):
            data["stop_grace_period"] = stripped.split(":", 1)[1].strip()
    binds = []
    for line in lines:
        m = _re.search(r"-\s+['\"]?(\./[^:'\"\s]+):([^:'\"\s]+)", line)
        if m:
            binds.append({"type": "bind", "source": m.group(1), "target": m.group(2)})
    data["volumes"] = binds + [
        {"type": "volume", "source": source, "target": target}
        for source, target in NAMED_VOLUMES.get(name, [])
    ]
    return data
rendered = {"name": "stub", "services": {name: service_render(name, lines) for name, lines in services.items()}}
for service in rendered["services"].values():
    service["x-logging"] = rendered_top.get("x-logging")
rendered.update(rendered_top)
print(json.dumps(rendered))
'''

BACKENDS = ("metaweave", "nl2sql")
APPS = ("metaweave", "nl2sql", "frontend")
# Doc 16：正式 env 是已生成的 raw 文件；受保护变量（控制令牌、数据源加密密钥）默认与候选一致
FORMAL_ENV = "DEPLOY_CONTROL_TOKEN=t0k\nSOURCE_CREDENTIAL_KEY=cr3d\nAPP_SETTING=old-value\nMILVUS_DATABASE=project_vectors\n"
CANDIDATE_ENV = (
    "DEPLOY_CONTROL_TOKEN=t0k\nSOURCE_CREDENTIAL_KEY=cr3d\nAPP_SETTING=candidate-s3cret-value\nMILVUS_DATABASE=project_vectors\n"
)

PLUGIN_DRIVER = r'''"""仅替换容器文件路径；执行部署脚本传入的真实 shell。"""
import json
import os
from pathlib import Path
import subprocess
import sys

root = Path(os.environ["DEPLOY_PLUGIN_FIXTURE"])
args = sys.argv[1:]
(root / "last-run.json").write_text(json.dumps(args))
assert "--network" in args and args[args.index("--network") + 1] == "none"
script = args[args.index("-c") + 1]
script = script.replace("/var/lib/neo4j/labs", str(root / "labs"))
script = script.replace("/plugins", str(root / "plugins"))
tail = args[args.index("-c") + 2:]
env = {**os.environ, "PATH": str(root / "bin") + ":/usr/bin:/bin"}
result = subprocess.run(["/bin/sh", "-c", script, *tail], env=env, check=False, timeout=10)
raise SystemExit(result.returncode)
'''


class Env:
    def __init__(self, tmp_path: Path):
        self.root = tmp_path / "deploy"
        (self.root / "state").mkdir(parents=True)
        (self.root / "releases").mkdir()
        (self.root / "config").mkdir()
        (self.root / "control").mkdir()
        self.env_file = self.root / "deploy.env"
        self.env_file.write_text(
            "POSTGRES_IMAGE=p@1\nNEO4J_IMAGE=n@1\nMILVUS_IMAGE=m@1\nATTU_IMAGE=a@1\n"
            "METAWEAVE_IMAGE=insightweave/metaweave:RID\n"
            "NL2SQL_IMAGE=insightweave/nl2sql:RID\n"
            "FRONTEND_IMAGE=insightweave/frontend:RID\n",
            encoding="utf-8",
        )
        self.log = tmp_path / "docker.log"
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        # Doc 16：正式 env（已生成的 raw 文件）与默认候选配置（属于 RID 这次发布）
        self.formal = {svc: self.root / "config" / f"{svc}.env" for svc in BACKENDS}
        for path in self.formal.values():
            self._private_env(path, FORMAL_ENV)
        self.pending = self.root / "config" / ".pending"
        for name, body in (
            ("docker", DOCKER_STUB),
            ("curl", CURL_STUB),
            ("sleep", SLEEP_STUB),
            ("date", DATE_STUB),  # 默认就是真实的 date；设了 DEPLOY_CLOCK_FILE 才按模拟时钟报时
            ("python3", PYTHON_STUB),
            ("mv", MV_STUB),
            ("install", INSTALL_STUB),
        ):
            stub = bin_dir / name
            stub.write_text(body, encoding="utf-8")
            stub.chmod(0o755)
        self.base = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "DEPLOY_ROOT": str(self.root),
            "ENV_FILE": str(self.env_file),
            "DEPLOY_LOG": str(self.log),
            "DEPLOY_CID": "cid0",
            "DEPLOY_ACTIVE": "0",
            "DEPLOY_MAINTAINING": "false",
            "DEPLOY_FRONTEND_IMAGE": "",
            "DEPLOY_DRAIN_TIMEOUT": "4",
            "PYTHON_BIN": str(bin_dir / "python3"),
        }
        self.base["CANDIDATE_APP_CONFIG_DIR"] = str(self.app_config("R1"))
        self.plugin = tmp_path / "plugin"
        for name in ("labs", "plugins", "bin"):
            (self.plugin / name).mkdir(parents=True)
        self.source_jar = self.plugin / "labs/apoc-5.26.19-core.jar"
        self.source_jar.write_bytes(b"fixed image APOC core")
        self.plugin_jar = self.plugin / "plugins/apoc.jar"
        self.plugin_jar.write_bytes(self.source_jar.read_bytes())
        (self.plugin / "driver.py").write_text(PLUGIN_DRIVER)
        self.base["DEPLOY_PLUGIN_FIXTURE"] = str(self.plugin)
        self.candidate = self.root / "candidate-R1.json"
        self.candidate.write_text(json.dumps(self.candidate_data()))
        self.base["CANDIDATE_MANIFEST"] = str(self.candidate)
        self.compose_render = tmp_path / "compose_render.py"
        self.compose_render.write_text(COMPOSE_RENDER, encoding="utf-8")
        self.base["DEPLOY_COMPOSE_RENDER"] = str(self.compose_render)

    @staticmethod
    def entry(app, tag, digest=False):
        """一个应用在清单里的条目。digest：带构建输入摘要（同一应用、同一镜像标签的摘要固定）。"""
        image = f"insightweave/{app}:{tag}"
        data = {
            "image": image,
            "image_id": "sha256:" + hashlib.sha256(image.encode()).hexdigest(),
        }
        if digest:
            data["build_input_sha256"] = hashlib.sha256(f"{app}:{tag}".encode()).hexdigest()
        return data

    def candidate_data(self, rid="R1", base="R0", build=APPS, reuse=None):
        """ci.sh 为本次发布生成的候选清单（doc 17 §4.1）：build 里的应用是本次构建并带本次标签，
        其余沿用 reuse 里的 {应用: 标签}，与基线清单里的条目相同。"""
        reuse = reuse or {}
        return {
            "release_id": rid,
            "source_sha": SOURCE_SHA,
            "deployment_contract_version": 1,
            "base_release_id": base,
            "applications": {
                app: self.entry(app, rid if app in build else reuse[app], digest=True)
                for app in APPS
            },
        }

    def write_candidate(self, **selection):
        """按给定选择重写默认候选清单（R1，以 R0 为基线）。"""
        self.candidate.write_text(json.dumps(self.candidate_data(**selection)))
        return self.candidate

    def manifest(self, rid, digests=False, tags=None):
        tags = tags or {}
        return {
            "release_id": rid,
            "source_sha": SOURCE_SHA,
            "deployment_contract_version": 1,
            "applications": {
                app: self.entry(app, tags.get(app, rid), digest=digests)
                for app in APPS
            },
        }

    def snapshot(self, rid, digests=False, tags=None):
        target = self.root / "releases" / rid
        target.mkdir(parents=True, exist_ok=True)
        manifest = self.manifest(rid, digests, tags)
        manifest["upstream_images"] = {
            "POSTGRES_IMAGE": "p@1",
            "NEO4J_IMAGE": "n@1",
            "MILVUS_IMAGE": "m@1",
            "ATTU_IMAGE": "a@1",
        }
        manifest["config_hashes"] = {}
        for name in SNAPSHOT_FILES:
            contents = (REPO_ROOT / "deploy" / name).read_bytes()
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(contents)
            manifest["config_hashes"][name] = hashlib.sha256(contents).hexdigest()
        (target / "manifest.json").write_text(json.dumps(manifest))

    def run(self, *args, rid="R1", extra=None, bootstrap_candidate=True):
        env = {**self.base, **(extra or {})}
        cmd = (
            ["bash", str(SCRIPT), args[0], args[1].replace("RID", rid)]
            if len(args) == 2
            else ["bash", str(SCRIPT), *args]
        )
        if len(cmd) == 4 and cmd[2] == "bootstrap" and bootstrap_candidate:
            # 首次安装只接受 bootstrap 模式的候选（doc 17 §4.1）：没有发布基线，三个镜像都是本次标签
            self.candidate.write_text(
                json.dumps(self.candidate_data(rid=cmd[3], base=None)), encoding="utf-8"
            )
        return subprocess.run(
            cmd, env=env, capture_output=True, text=True, timeout=120, check=False
        )

    def app_config(self, rid, text=CANDIDATE_ENV):
        """为一次发布准备候选配置目录（doc 16 §3.2）；已存在的文件不改写。"""
        target = self.pending / rid
        for svc in BACKENDS:
            path = target / f"{svc}.env"
            if not path.exists():
                self._private_env(path, text)
        return target

    @staticmethod
    def _private_env(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(0o600)

    def envfiles(self) -> list[str]:
        """每次 Compose 调用及其使用的两个后端 env 文件；脚本未覆盖时记为 -。"""
        log = self.root / "envfiles.log"
        return log.read_text().splitlines() if log.exists() else []

    def state(self) -> dict:
        f = self.root / "state" / "deployment.json"
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}

    def calls(self) -> str:
        return self.log.read_text(encoding="utf-8") if self.log.exists() else ""

    def set_state(self, phase, current=None, previous=None):
        for rid in (current, previous):
            if rid:
                self.snapshot(rid)
        f = self.root / "state" / "deployment.json"
        f.write_text(
            json.dumps(
                {
                    "phase": phase,
                    "current": current,
                    "previous": previous,
                    "last_operation": "-",
                }
            ),
            encoding="utf-8",
        )


# ---------------------------------------------------------------- doc 16：后端 env 随发布同步


def envfiles_of(line: str) -> tuple[str, str]:
    """ENVFILES 记录行 → (METAWEAVE_ENV_FILE, NL2SQL_ENV_FILE)；脚本未覆盖时为 -。"""
    mw, nl = line.split(" :: ", 1)[1].split(" ")
    return mw.partition("=")[2], nl.partition("=")[2]


def formal_binding(env) -> tuple[str, str]:
    """正式 env 的路径：部署根目录 config/ 里的两份文件（doc 16 §1）。doc 16 起部署脚本的
    Compose 调用、受保护变量比较、正式文件的更新与恢复共用这一组路径，不取调用方或 deploy.env 的取值。"""
    return str(env.formal["metaweave"]), str(env.formal["nl2sql"])


def compose_file_of(line: str) -> str:
    """ENVFILES 记录行里这次 Compose 调用使用的 Compose 文件（-f 的值）。"""
    return line.split(" :: ", 1)[0].split(" -f ", 1)[1].split(" ", 1)[0]


def candidate_binding(env, rid="R1") -> tuple[str, str]:
    return str(env.pending / rid / "metaweave.env"), str(env.pending / rid / "nl2sql.env")


def backend_ups(env) -> list[tuple[str, str]]:
    """按发生顺序列出每次后端 up 使用的 env 文件。"""
    return [
        envfiles_of(line)
        for line in env.envfiles()
        if "up -d --no-deps --no-build --pull never --force-recreate metaweave nl2sql" in line
    ]


def config_checks(env) -> list[tuple[str, str]]:
    """按发生顺序列出每次目标配置预检（容器内加载应用配置）使用的 env 文件。"""
    return [
        envfiles_of(line) for line in env.envfiles() if "load_base_db_agent_config" in line
    ]


def without_raw_env(text: str) -> str:
    old = (
        "      - path: ${NL2SQL_ENV_FILE:?deploy.env 需提供 NL2SQL_ENV_FILE}\n"
        "        format: raw\n"
    )
    assert old in text
    return text.replace(
        old, "      - ${NL2SQL_ENV_FILE:?deploy.env 需提供 NL2SQL_ENV_FILE}\n"
    )


def break_raw_env_format(env, rid) -> None:
    """把快照里的 env_file 改回普通写法，并同步清单哈希：快照本身仍然自洽。"""
    target = env.root / "releases" / rid
    compose = target / "compose.yaml"
    compose.write_text(
        without_raw_env(compose.read_text(encoding="utf-8")), encoding="utf-8"
    )
    manifest_path = target / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["config_hashes"]["compose.yaml"] = hashlib.sha256(
        compose.read_bytes()
    ).hexdigest()
    manifest_path.write_text(json.dumps(manifest))


def deploy_copy_without_raw(tmp_path) -> Path:
    """复制一套部署配置并把 nl2sql 的 env_file 改回普通写法，用作本次发布的候选 Compose。"""
    target = tmp_path / "deploy"
    for name in SNAPSHOT_FILES:
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / "deploy" / name, target / name)
    compose = target / "compose.yaml"
    compose.write_text(
        without_raw_env(compose.read_text(encoding="utf-8")), encoding="utf-8"
    )
    return compose


def config_dir_names(env) -> list[str]:
    return sorted(path.name for path in (env.root / "config").iterdir())


def change_log(result) -> list[str]:
    """发布日志里的配置变更行（去掉 deploy.sh 的日志前缀），按输出顺序。"""
    return [
        match.group(1)
        for match in (
            re.search(r"^\[deploy\] \d\d:\d\d:\d\d 配置变更 (.+)$", line)
            for line in result.stdout.splitlines()
        )
        if match
    ]


class TestGuards:
    def test_no_state_release_refuses(self, tmp_path):
        env = Env(tmp_path)
        r = env.run("release", "R1")
        assert r.returncode != 0
        assert "ready" in r.stderr

    def test_release_with_marker_refuses(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        (env.root / "control" / "maintenance").write_text("", encoding="utf-8")
        r = env.run("release", "R1")
        assert r.returncode != 0
        assert "维护标记" in r.stderr

    def test_rollback_target_outside_refs_refuses(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("ready", current="R0", previous="R1")
        r = env.run("rollback", "R9")
        assert r.returncode != 0
        assert "current" in r.stderr and "previous" in r.stderr


class TestRelease:
    def _ready(self, env):
        env.set_state("ready", current="R0")

    def test_release_reusing_the_current_release_id_is_a_config_error(self, tmp_path):
        """doc 16 §3.1：应用新配置必须用新的 release_id；同版本只读核验走 bootstrap/rollback。"""
        env = Env(tmp_path)
        self._ready(env)
        env.app_config("R0")
        # 候选配置和候选清单都为 R0 备齐：唯一拦住这次发布的只能是"同版本"这条规则
        manifest = tmp_path / "candidate-R0.json"
        manifest.write_text(json.dumps(env.manifest("R0")), encoding="utf-8")
        before = env.state()
        result = env.run(
            "release",
            "R0",
            extra={
                "CANDIDATE_MANIFEST": str(manifest),
                "CANDIDATE_APP_CONFIG_DIR": str(env.pending / "R0"),
            },
        )
        assert result.returncode != 0 and "R0" in result.stderr
        assert env.state() == before
        assert "up " not in env.calls() and "enter" not in env.calls()

    def test_release_b_success_flow(self, tmp_path):
        env = Env(tmp_path)
        self._ready(env)
        r = env.run("release", "R1")
        assert r.returncode == 0, r.stderr
        state = env.state()
        assert (
            state["current"] == "R1"
            and state["previous"] == "R0"
            and state["phase"] == "ready"
        )
        calls = env.calls()
        # §7.4 成功边界顺序：enter（排空）→ up 后端 → maintenance 冒烟 → leave → public 冒烟
        i_enter = calls.index("exec -T metaweave sh -eu -c")
        i_up = calls.index("up -d --no-deps --no-build --pull never --force-recreate metaweave nl2sql")
        assert i_enter < i_up
        assert "maintenance" in calls and "public" in calls
        assert calls.index(
            "up -d --no-deps --no-build --pull never --force-recreate metaweave nl2sql"
        ) < calls.index("--mode maintenance")
        assert (
            calls.index("--mode maintenance") < calls.rindex("leave")
            or "leave" in calls
        )

    def test_public_smoke_fail_rolls_back_to_current(self, tmp_path):
        env = Env(tmp_path)
        self._ready(env)
        r = env.run("release", "R1", extra={"FAIL_SMOKE_MODE": "--mode public"})
        assert r.returncode != 0
        state = env.state()
        assert state["current"] == "R0" and state["phase"] == "ready"
        assert "已恢复" in (r.stderr + r.stdout) or "恢复" in state.get(
            "last_operation", ""
        )


class TestDrain:
    def test_drain_timeout_cancels_without_recreate(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        r = env.run("release", "R1", extra={"DEPLOY_ACTIVE": "2"})
        assert r.returncode != 0
        assert "排空超时" in r.stderr
        calls = env.calls()
        assert "up -d --no-deps --no-build --pull never --force-recreate metaweave nl2sql" not in calls
        assert "leave" in calls  # 已 leave 退出维护


class TestBootstrap:
    def test_fresh_bootstrap_success(self, tmp_path):
        env = Env(tmp_path)
        r = env.run("bootstrap", "R1")
        assert r.returncode == 0, r.stderr
        state = env.state()
        assert (
            state["current"] == "R1"
            and state["previous"] is None
            and state["phase"] == "ready"
        )
        calls = env.calls()
        assert "01-create-databases" in calls
        assert "metaweave --mode initialize" in calls
        assert "maintenance" in calls and "public" in calls

    def test_bootstrap_with_current_ready_other_version_refuses(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        r = env.run("bootstrap", "R1")
        assert r.returncode != 0
        assert "release" in r.stderr

    def test_bootstrap_non_ready_with_current_refuses_to_rollback(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("deploying", current="R0")
        r = env.run("bootstrap", "R1")
        assert r.returncode != 0
        assert "rollback" in r.stderr


class TestBringUpAppsExplicitFailure:
    """bring_up_apps 显式 return 1（审核 P1：|| 上下文禁用 set -e）。"""

    def test_backend_replace_failure_triggers_recovery(self, tmp_path):
        """后端替换命令失败(exit 42) → ok=0 → 自动回退到旧版本。"""
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        r = env.run("release", "R1", extra={"DEPLOY_UP_FAIL": "1"})
        assert r.returncode != 0
        state = env.state()
        assert state["current"] == "R0", f"应回退到 R0，实际 {state}"
        assert state["phase"] == "ready"

    def test_unhealthy_new_release_triggers_recovery(self, tmp_path):
        """新版持续未达 healthy → 不直接退出，自动恢复旧版本。"""
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        r = env.run("release", "R1", extra={"DEPLOY_UNHEALTHY_NEW_RELEASE": "1"})
        assert r.returncode != 0
        assert "metaweave 未达 healthy" in r.stdout + r.stderr
        state = env.state()
        assert state["current"] == "R0", f"应回退到 R0，实际 {state}"
        assert state["phase"] == "ready"
        ups = [
            line
            for line in env.calls().splitlines()
            if line.startswith("up ")
            and line.endswith("--force-recreate metaweave nl2sql")
        ]
        assert len(ups) == 2, f"应有发布和回退两次后端 up，实际 {ups}"


class TestAutoRollbackRebind:
    """自动回退须重绑镜像环境变量到旧版本（审核 P1）。"""

    def test_rollback_branch_rebinds_to_old_version(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        r = env.run("release", "R1", extra={"FAIL_SMOKE_MODE": "--mode public"})
        assert r.returncode != 0
        calls = env.calls()
        # 回退分支的 up 应出现在 release 的 up 之后
        ups = [line for line in calls.splitlines() if "force-recreate" in line]
        assert len(ups) >= 2, f"应有两次 up（发布+回退），实际 {len(ups)}: {ups}"
        state = env.state()
        assert state["current"] == "R0" and state["phase"] == "ready"


class TestRollback:
    def _setup(self, env):
        env.set_state("deploying", current="R0", previous="R1")

    def test_rollback_previous_swaps_refs(self, tmp_path):
        env = Env(tmp_path)
        self._setup(env)
        r = env.run("rollback", "R1")
        assert r.returncode == 0, r.stderr
        state = env.state()
        assert (
            state["current"] == "R1"
            and state["previous"] == "R0"
            and state["phase"] == "ready"
        )

    def test_rollback_upstream_mismatch_refuses_before_maintenance(self, tmp_path):
        env = Env(tmp_path)
        self._setup(env)
        path = env.root / "releases" / "R1" / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest["upstream_images"]["POSTGRES_IMAGE"] = "p@OTHER"
        path.write_text(json.dumps(manifest))
        r = env.run("rollback", "R1")
        assert r.returncode != 0
        assert "POSTGRES_IMAGE" in r.stderr
        assert "enter" not in env.calls()

    def test_rollback_same_version_ready_verify_only(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("ready", current="R0", previous="R1")
        r = env.run("rollback", "R0")
        assert r.returncode == 0, r.stderr
        assert env.state()["previous"] == "R1"  # 不变
        assert "up " not in env.calls().replace("up -d --no-deps", "")


class TestScriptQuality:
    def test_bash_syntax(self):
        r = subprocess.run(
            ["bash", "-n", str(SCRIPT)], capture_output=True, text=True, check=False
        )
        assert r.returncode == 0, r.stderr

    def test_executable(self):
        assert SCRIPT.stat().st_mode & stat.S_IXUSR


class TestReleaseSnapshots:
    def test_new_snapshot_uses_candidate_and_complete_relative_files(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        result = env.run("release", "R1")
        assert result.returncode == 0, result.stderr
        target = env.root / "releases" / "R1"
        data = json.loads((target / "manifest.json").read_text())
        assert data["applications"]["nl2sql"]["image"] == "insightweave/nl2sql:R1"
        assert data["source_sha"] == SOURCE_SHA
        assert all((target / name).is_file() for name in SNAPSHOT_FILES)

    def test_missing_or_wrong_candidate_stops_before_enter(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        env.candidate.unlink()
        result = env.run("release", "R1")
        assert result.returncode != 0
        assert "enter" not in env.calls()
        assert env.state()["phase"] == "ready"

    def test_rollback_selects_old_compose_and_current_secrets(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("deploying", current="R1", previous="R0")
        result = env.run("rollback", "R0")
        assert result.returncode == 0, result.stderr
        calls = [line for line in env.calls().splitlines() if line.startswith("up ")]
        assert calls
        assert all(f"-f {env.root}/releases/R0/compose.yaml" in line for line in calls)
        assert all(f"--env-file {env.env_file}" in line for line in calls)
        assert all("--no-deps" in line for line in calls)

    def test_automatic_recovery_uses_old_snapshot(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        result = env.run("release", "R1", extra={"FAIL_SMOKE_MODE": "--mode public"})
        assert result.returncode != 0
        calls = [line for line in env.calls().splitlines() if line.startswith("up ")]
        assert any(f"-f {env.root}/releases/R1/compose.yaml" in line for line in calls)
        assert any(f"-f {env.root}/releases/R0/compose.yaml" in line for line in calls)
        assert env.state()["current"] == "R0" and env.state()["phase"] == "ready"

    def test_missing_legacy_current_snapshot_blocks_new_release_before_maintenance(
        self, tmp_path
    ):
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        (env.root / "releases/R0/manifest.json").unlink()
        result = env.run("release", "R1")
        assert result.returncode != 0
        assert "enter" not in env.calls()
        assert env.state()["phase"] == "ready"

    def test_http_smoke_cannot_hide_wrong_container_id(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        result = env.run("release", "R1", extra={"DEPLOY_WRONG_IMAGE": "1"})
        assert result.returncode != 0
        assert env.state()["current"] != "R1"


class TestPreflight:
    def test_contract_failure_does_not_enter_maintenance_or_change_state(
        self, tmp_path
    ):
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        result = env.run("release", "R1", extra={"DEPLOY_CONTRACT_VERSION": "99"})
        assert result.returncode != 0
        assert env.state()["phase"] == "ready" and env.state()["current"] == "R0"
        assert "enter" not in env.calls() and "up " not in env.calls()
        assert not (env.root / "control/maintenance").exists()

    def test_upstream_mismatch_does_not_touch_containers(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        result = env.run("release", "R1", extra={"DEPLOY_WRONG_UPSTREAM": "attu"})
        assert result.returncode != 0 and "attu" in result.stderr
        assert "enter" not in env.calls() and "up " not in env.calls()

    def test_infra_failure_cancels_before_marker_and_recreate(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        result = env.run("release", "R1", extra={"DEPLOY_INFRA_FAIL": "1"})
        assert result.returncode != 0 and "milvus" in result.stderr
        assert env.state()["phase"] == "ready"
        assert "enter" not in env.calls() and "up " not in env.calls()

    def test_release_preflight_precedes_enter(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        result = env.run("release", "R1")
        assert result.returncode == 0, result.stderr
        calls = env.calls()
        assert calls.index("infra ") < calls.index("/_deploy/enter")

    def test_bootstrap_checks_infra_after_initialization(self, tmp_path):
        env = Env(tmp_path)
        result = env.run("bootstrap", "R1")
        assert result.returncode == 0, result.stderr
        assert env.calls().index("milvus --mode initialize") < env.calls().index(
            "infra "
        )

    def test_rollback_skips_confirmed_stopped_backend_but_not_live_unknown(
        self, tmp_path
    ):
        env = Env(tmp_path)
        env.set_state("deploying", current="R1", previous="R0")
        result = env.run("rollback", "R0", extra={"DEPLOY_STOPPED_SERVICE": "nl2sql"})
        assert result.returncode == 0, result.stderr
        assert env.state()["phase"] == "ready" and env.state()["current"] == "R0"
        # 排空只 enter 当时还在运行的后端；替换后两端照常 leave。
        control_calls = [
            line for line in env.calls().splitlines() if line.startswith("exec ")
        ]
        assert not any(
            "exec -T nl2sql " in line and "/_deploy/enter" in line
            for line in control_calls
        )

    def test_rollback_live_control_failure_stops_before_enter(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("deploying", current="R1", previous="R0")
        result = env.run(
            "rollback", "R0", extra={"DEPLOY_CONTROL_FAIL_SERVICE": "nl2sql"}
        )
        assert result.returncode != 0
        assert "enter" not in env.calls() and "up " not in env.calls()


class TestSameVersionRecovery:
    def test_first_start_has_maintenance_marker_before_any_service_starts(
        self, tmp_path
    ):
        env = Env(tmp_path)
        result = env.run("bootstrap", "R1", extra={"DEPLOY_EMPTY_PROJECT": "1"})
        assert result.returncode == 0, result.stderr
        assert "up-marker present" in env.calls()
        assert "up-marker absent" not in env.calls()
        assert not (env.root / "control/maintenance").exists()

    def test_same_bootstrap_is_read_only_and_keeps_both_refs(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("ready", current="R0", previous="P")
        result = env.run("bootstrap", "R0")
        assert result.returncode == 0, result.stderr
        assert env.state()["current"] == "R0" and env.state()["previous"] == "P"
        assert "up " not in env.calls() and "initialize" not in env.calls()
        assert "enter" not in env.calls()

    # release <current> 自 doc 16 起是配置错误（见 TestRelease），同版本核验只剩 bootstrap
    @pytest.mark.parametrize("command", ["bootstrap"])
    @pytest.mark.parametrize(
        "fault", ["image", "marker", "closed", "smoke", "snapshot"]
    )
    def test_failed_same_version_check_marks_recovery_without_replacing(
        self, tmp_path, command, fault
    ):
        env = Env(tmp_path)
        env.set_state("ready", current="R0", previous="P")
        extra = {}
        if fault == "image":
            (env.root / ".live-nl2sql").write_text("BAD")
        elif fault == "marker":
            (env.root / "control/maintenance").touch()
        elif fault == "closed":
            extra["DEPLOY_MAINTAINING"] = "true"
        elif fault == "smoke":
            extra["FAIL_SMOKE_MODE"] = "--mode public"
        else:
            (env.root / "releases/R0/manifest.json").unlink()
        result = env.run(command, "R0", extra=extra)
        assert result.returncode != 0
        assert env.state()["phase"] == "recovery_required"
        assert env.state()["current"] == "R0" and env.state()["previous"] == "P"
        assert "up " not in env.calls() and "enter" not in env.calls()
        assert "rollback R0" in result.stdout + result.stderr

    @pytest.mark.parametrize(
        "fault", ["image", "marker", "closed", "smoke", "stopped", "absent"]
    )
    def test_rollback_current_recovers_bad_ready_site_and_preserves_previous(
        self, tmp_path, fault
    ):
        env = Env(tmp_path)
        env.set_state("ready", current="R0", previous="P")
        extra = {}
        if fault == "image":
            (env.root / ".live-nl2sql").write_text("BAD")
        elif fault == "marker":
            (env.root / "control/maintenance").touch()
        elif fault == "closed":
            extra["DEPLOY_MAINTAINING"] = "true"
        elif fault == "smoke":
            extra["FAIL_SMOKE_MODE"] = "--mode public"
        else:
            extra["DEPLOY_" + fault.upper() + "_SERVICE"] = "nl2sql"
        result = env.run("rollback", "R0", extra=extra)
        assert result.returncode == 0, result.stderr
        assert env.state()["phase"] == "ready"
        assert env.state()["current"] == "R0" and env.state()["previous"] == "P"
        assert (env.root / ".live-nl2sql").read_text().strip() == "R0"
        calls = env.calls()
        if fault in ("image", "stopped", "absent"):
            assert "up -d --no-deps --no-build --pull never --force-recreate nl2sql" in calls
            assert "up -d --no-deps --no-build --pull never --force-recreate metaweave nl2sql" not in calls
        else:
            assert "up -d --no-deps --no-build --pull never --force-recreate metaweave nl2sql" in calls
        assert calls.index("/_deploy/enter") < calls.index("up -d")
        assert calls.index("--mode maintenance") < calls.rindex("--mode public")
        assert (
            "initialize" not in calls
            and not (env.root / "control/maintenance").exists()
        )

    def test_rollback_current_unknown_live_control_requires_manual_recovery(
        self, tmp_path
    ):
        env = Env(tmp_path)
        env.set_state("ready", current="R0", previous="P")
        result = env.run(
            "rollback", "R0", extra={"DEPLOY_CONTROL_FAIL_SERVICE": "nl2sql"}
        )
        assert result.returncode != 0
        assert env.state()["phase"] == "recovery_required"
        assert env.state()["previous"] == "P"
        assert "enter" not in env.calls() and "up " not in env.calls()

    def test_bootstrap_database_only_retry_does_not_enter_absent_backends(
        self, tmp_path
    ):
        env = Env(tmp_path)
        result = env.run(
            "bootstrap",
            "R1",
            extra={"DEPLOY_ABSENT_SERVICES": "metaweave nl2sql frontend"},
        )
        assert result.returncode == 0, result.stderr
        assert env.state()["current"] == "R1"
        assert "/_deploy/enter" not in env.calls()
        assert "up-marker absent" not in env.calls()

    @pytest.mark.parametrize(
        "failure", ["none", "metaweave", "nl2sql", "smoke"]
    )
    def test_drain_timeout_only_marks_ready_after_confirming_original_site(
        self, tmp_path, failure
    ):
        # 运行中的后端镜像不符（原 image 故障）自 doc 17 起在排空之前就被拒绝，见 TestDoc17Replacement
        env = Env(tmp_path)
        env.set_state("ready", current="R0", previous="P")
        extra = {"DEPLOY_ACTIVE": "2"}
        if failure in ("metaweave", "nl2sql"):
            extra["DEPLOY_LEAVE_FAIL_SERVICE"] = failure
        elif failure == "smoke":
            extra["FAIL_SMOKE_MODE"] = "--mode public"
        result = env.run("release", "R1", extra=extra)
        assert result.returncode != 0
        assert env.state()["phase"] == (
            "ready" if failure == "none" else "recovery_required"
        )
        assert env.state()["current"] == "R0" and env.state()["previous"] == "P"
        assert "up " not in env.calls()
        if failure == "none":
            assert "--mode public" in env.calls()
            assert not (env.root / "control/maintenance").exists()

    def test_failed_actual_restore_stays_non_ready(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("ready", current="R0", previous="P")
        (env.root / "control/maintenance").touch()
        result = env.run("rollback", "R0", extra={"DEPLOY_UP_FAIL": "1"})
        assert result.returncode != 0
        assert env.state()["phase"] == "recovery_required"
        assert env.state()["current"] == "R0" and env.state()["previous"] == "P"
        assert (env.root / "control/maintenance").exists()

    def test_drain_timeout_keeps_existing_maintenance_closed(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("recovery_required", current="R0", previous="P")
        (env.root / "control/maintenance").touch()
        result = env.run("rollback", "R0", extra={"DEPLOY_ACTIVE": "2"})
        assert result.returncode != 0
        assert env.state()["phase"] == "recovery_required"
        assert (env.root / "control/maintenance").exists()
        assert "up " not in env.calls() and "/_deploy/leave" not in env.calls()


class TestApocPreparation:
    def test_first_copy_is_verified_and_readable_before_neo4j_start(self, tmp_path):
        env = Env(tmp_path)
        env.plugin_jar.unlink()
        result = env.run("bootstrap", "R1", extra={"DEPLOY_STOPPED_SERVICE": "neo4j"})
        assert result.returncode == 0, result.stderr
        assert env.plugin_jar.read_bytes() == b"fixed image APOC core"
        assert stat.S_IMODE(env.plugin_jar.stat().st_mode) == 0o644
        assert not list((env.plugin / "plugins").glob(".apoc.*"))
        assert env.calls().index(" run --rm ") < env.calls().index(
            "up -d postgres neo4j milvus"
        )

    @pytest.mark.parametrize("running", [False, True])
    def test_matching_file_keeps_inode_mtime_and_other_plugins(self, tmp_path, running):
        env = Env(tmp_path)
        (env.plugin / "plugins/other.jar").write_bytes(b"other plugin")
        before = env.plugin_jar.stat()
        extra = {} if running else {"DEPLOY_STOPPED_SERVICE": "neo4j"}
        result = env.run("bootstrap", "R1", extra=extra)
        assert result.returncode == 0, result.stderr
        after = env.plugin_jar.stat()
        assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
        assert (env.plugin / "plugins/other.jar").read_bytes() == b"other plugin"
        if running:
            assert "readonly" in env.calls() or ":/plugins:ro" in env.calls()
            assert "volume create" not in env.calls()

    @pytest.mark.parametrize(
        "fault",
        [
            "damaged",
            "duplicate",
            "hidden_duplicate",
            "unknown_name",
            "source_missing",
            "source_duplicate",
        ],
    )
    def test_conflicting_files_stop_bootstrap_and_preserve_originals(
        self, tmp_path, fault
    ):
        env = Env(tmp_path)
        if fault == "damaged":
            env.plugin_jar.write_bytes(b"damaged")
        elif fault == "duplicate":
            (env.plugin / "plugins/apoc-old.jar").write_bytes(b"older")
        elif fault == "hidden_duplicate":
            (env.plugin / "plugins/.apoc-old.jar").write_bytes(b"older")
        elif fault == "unknown_name":
            env.plugin_jar.rename(env.plugin / "plugins/apoc-custom.jar")
        elif fault == "source_missing":
            env.source_jar.unlink()
        else:
            (env.plugin / "labs/apoc-other-core.jar").write_bytes(b"another source")
        before = {p.name: p.read_bytes() for p in (env.plugin / "plugins").iterdir()}
        result = env.run("bootstrap", "R1", extra={"DEPLOY_STOPPED_SERVICE": "neo4j"})
        assert result.returncode != 0
        assert "up " not in env.calls()
        assert env.state()["phase"] == "recovery_required"
        assert {
            p.name: p.read_bytes() for p in (env.plugin / "plugins").iterdir()
        } == before

    @pytest.mark.parametrize(
        "fault",
        [
            "missing",
            "damaged",
            "duplicate",
            "wrong_mount",
            "missing_volume",
            "unknown_state",
        ],
    )
    def test_live_neo4j_only_checks_actual_plugin_volume(self, tmp_path, fault):
        env = Env(tmp_path)
        extra = {}
        if fault == "missing":
            env.plugin_jar.unlink()
        elif fault == "damaged":
            env.plugin_jar.write_bytes(b"damaged")
        elif fault == "duplicate":
            (env.plugin / "plugins/APOC-old.JAR").write_bytes(b"older")
        elif fault == "wrong_mount":
            extra["DEPLOY_PLUGIN_MOUNT"] = "volume:other-plugins"
        elif fault == "missing_volume":
            extra["DEPLOY_VOLUME_MISSING"] = "1"
        else:
            extra["DEPLOY_NEO4J_STATE"] = "unknown"
        before = {p.name: p.read_bytes() for p in (env.plugin / "plugins").iterdir()}
        result = env.run("bootstrap", "R1", extra=extra)
        assert result.returncode != 0
        assert "up " not in env.calls() and "volume create" not in env.calls()
        assert {
            p.name: p.read_bytes() for p in (env.plugin / "plugins").iterdir()
        } == before

    @pytest.mark.parametrize("command", ["volume", "cp", "chmod", "sha256sum", "mv"])
    def test_preparation_failure_cleans_only_own_temp_and_never_starts_services(
        self, tmp_path, command
    ):
        env = Env(tmp_path)
        env.plugin_jar.unlink()
        (env.plugin / "plugins/other.jar").write_bytes(b"keep")
        (env.plugin / "plugins/.apoc.previous").write_bytes(b"unrelated old temp")
        extra = {"DEPLOY_STOPPED_SERVICE": "neo4j"}
        if command == "volume":
            extra["DEPLOY_VOLUME_FAIL"] = "1"
        else:
            shim = env.plugin / "bin" / command
            body = "exit 8"
            if command == "cp":
                body = 'printf partial > "$2"; exit 8'
            elif command == "sha256sum":
                body = 'case "$1" in */.apoc.*) printf "%064d  %s\\n" 0 "$1" ;; *) exec /usr/bin/sha256sum "$@" ;; esac'
            shim.write_text("#!/bin/sh\n" + body + "\n")
            shim.chmod(0o755)
        result = env.run("bootstrap", "R1", extra=extra)
        assert result.returncode != 0
        assert "up " not in env.calls() and not env.plugin_jar.exists()
        assert {p.name: p.read_bytes() for p in (env.plugin / "plugins").iterdir()} == {
            "other.jar": b"keep",
            ".apoc.previous": b"unrelated old temp",
        }

    @pytest.mark.parametrize("damaged", [False, True])
    def test_same_version_bootstrap_checks_plugin_read_only_and_keeps_refs(
        self, tmp_path, damaged
    ):
        env = Env(tmp_path)
        env.set_state("ready", current="R0", previous="P")
        if damaged:
            env.plugin_jar.write_bytes(b"damaged")
        before = env.plugin_jar.stat()
        result = env.run("bootstrap", "R0")
        assert (result.returncode == 0) is (not damaged)
        assert env.state()["phase"] == ("recovery_required" if damaged else "ready")
        assert env.state()["current"] == "R0" and env.state()["previous"] == "P"
        assert "up " not in env.calls() and "volume create" not in env.calls()
        assert env.plugin_jar.stat().st_ino == before.st_ino
        assert "readonly" in env.calls() or ":/plugins:ro" in env.calls()


class TestHostPortPreflight:
    # release <current> 自 doc 16 起是配置错误，轮不到端口核验
    @pytest.mark.parametrize("command", ["bootstrap", "rollback"])
    def test_same_version_verification_does_not_accept_foreign_port(
        self, tmp_path, command
    ):
        env = Env(tmp_path)
        env.set_state("ready", current="R0", previous="P")
        result = env.run(command, "R0", extra={"DEPLOY_PORT_CONFLICT": "1"})
        assert result.returncode != 0
        assert env.state()["phase"] == "recovery_required"
        assert env.state()["current"] == "R0" and env.state()["previous"] == "P"
        assert "up " not in env.calls() and "enter" not in env.calls()

    @pytest.mark.parametrize("command", ["bootstrap", "release", "rollback"])
    def test_foreign_binding_refuses_before_maintenance_or_replacement(
        self, tmp_path, command
    ):
        env = Env(tmp_path)
        if command == "release":
            env.set_state("ready", current="R0", previous="P")
        elif command == "rollback":
            env.set_state("recovery_required", current="R1", previous="R0")
        before = env.state()
        result = env.run(
            command,
            "R0" if command == "rollback" else "R1",
            extra={"DEPLOY_PORT_CONFLICT": "1"},
        )
        assert result.returncode != 0 and "6432" in result.stderr
        assert env.state() == before
        assert "enter" not in env.calls() and "up " not in env.calls()
        assert not (env.root / "control/maintenance").exists()

    @pytest.mark.parametrize(
        "fault", ["DEPLOY_PORT_QUERY_FAIL", "DEPLOY_PORT_WRONG_SERVICE"]
    )
    def test_existing_project_container_does_not_bypass_port_ownership(
        self, tmp_path, fault
    ):
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        result = env.run("release", "R1", extra={fault: "1"})
        assert result.returncode != 0
        assert env.state()["phase"] == "ready"
        assert "up " not in env.calls() and "enter" not in env.calls()


class TestFinalReviewRegressions:
    def test_same_tag_wrong_frontend_image_is_actually_recovered(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("ready", current="R0", previous="P")
        (env.root / ".live-frontend").write_text("BAD")
        result = env.run(
            "rollback",
            "R0",
            extra={"DEPLOY_FRONTEND_IMAGE": "insightweave/frontend:R0"},
        )
        assert result.returncode == 0, result.stderr
        assert env.state()["phase"] == "ready" and env.state()["previous"] == "P"
        assert (env.root / ".live-frontend").read_text().strip() == "R0"

    def test_rollback_recreates_frontend_even_when_its_image_matches(self, tmp_path):
        """doc 17 §4.2：手动回退按目标快照重建全部三个应用，即使前端镜像与现场相同，
        也重新应用目标 Compose，这样才能恢复同镜像下的旧配置；保留并 reload 只属于正常发布。"""
        env = Env(tmp_path)
        env.set_state("recovery_required", current="R0", previous="P")
        result = env.run(
            "rollback",
            "R0",
            extra={"DEPLOY_FRONTEND_IMAGE": "insightweave/frontend:R0"},
        )
        assert result.returncode == 0, result.stderr
        ups = [line for line in env.calls().splitlines() if line.startswith("up ")]
        assert [line.split("up -d --no-deps --no-build --pull never --force-recreate ", 1)[1] for line in ups] == [
            "metaweave nl2sql",
            "frontend",
        ]
        assert "nginx -s reload" not in env.calls()
        assert env.state()["phase"] == "ready" and env.state()["previous"] == "P"
        assert (env.root / ".live-frontend").read_text().strip() == "R0"

    @pytest.mark.parametrize(
        "fault", ["truncated", "not_maintaining", "failed_transport"]
    )
    def test_unknown_drain_state_does_not_replace_containers(self, tmp_path, fault):
        env = Env(tmp_path)
        env.set_state("ready", current="R0", previous="P")
        result = env.run("release", "R1", extra={"DEPLOY_DRAIN_STATE_FAULT": fault})
        assert result.returncode != 0
        assert "up " not in env.calls()
        assert env.state()["phase"] == "recovery_required"
        assert (env.root / "control/maintenance").exists()

    @pytest.mark.parametrize("once", [False, True])
    def test_leave_failure_enters_recovery_and_never_leaves_unknown_site_open(
        self, tmp_path, once
    ):
        env = Env(tmp_path)
        env.set_state("ready", current="R0", previous="P")
        extra = (
            {"DEPLOY_LEAVE_FAIL_ONCE": "1"}
            if once
            else {"DEPLOY_LEAVE_FAIL_SERVICE": "nl2sql"}
        )
        result = env.run("release", "R1", extra=extra)
        assert result.returncode != 0
        assert env.state()["current"] == "R0" and env.state()["previous"] == "P"
        assert env.state()["phase"] == ("ready" if once else "recovery_required")
        assert (env.root / "control/maintenance").exists() is (not once)
        assert (env.root / ".maintaining-metaweave").read_text().strip() == (
            "false" if once else "true"
        )
        assert (
            len(
                [
                    line
                    for line in env.calls().splitlines()
                    if line.startswith("up ") and line.endswith(" metaweave nl2sql")
                ]
            )
            == 2
        )

    def test_recovery_preflight_failure_keeps_marker_and_closes_opened_backend(
        self, tmp_path
    ):
        env = Env(tmp_path)
        env.set_state("ready", current="R0", previous="P")
        result = env.run(
            "release",
            "R1",
            extra={
                "FAIL_SMOKE_MODE": "--mode public",
                "DEPLOY_INFRA_FAIL_ON_RECOVERY": "1",
            },
        )
        assert result.returncode != 0
        assert env.state()["phase"] == "recovery_required"
        assert (env.root / "control/maintenance").exists()
        assert (env.root / ".maintaining-metaweave").read_text().strip() == "true"
        assert (env.root / ".maintaining-nl2sql").read_text().strip() == "true"

    def test_target_nl_config_failure_stops_before_maintenance(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        result = env.run("release", "R1", extra={"DEPLOY_TARGET_CONFIG_FAIL": "1"})
        assert result.returncode != 0
        assert env.state()["phase"] == "ready" and env.state()["current"] == "R0"
        assert "enter" not in env.calls() and "up " not in env.calls()
        assert not (env.root / "control/maintenance").exists()
        assert "private configuration details" not in result.stdout + result.stderr


# ---------------------------------------------------------------- doc 16：候选配置的准入


class TestAppConfigCandidate:
    def _ready(self, env):
        env.set_state("ready", current="R0")

    def test_release_without_candidate_config_is_refused_before_any_change(
        self, tmp_path
    ):
        env = Env(tmp_path)
        self._ready(env)
        result = env.run("release", "R1", extra={"CANDIDATE_APP_CONFIG_DIR": ""})
        assert result.returncode != 0
        assert "CANDIDATE_APP_CONFIG_DIR" in result.stderr
        assert env.state()["phase"] == "ready" and env.state()["current"] == "R0"
        assert "enter" not in env.calls() and "up " not in env.calls()

    @pytest.mark.parametrize(
        "fault",
        ["other_release", "missing_dir", "missing_metaweave", "world_readable"],
    )
    def test_candidate_config_must_belong_to_this_release_and_stay_private(
        self, tmp_path, fault
    ):
        env = Env(tmp_path)
        self._ready(env)
        candidate = env.app_config("R1")
        extra = {}
        if fault == "other_release":
            extra["CANDIDATE_APP_CONFIG_DIR"] = str(env.app_config("R9"))
        elif fault == "missing_dir":
            shutil.rmtree(candidate)
        elif fault == "missing_metaweave":
            (candidate / "metaweave.env").unlink()
        else:
            (candidate / "nl2sql.env").chmod(0o644)
        before = env.state()
        result = env.run("release", "R1", extra=extra)
        assert result.returncode != 0 and "候选配置" in result.stderr
        assert env.state() == before
        assert "enter" not in env.calls() and "up " not in env.calls()
        assert all(
            path.read_text(encoding="utf-8") == FORMAL_ENV
            for path in env.formal.values()
        )

    @pytest.mark.parametrize(
        ("service", "key", "replacement"),
        [
            ("metaweave", "DEPLOY_CONTROL_TOKEN", "DEPLOY_CONTROL_TOKEN=other-t0k"),
            ("nl2sql", "DEPLOY_CONTROL_TOKEN", "DEPLOY_CONTROL_TOKEN=other-t0k"),
            ("metaweave", "SOURCE_CREDENTIAL_KEY", "SOURCE_CREDENTIAL_KEY=other-cr3d"),
            ("nl2sql", "SOURCE_CREDENTIAL_KEY", "SOURCE_CREDENTIAL_KEY=other-cr3d"),
            ("nl2sql", "SOURCE_CREDENTIAL_KEY", ""),  # 候选里没有这一项：无法确认
        ],
    )
    def test_control_token_and_credential_key_must_match_the_formal_config(
        self, tmp_path, service, key, replacement
    ):
        """排空旧容器和冒烟都靠正式令牌；密钥变了就解不开平台库里已登记的数据源凭据。"""
        env = Env(tmp_path)
        self._ready(env)
        line = f"{key}=" + ("t0k" if key == "DEPLOY_CONTROL_TOKEN" else "cr3d")
        (env.app_config("R1") / f"{service}.env").write_text(
            CANDIDATE_ENV.replace(line + "\n", replacement + "\n"), encoding="utf-8"
        )
        before = env.state()
        result = env.run("release", "R1")
        assert result.returncode != 0
        output = result.stdout + result.stderr
        assert f"{service} 的 {key}" in output
        for value in ("t0k", "cr3d", "candidate-s3cret-value"):
            assert value not in output
        assert env.state() == before
        assert "enter" not in env.calls() and "up " not in env.calls()

    @pytest.mark.parametrize(
        ("service", "key", "formal_value", "candidate_value", "accepted"),
        [
            ("metaweave", "DEPLOY_CONTROL_TOKEN", ' t0k # a=b "q" ', ' t0k # a=b "q" ', True),
            # 只差尾部空格：容器拿到的值不同，不能当作一致
            ("metaweave", "DEPLOY_CONTROL_TOKEN", ' t0k # a=b "q" ', ' t0k # a=b "q"', False),
            ("nl2sql", "SOURCE_CREDENTIAL_KEY", "cr3d # part=1", "cr3d # part=1", True),
            # 只差 # 之后的内容：按 dotenv 语义会被当成注释，raw 规则下是值的一部分
            ("nl2sql", "SOURCE_CREDENTIAL_KEY", "cr3d # part=1", "cr3d # other=1", False),
        ],
    )
    def test_protected_values_are_compared_with_the_raw_rule(
        self, tmp_path, service, key, formal_value, candidate_value, accepted
    ):
        env = Env(tmp_path)
        self._ready(env)
        old = f"{key}=" + ("t0k" if key == "DEPLOY_CONTROL_TOKEN" else "cr3d") + "\n"
        # 放行的情形要让整组配置自洽：两个服务用同一把数据源加密密钥，所以两边一起换
        targets = BACKENDS if accepted else (service,)
        for target in targets:
            env.formal[target].write_text(
                FORMAL_ENV.replace(old, f"{key}={formal_value}\n"), encoding="utf-8"
            )
            (env.app_config("R1") / f"{target}.env").write_text(
                CANDIDATE_ENV.replace(old, f"{key}={candidate_value}\n"), encoding="utf-8"
            )
        before = env.state()
        result = env.run("release", "R1")
        output = result.stdout + result.stderr
        for value in ("t0k", "cr3d"):
            assert value not in output
        if accepted:
            assert result.returncode == 0, result.stderr
            assert env.state()["current"] == "R1"
        else:
            assert result.returncode != 0
            assert f"{service} 的 {key}" in output
            assert env.state() == before
            assert "enter" not in env.calls() and "up " not in env.calls()

    def test_formal_value_that_cannot_be_confirmed_blocks_the_release(self, tmp_path):
        env = Env(tmp_path)
        self._ready(env)
        env.formal["nl2sql"].write_text(
            FORMAL_ENV.replace("SOURCE_CREDENTIAL_KEY=cr3d\n", ""), encoding="utf-8"
        )
        before = env.state()
        result = env.run("release", "R1")
        assert result.returncode != 0
        assert "nl2sql 的 SOURCE_CREDENTIAL_KEY" in result.stdout + result.stderr
        assert env.state() == before
        assert "enter" not in env.calls() and "up " not in env.calls()

    @pytest.mark.parametrize(
        ("metaweave_key", "nl2sql_key"),
        [
            ("k3y-metaweave", "k3y-other"),  # 两把都合法，但不是同一把
            ("k3y-metaweave", ""),  # NL2SQL 那份缺失
            ("", ""),  # 两份都缺失（覆盖模板里这一行留空就是这种情形）
        ],
    )
    def test_release_is_refused_unless_both_services_share_the_credential_key(
        self, tmp_path, metaweave_key, nl2sql_key
    ):
        """doc 16 §2、§4：两个服务用同一把数据源加密密钥，否则 NL2SQL 解不开 MetaWeave 登记的凭据。
        这里候选与各自的正式值都相同，逐服务比较发现不了，必须再比较两个服务之间是否一致。"""
        env = Env(tmp_path)
        self._ready(env)
        for service, key in (
            ("metaweave", metaweave_key),
            ("nl2sql", nl2sql_key),
        ):
            line = f"SOURCE_CREDENTIAL_KEY={key}\n"
            env.formal[service].write_text(
                FORMAL_ENV.replace("SOURCE_CREDENTIAL_KEY=cr3d\n", line), encoding="utf-8"
            )
            (env.app_config("R1") / f"{service}.env").write_text(
                CANDIDATE_ENV.replace("SOURCE_CREDENTIAL_KEY=cr3d\n", line),
                encoding="utf-8",
            )
        before = env.state()
        result = env.run("release", "R1")
        output = result.stdout + result.stderr
        assert result.returncode != 0
        assert "SOURCE_CREDENTIAL_KEY" in output and "k3y" not in output
        assert env.state() == before
        assert "enter" not in env.calls() and "up " not in env.calls()

    @pytest.mark.parametrize(
        ("metaweave_key", "nl2sql_key"),
        [("k3y-metaweave", "k3y-other"), ("k3y-metaweave", ""), ("", "")],
    )
    def test_bootstrap_is_refused_unless_both_formal_files_share_the_credential_key(
        self, tmp_path, metaweave_key, nl2sql_key
    ):
        """全新开发栈按 doc 16 §4.1 把候选文件装到正式路径后执行 bootstrap：
        两份正式 env 的密钥必须非空且一致，否则两个服务各自都能启动，之后却解不开对方登记的凭据。"""
        env = Env(tmp_path)
        for service, key in (
            ("metaweave", metaweave_key),
            ("nl2sql", nl2sql_key),
        ):
            env.formal[service].write_text(
                FORMAL_ENV.replace(
                    "SOURCE_CREDENTIAL_KEY=cr3d\n", f"SOURCE_CREDENTIAL_KEY={key}\n"
                ),
                encoding="utf-8",
            )
        result = env.run("bootstrap", "R1")
        output = result.stdout + result.stderr
        assert result.returncode != 0
        assert "SOURCE_CREDENTIAL_KEY" in output and "k3y" not in output
        assert env.state() == {}  # 写入 deploying 之前就停止
        assert "up " not in env.calls() and "init_platform" not in env.calls()

    def test_bootstrap_refuses_a_snapshot_that_reads_env_the_old_way(self, tmp_path):
        """bootstrap 登记的快照就是此后每次 release 的 current 基线（doc 16 §3.2）：
        它必须按 format: raw 读取后端 env，否则基线一旦登记，之后的 release 全部被拒绝。"""
        env = Env(tmp_path)
        compose = deploy_copy_without_raw(tmp_path)
        result = env.run("bootstrap", "R1", extra={"COMPOSE_FILE": str(compose)})
        output = result.stdout + result.stderr
        assert result.returncode != 0
        assert "format: raw" in output
        assert env.state() == {}  # 不登记基线
        assert "up " not in env.calls() and "init_platform" not in env.calls()

    def test_release_is_refused_while_the_running_snapshot_reads_env_the_old_way(
        self, tmp_path
    ):
        env = Env(tmp_path)
        self._ready(env)
        break_raw_env_format(env, "R0")
        before = env.state()
        result = env.run("release", "R1")
        assert result.returncode != 0
        assert "format: raw" in result.stdout + result.stderr
        assert env.state() == before
        assert "enter" not in env.calls() and "up " not in env.calls()

    def test_release_is_refused_when_the_candidate_compose_reads_env_the_old_way(
        self, tmp_path
    ):
        env = Env(tmp_path)
        self._ready(env)
        compose = deploy_copy_without_raw(tmp_path)
        before = env.state()
        result = env.run("release", "R1", extra={"COMPOSE_FILE": str(compose)})
        assert result.returncode != 0
        assert "format: raw" in result.stdout + result.stderr
        assert env.state() == before
        assert "enter" not in env.calls() and "up " not in env.calls()


# ---------------------------------------------------------------- doc 16：候选与正式 env 的切换


class TestAppConfigRelease:
    def test_candidate_env_is_used_for_preflight_and_recreation(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        result = env.run("release", "R1")
        assert result.returncode == 0, result.stderr
        assert config_checks(env) == [candidate_binding(env)]
        assert backend_ups(env) == [candidate_binding(env)]

    def test_recovery_switches_back_to_the_formal_env(self, tmp_path):
        """验收失败：正式文件不能被改动，恢复原版本时也不再使用候选配置。"""
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        result = env.run("release", "R1", extra={"FAIL_SMOKE_MODE": "--mode public"})
        assert result.returncode != 0
        assert config_checks(env) == [candidate_binding(env), formal_binding(env)]
        assert backend_ups(env) == [candidate_binding(env), formal_binding(env)]
        state = env.state()
        assert state["current"] == "R0" and state["phase"] == "ready"
        assert "pending_config_release_id" not in state
        assert all(
            path.read_text(encoding="utf-8") == FORMAL_ENV
            for path in env.formal.values()
        )
        assert not (env.pending / "R1").exists()

    def test_drain_timeout_verifies_the_original_site_with_the_formal_env(
        self, tmp_path
    ):
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        result = env.run("release", "R1", extra={"DEPLOY_ACTIVE": "2"})
        assert result.returncode != 0 and env.state()["phase"] == "ready"
        assert config_checks(env) == [candidate_binding(env), formal_binding(env)]
        assert backend_ups(env) == []

    def test_old_containers_are_drained_with_their_own_snapshot_and_the_formal_env(
        self, tmp_path
    ):
        """doc 16 §3.2 第 3 步：排空旧容器使用正式配置。旧容器是用当前快照和正式 env 创建的；
        候选配置只用于目标配置预检、创建新容器和验收。"""
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        result = env.run("release", "R1")
        assert result.returncode == 0, result.stderr
        lines = env.envfiles()
        recreate = next(
            i
            for i, line in enumerate(lines)
            if "up -d --no-deps --no-build --pull never --force-recreate metaweave nl2sql" in line
        )
        enters = [(i, line) for i, line in enumerate(lines) if "_deploy/enter" in line]
        assert [line.split("exec -T ", 1)[1].split(" ", 1)[0] for _, line in enters] == list(
            BACKENDS
        )
        for index, line in enters:
            assert index < recreate  # 两次 enter 排空的是旧容器
            assert envfiles_of(line) == formal_binding(env)
            assert compose_file_of(line) == str(env.root / "releases" / "R0" / "compose.yaml")
        # 排空之后才切到候选快照和候选配置，重建容器
        assert compose_file_of(lines[recreate]) == str(
            env.root / "releases" / "R1" / "compose.yaml"
        )
        assert envfiles_of(lines[recreate]) == candidate_binding(env)


# ---------------------------------------------------------------- doc 16：正式配置的路径


class TestAppConfigPaths:
    """正式配置的读取、更新和恢复共用部署根目录 config/ 里的一组路径（doc 16 §1）。"""

    def _elsewhere(self, tmp_path):
        """调用方把两个 *_ENV_FILE 指到的另一组文件。"""
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        for service in BACKENDS:
            (elsewhere / f"{service}.env").write_text(
                "DEPLOY_CONTROL_TOKEN=elsewhere\n", encoding="utf-8"
            )
        return {
            "METAWEAVE_ENV_FILE": str(elsewhere / "metaweave.env"),
            "NL2SQL_ENV_FILE": str(elsewhere / "nl2sql.env"),
        }

    def test_release_updates_the_files_that_compose_reads(self, tmp_path):
        """调用方（或 deploy.env）把两个 *_ENV_FILE 指到别处时，不能出现
        「Compose 读一处、脚本更新另一处」：比对、更新、恢复和 Compose 都用部署根目录里的两份文件。"""
        env = Env(tmp_path)
        env.set_state("ready", current="R0")
        extra = self._elsewhere(tmp_path)
        result = env.run("release", "R1", extra=extra)
        assert result.returncode == 0, result.stderr
        assert {envfiles_of(line) for line in env.envfiles()} == {
            candidate_binding(env),
            formal_binding(env),
        }
        for service in BACKENDS:
            assert env.formal[service].read_text(encoding="utf-8") == CANDIDATE_ENV
            assert Path(extra[f"{service.upper()}_ENV_FILE"]).read_text(
                encoding="utf-8"
            ) == "DEPLOY_CONTROL_TOKEN=elsewhere\n"

    @pytest.mark.parametrize(("command", "rid"), [("bootstrap", "R1"), ("rollback", "R0")])
    def test_bootstrap_and_rollback_read_the_formal_files_from_the_deploy_root(
        self, tmp_path, command, rid
    ):
        env = Env(tmp_path)
        if command == "rollback":
            env.set_state("ready", current="R0")
        result = env.run(command, rid, extra=self._elsewhere(tmp_path))
        assert result.returncode == 0, result.stderr
        assert {envfiles_of(line) for line in env.envfiles()} == {formal_binding(env)}


# ---------------------------------------------------------------- doc 16：正式配置的更新与中断


class TestAppConfigPromotion:
    def _ready(self, env):
        env.set_state("ready", current="R0")

    def test_accepted_candidate_becomes_the_formal_config(self, tmp_path):
        env = Env(tmp_path)
        self._ready(env)
        result = env.run("release", "R1")
        assert result.returncode == 0, result.stderr
        for service in BACKENDS:
            formal = env.formal[service]
            assert formal.read_text(encoding="utf-8") == CANDIDATE_ENV
            assert stat.S_IMODE(formal.stat().st_mode) == 0o600
        assert not (env.pending / "R1").exists()
        state = env.state()
        assert (
            state["current"] == "R1"
            and state["previous"] == "R0"
            and state["phase"] == "ready"
        )
        assert "pending_config_release_id" not in state
        assert config_dir_names(env) == [".pending", "metaweave.env", "nl2sql.env"]

    def test_change_log_names_variables_but_never_values(self, tmp_path):
        env = Env(tmp_path)
        self._ready(env)
        formal = (
            "DEPLOY_CONTROL_TOKEN=t0k\nSOURCE_CREDENTIAL_KEY=cr3d\n"
            "APP_SETTING=old-s3cret-value\nREMOVED_VAR=removed-s3cret-value\n"
        )
        candidate = (
            "DEPLOY_CONTROL_TOKEN=t0k\nSOURCE_CREDENTIAL_KEY=cr3d\n"
            "APP_SETTING=new-s3cret-value\nADDED_VAR=added-s3cret-value\n"
        )
        for service in BACKENDS:
            env.formal[service].write_text(formal, encoding="utf-8")
            (env.app_config("R1") / f"{service}.env").write_text(
                candidate, encoding="utf-8"
            )
        result = env.run("release", "R1")
        assert result.returncode == 0, result.stderr
        assert change_log(result) == [
            f"{service}：新增 ADDED_VAR；修改 APP_SETTING；删除 REMOVED_VAR"
            for service in BACKENDS
        ]
        output = result.stdout + result.stderr
        for value in ("s3cret", "t0k", "cr3d"):
            assert value not in output

    def test_unchanged_config_is_reported_as_no_change(self, tmp_path):
        env = Env(tmp_path)
        self._ready(env)
        for service in BACKENDS:
            (env.app_config("R1") / f"{service}.env").write_text(
                FORMAL_ENV, encoding="utf-8"
            )
        result = env.run("release", "R1")
        assert result.returncode == 0, result.stderr
        assert change_log(result) == [f"{service}：无变化" for service in BACKENDS]

    def test_change_log_compares_raw_values(self, tmp_path):
        """raw 规则：第一个 = 之后直到行末都是值。只差尾部空格或 # 之后的内容也算修改；
        逐字相同的不报；正式文件里的注释行不是被删除的变量。"""
        env = Env(tmp_path)
        self._ready(env)
        formal = (
            'DEPLOY_CONTROL_TOKEN= t0k # a=b "q" \n'
            "SOURCE_CREDENTIAL_KEY= cr3d \n"
            'RAW_SAME=  same-s3cret # "q" a=b  \n'
            "TRAILING=  trail-s3cret  \n"
            "AFTER_HASH=x # first-s3cret\n"
            "#COMMENTED_OUT=comment-s3cret\n"
        )
        candidate = (
            'DEPLOY_CONTROL_TOKEN= t0k # a=b "q" \n'
            "SOURCE_CREDENTIAL_KEY= cr3d \n"
            'RAW_SAME=  same-s3cret # "q" a=b  \n'
            "TRAILING=  trail-s3cret \n"
            "AFTER_HASH=x # second-s3cret\n"
            'RAW_ADDED= "added-s3cret" # z=w \n'
        )
        for service in BACKENDS:
            env.formal[service].write_text(formal, encoding="utf-8")
            (env.app_config("R1") / f"{service}.env").write_text(candidate, encoding="utf-8")
        result = env.run("release", "R1")
        assert result.returncode == 0, result.stderr
        assert change_log(result) == [
            f"{service}：新增 RAW_ADDED；修改 AFTER_HASH、TRAILING" for service in BACKENDS
        ]
        assert "s3cret" not in result.stdout + result.stderr
        for service in BACKENDS:  # 正式文件与候选逐字相同：首尾空格、# 和引号都保留
            assert env.formal[service].read_text(encoding="utf-8") == candidate

    def test_base_change_hidden_by_the_docker_override_is_reported_as_no_change(
        self, tmp_path
    ):
        """生产基础文件改了被 Docker 覆盖的变量：合并后的候选与正式配置相同，按无变化处理。
        本次候选和上一份正式配置都由真实的 prepare_app_env.py 生成。"""
        env = Env(tmp_path)
        self._ready(env)
        prod = tmp_path / "production"

        def put(path, lines):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        def generate(release_id):
            subprocess.run(
                [
                    sys.executable, str(PREPARE_TOOL),
                    "--production-root", str(prod), "--deploy-root", str(env.root),
                    "--release-id", release_id,
                ],
                check=True, capture_output=True, text=True, cwd="/",
            )

        shutil.rmtree(env.pending / "R1")  # 本次发布的候选配置改由同步程序生成
        for service in BACKENDS:
            put(prod / f"{service}.env", ["APP_SETTING=first", "BASE_ONLY=1"])
            put(
                prod / "overrides" / f"{service}.env",
                ["APP_SETTING=pinned-by-override", "DEPLOY_CONTROL_TOKEN=t0k",
                 "SOURCE_CREDENTIAL_KEY=cr3d"],
            )
            # 旧位置诱饵文件存在也不参与合并
            put(env.root / "config" / "overrides" / f"{service}.env",
                ["APP_SETTING=legacy-must-not-be-read"])
        generate("previous")
        for service in BACKENDS:  # 上一次发布生成的配置就是现在的正式文件
            shutil.copyfile(env.pending / "previous" / f"{service}.env", env.formal[service])
        shutil.rmtree(env.pending / "previous")
        for service in BACKENDS:  # 基础文件：只改了被 Docker 覆盖的那个变量
            put(prod / f"{service}.env", ["APP_SETTING=second", "BASE_ONLY=1"])
        generate("R1")

        result = env.run("release", "R1")
        assert result.returncode == 0, result.stderr
        assert change_log(result) == [f"{service}：无变化" for service in BACKENDS]
        for service in BACKENDS:
            assert env.formal[service].read_text(encoding="utf-8") == (
                "APP_SETTING=pinned-by-override\n"
                "BASE_ONLY=1\n"
                "DEPLOY_CONTROL_TOKEN=t0k\n"
                "SOURCE_CREDENTIAL_KEY=cr3d\n"
            )
            assert stat.S_IMODE(env.formal[service].stat().st_mode) == 0o600

    def test_failed_replacement_restores_the_formal_config_and_recovers_the_old_version(
        self, tmp_path
    ):
        """第二份正式文件替换失败属于可处理的错误：从登记的备份恢复两份正式文件，
        再走原版本自动恢复；验收通过后清除待恢复 ID 并清理备份。"""
        env = Env(tmp_path)
        self._ready(env)
        result = env.run("release", "R1", extra={"DEPLOY_TEST_INTERRUPT": "fail"})
        assert result.returncode != 0
        state = env.state()
        assert state["phase"] == "ready" and state["current"] == "R0"
        assert "pending_config_release_id" not in state
        assert all(
            path.read_text(encoding="utf-8") == FORMAL_ENV
            for path in env.formal.values()
        )
        assert backend_ups(env) == [candidate_binding(env), formal_binding(env)]
        assert config_dir_names(env) == [".pending", "metaweave.env", "nl2sql.env"]
        assert list((env.root / "config" / ".pending").iterdir()) == []

    @pytest.mark.parametrize("interrupt", ["backup-fail", "register-fail"])
    def test_failure_before_registration_replaces_nothing_and_recovers_the_old_version(
        self, tmp_path, interrupt
    ):
        """写登记的备份或登记待恢复 ID 时失败：两份正式文件还没被改动，不需要从备份恢复，
        直接走原版本自动恢复；写回 ready 并清理候选目录。"""
        env = Env(tmp_path)
        self._ready(env)
        result = env.run("release", "R1", extra={"DEPLOY_TEST_INTERRUPT": interrupt})
        assert result.returncode != 0
        state = env.state()
        assert state["phase"] == "ready" and state["current"] == "R0"
        assert "pending_config_release_id" not in state
        assert all(
            path.read_text(encoding="utf-8") == FORMAL_ENV for path in env.formal.values()
        )
        assert backend_ups(env) == [candidate_binding(env), formal_binding(env)]
        assert config_dir_names(env) == [".pending", "metaweave.env", "nl2sql.env"]
        assert list((env.root / "config" / ".pending").iterdir()) == []

    def test_failed_replacement_and_failed_restore_keep_the_backup_and_pending_id(
        self, tmp_path
    ):
        """自动恢复失败：收尾函数把 deploying 转为 recovery_required，
        并保留待恢复 ID 和登记的备份，等待人工恢复。"""
        env = Env(tmp_path)
        self._ready(env)
        result = env.run("release", "R1", extra={"DEPLOY_TEST_INTERRUPT": "fail-always"})
        assert result.returncode != 0
        state = env.state()
        assert state["phase"] == "recovery_required" and state["current"] == "R0"
        assert state["pending_config_release_id"] == "R1"
        backup = env.pending / "R1" / "previous"
        for service in BACKENDS:
            assert (backup / f"{service}.env").read_text(encoding="utf-8") == FORMAL_ENV
        assert (env.root / "control/maintenance").exists()
        # 自动恢复失败后，收尾函数重新关闭入口时也使用正式 env
        enters = [envfiles_of(line) for line in env.envfiles() if "_deploy/enter" in line]
        assert enters[-1] == formal_binding(env)

    def test_manual_rollback_after_a_failed_restore_recovers_config_and_version(
        self, tmp_path
    ):
        env = Env(tmp_path)
        self._ready(env)
        env.run("release", "R1", extra={"DEPLOY_TEST_INTERRUPT": "fail-always"})
        result = env.run("rollback", "R0")
        assert result.returncode == 0, result.stderr
        state = env.state()
        assert state["phase"] == "ready" and state["current"] == "R0"
        assert "pending_config_release_id" not in state
        assert all(
            path.read_text(encoding="utf-8") == FORMAL_ENV
            for path in env.formal.values()
        )
        assert backend_ups(env)[-1] == formal_binding(env)
        assert config_dir_names(env) == [".pending", "metaweave.env", "nl2sql.env"]
        assert not (env.pending / "R1").exists()  # 成功恢复后才清理备份

    def test_kill_between_replacements_leaves_the_site_for_manual_recovery(
        self, tmp_path
    ):
        """进程被强制终止：状态停在 deploying，待恢复 ID 已登记，两份正式文件一新一旧。"""
        env = Env(tmp_path)
        self._ready(env)
        result = env.run("release", "R1", extra={"DEPLOY_TEST_INTERRUPT": "KILL"})
        assert result.returncode == -9  # SIGKILL：收尾函数来不及运行
        state = env.state()
        assert state["phase"] == "deploying" and state["current"] == "R0"
        assert state["pending_config_release_id"] == "R1"
        assert env.formal["metaweave"].read_text(encoding="utf-8") == CANDIDATE_ENV
        assert env.formal["nl2sql"].read_text(encoding="utf-8") == FORMAL_ENV
        assert (env.pending / "R1" / "previous" / "metaweave.env").read_text(
            encoding="utf-8"
        ) == FORMAL_ENV

        result = env.run("rollback", "R0")
        assert result.returncode == 0, result.stderr
        state = env.state()
        assert state["phase"] == "ready" and state["current"] == "R0"
        assert "pending_config_release_id" not in state
        assert all(
            path.read_text(encoding="utf-8") == FORMAL_ENV
            for path in env.formal.values()
        )
        assert backend_ups(env) == [candidate_binding(env), formal_binding(env)]
        assert config_dir_names(env) == [".pending", "metaweave.env", "nl2sql.env"]
        assert not (env.pending / "R1").exists()


# ---------------------------------------------------------------- doc 16：回退与恢复


class TestAppConfigRollback:
    def _pending(self, env):
        """模拟发布中断后的现场：状态登记了待恢复 ID，备份完整。"""
        env.set_state("deploying", current="R0")
        env.app_config("R1")
        for service in BACKENDS:
            env._private_env(
                env.pending / "R1" / "previous" / f"{service}.env", FORMAL_ENV
            )
        path = env.root / "state" / "deployment.json"
        data = json.loads(path.read_text())
        data["pending_config_release_id"] = "R1"
        path.write_text(json.dumps(data), encoding="utf-8")

    @pytest.mark.parametrize(
        ("fault", "missing"),
        [
            ("missing_dir", None),
            ("missing_metaweave", "metaweave"),
            ("missing_nl2sql", "nl2sql"),  # 第一份已被改写后才发现第二份缺失
            ("unreadable_nl2sql", "nl2sql"),
        ],
    )
    def test_rollback_stops_when_the_registered_backup_is_incomplete(
        self, tmp_path, fault, missing
    ):
        """整组备份核对通过之前不改写任何正式文件：缺任何一份（或读不了）时两份都保持原样。"""
        env = Env(tmp_path)
        self._pending(env)
        backup = env.pending / "R1" / "previous"
        for service in BACKENDS:  # 正式文件与备份的内容不同，才能看出有没有被改写
            env.formal[service].write_text(CANDIDATE_ENV, encoding="utf-8")
        if fault == "missing_dir":
            shutil.rmtree(backup)
        elif fault.startswith("missing_"):
            (backup / f"{missing}.env").unlink()
        else:
            if os.geteuid() == 0:
                pytest.skip("root 无视文件权限")
            (backup / f"{missing}.env").chmod(0)
        before = env.state()
        result = env.run("rollback", "R0")
        assert result.returncode != 0
        assert "备份" in result.stdout + result.stderr
        assert env.state() == before
        assert all(
            path.read_text(encoding="utf-8") == CANDIDATE_ENV for path in env.formal.values()
        )
        assert "enter" not in env.calls() and "up " not in env.calls()

    def test_rollback_refuses_a_snapshot_that_reads_env_the_old_way(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("deploying", current="R1", previous="R0")
        break_raw_env_format(env, "R0")
        before = env.state()
        result = env.run("rollback", "R0")
        assert result.returncode != 0
        assert "format: raw" in result.stdout + result.stderr
        assert env.state() == before
        assert "enter" not in env.calls() and "up " not in env.calls()

    def test_pending_id_and_backup_survive_a_failed_recovery(self, tmp_path):
        env = Env(tmp_path)
        self._pending(env)
        result = env.run("rollback", "R0", extra={"DEPLOY_UP_FAIL": "1"})
        assert result.returncode != 0
        state = env.state()
        assert state["phase"] == "recovery_required"
        assert state["pending_config_release_id"] == "R1"
        assert (env.pending / "R1" / "previous" / "metaweave.env").exists()


# ---------------------------------------------------------------- doc 17：按服务决定替换范围


def ups(env) -> list[str]:
    """按发生顺序列出每次替换（up --force-recreate）的服务集合。"""
    return [
        line.split("up -d --no-deps --no-build --pull never --force-recreate ", 1)[1]
        for line in env.calls().splitlines()
        if line.startswith("up ") and "--force-recreate" in line
    ]


def live_tags(env) -> dict[str, str]:
    """现场三个应用容器实际运行的镜像标签（替身在 up 时按实际镜像变量记录）。"""
    return {
        app: (env.root / f".live-{app}").read_text().strip()
        if (env.root / f".live-{app}").exists()
        else "R0"
        for app in APPS
    }


def deploy_copy_changed(tmp_path, old=None, new=None) -> Path:
    """复制一套部署配置，可选地改动 Compose 里的一处文本，用作本次发布的候选 Compose。"""
    target = tmp_path / "candidate-deploy"
    for name in SNAPSHOT_FILES:
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / "deploy" / name, target / name)
    if old is not None:
        compose = target / "compose.yaml"
        text = compose.read_text(encoding="utf-8")
        assert old in text, old
        compose.write_text(text.replace(old, new, 1), encoding="utf-8")
    return target


class TestDoc17Replacement:
    """doc 17 §3.3、§4.1、§4.2：按服务决定替换范围。

    默认现场：current=R0（快照带构建输入摘要，此后才能复用它的镜像），previous=P，三个应用都以
    R0 的镜像运行，前端容器的镜像引用与目标一致；候选 R1 以 R0 为基线，两份后端配置都没有变化。
    """

    FRONTEND_R0 = {"DEPLOY_FRONTEND_IMAGE": "insightweave/frontend:R0"}

    def _site(self, env, previous="P"):
        env.set_state("ready", current="R0", previous=previous)
        env.snapshot("R0", digests=True)
        for service in BACKENDS:  # 候选配置与正式配置相同
            (env.pending / "R1" / f"{service}.env").write_text(FORMAL_ENV, encoding="utf-8")

    def _keep(self, env, *build, **extra):
        """候选只构建 build 里的应用，其余复用 R0 的镜像。"""
        reuse = {app: "R0" for app in APPS if app not in build}
        env.write_candidate(build=build, reuse=reuse)
        return env.run("release", "R1", extra={**self.FRONTEND_R0, **extra})

    @staticmethod
    def _reuse_all(env):
        env.write_candidate(build=(), reuse={app: "R0" for app in APPS})

    @staticmethod
    def _use_measured_nl2sql(env):
        image_id = "sha256:2796cffcfb93644be9fe2ff62d93c9247b37db7eb8eaaab5e25d72b69583fa6e"
        for path in (env.root / "releases/R0/manifest.json", env.candidate):
            data = json.loads(path.read_text())
            data["applications"]["nl2sql"]["image_id"] = image_id
            path.write_text(json.dumps(data))

    def test_image_change_replaces_only_that_backend_and_keeps_the_frontend(self, tmp_path):
        env = Env(tmp_path)
        self._site(env)
        result = self._keep(env, "nl2sql")
        assert result.returncode == 0, result.stderr
        assert ups(env) == ["nl2sql"]
        assert live_tags(env) == {"metaweave": "R0", "nl2sql": "R1", "frontend": "R0"}
        calls = env.calls()
        assert "nginx -s reload" in calls  # 保留前端：刷新上游地址
        assert calls.index("/_deploy/enter") < calls.index("up -d")  # 仍进入维护并排空
        assert "--mode maintenance" in calls and "--mode public" in calls
        state = env.state()
        assert (state["current"], state["previous"], state["phase"]) == ("R1", "R0", "ready")
        # 发布日志记录每个服务的构建、复用、替换结果
        for line in (
            "计划 metaweave：复用镜像 insightweave/metaweave:R0",
            "计划 nl2sql：镜像变化（insightweave/nl2sql:R1）",
            "计划 frontend：复用镜像 insightweave/frontend:R0",
            "计划 frontend：容器保留",
            "替换范围：nl2sql",
        ):
            assert line in result.stdout, line
        # 新快照由混合镜像组成：NL2SQL 是本次标签，其余沿用 R0 的标签
        manifest = json.loads((env.root / "releases/R1/manifest.json").read_text())
        assert [manifest["applications"][app]["image"] for app in APPS] == [
            "insightweave/metaweave:R0",
            "insightweave/nl2sql:R1",
            "insightweave/frontend:R0",
        ]

    def test_env_change_replaces_that_backend_with_the_unchanged_image(self, tmp_path):
        """只改 nl2sql 的 .env 或 Docker 覆盖值：不构建镜像，只替换 NL2SQL 并注入候选 env。"""
        env = Env(tmp_path)
        self._site(env)
        (env.pending / "R1" / "nl2sql.env").write_text(CANDIDATE_ENV, encoding="utf-8")
        result = self._keep(env)
        assert result.returncode == 0, result.stderr
        assert ups(env) == ["nl2sql"]
        assert live_tags(env) == {app: "R0" for app in APPS}
        assert change_log(result) == [
            "metaweave：无变化",
            "nl2sql：修改 APP_SETTING",
        ]
        recreate = next(line for line in env.envfiles() if "force-recreate nl2sql" in line)
        assert envfiles_of(recreate) == candidate_binding(env)
        assert env.formal["nl2sql"].read_text(encoding="utf-8") == CANDIDATE_ENV
        assert env.formal["metaweave"].read_text(encoding="utf-8") == FORMAL_ENV
        assert "pending_config_release_id" not in env.state()

    def test_frontend_image_change_replaces_only_the_frontend(self, tmp_path):
        env = Env(tmp_path)
        self._site(env)
        result = self._keep(env, "frontend")
        assert result.returncode == 0, result.stderr
        assert ups(env) == ["frontend"]
        assert live_tags(env) == {"metaweave": "R0", "nl2sql": "R0", "frontend": "R1"}
        assert "nginx -s reload" not in env.calls()
        assert env.formal["metaweave"].read_text(encoding="utf-8") == FORMAL_ENV

    def test_shared_backend_input_change_replaces_both_backends_and_reloads_frontend(self, tmp_path):
        env = Env(tmp_path)
        self._site(env)
        result = self._keep(env, "metaweave", "nl2sql")
        assert result.returncode == 0, result.stderr
        assert ups(env) == ["metaweave nl2sql"]
        assert live_tags(env) == {"metaweave": "R1", "nl2sql": "R1", "frontend": "R0"}
        assert "nginx -s reload" in env.calls()

    def test_neo4j_change_uses_timeout_and_recreates_unverified_consumers(self, tmp_path):
        env = Env(tmp_path)
        self._site(env)
        self._reuse_all(env)
        target = deploy_copy_changed(
            tmp_path, 'NEO4J_dbms_usage__report_enabled: "false"',
            'NEO4J_dbms_usage__report_enabled: "true"',
        )
        result = env.run(
            "release", "R1", extra={"COMPOSE_FILE": str(target / "compose.yaml"), **self.FRONTEND_R0}
        )
        assert result.returncode == 0, result.stderr
        assert ups(env) == ["--timeout 60 neo4j", "metaweave nl2sql"]
        assert "started_services" not in env.state()
        assert "没有 neo4j / metaweave 的适用首读实测" in result.stdout
        assert "保留规则的镜像 ID 不匹配" in result.stdout

    def test_neo4j_retains_the_measured_nl2sql_image(self, tmp_path):
        env = Env(tmp_path)
        self._site(env)
        self._reuse_all(env)
        self._use_measured_nl2sql(env)
        target = deploy_copy_changed(
            tmp_path, 'NEO4J_dbms_usage__report_enabled: "false"',
            'NEO4J_dbms_usage__report_enabled: "true"',
        )
        result = env.run(
            "release", "R1",
            extra={
                "COMPOSE_FILE": str(target / "compose.yaml"), **self.FRONTEND_R0,
                "DEPLOY_IMAGE_ID_NL2SQL": "sha256:2796cffcfb93644be9fe2ff62d93c9247b37db7eb8eaaab5e25d72b69583fa6e",
            },
        )
        assert result.returncode == 0, result.stderr
        assert ups(env) == ["--timeout 60 neo4j", "metaweave"]
        assert "nl2sql：在 neo4j 重建后保留" in result.stdout
        assert "/readiness" in env.calls()

    def test_milvus_retains_measured_nl2sql_and_attu(self, tmp_path):
        env = Env(tmp_path)
        self._site(env)
        self._reuse_all(env)
        self._use_measured_nl2sql(env)
        target = deploy_copy_changed(tmp_path, "stop_grace_period: 30s", "stop_grace_period: 45s")
        result = env.run(
            "release", "R1",
            extra={
                "COMPOSE_FILE": str(target / "compose.yaml"), **self.FRONTEND_R0,
                "DEPLOY_IMAGE_ID_NL2SQL": "sha256:2796cffcfb93644be9fe2ff62d93c9247b37db7eb8eaaab5e25d72b69583fa6e",
                "DEPLOY_IMAGE_ID_ATTU": "sha256:709bb38bf5cb5a5be0dbb372c7ad9792bebd6251ff957c31ac7b5d25ce76c5b4",
            },
        )
        assert result.returncode == 0, result.stderr
        assert ups(env) == ["--timeout 45 milvus", "metaweave"]
        assert "nl2sql：在 milvus 重建后保留" in result.stdout
        assert "attu：在 milvus 重建后保留" in result.stdout
        assert "/collections/names" in env.calls()
        # 保留的 Attu 在 Milvus 重建之前建立连接基线；发布成功后临时基线已清理
        calls = env.calls()
        assert calls.index("/milvus/connect") < calls.index("up -d --no-deps")
        assert not (env.root / "state/.attu-milvus-baseline.json").exists()

    def test_single_application_compose_change_replaces_only_that_application(self, tmp_path):
        env = Env(tmp_path)
        self._site(env)
        self._reuse_all(env)
        target = deploy_copy_changed(tmp_path, "    stop_grace_period: 150s\n", "    stop_grace_period: 160s\n")
        result = env.run(
            "release", "R1", extra={"COMPOSE_FILE": str(target / "compose.yaml"), **self.FRONTEND_R0}
        )
        assert result.returncode == 0, result.stderr
        assert ups(env) == ["metaweave"]
        assert "metaweave：Compose 或挂载文件变化" in result.stdout

    def test_shared_logging_change_replaces_all_services_in_dependency_order(self, tmp_path):
        env = Env(tmp_path)
        self._site(env)
        self._reuse_all(env)
        target = deploy_copy_changed(tmp_path, "max-size: 10m", "max-size: 20m")
        result = env.run(
            "release", "R1", extra={"COMPOSE_FILE": str(target / "compose.yaml"), **self.FRONTEND_R0}
        )
        assert result.returncode == 0, result.stderr
        assert ups(env) == [
            "--timeout 60 postgres", "--timeout 30 milvus", "--timeout 60 neo4j",
            "metaweave nl2sql attu", "frontend",
        ]
        reads = [line for line in env.calls().splitlines() if "dependency_read.py read " in line]
        assert [re.search(r"--database (\w+) --consumer (\w+)", line).groups() for line in reads] == [
            ("postgres", "metaweave"), ("postgres", "nl2sql"),
            ("milvus", "metaweave"), ("milvus", "nl2sql"), ("milvus", "attu"),
            ("neo4j", "metaweave"), ("neo4j", "nl2sql"),
        ]

    def test_every_recreate_batch_is_registered_before_compose_up(self, tmp_path):
        env = Env(tmp_path)
        self._site(env)
        self._reuse_all(env)
        target = deploy_copy_changed(tmp_path, "max-size: 10m", "max-size: 20m")
        result = env.run(
            "release", "R1", extra={"COMPOSE_FILE": str(target / "compose.yaml"), **self.FRONTEND_R0}
        )
        assert result.returncode == 0, result.stderr
        states = [json.loads(line) for line in (env.root / "up-states.log").read_text().splitlines()]
        expected = [
            {"postgres"},
            {"postgres", "milvus"},
            {"postgres", "milvus", "neo4j"},
            {"postgres", "milvus", "neo4j", "metaweave", "nl2sql", "attu"},
            {"postgres", "milvus", "neo4j", "metaweave", "nl2sql", "attu", "frontend"},
        ]
        assert len(states) == len(expected)
        for actual, required in zip(states, expected):
            assert set(actual) == required

    def test_release_without_any_change_replaces_nothing_and_keeps_previous(self, tmp_path):
        """只改文档之类与构建、运行无关的内容：零现场变更，登记新的 current，previous 保持。"""
        env = Env(tmp_path)
        self._site(env)
        result = self._keep(env)
        assert result.returncode == 0, result.stderr
        calls = env.calls()
        assert ups(env) == []
        assert "/_deploy/enter" not in calls and "--mode maintenance" not in calls
        assert "--mode public" in calls  # 只读验收：整套身份和公共冒烟
        assert not (env.root / "control/maintenance").exists()
        assert live_tags(env) == {app: "R0" for app in APPS}
        state = env.state()
        assert (state["current"], state["previous"], state["phase"]) == ("R1", "P", "ready")
        assert (env.root / "releases/R1/manifest.json").is_file()  # 新 current 的源码与快照
        assert not (env.pending / "R1").exists()
        assert all(path.read_text(encoding="utf-8") == FORMAL_ENV for path in env.formal.values())
        assert "无容器替换" in result.stdout

    def test_failed_readonly_acceptance_keeps_the_version_references(self, tmp_path):
        env = Env(tmp_path)
        self._site(env)
        before = env.state()
        result = self._keep(env, FAIL_SMOKE_MODE="--mode public")
        assert result.returncode != 0
        assert ups(env) == [] and "/_deploy/enter" not in env.calls()
        assert env.state() == before and not (env.root / "control/maintenance").exists()

    @pytest.mark.parametrize("fault", ["old-image", "absent"])
    def test_backend_not_running_the_current_image_is_rejected_before_any_change(
        self, tmp_path, fault
    ):
        """运行中的后端镜像与 current 不符，或后端容器缺失时，仍在创建快照、写 deploying 和排空之前停止。"""
        env = Env(tmp_path)
        self._site(env)
        extra = {}
        if fault == "old-image":
            (env.root / ".live-nl2sql").write_text("OLD")
        else:
            extra["DEPLOY_" + fault.upper() + "_SERVICE"] = "nl2sql"
        before = env.state()
        result = env.run("release", "R1", extra={**self.FRONTEND_R0, **extra})
        assert result.returncode != 0
        output = result.stdout + result.stderr
        assert "nl2sql" in output
        if fault == "old-image":
            assert "rollback R0" in output
        assert not (env.root / "releases/R1").exists()
        assert "/_deploy/enter" not in env.calls() and ups(env) == []
        assert not [line for line in env.calls().splitlines() if line.startswith("start ")]
        assert env.state() == before
        assert not (env.root / "control/maintenance").exists()

    def test_stopped_backend_in_exited_state_is_started_and_released(self, tmp_path):
        """Doc 18.2：exited 的后端不再拒绝普通发布，先启动原容器再按原流程发布。"""
        env = Env(tmp_path)
        self._site(env)
        result = self._keep(env, DEPLOY_STOPPED_SERVICE="nl2sql")
        assert result.returncode == 0, result.stderr
        starts = [line for line in env.calls().splitlines() if line.startswith("start ")]
        assert starts == ["start cid0-nl2sql nl2sql"]
        assert env.state()["phase"] == "ready" and env.state()["current"] == "R1"

    @pytest.mark.parametrize(
        "extra",
        [
            {"DEPLOY_ABSENT_SERVICE": "frontend"},
            {"DEPLOY_STOPPED_SERVICE": "frontend"},
            {"DEPLOY_FRONTEND_IMAGE": "insightweave/frontend:OTHER"},
            {"DEPLOY_FRONTEND_IMAGE": ""},
        ],
        ids=["absent", "stopped", "other-image", "unknown-image"],
    )
    def test_frontend_not_running_the_target_image_is_started_or_replaced(self, tmp_path, extra):
        """前端未运行或实际镜像身份与目标不一致：对照现行预检补启动或替换前端，后端保留。"""
        env = Env(tmp_path)
        self._site(env)
        changes = {**self.FRONTEND_R0, **extra}
        result = self._keep(env, **changes)
        assert result.returncode == 0, result.stderr
        assert ups(env) == ["frontend"]
        assert live_tags(env) == {app: "R0" for app in APPS}
        assert env.state()["current"] == "R1"

    def test_unconfirmed_frontend_state_stops_the_release(self, tmp_path):
        env = Env(tmp_path)
        self._site(env)
        before = env.state()
        result = self._keep(env, DEPLOY_FRONTEND_INSPECT_FAIL="1")
        assert result.returncode != 0
        assert "无法确认 frontend" in result.stdout + result.stderr
        assert "/_deploy/enter" not in env.calls() and ups(env) == []
        assert env.state() == before and not (env.root / "control/maintenance").exists()

    def test_candidate_built_against_another_base_is_rejected_without_a_snapshot(self, tmp_path):
        """构建期间 current 被其他发布或回退改动：拒绝过期候选，不创建它的发布快照目录。"""
        env = Env(tmp_path)
        self._site(env)
        env.write_candidate(base="P")
        before = env.state()
        result = env.run("release", "R1")
        assert result.returncode != 0 and "过期" in result.stderr
        assert not (env.root / "releases/R1").exists()
        assert "/_deploy/enter" not in env.calls() and ups(env) == [] and env.state() == before

    def test_forged_reuse_in_the_candidate_is_rejected_without_a_snapshot(self, tmp_path):
        """候选里标成复用的镜像必须在 current 清单里：伪造的复用标签不能进入快照。"""
        env = Env(tmp_path)
        self._site(env)
        env.write_candidate(build=(), reuse={"metaweave": "R0", "nl2sql": "R9", "frontend": "R0"})
        before = env.state()
        result = env.run("release", "R1")
        assert result.returncode != 0 and "nl2sql" in result.stderr
        assert not (env.root / "releases/R1").exists()
        assert "/_deploy/enter" not in env.calls() and ups(env) == [] and env.state() == before

    def test_pending_config_release_blocks_the_release_before_any_change(self, tmp_path):
        env = Env(tmp_path)
        self._site(env)
        path = env.root / "state" / "deployment.json"
        data = json.loads(path.read_text())
        data["pending_config_release_id"] = "X1"
        path.write_text(json.dumps(data))
        before = env.state()
        result = env.run("release", "R1")
        assert result.returncode != 0 and "pending_config_release_id" in result.stderr
        assert not (env.root / "releases/R1").exists()
        assert "/_deploy/enter" not in env.calls() and ups(env) == [] and env.state() == before

    @pytest.mark.parametrize(
        ("old", "new", "named"),
        [
            ("max-size: 10m", "max-size: 20m", "x-logging"),  # 七个服务共用的锚点
            ("    mem_limit: 2g\n", "    mem_limit: 4g\n", "postgres"),
        ],
    )
    def test_infrastructure_compose_change_selects_the_affected_services(
        self, tmp_path, old, new, named
    ):
        env = Env(tmp_path)
        self._site(env)
        self._reuse_all(env)
        target = deploy_copy_changed(tmp_path, old, new)
        result = env.run(
            "release", "R1", extra={"COMPOSE_FILE": str(target / "compose.yaml"), **self.FRONTEND_R0}
        )
        assert result.returncode == 0, result.stderr
        assert named in result.stdout and env.state()["current"] == "R1"
        if named == "x-logging":
            assert ups(env) == [
                "--timeout 60 postgres", "--timeout 30 milvus", "--timeout 60 neo4j",
                "metaweave nl2sql attu", "frontend",
            ]
        else:
            assert ups(env) == ["--timeout 60 postgres", "metaweave nl2sql"]

    @pytest.mark.parametrize(
        "asset", ["postgres/01-create-databases.sh", "milvus/embedEtcd.yaml", "milvus/user.yaml"]
    )
    def test_infrastructure_mount_asset_change_selects_its_owner_and_consumers(
        self, tmp_path, asset
    ):
        env = Env(tmp_path)
        self._site(env)
        self._reuse_all(env)
        target = deploy_copy_changed(tmp_path)
        changed = target / asset
        changed.write_text(changed.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
        result = env.run(
            "release", "R1", extra={"COMPOSE_FILE": str(target / "compose.yaml"), **self.FRONTEND_R0}
        )
        assert result.returncode == 0, result.stderr
        assert asset in result.stdout and env.state()["current"] == "R1"
        if asset.startswith("postgres/"):
            assert ups(env) == ["--timeout 60 postgres", "metaweave nl2sql"]
        else:
            assert ups(env) == ["--timeout 30 milvus", "metaweave nl2sql attu"]

    @pytest.mark.parametrize(
        ("old", "new", "named"),
        [
            ("max-size: 10m", "max-size: 20m", "x-logging"),  # 共享变更
            ("    mem_limit: 2g\n", "    mem_limit: 4g\n", "postgres"),  # 基础服务定义
        ],
    )
    def test_comparison_uses_the_named_candidate_file_not_the_default_name(
        self, tmp_path, old, new, named
    ):
        """COMPOSE_FILE 可以指向别的文件名：比较必须用它本身，不能退回同目录的 compose.yaml。"""
        env = Env(tmp_path)
        self._site(env)
        self._reuse_all(env)
        target = deploy_copy_changed(tmp_path, old, new)
        named_file = target / "compose.other.yaml"
        (target / "compose.yaml").rename(named_file)  # 被改动的文件换一个名字
        shutil.copy2(REPO_ROOT / "deploy/compose.yaml", target / "compose.yaml")  # 同目录留一份没改的
        result = env.run(
            "release", "R1", extra={"COMPOSE_FILE": str(named_file), **self.FRONTEND_R0}
        )
        assert result.returncode == 0, result.stderr
        assert named in result.stdout and env.state()["current"] == "R1"
        assert (env.root / "releases/R1/manifest.json").is_file()
        if named == "x-logging":
            assert len(ups(env)) == 5
        else:
            assert ups(env) == ["--timeout 60 postgres", "metaweave nl2sql"]

    def test_named_candidate_file_is_also_what_gets_registered_and_checked_for_app_changes(
        self, tmp_path
    ):
        env = Env(tmp_path)
        self._site(env)
        target = deploy_copy_changed(tmp_path, "    stop_grace_period: 150s\n", "    stop_grace_period: 160s\n")
        named_file = target / "compose.other.yaml"
        (target / "compose.yaml").rename(named_file)
        shutil.copy2(REPO_ROOT / "deploy/compose.yaml", target / "compose.yaml")
        env.write_candidate(build=(), reuse={app: "R0" for app in APPS})
        result = env.run(
            "release", "R1", extra={"COMPOSE_FILE": str(named_file), **self.FRONTEND_R0}
        )
        assert result.returncode == 0, result.stderr
        assert "metaweave：Compose 或挂载文件变化" in result.stdout  # 改动在指定的文件里
        assert ups(env) == ["metaweave"]
        registered = (env.root / "releases/R1/compose.yaml").read_text(encoding="utf-8")
        assert "stop_grace_period: 160s" in registered  # 快照登记的也是这个文件

    @staticmethod
    def _symlinked_candidate(tmp_path, change_real_asset):
        """候选 Compose 是符号链接：别名目录 candidate-deploy 里留着一份没改的资产副本，
        compose.alias.yaml 指向 elsewhere/compose.yaml（定义相同）；资产改动只出现在 elsewhere。"""
        alias_dir = deploy_copy_changed(tmp_path)
        real_dir = tmp_path / "elsewhere"
        shutil.copytree(alias_dir, real_dir)
        (alias_dir / "compose.yaml").unlink()
        alias = alias_dir / "compose.alias.yaml"
        alias.symlink_to(real_dir / "compose.yaml")
        if change_real_asset:
            script = real_dir / "postgres" / "01-create-databases.sh"
            script.write_text(
                script.read_text(encoding="utf-8") + "\n# changed where the symlink points\n",
                encoding="utf-8",
            )
        return alias, real_dir

    def test_symlinked_candidate_compose_cannot_hide_a_changed_mount_asset(self, tmp_path):
        """快照登记的是 Compose 真实文件所在目录的资产，比较也必须核对同一处：
        别名目录里没改的副本不能让基础服务挂载文件的变化绕过去。"""
        env = Env(tmp_path)
        self._site(env)
        self._reuse_all(env)
        alias, _ = self._symlinked_candidate(tmp_path, change_real_asset=True)
        result = env.run("release", "R1", extra={"COMPOSE_FILE": str(alias), **self.FRONTEND_R0})
        assert result.returncode == 0, result.stderr
        assert "postgres/01-create-databases.sh" in result.stdout
        assert ups(env) == ["--timeout 60 postgres", "metaweave nl2sql"]
        assert env.state()["current"] == "R1"

    def test_symlinked_candidate_compose_with_unchanged_assets_registers_the_real_files(self, tmp_path):
        env = Env(tmp_path)
        self._site(env)
        alias, real_dir = self._symlinked_candidate(tmp_path, change_real_asset=False)
        env.write_candidate(build=(), reuse={app: "R0" for app in APPS})
        result = env.run("release", "R1", extra={"COMPOSE_FILE": str(alias), **self.FRONTEND_R0})
        assert result.returncode == 0, result.stderr
        assert env.state()["current"] == "R1"
        registered = env.root / "releases/R1"
        for name in SNAPSHOT_FILES:  # 登记的是符号链接指向的真实文件和它所在目录的资产
            assert (registered / name).read_bytes() == (real_dir / name).read_bytes(), name

    def test_fresh_bootstrap_rejects_a_release_candidate(self, tmp_path):
        """首次安装只接受 bootstrap 模式的候选：没有发布基线，三个镜像都是本次构建的。
        普通发布的候选带着基线和复用的镜像，不能借 bootstrap 绕过 release 的基线核验。"""
        env = Env(tmp_path)
        env.write_candidate(base="R0", build=("metaweave",), reuse={"nl2sql": "R0", "frontend": "R0"})
        result = env.run("bootstrap", "R1", bootstrap_candidate=False)
        assert result.returncode != 0
        assert "bootstrap" in result.stderr and "候选" in result.stderr
        assert env.state() == {}  # 创建快照、初始化和维护之前就停止
        assert not (env.root / "releases/R1").exists()
        assert ups(env) == [] and "/_deploy/enter" not in env.calls() and "01-create-databases" not in env.calls()

    @pytest.mark.parametrize("fault", ["no-digests", "one-digest", "no-base-key"])
    def test_fresh_bootstrap_rejects_a_candidate_without_digests_or_base(self, tmp_path, fault):
        """doc 17 §4.1：新栈的基线要带三个构建输入摘要（base_release_id 为 null），否则此后每次发布
        只能全部重建。为历史版本补登记快照的手工路径不经过 deploy.sh bootstrap。"""
        env = Env(tmp_path)
        data = env.candidate_data(base=None)
        if fault == "one-digest":
            data["applications"]["nl2sql"].pop("build_input_sha256")
        else:
            for entry in data["applications"].values():
                entry.pop("build_input_sha256")
        if fault == "no-base-key":
            data.pop("base_release_id")
        env.candidate.write_text(json.dumps(data))
        result = env.run("bootstrap", "R1", bootstrap_candidate=False)
        assert result.returncode != 0
        assert "bootstrap" in result.stderr or "摘要" in result.stderr
        assert env.state() == {}  # 创建快照、初始化和维护之前就停止
        assert not (env.root / "releases/R1").exists()
        assert ups(env) == [] and "/_deploy/enter" not in env.calls()
        assert "01-create-databases" not in env.calls() and not (env.root / "control/maintenance").exists()

    def test_candidate_from_ci_bootstrap_registers_as_the_baseline(self, tmp_path):
        """ci.sh --bootstrap 生成的候选：base_release_id 为 null，三个镜像都是本次标签，带三个摘要。"""
        env = Env(tmp_path)
        result = env.run("bootstrap", "R1")  # Env.run 为 bootstrap 写出的就是这种候选
        assert result.returncode == 0, result.stderr
        manifest = json.loads((env.root / "releases/R1/manifest.json").read_text())
        assert manifest["base_release_id"] is None
        assert all(
            entry["image"] == f"insightweave/{app}:R1" and len(entry["build_input_sha256"]) == 64
            for app, entry in manifest["applications"].items()
        )
        assert env.state()["current"] == "R1" and env.state()["phase"] == "ready"

    def test_registered_legacy_snapshot_can_be_released_from_and_rolled_back_to(self, tmp_path):
        """正对照：按 doc 16 登记的快照没有摘要，仍可作为发布基线，也可以回退到它。"""
        env = Env(tmp_path)
        env.set_state("ready", current="R0", previous="P")  # 两份快照都没有 build_input_sha256
        assert all(
            "build_input_sha256" not in entry
            for rid in ("R0", "P")
            for entry in json.loads((env.root / "releases" / rid / "manifest.json").read_text())["applications"].values()
        )
        result = env.run("release", "R1")
        assert result.returncode == 0, result.stderr
        assert (env.state()["current"], env.state()["previous"]) == ("R1", "R0")
        result = env.run("rollback", "R0")
        assert result.returncode == 0, result.stderr
        assert (env.state()["current"], env.state()["previous"]) == ("R0", "R1")
        assert live_tags(env) == {app: "R0" for app in APPS}

    def test_failed_release_restores_the_original_images_and_the_formal_config(self, tmp_path):
        """切换后冒烟失败：恢复原镜像组合和原正式配置，仅重建已开始切换的应用。"""
        env = Env(tmp_path)
        self._site(env)
        result = self._keep(env, "metaweave", FAIL_SMOKE_MODE="--mode public")
        assert result.returncode != 0
        assert ups(env) == ["metaweave", "metaweave"]  # 发布和恢复都只重建已开始切换的 MetaWeave
        assert live_tags(env) == {app: "R0" for app in APPS}
        state = env.state()
        assert (state["current"], state["previous"], state["phase"]) == ("R0", "P", "ready")
        assert all(path.read_text(encoding="utf-8") == FORMAL_ENV for path in env.formal.values())
        assert "pending_config_release_id" not in state and not (env.pending / "R1").exists()
        recovery = [line for line in env.envfiles() if "nginx -s reload" in line]
        assert envfiles_of(recovery[-1]) == formal_binding(env)
        assert compose_file_of(recovery[-1]) == str(env.root / "releases" / "R0" / "compose.yaml")

    def test_failed_env_only_release_restores_the_formal_config_with_the_same_images(self, tmp_path):
        """同镜像只改 env：新容器读取候选配置后验收失败，恢复时仍用原镜像重建该后端，
        并从登记的备份恢复原正式配置。"""
        env = Env(tmp_path)
        self._site(env)
        (env.pending / "R1" / "nl2sql.env").write_text(CANDIDATE_ENV, encoding="utf-8")
        result = self._keep(env, FAIL_SMOKE_MODE="--mode public")
        assert result.returncode != 0
        assert ups(env) == ["nl2sql", "nl2sql"]
        assert live_tags(env) == {app: "R0" for app in APPS}
        state = env.state()
        assert (state["current"], state["previous"], state["phase"]) == ("R0", "P", "ready")
        assert all(path.read_text(encoding="utf-8") == FORMAL_ENV for path in env.formal.values())
        assert "pending_config_release_id" not in state and not (env.pending / "R1").exists()
        lines = env.envfiles()
        release_up = next(line for line in lines if "force-recreate nl2sql" in line)
        recovery_up = [line for line in lines if "force-recreate nl2sql" in line][-1]
        assert envfiles_of(release_up) == candidate_binding(env)  # 新容器读取候选配置
        assert envfiles_of(recovery_up) == formal_binding(env)  # 恢复使用原正式配置

    def test_mixed_snapshot_can_be_rolled_back_to_and_restored(self, tmp_path):
        """一次发布的快照可以由不同构建版本的镜像组成：回到旧快照，再恢复混合镜像快照，
        两次都按各自目标快照里的实际镜像重建并通过身份核验。"""
        env = Env(tmp_path)
        env.set_state("deploying", current="M", previous="Z")
        env.snapshot("M", tags={"nl2sql": "Z", "frontend": "Z"})  # M 只重新构建了 metaweave
        (env.root / ".live-metaweave").write_text("M")
        (env.root / ".live-nl2sql").write_text("Z")
        (env.root / ".live-frontend").write_text("Z")
        result = env.run("rollback", "Z")
        assert result.returncode == 0, result.stderr
        assert live_tags(env) == {app: "Z" for app in APPS}
        assert (env.state()["current"], env.state()["previous"]) == ("Z", "M")
        result = env.run("rollback", "M")
        assert result.returncode == 0, result.stderr
        assert live_tags(env) == {"metaweave": "M", "nl2sql": "Z", "frontend": "Z"}
        assert (env.state()["current"], env.state()["previous"]) == ("M", "Z")
        assert ups(env) == ["metaweave", "frontend"] * 2


class TestDoc171Recovery:
    def test_failed_app_release_recovers_only_the_started_app(self, tmp_path):
        env = Env(tmp_path)
        TestDoc17Replacement()._site(env)
        result = TestDoc17Replacement()._keep(env, "nl2sql", FAIL_SMOKE_MODE="--mode public")
        assert result.returncode != 0
        assert ups(env) == ["nl2sql", "nl2sql"]
        assert env.state()["phase"] == "ready" and env.state()["current"] == "R0"
        assert "started_services" not in env.state()

    def test_failed_neo4j_release_recovers_all_direct_consumers(self, tmp_path):
        env = Env(tmp_path)
        TestDoc17Replacement()._site(env)
        TestDoc17Replacement()._reuse_all(env)
        target = deploy_copy_changed(
            tmp_path, 'NEO4J_dbms_usage__report_enabled: "false"',
            'NEO4J_dbms_usage__report_enabled: "true"',
        )
        result = env.run(
            "release", "R1",
            extra={"COMPOSE_FILE": str(target / "compose.yaml"), "DEPLOY_FRONTEND_IMAGE": "insightweave/frontend:R0", "FAIL_SMOKE_MODE": "--mode public"},
        )
        assert result.returncode != 0
        assert ups(env) == [
            "--timeout 60 neo4j", "metaweave nl2sql",
            "--timeout 60 neo4j", "metaweave nl2sql",
        ]
        assert env.state()["phase"] == "ready" and env.state()["current"] == "R0"
        assert "started_services" not in env.state()

    def test_rollback_previous_rejects_even_an_empty_switch_record(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("recovery_required", current="R0", previous="P")
        path = env.root / "state/deployment.json"
        data = json.loads(path.read_text())
        data["started_services"] = []
        path.write_text(json.dumps(data))
        before = env.state()
        result = env.run("rollback", "P")
        assert result.returncode != 0 and "rollback R0" in result.stderr
        assert env.state() == before and ups(env) == []

    def test_rollback_current_empty_record_verifies_and_clears_it(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("recovery_required", current="R0", previous="P")
        path = env.root / "state/deployment.json"
        data = json.loads(path.read_text())
        data["started_services"] = []
        path.write_text(json.dumps(data))
        result = env.run("rollback", "R0")
        assert result.returncode == 0, result.stderr
        assert ups(env) == [] and env.state()["phase"] == "ready"
        assert "started_services" not in env.state()

    def test_rollback_current_nonempty_record_recovers_database_consumers(self, tmp_path):
        env = Env(tmp_path)
        env.set_state("recovery_required", current="R0", previous="P")
        path = env.root / "state/deployment.json"
        data = json.loads(path.read_text())
        data["started_services"] = ["neo4j"]
        path.write_text(json.dumps(data))
        result = env.run("rollback", "R0")
        assert result.returncode == 0, result.stderr
        assert ups(env) == ["--timeout 60 neo4j", "metaweave nl2sql"]
        assert env.state()["phase"] == "ready" and "started_services" not in env.state()


class TestDoc171ReviewRound1:
    MEASURED_ATTU = "sha256:709bb38bf5cb5a5be0dbb372c7ad9792bebd6251ff957c31ac7b5d25ce76c5b4"
    MEASURED_NL2SQL = "sha256:2796cffcfb93644be9fe2ff62d93c9247b37db7eb8eaaab5e25d72b69583fa6e"
    # Milvus 的停止宽限（进入替换集合，Attu 按实测规则保留）和 Neo4j 的遥测参数（触发只读 APOC 核验）
    PLAN_CHANGES = (
        ("stop_grace_period: 30s", "stop_grace_period: 45s"),
        ('NEO4J_dbms_usage__report_enabled: "false"', 'NEO4J_dbms_usage__report_enabled: "true"'),
    )

    def test_recovery_skips_every_selected_missing_upstream(self, tmp_path):
        """第 1 项：恢复预检先算出完整恢复集合（Milvus 及其全部直接消费者），其中待恢复的上游当前缺失
        也不阻塞；只重建 Milvus 及其直接消费者，切换后的完整验收照常执行。"""
        env = Env(tmp_path)
        env.set_state("recovery_required", current="R0", previous="P")
        path = env.root / "state/deployment.json"
        data = json.loads(path.read_text())
        data["started_services"] = ["milvus"]
        path.write_text(json.dumps(data))
        result = env.run("rollback", "R0", extra={"DEPLOY_ABSENT_SERVICE": "attu"})
        assert result.returncode == 0, result.stderr
        assert ups(env) == ["--timeout 30 milvus", "metaweave nl2sql attu"]
        calls = env.calls()
        assert calls.index("up -d --no-deps") < calls.index("--scope infra")  # 数据库侧检查在重建之后
        assert calls.index("--mode maintenance") < calls.rindex("--mode public")
        state = env.state()
        assert (state["phase"], state["current"], state["previous"]) == ("ready", "R0", "P")
        assert "started_services" not in state

    @pytest.mark.parametrize("outside", ["postgres", "neo4j"])
    def test_recovery_still_verifies_upstreams_outside_the_recovery_set(self, tmp_path, outside):
        """恢复集合之外的服务照常核验：PostgreSQL 或 Neo4j 运行的镜像不对时，恢复在替换任何容器之前停止，
        保持维护状态、版本引用和服务列表。"""
        env = Env(tmp_path)
        env.set_state("recovery_required", current="R0", previous="P")
        path = env.root / "state/deployment.json"
        data = json.loads(path.read_text())
        data["started_services"] = ["milvus"]
        path.write_text(json.dumps(data))
        result = env.run("rollback", "R0", extra={"DEPLOY_WRONG_UPSTREAM": outside})
        assert result.returncode != 0
        assert f"镜像 ID 不匹配：{outside}" in result.stderr
        assert ups(env) == []
        state = env.state()
        assert (state["phase"], state["current"], state["previous"]) == ("recovery_required", "R0", "P")
        assert state["started_services"] == ["milvus"]
        assert (env.root / "control/maintenance").exists()

    def _plan_retaining_attu(self, tmp_path, env, entry, apoc=True):
        """准备一次重建 Milvus、按实测规则保留 Attu 的操作（apoc=True 时同时重建 Neo4j，会经过只读 APOC 核验）。
        返回 ((命令, 目标版本), 附加环境)。"""
        milvus_change, neo4j_change = self.PLAN_CHANGES
        if entry == "release":
            TestDoc17Replacement()._site(env)
            TestDoc17Replacement()._reuse_all(env)
            TestDoc17Replacement()._use_measured_nl2sql(env)
            compose = deploy_copy_changed(tmp_path, *milvus_change) / "compose.yaml"
            if apoc:
                compose.write_text(compose.read_text(encoding="utf-8").replace(*neo4j_change), encoding="utf-8")
            return ("release", "R1"), {
                "COMPOSE_FILE": str(compose), "DEPLOY_FRONTEND_IMAGE": "insightweave/frontend:R0",
                "DEPLOY_IMAGE_ID_NL2SQL": self.MEASURED_NL2SQL,
            }
        env.set_state("ready", current="R0", previous="P")
        compose = env.root / "releases/P/compose.yaml"
        text = compose.read_text(encoding="utf-8")
        for old, new in self.PLAN_CHANGES[: 2 if apoc else 1]:
            assert text.count(old) == 1, old
            text = text.replace(old, new)
        compose.write_text(text, encoding="utf-8")
        manifest_path = env.root / "releases/P/manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["config_hashes"]["compose.yaml"] = hashlib.sha256(compose.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest))
        return ("rollback", "P"), {"DEPLOY_FRONTEND_IMAGE": "insightweave/frontend:P"}

    @staticmethod
    def _current_snapshot_loads(env, rid="R0"):
        """调用日志里对某个快照执行加载核验的位置（python 替身记录每一行 python 调用）。"""
        needle = f"load --snapshot {env.root}/releases/{rid} --env-file"
        return [
            index for index, line in enumerate(env.calls().splitlines())
            if line.startswith("python ") and needle in line
        ]

    @pytest.mark.parametrize("entry", ["release", "rollback-previous"])
    def test_apoc_rejection_has_no_attu_connection_or_baseline_side_effect(self, tmp_path, entry):
        """第 1 轮第 3 项：两个入口都先做完全部会拒绝计划的只读核验，再为保留的 Attu 采集基线。
        APOC 拒绝时没有调用 Attu connect、没有基线文件，也没有进入维护或替换容器。"""
        env = Env(tmp_path)
        (command, rid), extra = self._plan_retaining_attu(tmp_path, env, entry)
        before = env.state()
        result = env.run(
            command, rid,
            extra={**extra, "DEPLOY_IMAGE_ID_ATTU": self.MEASURED_ATTU, "DEPLOY_VOLUME_MISSING": "1"},
        )
        assert result.returncode != 0
        assert "attu：在 milvus 重建后保留" in result.stdout  # 计划已确定保留 Attu，随后停在只读 APOC 核验
        assert env.calls().splitlines()[-1].endswith("volume inspect insightweave-local_neo4j-plugins")
        assert ups(env) == [] and "/_deploy/enter" not in env.calls()
        assert env.state() == before
        assert "/milvus/connect" not in env.calls()
        assert not (env.root / "state/.attu-milvus-baseline.json").exists()

    @pytest.mark.parametrize("entry", ["release", "rollback-previous"])
    def test_current_snapshot_load_failure_leaves_no_attu_side_effect(self, tmp_path, entry):
        """第 2 轮第 2 项：切回 current 快照的加载核验是采集基线之前最后一道会拒绝的检查。
        这次加载失败时没有调用 Attu connect、没有基线文件，也没有进入维护或替换容器。"""
        env = Env(tmp_path)
        (command, rid), extra = self._plan_retaining_attu(tmp_path, env, entry)
        before = env.state()
        result = env.run(
            command, rid,
            extra={
                **extra, "DEPLOY_IMAGE_ID_ATTU": self.MEASURED_ATTU,
                # 第 1 次是入口处的基线核验；第 2 次是计划确认后、采集基线前的那次
                "DEPLOY_FAIL_LOAD_OF": "R0", "DEPLOY_FAIL_LOAD_AT": "2",
            },
        )
        assert result.returncode != 0
        assert "attu：在 milvus 重建后保留" in result.stdout
        assert ups(env) == [] and "/_deploy/enter" not in env.calls()
        assert env.state() == before and not (env.root / "control/maintenance").exists()
        assert "/milvus/connect" not in env.calls()
        assert not (env.root / "state/.attu-milvus-baseline.json").exists()
        python_calls = [line for line in env.calls().splitlines() if line.startswith("python ")]
        assert python_calls[-1].endswith(f"load --snapshot {env.root}/releases/R0 --env-file {env.env_file}")

    @pytest.mark.parametrize("entry", ["release", "rollback-previous"])
    def test_attu_baseline_is_captured_after_the_last_rejecting_load(self, tmp_path, entry):
        """第 2 轮第 2 项：基线在最后一次拒绝性核验（切回 current 快照的加载）之后、Milvus 重建之前采集，
        因此采自当时仍在运行的旧 Attu；零替换以外的成功路径照常完成。"""
        env = Env(tmp_path)
        (command, rid), extra = self._plan_retaining_attu(tmp_path, env, entry, apoc=False)
        result = env.run(command, rid, extra={**extra, "DEPLOY_IMAGE_ID_ATTU": self.MEASURED_ATTU})
        assert result.returncode == 0, result.stderr
        calls = env.calls().splitlines()
        current_loads = self._current_snapshot_loads(env)
        connect = next(index for index, line in enumerate(calls) if "/milvus/connect" in line)
        first_up = next(index for index, line in enumerate(calls) if line.startswith("up "))
        assert len(current_loads) == 2
        assert current_loads[-1] < connect < first_up

    def test_controlled_failure_cleans_the_attu_baseline(self, tmp_path):
        env = Env(tmp_path)
        TestDoc17Replacement()._site(env)
        TestDoc17Replacement()._reuse_all(env)
        TestDoc17Replacement()._use_measured_nl2sql(env)
        target = deploy_copy_changed(tmp_path, *self.PLAN_CHANGES[0])
        result = env.run(
            "release", "R1",
            extra={
                "COMPOSE_FILE": str(target / "compose.yaml"),
                "DEPLOY_FRONTEND_IMAGE": "insightweave/frontend:R0",
                "DEPLOY_IMAGE_ID_NL2SQL": self.MEASURED_NL2SQL,
                "DEPLOY_IMAGE_ID_ATTU": self.MEASURED_ATTU,
                "FAIL_SMOKE_MODE": "--mode public",
            },
        )
        assert result.returncode != 0
        assert "/milvus/connect" in env.calls()
        assert not (env.root / "state/.attu-milvus-baseline.json").exists()
        assert env.state()["phase"] == "ready" and "started_services" not in env.state()

    @pytest.mark.parametrize("service", ["frontend", "nl2sql"])
    def test_ready_rollback_current_recovers_only_the_drifted_application(self, tmp_path, service):
        """第 4 项：ready 且没有切换记录时，rollback current 只重建运行身份与 current 不符的应用；
        健康且匹配的应用保留，后端被重建时保留的前端按既有规则 reload。"""
        env = Env(tmp_path)
        env.set_state("ready", current="R0", previous="P")
        (env.root / f".live-{service}").write_text("BAD")
        result = env.run(
            "rollback", "R0", extra={"DEPLOY_FRONTEND_IMAGE": "insightweave/frontend:R0"}
        )
        assert result.returncode == 0, result.stderr
        assert ups(env) == [service]
        assert f"恢复范围：{service}" in result.stdout
        assert ("nginx -s reload" in env.calls()) is (service == "nl2sql")
        assert live_tags(env) == {app: "R0" for app in APPS}
        state = env.state()
        assert (state["phase"], state["current"], state["previous"]) == ("ready", "R0", "P")
        assert "started_services" not in state

    # 第 2 轮第 1 项：验收阶段的非定位性故障。public 与 maintenance 是一次性的冒烟失败，leave-once 是一次性的解除维护失败
    WIDENING_FAULTS = {
        "public": {"FAIL_SMOKE_MODE": "--mode public"},
        "maintenance": {"FAIL_SMOKE_MODE": "--mode maintenance"},
        "leave-once": {"DEPLOY_LEAVE_FAIL_ONCE": "1"},
    }

    @pytest.mark.parametrize(
        "fault, persists",
        [("public", True), ("public", False), ("maintenance", False), ("leave-once", False)],
        ids=["public-still-failing", "public-recovered", "maintenance", "leave-once"],
    )
    def test_unlocated_acceptance_failure_after_narrow_recovery_widens_the_next_recovery(
        self, tmp_path, fault, persists
    ):
        """按身份限定的窄范围恢复之后，维护冒烟、解除维护或普通冒烟仍失败，说明故障不只在身份漂移的应用上。
        首次失败保持维护状态、版本引用和待恢复的正式 env 引用，并在同一把部署锁内把三个应用并入
        started_services；下一次 rollback current 实际按三个应用恢复，不再反复只重建 NL2SQL。"""
        env = Env(tmp_path)
        env.set_state("ready", current="R0", previous="P")
        path = env.root / "state/deployment.json"
        data = json.loads(path.read_text())
        data["pending_config_release_id"] = "R1"  # 待恢复的正式 env 引用
        path.write_text(json.dumps(data))
        for service in BACKENDS:
            (env.pending / "R1/previous").mkdir(parents=True, exist_ok=True)
            (env.pending / f"R1/previous/{service}.env").write_text(FORMAL_ENV)
        (env.root / ".live-nl2sql").write_text("BAD")
        extra = {"DEPLOY_FRONTEND_IMAGE": "insightweave/frontend:R0", **self.WIDENING_FAULTS[fault]}
        first = env.run("rollback", "R0", extra=extra)
        assert first.returncode != 0
        assert ups(env) == ["nl2sql"]  # 第一次仍只按身份漂移恢复 NL2SQL
        state = env.state()
        assert (state["phase"], state["current"], state["previous"]) == ("recovery_required", "R0", "P")
        assert state["started_services"] == ["nl2sql", "metaweave", "frontend"]
        assert state["pending_config_release_id"] == "R1"
        assert (env.root / "control/maintenance").exists()
        if persists:
            (env.root / "..fail_marker").unlink()  # 替身的冒烟失败是一次性的：去掉标记，让故障仍在
        second = env.run("rollback", "R0", extra=extra)
        assert ups(env)[1:] == ["metaweave nl2sql", "frontend"]  # 下一次的实际替换范围
        state = env.state()
        assert (state["current"], state["previous"]) == ("R0", "P")
        if persists:
            assert second.returncode != 0  # 故障仍在：保持维护，列表仍是三个应用
            assert state["phase"] == "recovery_required"
            assert state["started_services"] == ["nl2sql", "metaweave", "frontend"]
            assert state["pending_config_release_id"] == "R1"
            assert (env.root / "control/maintenance").exists()
        else:
            assert second.returncode == 0, second.stderr
            assert state["phase"] == "ready"
            assert "started_services" not in state and "pending_config_release_id" not in state
            assert not (env.root / "control/maintenance").exists()

    def test_replacement_failure_in_narrow_recovery_keeps_the_narrow_record(self, tmp_path):
        """只有验收阶段的非定位性失败才扩大恢复范围：窄范围恢复在替换阶段失败时，恢复列表保持原样。"""
        env = Env(tmp_path)
        env.set_state("ready", current="R0", previous="P")
        (env.root / ".live-nl2sql").write_text("BAD")
        extra = {"DEPLOY_FRONTEND_IMAGE": "insightweave/frontend:R0"}
        first = env.run("rollback", "R0", extra={**extra, "DEPLOY_UP_FAIL": "1"})
        assert first.returncode != 0
        state = env.state()
        assert state["phase"] == "recovery_required" and state["started_services"] == ["nl2sql"]
        second = env.run("rollback", "R0", extra=extra)  # 替身的 up 失败是一次性的
        assert second.returncode == 0, second.stderr
        assert ups(env) == ["nl2sql", "nl2sql"]  # 第一次的 up 已记录但失败了；下一次仍只恢复 NL2SQL
        assert env.state()["phase"] == "ready" and "started_services" not in env.state()


class TestDoc171Handoff:
    def _state(self, env):
        env.set_state("recovery_required", current="R0", previous="P")
        path = env.root / "state/deployment.json"
        data = json.loads(path.read_text())
        data.update(started_services=["neo4j", "postgres"], pending_config_release_id="R1")
        path.write_text(json.dumps(data))
        (env.pending / "R1/previous").mkdir(parents=True, exist_ok=True)
        for service in BACKENDS:
            (env.pending / f"R1/previous/{service}.env").write_text(FORMAL_ENV)
        return data

    def test_handoff_atomically_removes_database_and_adds_its_consumers(self, tmp_path):
        env = Env(tmp_path)
        self._state(env)
        result = env.run("handoff", "neo4j")
        assert result.returncode == 0, result.stderr
        assert ups(env) == []
        state = env.state()
        assert state["phase"] == "recovery_required"
        assert state["current"] == "R0" and state["previous"] == "P"
        assert state["pending_config_release_id"] == "R1"
        assert state["started_services"] == ["postgres", "metaweave", "nl2sql"]
        assert state["handed_over_databases"] == ["neo4j"]  # 续跑时新消费者仍要读取它
        assert "infra-neo4j-check" in env.calls()  # 登记前在应用网络上独立核对过
        assert "rollback R0" in result.stdout

    def test_handoff_rejects_service_outside_the_recovery_record(self, tmp_path):
        env = Env(tmp_path)
        before = self._state(env)
        result = env.run("handoff", "milvus")
        assert result.returncode != 0
        assert env.state() == before and ups(env) == []

    def test_handoff_failure_preserves_the_original_list(self, tmp_path):
        """独立检查器没有通过时不得登记：状态与登记前完全一致。"""
        env = Env(tmp_path)
        before = self._state(env)
        result = env.run("handoff", "neo4j", extra={"DEPLOY_DB_CHECK_FAIL": "neo4j"})
        assert result.returncode != 0
        assert "基础设施预检失败：neo4j" in result.stderr
        assert env.state() == before and ups(env) == []


class TestCodexFinalReview:
    """Codex 最终审核第 1 次提出的三处问题：依赖读取不依赖尚未启动的前端、handoff 的读取边界、正常的空库。"""

    MEASURED_NL2SQL = TestDoc171ReviewRound1.MEASURED_NL2SQL
    MEASURED_ATTU = TestDoc171ReviewRound1.MEASURED_ATTU
    NEO4J_CHANGE = ('NEO4J_dbms_usage__report_enabled: "false"', 'NEO4J_dbms_usage__report_enabled: "true"')
    MILVUS_CHANGE = ("stop_grace_period: 30s", "stop_grace_period: 45s")

    @staticmethod
    def docker_calls(env) -> list[str]:
        """按 docker 调用切分日志：替身为每次调用先记一行 docker …，其后直到下一次调用之前的行都属于这次调用
        （curl 的 --write-out 和控制调用的脚本里带换行）。"""
        calls = []
        for line in env.calls().splitlines():
            if line.startswith("docker "):
                calls.append(line)
            elif calls:
                calls[-1] += "\n" + line
        return calls

    @classmethod
    def first_call(cls, env, needle):
        return next(index for index, line in enumerate(cls.docker_calls(env)) if needle in line)

    def _release(self, env, tmp_path, change, **extra):
        TestDoc17Replacement()._site(env)
        TestDoc17Replacement()._reuse_all(env)
        TestDoc17Replacement()._use_measured_nl2sql(env)
        target = deploy_copy_changed(tmp_path, *change)
        return env.run(
            "release", "R1",
            extra={
                "COMPOSE_FILE": str(target / "compose.yaml"),
                "DEPLOY_FRONTEND_IMAGE": "insightweave/frontend:R0",
                "DEPLOY_IMAGE_ID_NL2SQL": self.MEASURED_NL2SQL,
                **extra,
            },
        )

    def test_database_release_does_not_depend_on_the_not_yet_started_frontend(self, tmp_path):
        """第 1 项：前端缺失时普通发布按计划把它补起来；在那之前数据库已重建、保留消费者的首次读取必须照常进行，
        所以读取不能经过这个尚未启动的前端。只替换计划所需的服务并成功，读取仍发生在维护期。"""
        env = Env(tmp_path)
        result = self._release(env, tmp_path, self.NEO4J_CHANGE, DEPLOY_ABSENT_SERVICE="frontend")
        assert result.returncode == 0, result.stderr
        # Neo4j（Compose 变化）、MetaWeave（没有适用的实测，联动重建）、前端（缺失，补启动）；NL2SQL 保留
        assert ups(env) == ["--timeout 60 neo4j", "metaweave", "frontend"]
        calls = self.docker_calls(env)
        readiness = [index for index, line in enumerate(calls) if "/readiness" in line]
        assert all(" exec -T nl2sql curl " in calls[index] for index in readiness)  # 在真实消费者 NL2SQL 自己的容器里读
        enter, leave = self.first_call(env, "/_deploy/enter"), self.first_call(env, "/_deploy/leave")
        assert len(readiness) == 2 and readiness[0] < enter < readiness[1] < leave  # 维护前探测一次，重建后首读一次
        assert not any(" exec -T frontend " in line for line in calls)  # 前端启动之后也没有经过它读取
        state = env.state()
        assert (state["phase"], state["current"], state["previous"]) == ("ready", "R1", "R0")

    def test_retained_nl2sql_first_read_waits_for_the_old_readiness_cache_to_expire(self, tmp_path):
        """最终审核第 2 次第 1 项：保留的 NL2SQL 只能靠它自己的 readiness 证明读取，而成功的完整检查结果缓存 30 秒，
        命中时返回旧的 checked_at。实测规则的 13 秒不一定覆盖这份缓存：首读之前另外等到排空完成以来的缓存必然过期，
        这次读取才是切换之后的真实读取，而不是把旧结果或证据不足当成依赖故障。"""
        env = Env(tmp_path)
        result = self._release(env, tmp_path, self.NEO4J_CHANGE)
        assert result.returncode == 0, result.stderr
        assert ups(env) == ["--timeout 60 neo4j", "metaweave"]
        raw = env.calls().splitlines()
        # 最后一条 readiness 记录是切换后的首次读取；第一条是进入维护前的探测
        readiness = max(index for index, line in enumerate(raw) if "/readiness" in line)
        waits = [int(line.split()[1]) for line in raw[:readiness] if line.startswith("sleep ")]
        assert 13 in waits  # 实测规则：healthy 后等 13 秒
        assert any(25 <= seconds <= 31 for seconds in waits)  # 另外等旧进程的 readiness 结果缓存（30 秒）过期
        assert "保留的 NL2SQL 进程里旧的 readiness 结果过期" in result.stdout

    def test_retained_attu_is_read_inside_the_attu_container(self, tmp_path):
        """第 1 项：Attu 的基线采集和首次读取在 Attu 容器里用 Node 发出（镜像里没有 curl），不经过前端。"""
        env = Env(tmp_path)
        result = self._release(env, tmp_path, self.MILVUS_CHANGE, DEPLOY_IMAGE_ID_ATTU=self.MEASURED_ATTU)
        assert result.returncode == 0, result.stderr
        assert ups(env) == ["--timeout 45 milvus", "metaweave"]
        calls = self.docker_calls(env)
        attu_requests = [line for line in calls if "node:http" in line]
        assert len(attu_requests) == 3 and all(" exec -T attu /usr/local/bin/node -e " in line for line in attu_requests)
        assert not any(" exec -T frontend curl " in line for line in calls)

    def test_attu_baseline_uses_the_target_metaweave_milvus_database(self, tmp_path):
        env = Env(tmp_path)
        review = TestDoc171ReviewRound1()
        command, extra = review._plan_retaining_attu(tmp_path, env, "release", apoc=False)
        candidate = env.pending / "R1/metaweave.env"
        candidate.write_text(FORMAL_ENV.replace("project_vectors", "target_vectors"), encoding="utf-8")
        result = env.run(*command, extra={**extra, "DEPLOY_IMAGE_ID_ATTU": self.MEASURED_ATTU})
        assert result.returncode == 0, result.stderr
        (connect,) = [line for line in self.docker_calls(env) if "/milvus/connect" in line]
        assert '"database": "target_vectors"' in connect
        assert ups(env) == ["--timeout 45 milvus", "metaweave"]

    def test_nl2sql_is_rebuilt_and_checked_in_its_new_container_when_no_source_is_registered(self, tmp_path):
        """第 3 项：新栈只初始化平台结构和目标库，没有登记业务源。空业务数据不是故障：readiness 无从调用，
        原本可保留的 NL2SQL 改为联动重建，重建后在新容器里用已有的只读检查器核对目标库，发布照常成功。"""
        env = Env(tmp_path)
        result = self._release(env, tmp_path, self.MILVUS_CHANGE, DEPLOY_NO_SOURCES="1")
        assert result.returncode == 0, result.stderr
        assert "nl2sql：联动重建；保留的 nl2sql 现在经 readiness 读不到知识库" in result.stdout
        assert ups(env) == ["--timeout 45 milvus", "metaweave nl2sql attu"]  # Attu 的镜像不是实测规则里的那个，照常联动
        calls = self.docker_calls(env)
        check = next(index for index, line in enumerate(calls) if "build_default_infra_checkers" in line)
        assert " exec -T nl2sql python -c " in calls[check] and "['milvus']()" in calls[check]
        assert self.first_call(env, "/_deploy/enter") < check < self.first_call(env, "/_deploy/leave")
        assert "/readiness" not in env.calls()
        assert (env.state()["phase"], env.state()["current"]) == ("ready", "R1")

    def test_inactive_source_does_not_block_a_database_release(self, tmp_path):
        """最终审核第 2 次第 1 项：现场只有一条停用的数据源。readiness 对它提前返回（409），连目标库都不读，
        不能当作数据库切换成功的前提：Neo4j 只重建一次，NL2SQL 联动重建并在新容器里核对，发布成功。"""
        env = Env(tmp_path)
        result = self._release(env, tmp_path, self.NEO4J_CHANGE, DEPLOY_SOURCE_INACTIVE="1")
        assert result.returncode == 0, result.stderr
        assert "nl2sql：联动重建；保留的 nl2sql 现在经 readiness 读不到知识库" in result.stdout
        assert ups(env) == ["--timeout 60 neo4j", "metaweave nl2sql"]
        assert "/readiness" not in env.calls()  # 没有对停用的源调用 readiness
        calls = self.docker_calls(env)
        check = next(index for index, line in enumerate(calls) if "build_default_infra_checkers" in line)
        assert " exec -T nl2sql python -c " in calls[check] and "['neo4j']()" in calls[check]
        assert self.first_call(env, "/_deploy/enter") < check < self.first_call(env, "/_deploy/leave")
        assert (env.state()["phase"], env.state()["current"], env.state()["previous"]) == ("ready", "R1", "R0")

    def test_attu_with_an_empty_baseline_is_rebuilt_instead_of_retained(self, tmp_path):
        """最终审核第 2 次第 2 项：基线是空列表时，旧 Attu 的连接是否还在读目标库无从证明（它对未知的 clientId
        也返回空列表）。写入 deploying 之前把 Attu 并入本次联动并更新最终计划；重建后的 Attu 重新建立连接，
        正常的空集合列表可以通过，业务库为空不阻断更新。"""
        env = Env(tmp_path)
        result = self._release(
            env, tmp_path, self.MILVUS_CHANGE, DEPLOY_IMAGE_ID_ATTU=self.MEASURED_ATTU, DEPLOY_ATTU_EMPTY="1"
        )
        assert result.returncode == 0, result.stderr
        assert ups(env) == ["--timeout 45 milvus", "metaweave attu"]
        assert "attu：在 milvus 重建后保留" in result.stdout  # 计划阶段先按规则保留
        assert "最终替换范围：milvus metaweave attu" in result.stdout and "Attu 基线是空列表" in result.stdout
        calls = self.docker_calls(env)
        attu_requests = [index for index, line in enumerate(calls) if "node:http" in line]
        first_up = next(index for index, line in enumerate(calls) if " up -d " in line)
        # 旧实例上采集基线（连接、读列表）在变更之前；重建后的新实例重新连接、读基线、做首次读取
        assert len(attu_requests) == 5 and attu_requests[1] < first_up < attu_requests[2]
        assert self.first_call(env, "/_deploy/leave") > attu_requests[-1]

    def test_attu_result_different_from_the_baseline_still_fails_the_release(self, tmp_path):
        """第 3 项：空结果只在前后一致时才算通过。基线非空而 Milvus 重建后读到空列表：发布失败并恢复原版本。"""
        env = Env(tmp_path)
        result = self._release(
            env, tmp_path, self.MILVUS_CHANGE, DEPLOY_IMAGE_ID_ATTU=self.MEASURED_ATTU, DEPLOY_ATTU_EMPTY_AFTER_UP="1"
        )
        assert result.returncode != 0
        assert "Attu 集合首次读取与基线不符" in result.stderr
        state = env.state()
        assert (state["phase"], state["current"], state["previous"]) == ("ready", "R0", "P")

    @pytest.mark.parametrize("new_consumer_read", ["passes", "fails"])
    def test_handoff_is_independent_of_old_consumers_and_the_continuation_checks_new_ones(
        self, tmp_path, new_consumer_read
    ):
        """第 2 项：登记前用应用网络上的独立检查器核对数据库，不经过接下来要重建的旧业务进程（它们不可用时也能登记）；
        续跑时新消费者读取被交接的数据库：读失败不写 ready，读成功才完成；不重建已手工恢复的数据库。"""
        env = Env(tmp_path)
        env.set_state("recovery_required", current="R0", previous="P")
        path = env.root / "state/deployment.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "started_services": ["neo4j"]}))
        handed = env.run("handoff", "neo4j", extra={"DEPLOY_DEPENDENCY_FAIL": "1"})  # 旧业务进程的读取不可用
        assert handed.returncode == 0, handed.stderr
        state = env.state()
        assert state["started_services"] == ["metaweave", "nl2sql"]
        assert state["handed_over_databases"] == ["neo4j"]
        assert (state["phase"], state["current"], state["previous"]) == ("recovery_required", "R0", "P")
        calls = self.docker_calls(env)
        check = next(index for index, line in enumerate(calls) if "infra-neo4j-check" in line)
        assert "['neo4j']()" in calls[check]  # 登记之前，独立检查器已在应用网络上跑过
        assert not any("/readiness" in line or "/api/v2/sessions" in line for line in calls)
        assert "/_deploy/enter" not in env.calls() and ups(env) == []
        continued = env.run(
            "rollback", "R0", extra={"DEPLOY_DB_CHECK_FAIL": "neo4j"} if new_consumer_read == "fails" else {}
        )
        assert ups(env) == ["metaweave nl2sql"]  # 已手工恢复的 Neo4j 不再重建
        calls = self.docker_calls(env)
        # 新的 NL2SQL 容器在自己的容器里读取被交接的 Neo4j（重建的消费者不看登记数据，直接用已有的检查器）
        reads = [
            index for index, line in enumerate(calls)
            if "build_default_infra_checkers" in line and " exec -T nl2sql " in line
        ]
        assert reads and "['neo4j']()" in calls[reads[-1]]
        read = reads[-1]
        assert self.first_call(env, "/_deploy/enter") < read  # 读取仍在维护期
        state = env.state()
        if new_consumer_read == "fails":
            assert continued.returncode != 0
            assert "/_deploy/leave" not in env.calls()  # 读失败：入口没有开放
            assert state["phase"] == "recovery_required"
            assert state["started_services"] == ["metaweave", "nl2sql"]
            assert state["handed_over_databases"] == ["neo4j"]
            assert (env.root / "control/maintenance").exists()
        else:
            assert continued.returncode == 0, continued.stderr
            assert read < self.first_call(env, "/_deploy/leave")  # 读成功之后才开放入口
            assert (state["phase"], state["current"], state["previous"]) == ("ready", "R0", "P")
            assert "started_services" not in state and "handed_over_databases" not in state
            assert not (env.root / "control/maintenance").exists()

    def test_source_probe_runs_once_per_plan(self, tmp_path):
        """计划阶段只为判断能否保留 NL2SQL 探测一次：Milvus 和 Neo4j 都重建、NL2SQL 对两者都保留时，也只探测一次。
        探测在进入维护之前完成，用的是旧进程自己的 readiness；切换之后两个库各做一次真实的首次读取。"""
        env = Env(tmp_path)
        TestDoc17Replacement()._site(env)
        TestDoc17Replacement()._reuse_all(env)
        TestDoc17Replacement()._use_measured_nl2sql(env)
        compose = deploy_copy_changed(tmp_path, *self.MILVUS_CHANGE) / "compose.yaml"
        compose.write_text(compose.read_text(encoding="utf-8").replace(*self.NEO4J_CHANGE), encoding="utf-8")
        result = env.run(
            "release", "R1",
            extra={
                "COMPOSE_FILE": str(compose), "DEPLOY_FRONTEND_IMAGE": "insightweave/frontend:R0",
                "DEPLOY_IMAGE_ID_NL2SQL": self.MEASURED_NL2SQL,
            },
        )
        assert result.returncode == 0, result.stderr
        assert ups(env) == ["--timeout 45 milvus", "--timeout 60 neo4j", "metaweave attu"]  # Attu 不是实测镜像，联动重建
        probes = [line for line in env.calls().splitlines() if line.startswith("python ") and " usable-source " in line]
        assert len(probes) == 1
        calls = self.docker_calls(env)
        readiness = [index for index, line in enumerate(calls) if "/readiness" in line]
        enter = self.first_call(env, "/_deploy/enter")
        leave = self.first_call(env, "/_deploy/leave")
        assert len(readiness) == 3 and readiness[0] < enter < readiness[1] < readiness[2] < leave

    @pytest.mark.parametrize(
        ("startup", "expected_waits"),
        [
            ("milvus=0,neo4j=0", [3, 28, 13, 18]),  # 第二个库与第一次读取落在同一秒：缓存里的旧结果本会被当成通过
            ("milvus=20,neo4j=8", [3, 8, 13, 10]),  # 第二个库晚于第一次读取才健康：旧结果本会被误报成故障
        ],
        ids=["same-second", "later-healthy"],
    )
    def test_second_database_read_does_not_reuse_the_first_readiness_cache(self, tmp_path, startup, expected_waits):
        """最终审核第 3 次：同一批依次重建 Milvus 和 Neo4j，保留 NL2SQL。readiness 的成功结果按数据源缓存 30 秒，
        不区分数据库：第一次真实读取通过后，第二个库的检查若还按排空时点算，会读到早于它切换的缓存。
        缓存等待的下限取 max(排空完成, 上一次成功读取保留 NL2SQL 的完成时点)，只等剩余的时间，两次都是真实读取。"""
        env = Env(tmp_path)
        TestDoc17Replacement()._site(env)
        TestDoc17Replacement()._reuse_all(env)
        TestDoc17Replacement()._use_measured_nl2sql(env)
        compose = deploy_copy_changed(tmp_path, *self.MILVUS_CHANGE) / "compose.yaml"
        compose.write_text(compose.read_text(encoding="utf-8").replace(*self.NEO4J_CHANGE), encoding="utf-8")
        (env.root / ".clock").write_text("0\n")
        result = env.run(
            "release", "R1",
            extra={
                "COMPOSE_FILE": str(compose), "DEPLOY_FRONTEND_IMAGE": "insightweave/frontend:R0",
                "DEPLOY_IMAGE_ID_NL2SQL": self.MEASURED_NL2SQL,
                # 模拟时钟与缓存：sleep 推进时钟，数据库重建按给定的秒数才 healthy，readiness 的 ready 结果缓存 30 秒
                "DEPLOY_CLOCK_FILE": str(env.root / ".clock"), "DEPLOY_READINESS_CACHE": "30",
                "DEPLOY_DB_STARTUP": startup,
            },
        )
        assert result.returncode == 0, result.stderr
        assert ups(env) == ["--timeout 45 milvus", "--timeout 60 neo4j", "metaweave attu"]
        calls = env.calls()
        # 进入维护前探测一次，两个库各做一次真实的首次读取：三次都是真实检查，没有任何一次读到缓存
        assert calls.count("readiness real check") == 3 and "readiness cache hit" not in calls
        assert calls.index("readiness real check") < calls.index("/_deploy/enter")
        waits = [int(line.split()[1]) for line in calls.splitlines() if line.startswith("sleep ")]
        assert waits == expected_waits  # 实测等待 3 秒、13 秒各一次；缓存等待只补剩余的时间
        assert (env.state()["phase"], env.state()["current"]) == ("ready", "R1")

    @pytest.mark.parametrize(
        ("knob", "expected"),
        [({"DEPLOY_SOURCE_FAILED_PUBLISH": "1"}, "linked"), ({}, "retained")],
        ids=["only-failed-publishes", "suitable-source"],
    )
    def test_retention_is_decided_by_what_the_old_nl2sql_reads_before_maintenance(self, tmp_path, knob, expected):
        """最终审核第 4 次：列表里的源活跃、有过发布运行，但只有失败的发布，readiness 在读目标数据库之前就以
        knowledge_missing 返回（目标数据库本身健康）。进入维护前先用旧 NL2SQL 自己的 readiness 探测：读不到目标库
        就把 NL2SQL 并入联动，Neo4j 只重建一次，发布进入 ready。直接对照：源真正可用时 NL2SQL 保留。"""
        env = Env(tmp_path)
        result = self._release(env, tmp_path, self.NEO4J_CHANGE, **knob)
        assert result.returncode == 0, result.stderr
        calls = self.docker_calls(env)
        readiness = [index for index, line in enumerate(calls) if "/readiness" in line]
        enter = self.first_call(env, "/_deploy/enter")
        leave = self.first_call(env, "/_deploy/leave")
        if expected == "linked":
            assert ups(env) == ["--timeout 60 neo4j", "metaweave nl2sql"]  # Neo4j 只重建一次
            assert "nl2sql：联动重建；" in result.stdout and "没有读取目标数据库" in result.stdout
            assert len(readiness) == 1 and readiness[0] < enter  # 只在维护前探测了一次，之后不再做保留读取
            check = next(index for index, line in enumerate(calls) if "build_default_infra_checkers" in line)
            assert " exec -T nl2sql python -c " in calls[check] and "['neo4j']()" in calls[check]
            assert enter < check < leave  # 重建后的 NL2SQL 在自己的新容器里核对目标库，仍在维护期
        else:
            assert ups(env) == ["--timeout 60 neo4j", "metaweave"]
            assert len(readiness) == 2 and readiness[0] < enter < readiness[1] < leave  # 维护前探测，重建后首读
        state = env.state()
        assert (state["phase"], state["current"], state["previous"]) == ("ready", "R1", "R0")


# ---------------------------------------------------------------- doc 18.2：发布时自动启动已停止的 Compose 容器


def start_cmds(log_text: str) -> list[tuple[str, str]]:
    out = []
    for line in log_text.splitlines():
        if line.startswith("start "):
            _, cid, svc = line.split()
            out.append((cid, svc))
    return out


def rebuilt_read_pairs(log_text: str) -> set[tuple[str, str]]:
    pairs = set()
    for line in log_text.splitlines():
        if "dependency_read.py read" in line and "--rebuilt" in line:
            m = re.search(r"--database (\w+) --consumer (\w+)", line)
            assert m, line
            pairs.add((m.group(1), m.group(2)))
    return pairs


def seed_pending(env, value, phase="ready", extra=None):
    path = env.root / "state/deployment.json"
    data = json.loads(path.read_text())
    data["pending_dependency_rebuilds"] = value
    data.update(extra or {})
    path.write_text(json.dumps(data))
    return data


def write_state_with_real_function(env, *args, script_text=None):
    """在锁外测试脚本内执行真实的 state_write 函数（去掉脚本末尾的 main 调用）。"""
    src = script_text or SCRIPT.read_text(encoding="utf-8")
    suffix = 'main "$@"\n'
    assert src.endswith(suffix)
    script_dir = env.root / "state-write-fixture"
    script_dir.mkdir(exist_ok=True)
    shutil.copy2(REPO_ROOT / "deploy/scripts/release_manifest.py", script_dir / "release_manifest.py")
    script = script_dir / "deploy.sh"
    script.write_text(src[: -len(suffix)] + '\nstate_write "$@"\n', encoding="utf-8")
    return subprocess.run(
        ["bash", str(script), *args],
        env={**env.base, "DEPLOY_TEST_INTERRUPT": ""},
        capture_output=True, text=True, timeout=30, check=False,
    )


class TestDoc182AutoStart:
    FRONTEND_R0 = {"DEPLOY_FRONTEND_IMAGE": "insightweave/frontend:R0"}
    ALL_SIX = ("postgres", "neo4j", "milvus", "metaweave", "nl2sql", "attu")

    def _env(self, tmp_path, build=()):
        env = Env(tmp_path)
        env.set_state("ready", current="R0", previous="P")
        env.snapshot("R0", digests=True)
        for svc in BACKENDS:
            p = env.pending / "R1" / f"{svc}.env"
            p.write_text(FORMAL_ENV, encoding="utf-8")
            p.chmod(0o600)
        reuse = {app: "R0" for app in APPS if app not in build}
        env.write_candidate(build=build, reuse=reuse)
        return env

    def _run(self, env, *args, extra=None):
        merged = {**self.FRONTEND_R0, **(extra or {})}
        return env.run(*args, extra=merged)

    def test_all_seven_stopped_starts_six_original_then_frontend_without_linkage(self, tmp_path):
        env = self._env(tmp_path)
        stopped = "postgres neo4j milvus metaweave nl2sql attu frontend"
        result = self._run(env, "release", "R1", extra={"DEPLOY_STOPPED_SERVICES": stopped})
        assert result.returncode == 0, result.stderr
        calls = env.calls()
        starts = start_cmds(calls)
        assert starts == [
            ("cid0-postgres", "postgres"), ("cid0-neo4j", "neo4j"), ("cid0-milvus", "milvus"),
            ("cid0-metaweave", "metaweave"), ("cid0-nl2sql", "nl2sql"), ("cid0-attu", "attu"),
        ], starts
        # 前端不提前 docker start，由原有发布逻辑最后补起/替换
        assert "frontend" not in [svc for _, svc in starts]
        first_up_idx = next(i for i, line in enumerate(calls.splitlines()) if line.startswith("up "))
        last_start_idx = max(i for i, line in enumerate(calls.splitlines()) if line.startswith("start "))
        assert last_start_idx < first_up_idx
        assert ups(env) == ["frontend"], ups(env)  # 只补起前端，不额外联动重建后端
        state = env.state()
        assert (state["phase"], state["current"]) == ("ready", "R1")
        assert "pending_dependency_rebuilds" not in state
        assert env.formal["metaweave"].read_text(encoding="utf-8") == FORMAL_ENV
        assert "--mode public" in calls

    def test_only_one_backend_stopped_refreshes_nginx_before_public_smoke_on_zero_replace(self, tmp_path):
        env = self._env(tmp_path)
        result = self._run(env, "release", "R1", extra={"DEPLOY_STOPPED_SERVICES": "nl2sql"})
        assert result.returncode == 0, result.stderr
        assert start_cmds(env.calls()) == [("cid0-nl2sql", "nl2sql")]
        assert ups(env) == []
        calls = env.calls()
        assert "nginx -t" in calls and "nginx -s reload" in calls
        assert calls.index("nginx -s reload") < calls.index("--mode public")
        assert "exec -T nl2sql " in calls and "_deploy/state" in calls  # 启动后仍做后端预检
        assert env.state()["current"] == "R1" and "pending_dependency_rebuilds" not in env.state()

    def test_only_attu_stopped_starts_attu_without_linkage(self, tmp_path):
        env = self._env(tmp_path)
        result = self._run(env, "release", "R1", extra={"DEPLOY_STOPPED_SERVICES": "attu"})
        assert result.returncode == 0, result.stderr
        assert start_cmds(env.calls()) == [("cid0-attu", "attu")]
        assert ups(env) == []
        assert env.state()["current"] == "R1" and "pending_dependency_rebuilds" not in env.state()

    @pytest.mark.parametrize("db", ["postgres", "neo4j"])
    def test_only_postgres_or_neo4j_stopped_links_two_backends_and_keeps_attu(self, tmp_path, db):
        env = self._env(tmp_path)
        result = self._run(env, "release", "R1", extra={"DEPLOY_STOPPED_SERVICES": db})
        assert result.returncode == 0, result.stderr
        assert start_cmds(env.calls()) == [(f"cid0-{db}", db)]
        assert ups(env) == ["metaweave nl2sql"]
        pairs = rebuilt_read_pairs(env.calls())
        assert (db, "metaweave") in pairs and (db, "nl2sql") in pairs
        assert all(c != "attu" for _, c in pairs)
        assert env.state()["current"] == "R1" and "pending_dependency_rebuilds" not in env.state()

    def test_only_milvus_stopped_links_backends_and_attu_and_read_failure_blocks_release(self, tmp_path):
        env = self._env(tmp_path)
        result = self._run(env, "release", "R1", extra={"DEPLOY_STOPPED_SERVICES": "milvus"})
        assert result.returncode == 0, result.stderr
        assert start_cmds(env.calls()) == [("cid0-milvus", "milvus")]
        assert ups(env) == ["metaweave nl2sql attu"]
        assert {("milvus", c) for c in ("metaweave", "nl2sql", "attu")} <= rebuilt_read_pairs(env.calls())
        assert "pending_dependency_rebuilds" not in env.state()

        # 强制依赖读取失败：不登记新版本，联动名单保留在状态中
        env2 = self._env(tmp_path / "fail")
        before_formal = {s: env2.formal[s].read_bytes() for s in BACKENDS}
        result2 = self._run(
            env2, "release", "R1",
            extra={"DEPLOY_STOPPED_SERVICES": "milvus", "DEPLOY_DEPENDENCY_FAIL": "1"},
        )
        assert result2.returncode != 0
        state = env2.state()
        assert state["current"] == "R0" and state["phase"] != "ready"
        assert state.get("pending_dependency_rebuilds", {}).get("milvus") == ["metaweave", "nl2sql", "attu"]
        for s in BACKENDS:
            assert env2.formal[s].read_bytes() == before_formal[s]

    def test_neo4j_milvus_attu_stopped_together_starts_three_and_rebuilds_backends_once(self, tmp_path):
        env = self._env(tmp_path)
        result = self._run(
            env, "release", "R1", extra={"DEPLOY_STOPPED_SERVICES": "neo4j milvus attu"}
        )
        assert result.returncode == 0, result.stderr
        starts = start_cmds(env.calls())
        assert starts == [
            ("cid0-neo4j", "neo4j"), ("cid0-milvus", "milvus"), ("cid0-attu", "attu")
        ]
        assert ups(env) == ["metaweave nl2sql"]
        pairs = rebuilt_read_pairs(env.calls())
        for db in ("neo4j", "milvus"):
            for consumer in ("metaweave", "nl2sql"):
                assert (db, consumer) in pairs
        assert all(c != "attu" for _, c in pairs)  # Attu 原容器启动，不因联动重建
        assert "pending_dependency_rebuilds" not in env.state()

    def test_only_frontend_stopped_or_all_running_issues_no_start(self, tmp_path):
        env = self._env(tmp_path / "fe")
        result = self._run(env, "release", "R1", extra={"DEPLOY_STOPPED_SERVICES": "frontend"})
        assert result.returncode == 0, result.stderr
        assert start_cmds(env.calls()) == []
        assert "frontend" in ups(env)

        env2 = self._env(tmp_path / "all")
        result2 = self._run(env2, "release", "R1")
        assert result2.returncode == 0, result2.stderr
        assert start_cmds(env2.calls()) == [] and ups(env2) == []

    def test_forbidden_compose_change_rejects_before_start(self, tmp_path):
        env = self._env(tmp_path)
        target = deploy_copy_changed(tmp_path, "  postgres:\n", "  extra-svc:\n    image: p@1\n  postgres:\n")
        result = self._run(
            env, "release", "R1",
            extra={"COMPOSE_FILE": str(target / "compose.yaml"), "DEPLOY_STOPPED_SERVICES": "postgres"},
        )
        assert result.returncode != 0
        assert start_cmds(env.calls()) == [] and ups(env) == []
        assert not (env.root / "releases/R1").exists()
        assert env.state()["current"] == "R0" and env.state()["phase"] == "ready"
        assert "pending_dependency_rebuilds" not in env.state()

    @pytest.mark.parametrize(
        "fault",
        ["missing", "duplicate", "paused", "created", "restarting", "dead", "unknown", "project-label"],
    )
    def test_abnormal_six_service_query_rejects_before_any_start(self, tmp_path, fault):
        env = self._env(tmp_path)
        extra = {"DEPLOY_STOPPED_SERVICES": "postgres"}
        if fault == "missing":
            extra["DEPLOY_ABSENT_SERVICE"] = "postgres"
        elif fault == "duplicate":
            extra["DEPLOY_DUPLICATE_SERVICE"] = "postgres"
        elif fault == "unknown":
            extra["DEPLOY_STATUS_MAP"] = "postgres=weird-state"
        elif fault == "project-label":
            extra["DEPLOY_LABEL_PROJECT"] = "other-project"
        else:
            extra["DEPLOY_STATUS_MAP"] = f"postgres={fault}"
        before = env.state()
        result = self._run(env, "release", "R1", extra=extra)
        assert result.returncode != 0, fault
        output = result.stdout + result.stderr
        assert "postgres" in output
        assert start_cmds(env.calls()) == [] and ups(env) == []
        assert not (env.root / "releases/R1").exists()
        assert env.state() == before and "pending_dependency_rebuilds" not in env.state()

    def test_image_volume_or_mount_mismatch_on_stopped_rejects_batch_before_start(self, tmp_path):
        for label, extra in (
            ("wrong-upstream", {"DEPLOY_WRONG_UPSTREAM": "postgres"}),
            ("wrong-backend-image", {"DEPLOY_IMAGE_ID_NL2SQL": "sha256:" + "f" * 64}),
            ("wrong-mount", {"DEPLOY_WRONG_MOUNTS_SERVICE": "postgres"}),
            ("missing-volume", {"DEPLOY_MISSING_VOLUME": "insightweave-local_pg-data"}),
        ):
            env = self._env(tmp_path / label)
            stopped = "postgres metaweave nl2sql"
            result = self._run(env, "release", "R1", extra={**extra, "DEPLOY_STOPPED_SERVICES": stopped})
            assert result.returncode != 0, label
            assert start_cmds(env.calls()) == [], label
            assert ups(env) == [] and " volume create " not in env.calls()
            assert not (env.root / "releases/R1").exists()
            assert env.state()["current"] == "R0" and "pending_dependency_rebuilds" not in env.state()

    @pytest.mark.parametrize("port", ["18080", "3000", "7474", "7687", "6432"])
    def test_each_host_port_conflict_including_18080_rejects_before_start(self, tmp_path, port):
        env = self._env(tmp_path)
        result = self._run(
            env, "release", "R1",
            extra={"DEPLOY_STOPPED_SERVICES": "postgres", "DEPLOY_PORT_CONFLICT_PORT": port},
        )
        assert result.returncode != 0
        assert port in (result.stdout + result.stderr)
        assert start_cmds(env.calls()) == [] and ups(env) == []
        assert not (env.root / "releases/R1").exists()

    def test_pending_write_failure_stops_before_first_start_and_keeps_original_state(self, tmp_path):
        env = self._env(tmp_path)
        state_file = env.root / "state/deployment.json"
        before_bytes = state_file.read_bytes()
        state_dir = env.root / "state"
        state_dir.chmod(0o555)
        try:
            result = self._run(env, "release", "R1", extra={"DEPLOY_STOPPED_SERVICES": "postgres"})
        finally:
            state_dir.chmod(0o755)
        assert result.returncode != 0
        assert state_file.read_bytes() == before_bytes
        assert start_cmds(env.calls()) == [] and ups(env) == []

    @pytest.mark.parametrize("mode", ["start-fail", "health-timeout"])
    def test_second_batch_failure_or_timeout_keeps_pending_and_retry_does_not_restart_running(self, tmp_path, mode):
        env = self._env(tmp_path)
        fault_extra = (
            {"DEPLOY_START_FAIL_SERVICE": "nl2sql"}
            if mode == "start-fail"
            else {"DEPLOY_UNHEALTHY_START_SERVICE": "nl2sql"}
        )
        # postgres 与 metaweave 初始停止：postgres 数据库启动联动元数据？metaweave 自身也停 -> 不联动 metaweave；
        # 改用 postgres 停、nl2sql 停、metaweave 运行：postgres 新联动 metaweave。
        # 再让 postgres 启动后第二批 nl2sql 启动失败/超时：第一批 postgres 已启动并保持运行。
        # 需要第一批 postgres 停了且第二批 nl2sql 停：metaweave 一直运行 -> postgres 联动 metaweave。
        result1 = self._run(
            env, "release", "R1",
            extra={"DEPLOY_STOPPED_SERVICES": "postgres nl2sql", **fault_extra},
        )
        assert result1.returncode != 0
        starts1 = start_cmds(env.calls())
        assert ("cid0-postgres", "postgres") in starts1
        assert ("cid0-nl2sql", "nl2sql") in starts1  # 已尝试启动第二批 nl2sql
        state = env.state()
        assert state["current"] == "R0" and state["phase"] == "ready"
        assert state["pending_dependency_rebuilds"] == {"postgres": ["metaweave"]}
        assert not (env.root / "releases/R1").exists()
        assert not (env.root / "control/maintenance").exists()
        assert env.formal["metaweave"].read_text(encoding="utf-8") == FORMAL_ENV
        assert "已启动原容器" in (result1.stdout + result1.stderr) or "自动启动" in (result1.stdout + result1.stderr)

        before_calls_len = len(env.calls())
        result2 = self._run(env, "release", "R1")
        assert result2.returncode == 0, result2.stderr
        retry_log = env.calls()[before_calls_len:]
        starts2 = start_cmds(retry_log)
        if mode == "start-fail":
            assert starts2 == [("cid0-nl2sql", "nl2sql")], starts2  # postgres 保持运行不重开
        else:
            assert starts2 == [], starts2  # 超时后 nl2sql 也已 start，全部运行不重开
        assert ("postgres", "metaweave") in rebuilt_read_pairs(retry_log)
        assert "pending_dependency_rebuilds" not in env.state()
        assert env.state()["current"] == "R1"

    def test_db_started_then_preflight_fails_and_retry_all_running_completes(self, tmp_path):
        env = self._env(tmp_path)
        before_formal = {s: env.formal[s].read_bytes() for s in BACKENDS}
        r1 = self._run(
            env, "release", "R1",
            extra={"DEPLOY_STOPPED_SERVICES": "postgres", "DEPLOY_TARGET_CONFIG_FAIL": "1"},
        )
        assert r1.returncode != 0
        assert start_cmds(env.calls()) == [("cid0-postgres", "postgres")]
        state = env.state()
        assert state["phase"] == "ready" and state["current"] == "R0"
        assert state["pending_dependency_rebuilds"] == {"postgres": ["metaweave", "nl2sql"]}
        assert not (env.root / "control/maintenance").exists()
        for s in BACKENDS:
            assert env.formal[s].read_bytes() == before_formal[s]
        # 日志在首次启动前已记录联动关系
        combined1 = r1.stdout + r1.stderr
        assert "联动" in combined1 and "已启动原容器" in combined1

        r2 = self._run(env, "release", "R1")
        assert r2.returncode == 0, r2.stderr
        assert start_cmds(env.calls())[1:] == []  # 重跑没有新的 start
        assert "metaweave nl2sql" in ups(env)  # 自动补齐替换，不走零替换分支
        assert "/_deploy/enter" in env.calls()
        pairs = rebuilt_read_pairs(env.calls())
        assert ("postgres", "metaweave") in pairs and ("postgres", "nl2sql") in pairs
        assert "pending_dependency_rebuilds" not in env.state()
        assert env.state()["current"] == "R1"

    def test_existing_pending_merges_with_new_stopped_db_dedupes_and_clears_on_success(self, tmp_path):
        env = self._env(tmp_path)
        seed_pending(env, {"neo4j": ["metaweave"]})
        result = self._run(
            env, "release", "R1", extra={"DEPLOY_STOPPED_SERVICES": "postgres"}
        )
        assert result.returncode == 0, result.stderr
        assert ups(env) == ["metaweave nl2sql"]  # metaweave 只替换一次
        pairs = rebuilt_read_pairs(env.calls())
        for pair in (("postgres", "metaweave"), ("postgres", "nl2sql"), ("neo4j", "metaweave")):
            assert pair in pairs
        assert "pending_dependency_rebuilds" not in env.state()
        # 合并写入发生在首次 docker start 之前
        lines = env.calls().splitlines()
        merge_idx = next(i for i, l in enumerate(lines) if "pending-rebuilds" in l and "--merge" in l)
        first_start_idx = next(i for i, l in enumerate(lines) if l.startswith("start "))
        assert merge_idx < first_start_idx

    def test_invalid_pending_field_blocks_release_rollback_and_preserves_state(self, tmp_path):
        bad_values = [
            [],
            "postgres",
            None,
            {"postgres": []},
            {"postgres": ["attu"]},
            {"unknown-db": ["metaweave"]},
            {"postgres": ["nl2sql", 5]},
        ]
        for idx, bad in enumerate(bad_values):
            env = self._env(tmp_path / str(idx))
            seed_pending(env, bad)
            before = (env.root / "state/deployment.json").read_bytes()
            for cmd in (("release", "R1"), ("rollback", "R0")):
                result = self._run(env, *cmd, extra={"DEPLOY_STOPPED_SERVICES": "postgres"})
                assert result.returncode != 0, (bad, cmd)
                assert "pending_dependency_rebuilds" in (result.stdout + result.stderr)
                assert (env.root / "state/deployment.json").read_bytes() == before
            assert start_cmds(env.calls()) == [] and ups(env) == []
            assert "/_deploy/enter" not in env.calls()
            assert not (env.root / "control/maintenance").exists()

    def test_state_write_preserves_list_across_phases_and_clear_pending_only(self, tmp_path):
        env = self._env(tmp_path)
        seed_pending(env, {"neo4j": ["nl2sql"]}, extra={"pending_config_release_id": "R1"})
        assert write_state_with_real_function(env, "deploying", "R0", "P", "op").returncode == 0
        assert write_state_with_real_function(env, "recovery_required", "R0", "P", "op2").returncode == 0
        s = env.state()
        assert s["pending_dependency_rebuilds"] == {"neo4j": ["nl2sql"]}
        assert s["phase"] == "recovery_required"

        r = write_state_with_real_function(env, "ready", "R0", "P", "op3", "--clear-pending")
        assert r.returncode == 0, r.stderr
        s = env.state()
        assert "pending_config_release_id" not in s and s["phase"] == "ready"
        assert s["pending_dependency_rebuilds"] == {"neo4j": ["nl2sql"]}

        # 状态格式无效时 state_write 不吞错、不改写原文件
        state_file = env.root / "state/deployment.json"
        state_file.write_text("{broken json", encoding="utf-8")
        before = state_file.read_bytes()
        assert write_state_with_real_function(env, "deploying", "R0", "P", "x").returncode != 0
        assert state_file.read_bytes() == before

        env.set_state("ready", current="R0", previous="P")
        seed_pending(env, {"neo4j": ["nl2sql"]})
        r = write_state_with_real_function(env, "ready", "R0", "P", "clear", "--clear-rebuilds")
        assert r.returncode == 0 and "pending_dependency_rebuilds" not in env.state()

    def test_full_recovery_clears_list_but_partial_recovery_keeps_it(self, tmp_path):
        # 部分恢复：只恢复 metaweave，联动名单里还有 nl2sql -> 恢复到 ready 仍保留整份名单
        env = self._env(tmp_path / "partial")
        env.set_state("recovery_required", current="R0", previous="P")
        env.snapshot("R0", digests=True)
        seed_pending(env, {"postgres": ["metaweave", "nl2sql"]}, extra={"started_services": ["metaweave"]})
        result = self._run(env, "rollback", "R0")
        assert result.returncode == 0, result.stderr
        s = env.state()
        assert s["phase"] == "ready" and s["current"] == "R0"
        assert s["pending_dependency_rebuilds"] == {"postgres": ["metaweave", "nl2sql"]}
        assert ("postgres", "metaweave") in rebuilt_read_pairs(env.calls())
        assert ("postgres", "nl2sql") not in rebuilt_read_pairs(env.calls())
        assert "重跑普通发布" in (result.stdout + result.stderr)

        # 完整恢复：联动名单内两个后端都重建并验证读库成功 -> 恢复成功时清除
        env2 = self._env(tmp_path / "full")
        env2.set_state("recovery_required", current="R0", previous="P")
        env2.snapshot("R0", digests=True)
        seed_pending(env2, {"postgres": ["metaweave", "nl2sql"]}, extra={"started_services": ["metaweave", "nl2sql"]})
        result2 = self._run(env2, "rollback", "R0")
        assert result2.returncode == 0, result2.stderr
        s2 = env2.state()
        assert s2["phase"] == "ready" and "pending_dependency_rebuilds" not in s2
        assert {("postgres", "metaweave"), ("postgres", "nl2sql")} <= rebuilt_read_pairs(env2.calls())

    def test_rollback_with_pending_list_distinguishes_ready_same_version_interrupted_and_previous(self, tmp_path):
        # ready 无其他待恢复事项：拒绝同版本误报
        env = self._env(tmp_path / "ready")
        seed_pending(env, {"neo4j": ["metaweave", "nl2sql"]})
        before_state = env.state()
        r = self._run(env, "rollback", "R0")
        assert r.returncode != 0 and "同版本核验通过" not in r.stdout
        assert "普通发布" in (r.stdout + r.stderr)
        assert env.state() == before_state and ups(env) == []

        # previous：名单清空前拒绝，不改动正式配置与版本引用
        formal_before = {s: env.formal[s].read_bytes() for s in BACKENDS}
        rp = self._run(env, "rollback", "P")
        assert rp.returncode != 0
        assert env.state() == before_state and ups(env) == []
        for s in BACKENDS:
            assert env.formal[s].read_bytes() == formal_before[s]

        # ready 但有维护标记（仍有待恢复事项）：允许恢复 current；部分恢复后保留名单
        env2 = self._env(tmp_path / "marker")
        seed_pending(env2, {"postgres": ["metaweave", "nl2sql"]})
        (env2.root / "control/maintenance").touch()
        rm = self._run(env2, "rollback", "R0")
        assert rm.returncode == 0, rm.stderr
        assert env2.state()["phase"] == "ready"
        # 该路径按三个应用恢复，两个联动后端均完成重建与读库验证后才清除名单
        assert "pending_dependency_rebuilds" not in env2.state()
        assert {("postgres", "metaweave"), ("postgres", "nl2sql")} <= rebuilt_read_pairs(env2.calls())


    def test_all_running_old_pending_unhealthy_db_checked_before_maintenance_and_keeps_state(self, tmp_path):
        env = self._env(tmp_path)
        seed_pending(env, {"neo4j": ["metaweave", "nl2sql"]})
        r = self._run(
            env, "release", "R1", extra={"DEPLOY_UNHEALTHY_START_SERVICE": "neo4j"}
        )
        assert r.returncode != 0
        calls = env.calls()
        health_checks = sum("State.Health" in line and "neo4j" in line for line in calls.splitlines())
        assert health_checks > 0, "未做任何 neo4j 健康检查就跳过了"
        assert start_cmds(calls) == [] and ups(env) == []
        assert "/_deploy/enter" not in calls and not (env.root / "control/maintenance").exists()
        assert not (env.root / "releases/R1").exists()
        s = env.state()
        assert s["phase"] == "ready" and s["current"] == "R0"
        assert s["pending_dependency_rebuilds"] == {"neo4j": ["metaweave", "nl2sql"]}

        # 健康正对照：进入维护/替换前先确认名单库健康，成功后自动补齐并清除
        env2 = self._env(tmp_path / "healthy")
        seed_pending(env2, {"neo4j": ["metaweave", "nl2sql"]})
        r2 = self._run(env2, "release", "R1")
        assert r2.returncode == 0, r2.stderr
        lines2 = env2.calls().splitlines()
        first_health = next(i for i, l in enumerate(lines2) if "State.Health" in l and "neo4j" in l)
        first_up = next(i for i, l in enumerate(lines2) if l.startswith("up "))
        assert first_health < first_up
        assert "pending_dependency_rebuilds" not in env2.state() and env2.state()["current"] == "R1"

    def test_postgres_turns_running_before_precheck_rejects_without_state_change(self, tmp_path):
        env = self._env(tmp_path)
        before = env.state()
        r = self._run(
            env, "release", "R1",
            extra={
                "DEPLOY_STOPPED_SERVICES": "postgres",
                "DEPLOY_FLIP_STATUS_SERVICE": "postgres",
                "DEPLOY_FLIP_STATUS_AFTER": "2",
                "DEPLOY_FLIP_TO_STATUS": "running",
            },
        )
        assert r.returncode != 0
        assert start_cmds(env.calls()) == [] and ups(env) == []
        assert not (env.root / "releases/R1").exists()
        assert env.state() == before

    def test_postgres_turns_running_just_before_docker_start_is_not_started_or_counted(self, tmp_path):
        env = self._env(tmp_path)
        # 第 1 次初查 exited、第 2 次整批预检 exited、第 3 次首启前复核 exited，第 4 次单目标启动前已变 running
        r = self._run(
            env, "release", "R1",
            extra={
                "DEPLOY_STOPPED_SERVICES": "postgres",
                "DEPLOY_FLIP_STATUS_SERVICE": "postgres",
                "DEPLOY_FLIP_STATUS_AFTER": "4",
                "DEPLOY_FLIP_TO_STATUS": "running",
            },
        )
        assert r.returncode != 0
        assert start_cmds(env.calls()) == [], start_cmds(env.calls())
        assert ups(env) == [] and not (env.root / "releases/R1").exists()
        s = env.state()
        assert s["phase"] == "ready" and s["current"] == "R0"
        # 按 §3.2 先记名单再启动：名单已写入并保留，但外部启动不算本次启动结果
        assert s["pending_dependency_rebuilds"] == {"postgres": ["metaweave", "nl2sql"]}

    def test_frontend_ps_failure_does_not_silently_skip_reload(self, tmp_path):
        env = self._env(tmp_path)
        r = self._run(
            env, "release", "R1",
            extra={"DEPLOY_STOPPED_SERVICES": "metaweave", "DEPLOY_FRONTEND_PS_FAIL": "1"},
        )
        assert r.returncode != 0
        assert "nginx -s reload" not in env.calls()
        assert not (env.root / "releases/R1").exists()
        s = env.state()
        assert s["phase"] == "ready" and s["current"] == "R0"
        assert not (env.root / "control/maintenance").exists()

    @pytest.mark.parametrize("links", [{"milvus": ["attu"]}, {"neo4j": ["metaweave", "nl2sql"]}])
    def test_rollback_with_pending_config_and_links_restores_only_config_without_false_same_version(self, tmp_path, links):
        env = self._env(tmp_path)
        old_text = FORMAL_ENV.replace("APP_SETTING=old-value", "APP_SETTING=restored-backup")
        for app in BACKENDS:
            env._private_env(env.pending / "R1" / "previous" / f"{app}.env", old_text)
        seed_pending(env, links, extra={"pending_config_release_id": "R1"})
        formal_now = {s: env.formal[s].read_bytes() for s in BACKENDS}
        assert all(v.decode() != old_text for v in formal_now.values())

        r = self._run(env, "rollback", "R0")
        assert r.returncode == 0, r.stderr
        out = r.stdout + r.stderr
        assert "同版本核验通过" not in out
        assert "仅恢复" in out and "重跑普通发布" in out
        s = env.state()
        assert s["phase"] == "ready" and s["current"] == "R0"
        assert "pending_config_release_id" not in s
        assert s["pending_dependency_rebuilds"] == links
        for app in BACKENDS:
            assert env.formal[app].read_text(encoding="utf-8") == old_text
        assert ups(env) == []


    @pytest.mark.parametrize(
        "stopped,unhealthy,expected_starts",
        [
            ("nl2sql", "postgres", []),  # 第二批有启动但第一批无需启动：也必须先等三个库健康
            ("attu", "milvus", []),
            ("postgres", "attu", [("cid0-postgres", "postgres")]),  # 仅第一批启动后也必须等第二组健康
        ],
    )
    def test_group_health_checked_between_batches_even_when_group_already_running(self, tmp_path, stopped, unhealthy, expected_starts):
        env = self._env(tmp_path)
        r = self._run(
            env, "release", "R1",
            extra={"DEPLOY_STOPPED_SERVICES": stopped, "DEPLOY_UNHEALTHY_START_SERVICE": unhealthy},
        )
        assert r.returncode != 0, (stopped, unhealthy, r.stdout, r.stderr)
        calls = env.calls()
        assert start_cmds(calls) == expected_starts
        assert ups(env) == []
        assert sum("State.Health" in l and unhealthy in l for l in calls.splitlines()) > 0
        assert not (env.root / "releases/R1").exists()
        assert not (env.root / "control/maintenance").exists()
        s = env.state()
        assert s["current"] == "R0" and s["phase"] == "ready"

    @pytest.mark.parametrize("stopped", ["nl2sql", "attu", "postgres"])
    def test_group_health_positive_controls_pass_and_publish(self, tmp_path, stopped):
        env = self._env(tmp_path)
        r = self._run(env, "release", "R1", extra={"DEPLOY_STOPPED_SERVICES": stopped})
        assert r.returncode == 0, r.stderr
        expected_svc = stopped
        assert (f"cid0-{expected_svc}", expected_svc) in start_cmds(env.calls())
        assert sum("State.Health" in l and "postgres" in l for l in env.calls().splitlines()) > 0
        assert sum("State.Health" in l and "attu" in l for l in env.calls().splitlines()) > 0
        assert env.state()["current"] == "R1"

    @pytest.mark.parametrize(
        "pattern",
        [
            'for k,v in d.items() for c in v',          # validate_rebuilt_reads 的依赖对展开
            'print(k + " " + ",".join(v))',               # 合并联动名单到 replace 的转换
            'print(k + "=" + v)',                        # 解析自动启动返回的健康时点
            'json.loads(sys.argv[1]).keys()',             # 健康名单库名提取
            '"%s|%s|%s"',                               # 初查容器状态行解析
            'chr(9)',                                    # 解析 Compose diff 为替换项
        ],
    )
    def test_python_helper_or_process_substitution_failure_never_silently_continues(self, tmp_path, pattern):
        env = self._env(tmp_path)
        seed_pending(env, {"milvus": ["attu"]})
        r = self._run(
            env, "release", "R1", extra={"DEPLOY_FAIL_PY_CONTAINS": pattern}
        )
        assert r.returncode != 0, f"{pattern} 失败后仍返回成功"
        s = env.state()
        assert s.get("current") != "R1", f"{pattern} 失败后仍登记新版本: {s}"
        assert s.get("pending_dependency_rebuilds") == {"milvus": ["attu"]}
        assert "injected python helper failure" in (r.stdout + r.stderr), f"模式未真实命中注入点: {pattern}"
        assert "发布完成" not in r.stdout and "发布完成（无容器替换）" not in r.stdout
