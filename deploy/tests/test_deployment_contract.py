"""部署契约测试（doc 13 §6.1、§8、任务 2A 切片 5）。

PG 建库脚本：自包含（直连 psql）、幂等（存在保留/缺才建）、可执行、
兼容官方入口直接执行与 bootstrap 独立 Bash 重入两种上下文。
psql 用桩替身（PATH 注入）做行为断言，不连真实数据库。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
# deploy 是仓库根下的命名空间包：无论从哪个目录启动 pytest，都按仓库根导入
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
SCRIPT = REPO_ROOT / "deploy" / "postgres" / "01-create-databases.sh"

PSQL_STUB = r"""#!/bin/bash
# 桩 psql：记录调用；SELECT pg_database 按 state 文件应答；CREATE DATABASE 落 state
log="$PSQL_STATE_DIR/psql.log"
state="$PSQL_STATE_DIR/dbs"
cmd=""
user=""; db=""
prev=""
for a in "$@"; do
  case "$prev" in
    --username) user="$a" ;;
    --dbname) db="$a" ;;
  esac
  prev="$a"
  case "$a" in SELECT*|CREATE*) cmd="$a" ;; esac
done
echo "user=$user db=$db cmd=$cmd" >> "$log"
if [[ "$cmd" == SELECT* ]]; then
  name=$(echo "$cmd" | sed -E "s/.*datname = '([a-z0-9_]+)'.*/\1/")
  if grep -qx "$name" "$state" 2>/dev/null; then echo 1; else echo ""; fi
elif [[ "$cmd" == CREATE* ]]; then
  name=$(echo "$cmd" | sed -E 's/CREATE DATABASE "([a-z0-9_]+)".*/\1/')
  echo "$name" >> "$state"
fi
"""


def setup_stub(tmp_path: Path) -> tuple[Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    psql = bin_dir / "psql"
    psql.write_text(PSQL_STUB, encoding="utf-8")
    psql.chmod(0o755)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "dbs").write_text("", encoding="utf-8")
    return bin_dir, state_dir


def _run(
    bin_dir: Path, state_dir: Path, *, via_bash: bool, env_extra: dict | None = None
) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "PSQL_STATE_DIR": str(state_dir),
        "POSTGRES_USER": "deploy_test",
        "POSTGRES_PASSWORD": "unused-by-stub",
    }
    env.update(env_extra or {})
    cmd = ["bash", str(SCRIPT)] if via_bash else [str(SCRIPT)]
    return subprocess.run(
        cmd, env=env, capture_output=True, text=True, timeout=30, check=False
    )


def run_script(
    tmp_path: Path, *, via_bash: bool, env_extra: dict | None = None
) -> subprocess.CompletedProcess:
    bin_dir, state_dir = setup_stub(tmp_path)
    return _run(bin_dir, state_dir, via_bash=via_bash, env_extra=env_extra)


class TestPgCreateDatabases:
    def test_direct_execution_creates_both_when_absent(self, tmp_path):
        result = run_script(tmp_path, via_bash=False)
        assert result.returncode == 0, result.stdout + result.stderr
        dbs = (tmp_path / "state" / "dbs").read_text().split()
        assert dbs == ["metaweave", "lg_persist"]

    def test_bash_reentry_creates_both_when_absent(self, tmp_path):
        result = run_script(tmp_path, via_bash=True)
        assert result.returncode == 0, result.stdout + result.stderr
        dbs = (tmp_path / "state" / "dbs").read_text().split()
        assert dbs == ["metaweave", "lg_persist"]

    def test_rerun_keeps_existing_and_creates_nothing(self, tmp_path):
        bin_dir, state_dir = setup_stub(tmp_path)
        first = _run(bin_dir, state_dir, via_bash=False)
        assert first.returncode == 0
        (state_dir / "psql.log").write_text("", encoding="utf-8")
        second = _run(bin_dir, state_dir, via_bash=True)
        assert second.returncode == 0
        log = (tmp_path / "state" / "psql.log").read_text()
        assert "CREATE" not in log, "幂等重入不应再次建库"
        assert "已存在" in second.stdout

    def test_partial_state_creates_only_missing(self, tmp_path):
        bin_dir, state_dir = setup_stub(tmp_path)
        (state_dir / "dbs").write_text("metaweave\n", encoding="utf-8")
        result = _run(bin_dir, state_dir, via_bash=False)
        assert result.returncode == 0
        dbs = (state_dir / "dbs").read_text().split()
        assert dbs == ["metaweave", "lg_persist"]
        log = (state_dir / "psql.log").read_text()
        assert log.count("CREATE") == 1
        assert "lg_persist" in log

    def test_psql_invoked_with_admin_db_and_user(self, tmp_path):
        result = run_script(tmp_path, via_bash=False)
        assert result.returncode == 0
        log = (tmp_path / "state" / "psql.log").read_text()
        assert "user=deploy_test" in log
        assert "db=postgres" in log

    def test_missing_postgres_user_fails(self, tmp_path):
        result = run_script(tmp_path, via_bash=True, env_extra={"POSTGRES_USER": ""})
        assert result.returncode != 0
        assert "POSTGRES_USER" in result.stderr

    def test_invalid_db_name_rejected(self, tmp_path):
        result = run_script(
            tmp_path, via_bash=True, env_extra={"PLATFORM_DB_NAME": "Bad;Name"}
        )
        assert result.returncode != 0


class TestPgScriptStaticRules:
    def test_script_exists_and_is_executable(self):
        assert SCRIPT.exists(), SCRIPT
        mode = SCRIPT.stat().st_mode
        assert mode & stat.S_IXUSR, "官方入口对可执行 .sh 直接执行，必须置可执行位"

    def test_self_contained_rules(self):
        text = SCRIPT.read_text(encoding="utf-8")
        code_lines = [
            line
            for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        code = "\n".join(code_lines)
        assert "docker_process_sql" not in code
        assert "exec psql" not in code
        assert "psql " in code  # 直接调用 psql

    def test_bash_syntax_ok(self):
        result = subprocess.run(
            ["bash", "-n", str(SCRIPT)], capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, result.stderr


class TestContractSpecDrift:
    """deploy/contract.json 与权威来源（静态 DDL / platform_pool 常量）不得漂移。"""

    def test_metaweave_schema_matches_static_ddl(self):
        import json

        from deploy.scripts.init_platform import build_metaweave_contract

        sql = (
            REPO_ROOT / "metaweave" / "db" / "rebuild_platform_schema.sql"
        ).read_text(encoding="utf-8")
        contract = json.loads(
            (REPO_ROOT / "deploy" / "contract.json").read_text(encoding="utf-8")
        )
        assert contract["metaweave_schema"] == build_metaweave_contract(sql)

    def test_nl2sql_tables_match_platform_pool(self):
        import json
        import sys

        sys.path.insert(0, str(REPO_ROOT / "nl2sql"))
        try:
            from src.modules.db_deepagent.persistence.platform_pool import (
                PLATFORM_TABLES,
                SNAPSHOT_TABLE,
            )
        finally:
            sys.path.remove(str(REPO_ROOT / "nl2sql"))
        contract = json.loads(
            (REPO_ROOT / "deploy" / "contract.json").read_text(encoding="utf-8")
        )
        assert contract["nl2sql_tables"] == list(PLATFORM_TABLES) + [SNAPSHOT_TABLE]

    def test_contract_declares_version_1(self):
        import json

        contract = json.loads(
            (REPO_ROOT / "deploy" / "contract.json").read_text(encoding="utf-8")
        )
        assert contract["deployment_contract_version"] == 1


class TestDeployRuntimeFiles:
    def test_required_runtime_files_exist(self):
        base = REPO_ROOT / "deploy"
        for rel in [
            "contract.json",
            "runtime/lifecycle.py",
            "scripts/init_platform.py",
            "scripts/smoke.py",
            "postgres/01-create-databases.sh",
        ]:
            assert (base / rel).exists(), rel

    def test_init_platform_script_entrypoint_direct_run(self):
        """直跑文件必须进入 main（回归：修复轮曾丢失 __main__ 调用块）。"""
        import subprocess
        import sys as _sys

        result = subprocess.run(
            [
                _sys.executable,
                str(REPO_ROOT / "deploy" / "scripts" / "init_platform.py"),
                "--help",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        )
        assert result.returncode == 0, result.stderr
        assert "usage:" in result.stdout, "argparse 未接管，__main__ 调用块缺失"


# CI 脚本测试共用的外部命令替身：记录 cwd 与完整命令；每次 pytest 调用另记一行平台库
# 哑配置是否就位（只记有无，不记值）。python 可在版本探测或 Agent 核心套件处失败，node 的
# 版本应答可改；docker 默认在首次构建处停止（证明已进入构建阶段，不实际构建），CI_BUILD_EXIT=0
# 时构建"成功"并继续到候选预检。doc 17 起 ci.sh 把基线核对的内嵌脚本和清单、构建输入两个工具
# 交给解释器执行，替身把这些调用转给真实的系统 python（工具只用标准库）。
CI_TOOL_STUB = """#!/bin/bash
if [ "$(basename "$0")" = node ] && [ "$1" = --input-type=module ]; then
  echo "$PWD|node validate-api-base-url" >> "$CI_PROBE_CALLS"
else
  echo "$PWD|$(basename "$0") $*" >> "$CI_PROBE_CALLS"
fi
case "$(basename "$0")" in
  python|ci-python)
    if [[ " $* " == *" -m pytest "* ]]; then
      set_flag() { [ -n "${!1:-}" ] && echo set || echo unset; }
      echo "$PWD|env-for-pytest PLATFORM_DB_HOST=${PLATFORM_DB_HOST:-<unset>} PLATFORM_DB_USER=${PLATFORM_DB_USER:-<unset>} PLATFORM_DB_PASSWORD=$(set_flag PLATFORM_DB_PASSWORD)" >> "$CI_PROBE_CALLS"
    fi
    [[ " $* " == *" -c import sys; assert sys.version_info"* ]] && exit "${CI_PY_EXIT:-0}"
    [[ " $* " == *" -m pytest src/tests/db_deepagent "* ]] && exit "${CI_CORE_EXIT:-0}"
    if [ "$1" = -B ]; then exec /usr/bin/python3 -B "${@:2}"; fi
    case "$1" in -|*.py) exec /usr/bin/python3 "$@" ;; esac ;;
  node)
    if [ "$1" = --version ]; then echo "${CI_NODE_VERSION:-v22.23.0}"; exit 0; fi
    # 地址校验直接跑真实 node 与真实 apiBaseUrl.ts；测试套件等其他 node 调用仍由替身跳过
    if [ "$1" = --input-type=module ]; then exec "__REAL_NODE__" "$@"; fi
    exit 0 ;;
  docker)
    case "$1" in
      image) echo "sha256:$(printf '%s' "${@: -1}" | sha256sum | cut -d' ' -f1)"; exit 0 ;;
      buildx)
        # 构建调用：记下上下文目录里有没有 .git 和被 Git 忽略的本地文件，再按 CI_BUILD_EXIT 退出
        context="${@: -1}"
        echo "context git=$([ -d "$context/.git" ] && echo yes || echo no) local_only=$(cd "$context" && find . -name local-only.txt | wc -l) dockerfile=$(basename -- "${@: -4}")" | sed "s#^#$PWD|#" >> "$CI_PROBE_CALLS"
        exit "${CI_BUILD_EXIT:-47}" ;;
      compose)
        # 快照登记需要规范化渲染；静态 bind 扫描仍读取真实 Compose 文件。
        if [[ " $* " == *" config "* ]] && [[ " $* " == *"--format json"* ]]; then
          echo '{"services":{}}'
        fi ;;
      exec)  # 候选探测容器里：控制状态查询和前端 HTTP 探测成功；其余检查在 CI_PRECHECK_FAIL=1 时失败
        if [[ " $* " == *"/_deploy/state"* ]]; then
          echo '{"deployment_contract_version":1,"maintaining":false,"active":0}'
        elif [[ " $* " == *"http_code"* ]]; then
          echo 200
        elif [ "${CI_PRECHECK_FAIL:-0}" = 1 ]; then exit 8; fi ;;
    esac
    exit 0 ;;
esac
exit 0
"""

SUITES = ("nl2sql", "agent_core", "deploy_tests", "metaweave", "frontend")
DEPLOY_FILES = (
    "compose.yaml",
    "contract.json",
    "postgres/01-create-databases.sh",
    "milvus/embedEtcd.yaml",
    "milvus/user.yaml",
)


def seed_build_inputs(repo):
    """按构建输入表放齐必需输入（目录输入里放一个占位文件），以及清单工具登记快照时要复制的部署配置。"""
    from deploy.scripts import release_inputs

    for app in release_inputs.APPS:
        for path, required in release_inputs.build_inputs(app):
            if not required:
                continue
            target = repo / path
            if (REPO_ROOT / path).is_dir():
                target.mkdir(parents=True, exist_ok=True)
                (target / "placeholder.txt").write_text(f"content of {path}\n", encoding="utf-8")
            elif not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(f"content of {path}\n", encoding="utf-8")
    for name in DEPLOY_FILES:
        target = repo / "deploy" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((REPO_ROOT / "deploy" / name).read_bytes())
    (repo / ".gitignore").write_text("local-only.txt\n", encoding="utf-8")


def make_ci_repo(tmp_path, scripts=("ci.sh", "check.sh")):
    """干净临时仓库（含工作区里的真实脚本）+ 外部命令替身；返回仓库、命令日志、运行环境。"""
    repo = tmp_path / "repo"
    if "ci.sh" in scripts:
        scripts = (*scripts, "prepare_app_env.py", "release_inputs.py", "release_manifest.py")
    for name in scripts:
        target = repo / "deploy" / "scripts" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((REPO_ROOT / "deploy" / "scripts" / name).read_bytes())
    if "ci.sh" in scripts:
        seed_build_inputs(repo)
        (repo / "frontend/package.json").write_text(
            '{"name":"ci-fixture","private":true,"type":"module"}\n', encoding="utf-8"
        )
        api_ts = repo / "frontend/src/api/apiBaseUrl.ts"
        api_ts.parent.mkdir(parents=True, exist_ok=True)
        api_ts.write_bytes((REPO_ROOT / "frontend/src/api/apiBaseUrl.ts").read_bytes())
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real_node = shutil.which("node")
    assert real_node, "测试需要 PATH 上有真实 node 来执行 apiBaseUrl.ts 校验"
    node_ver = subprocess.run(
        [real_node, "--version"], check=True, capture_output=True, text=True
    ).stdout.strip().lstrip("v")
    major, minor = (int(x) for x in node_ver.split(".")[:2])
    assert (major, minor) >= (22, 18), f"apiBaseUrl.ts 类型剥离校验需要 Node >=22.18，当前 {node_ver}"
    calls = tmp_path / "calls.log"
    for path in (
        bin_dir / "ci-python",
        bin_dir / "node",
        bin_dir / "uv",
        bin_dir / "npm",
        bin_dir / "docker",
        repo / "nl2sql/.venv/bin/python",
        repo / "metaweave/.venv/bin/python",
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(CI_TOOL_STUB.replace("__REAL_NODE__", real_node))
        path.chmod(0o755)
    for name in (
        "frontend/src/probe.test.cjs",
        "nl2sql/src/tests/db_deepagent/test_probe.py",
    ):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=CI Test",
            "-c",
            "user.email=ci@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "CI fixture",
        ],
        check=True,
    )
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "REPO_ROOT": str(repo),
        "INSIGHTWEAVE_CI_PYTHON": str(bin_dir / "ci-python"),
        "DOCKER_BIN": str(bin_dir / "docker"),
        "CI_PROBE_CALLS": str(calls),
        "CI_CORE_EXIT": "0",
        "TMPDIR": str(tmp_path / "tmp"),
    }
    Path(env["TMPDIR"]).mkdir()
    if "ci.sh" in scripts:
        prod_root = tmp_path / "prod-config"
        prod_root.mkdir(parents=True, exist_ok=True)
        frontend_env = prod_root / "frontend.env"
        frontend_env.write_text(
            'VITE_API_BASE_URL="http://127.0.0.1:18081"\n'
            "VITE_NL2SQL_API_BASE_URL=http://127.0.0.1:18082 # NL2SQL\n",
            encoding="utf-8",
        )
        dev_root = tmp_path / "dev-decoy"
        docker_local = dev_root / "frontend" / ".env.docker.local"
        docker_local.parent.mkdir(parents=True)
        docker_local.write_text(
            "VITE_API_BASE_URL=http://127.0.0.1:19991\n"
            "VITE_NL2SQL_API_BASE_URL=http://127.0.0.1:19992\n",
            encoding="utf-8",
        )
        env["INSIGHTWEAVE_PROD_CONFIG_ROOT"] = str(prod_root)
        # 故意保留旧变量且指向不同值，验证发布完全不读旧来源
        env["INSIGHTWEAVE_DEV_PROJECT_ROOT"] = str(dev_root)
        env["INSIGHTWEAVE_ENV_SYNC_PYTHON"] = sys.executable
    return repo, calls, env


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=CI Test", "-c", "user.email=ci@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def commit(repo, message="change"):
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


def build_calls(log):
    return [line for line in log.splitlines() if "|docker buildx build " in line]


def build_images(log):
    """按发生顺序列出被构建的镜像标签（-t 的值）。"""
    return [line.split(" -t ", 1)[1].split(" ", 1)[0] for line in build_calls(log)]


def probe_images(log):
    """按发生顺序列出候选预检容器使用的镜像（docker run 的最后一个参数）。"""
    return [
        line.rsplit(" ", 1)[1]
        for line in log.splitlines()
        if "|docker run --rm --network none " in line
    ]


def registered_baseline(tmp_path, repo, env, base="base-rid"):
    """跑一次首次安装模式的 ci.sh（替身 Docker 记录构建并给出确定的 image ID），用真实的清单
    工具登记快照，再写入 ready 状态：得到一份带构建输入摘要、可作基线的 current。"""
    deploy_root = tmp_path / "runtime"
    (deploy_root / "state").mkdir(parents=True)
    env_file = deploy_root / "deploy.env"
    env_file.write_text(
        "POSTGRES_IMAGE=p@1\nNEO4J_IMAGE=n@1\nMILVUS_IMAGE=m@1\nATTU_IMAGE=a@1\n",
        encoding="utf-8",
    )
    candidate = tmp_path / f"candidate-{base}.json"  # 写在仓库之外：源码检出保持干净
    result = run_ci_script(
        repo / "deploy/scripts/ci.sh",
        {**env, "CI_BUILD_EXIT": "0", "MANIFEST_OUT": str(candidate)},
        base, "--bootstrap",
    )
    assert result.returncode == 0, result.stderr
    snapshot = subprocess.run(
        [sys.executable, str(repo / "deploy/scripts/release_manifest.py"), "snapshot",
         "--release-id", base, "--source-sha", git(repo, "rev-parse", "HEAD"),
         "--candidate", str(candidate), "--compose-file", str(repo / "deploy/compose.yaml"),
         "--env-file", str(env_file), "--releases-dir", str(deploy_root / "releases")],
        env=env, capture_output=True, text=True, check=False, timeout=60,
    )
    assert snapshot.returncode == 0, snapshot.stderr
    (deploy_root / "state/deployment.json").write_text(
        json.dumps({"phase": "ready", "current": base, "previous": None}), encoding="utf-8"
    )
    env.update({"DEPLOY_ROOT": str(deploy_root), "ENV_FILE": str(env_file)})
    return deploy_root


def run_ci_script(script, env, *args):
    return subprocess.run(
        ["bash", str(script), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=env,
    )


def suites_run(repo, commands):
    """按各套件唯一的测试命令，从命令日志得出实际执行过的套件及其顺序。"""
    markers = (
        ("nl2sql", " -m pytest src/tests/unit/api "),
        ("agent_core", " -m pytest src/tests/db_deepagent "),
        ("deploy_tests", f" -m pytest {repo}/deploy/tests -q"),
        ("metaweave", " -m pytest tests/unit -q "),
        ("frontend", "|npm run typecheck"),
    )
    return [
        name for line in commands for name, marker in markers if marker in line
    ]


def real_work(log):
    """命令日志里版本探测之外的实际动作：依赖安装与测试命令。"""
    return [
        line
        for line in log.splitlines()
        if "uv sync " in line or " -m pytest " in line or "npm ci " in line
    ]


class TestCiSh:
    """ci.sh 门禁分支（doc 13 §7.2）；离线检查已提取到 check.sh，完整构建由实机/后续验收。"""

    @pytest.mark.parametrize("script", ["ci.sh", "check.sh"])
    def test_bash_syntax_and_executable(self, script):
        import stat as _stat

        sh = REPO_ROOT / "deploy" / "scripts" / script
        r = subprocess.run(
            ["bash", "-n", str(sh)], capture_output=True, text=True, check=False
        )
        assert r.returncode == 0, r.stderr
        assert sh.stat().st_mode & _stat.S_IXUSR

    def test_dirty_tree_refused_without_skip(self, tmp_path):
        """自建脏仓库：与宿主树状态无关（CI 的 checkout 是干净的）。"""
        repo, _calls, env = make_ci_repo(tmp_path)
        # doc 18 起前端生产配置校验在 check.sh all 之前，先让仓库仅因未跟踪文件而脏。
        (repo / "untracked.txt").write_text("x", encoding="utf-8")
        r = run_ci_script(
            repo / "deploy/scripts/ci.sh", env, "probe-rid", "--bootstrap"
        )
        assert r.returncode != 0
        assert "干净" in r.stderr or "不干净" in r.stderr

    def test_missing_ci_python_refused(self):
        import os as _os
        import subprocess as _sp

        env = {**_os.environ}
        env.pop("INSIGHTWEAVE_CI_PYTHON", None)
        r = _sp.run(
            ["bash", str(REPO_ROOT / "deploy" / "scripts" / "ci.sh"), "probe-rid"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            cwd=str(REPO_ROOT),
        )
        assert r.returncode != 0
        assert "INSIGHTWEAVE_CI_PYTHON" in r.stderr

    def test_deploy_scripts_importable(self):
        import importlib

        for module in [
            "deploy.runtime.lifecycle",
            "deploy.scripts.init_platform",
            "deploy.scripts.smoke",
        ]:
            assert importlib.import_module(module) is not None

    @pytest.mark.parametrize("core_exit", [0, 37])
    def test_agent_core_suite_runs_before_build_and_failure_stops_ci(
        self, tmp_path, core_exit
    ):
        """真实 CI 脚本 + 干净临时仓库；外部命令替身在首次构建处停止。"""
        repo, calls, env = make_ci_repo(tmp_path)
        env["CI_CORE_EXIT"] = str(core_exit)
        result = run_ci_script(repo / "deploy/scripts/ci.sh", env, "probe-rid", "--bootstrap")
        commands = calls.read_text().splitlines()
        core = [
            line for line in commands if " -m pytest src/tests/db_deepagent " in line
        ]
        assert len(core) == 1, commands
        assert core[0].startswith(f"{repo}/nl2sql|python ")
        assert "--run-db" not in core[0] and "--run-llm" not in core[0]
        builds = build_calls(calls.read_text())
        assert result.returncode != 0  # 核心失败或首次构建处的受控停止
        if core_exit:
            assert not builds
            assert "Agent 核心离线测试失败" in result.stderr
        else:
            assert builds and commands.index(core[0]) < commands.index(builds[0])
            assert "镜像构建失败" in result.stderr

    def test_frontend_build_reads_production_env_and_ignores_dev_and_ambient_env(self, tmp_path):
        repo, calls, env = make_ci_repo(tmp_path)
        env["CI_BUILD_EXIT"] = "0"
        env["VITE_API_BASE_URL"] = "http://127.0.0.1:18888"
        env["VITE_NL2SQL_API_BASE_URL"] = "http://127.0.0.1:18889"
        env.pop("INSIGHTWEAVE_DEV_PROJECT_ROOT")  # 没有旧变量也能发布
        result = run_ci_script(repo / "deploy/scripts/ci.sh", env, "probe-rid", "--bootstrap")
        builds = build_calls(calls.read_text())
        assert len(builds) == 3, result.stderr
        assert all("VITE_" not in line and "APP_GIT_SHA" not in line for line in builds[:2])
        assert builds[2].split(" -f ", 1)[1].split(" ", 1)[0].endswith("/frontend/Dockerfile")
        assert "--build-arg VITE_API_BASE_URL=http://127.0.0.1:18081" in builds[2]
        assert "--build-arg VITE_NL2SQL_API_BASE_URL=http://127.0.0.1:18082" in builds[2]
        assert "19991" not in builds[2] and "18888" not in builds[2]
        assert f"--build-arg APP_GIT_SHA={git(repo, 'rev-parse', 'HEAD')}" in builds[2]

    @pytest.mark.parametrize("missing_file", [True, False])
    def test_missing_frontend_build_config_stops_before_tests_and_docker(
        self, tmp_path, missing_file
    ):
        repo, calls, env = make_ci_repo(tmp_path)
        path = Path(env["INSIGHTWEAVE_PROD_CONFIG_ROOT"]) / "frontend.env"
        assert Path(env["INSIGHTWEAVE_DEV_PROJECT_ROOT"], "frontend/.env.docker.local").is_file()
        if missing_file:
            path.unlink()
        else:
            path.write_text(
                "VITE_API_BASE_URL=http://127.0.0.1:18081\nVITE_NL2SQL_API_BASE_URL=\n"
            )
        result = run_ci_script(repo / "deploy/scripts/ci.sh", env, "probe-rid", "--bootstrap")
        assert result.returncode != 0
        assert "frontend.env" in result.stderr
        if not missing_file:
            assert "VITE_NL2SQL_API_BASE_URL" in result.stderr
        log = calls.read_text() if calls.exists() else ""
        assert "|docker buildx build " not in log
        assert " -m pytest " not in log and "npm ci " not in log  # 在 check.sh all 之前停止

    @pytest.mark.parametrize(
        "url",
        [
            "https://example.com/api",
            "https://example.com/",
            "ftp://example.com",
            "https://EXAMPLE.com",
        ],
    )
    def test_invalid_frontend_origin_stops_before_tests_and_build(self, tmp_path, url):
        repo, calls, env = make_ci_repo(tmp_path)
        path = Path(env["INSIGHTWEAVE_PROD_CONFIG_ROOT"]) / "frontend.env"
        path.write_text(
            f'VITE_API_BASE_URL="{url}"\nVITE_NL2SQL_API_BASE_URL=http://127.0.0.1:18082\n',
            encoding="utf-8",
        )
        result = run_ci_script(repo / "deploy/scripts/ci.sh", env, "probe-rid", "--bootstrap")
        assert result.returncode != 0
        assert "VITE_API_BASE_URL" in result.stderr and "frontend.env" in result.stderr
        assert url not in result.stdout + result.stderr
        log = calls.read_text() if calls.exists() else ""
        assert " -m pytest " not in log and build_calls(log) == []

    def test_frontend_url_with_credentials_error_does_not_leak_secret(self, tmp_path):
        repo, calls, env = make_ci_repo(tmp_path)
        secret = "s3cret-passw0rd"
        path = Path(env["INSIGHTWEAVE_PROD_CONFIG_ROOT"]) / "frontend.env"
        path.write_text(
            f"VITE_API_BASE_URL=https://user:{secret}@example.com\n"
            "VITE_NL2SQL_API_BASE_URL=http://127.0.0.1:18082\n",
            encoding="utf-8",
        )
        result = run_ci_script(repo / "deploy/scripts/ci.sh", env, "probe-rid", "--bootstrap")
        assert result.returncode != 0
        assert secret not in result.stdout + result.stderr
        assert build_calls(calls.read_text() if calls.exists() else "") == []

    @pytest.mark.parametrize("value", [None, "", "relative/prod-config", "."])
    def test_prod_config_root_must_be_set_and_absolute_before_tests(self, tmp_path, value):
        repo, calls, env = make_ci_repo(tmp_path)
        if value is None:
            env.pop("INSIGHTWEAVE_PROD_CONFIG_ROOT")
        else:
            env["INSIGHTWEAVE_PROD_CONFIG_ROOT"] = value
        result = subprocess.run(
            ["bash", str(repo / "deploy/scripts/ci.sh"), "probe-rid", "--bootstrap"],
            capture_output=True, text=True, timeout=60, check=False,
            env=env, cwd=str(tmp_path),  # 让相对路径指向存在的目录也不被接受
        )
        assert result.returncode != 0
        assert "INSIGHTWEAVE_PROD_CONFIG_ROOT" in result.stderr
        log = calls.read_text() if calls.exists() else ""
        assert " -m pytest " not in log and build_calls(log) == []

    def test_never_falls_back_to_frontend_env_inside_checkout(self, tmp_path):
        repo, calls, env = make_ci_repo(tmp_path)
        (repo / ".gitignore").write_text(
            (repo / ".gitignore").read_text() + "deploy/env/production/\n"
        )
        commit(repo, "ignore production dir in fixture")
        decoy = repo / "deploy/env/production/frontend.env"
        decoy.parent.mkdir(parents=True, exist_ok=True)
        decoy.write_text(
            "VITE_API_BASE_URL=http://127.0.0.1:17771\n"
            "VITE_NL2SQL_API_BASE_URL=http://127.0.0.1:17772\n",
            encoding="utf-8",
        )
        env["CI_BUILD_EXIT"] = "0"
        result = run_ci_script(repo / "deploy/scripts/ci.sh", env, "probe-rid", "--bootstrap")
        assert result.returncode == 0, result.stderr
        log = calls.read_text()
        assert "--build-arg VITE_API_BASE_URL=http://127.0.0.1:18081" in log
        assert "17771" not in log

        calls.unlink()
        Path(env["INSIGHTWEAVE_PROD_CONFIG_ROOT"], "frontend.env").unlink()
        result = run_ci_script(repo / "deploy/scripts/ci.sh", env, "probe-rid-2", "--bootstrap")
        assert result.returncode != 0
        assert "frontend.env" in result.stderr
        log = calls.read_text() if calls.exists() else ""
        assert build_calls(log) == [] and " -m pytest " not in log

    def test_modifying_removing_dev_env_files_keeps_frontend_digest_unchanged(self, tmp_path):
        repo, calls, env = make_ci_repo(tmp_path)
        deploy_root = registered_baseline(tmp_path, repo, env)
        base_manifest = json.loads(
            (deploy_root / "releases/base-rid/manifest.json").read_text(encoding="utf-8")
        )
        dev_root = Path(env["INSIGHTWEAVE_DEV_PROJECT_ROOT"])
        for svc in ("metaweave", "nl2sql"):
            target = dev_root / svc / ".env"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("BROKEN_LINE_WITHOUT_EQUALS\n", encoding="utf-8")
        target = dev_root / "frontend/.env"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("VITE_API_BASE_URL=not-a-url\n", encoding="utf-8")
        (dev_root / "frontend/.env.docker.local").unlink()

        calls.unlink()
        manifest_out = tmp_path / "candidate-dev-changed.json"
        result = run_ci_script(
            repo / "deploy/scripts/ci.sh",
            {**env, "CI_BUILD_EXIT": "0", "MANIFEST_OUT": str(manifest_out)},
            "next-rid", "--base-release", "base-rid",
        )
        assert result.returncode == 0, result.stderr
        assert build_images(calls.read_text()) == []
        data = json.loads(manifest_out.read_text(encoding="utf-8"))
        for app in ("metaweave", "nl2sql", "frontend"):
            assert data["applications"][app]["build_input_sha256"] == (
                base_manifest["applications"][app]["build_input_sha256"]
            )

    # ---------------------------------------------------------------- doc 17 §4.3：模式、基线核对与构建计划

    @pytest.mark.parametrize(
        "args",
        [
            ("probe-rid",),  # 缺少模式
            ("probe-rid", "--base-release"),  # 缺少基线 ID
            ("probe-rid", "--deploy", "x"),  # 未知模式
            ("probe-rid", "--bootstrap", "extra"),
            ("probe-rid", "--base-release", "base-rid", "extra"),
            ("bad/rid", "--bootstrap"),  # release_id 会进入候选清单路径
        ],
    )
    def test_mode_is_required_and_extra_arguments_are_refused_before_any_test_runs(
        self, tmp_path, args
    ):
        repo, calls, env = make_ci_repo(tmp_path)
        result = run_ci_script(repo / "deploy/scripts/ci.sh", env, *args)
        assert result.returncode != 0
        assert not calls.exists() or calls.read_text() == ""
        assert list(Path(env["TMPDIR"]).iterdir()) == []  # 临时目录已经清理

    def test_bootstrap_builds_three_images_from_an_archive_of_the_commit(self, tmp_path):
        """首次安装：三个应用全部构建。构建上下文是整棵提交树的归档，不是工作区。"""
        repo, calls, env = make_ci_repo(tmp_path)
        (repo / "local-only.txt").write_text("ignored local file\n", encoding="utf-8")
        env["CI_BUILD_EXIT"] = "0"
        manifest = tmp_path / "candidate.json"
        result = run_ci_script(
            repo / "deploy/scripts/ci.sh",
            {**env, "MANIFEST_OUT": str(manifest)},
            "probe-rid", "--bootstrap",
        )
        assert result.returncode == 0, result.stderr
        log = calls.read_text()
        builds = build_calls(log)
        assert build_images(log) == [
            "insightweave/metaweave:probe-rid",
            "insightweave/nl2sql:probe-rid",
            "insightweave/frontend:probe-rid",
        ]
        contexts = {line.rsplit(" ", 1)[1] for line in builds}  # 三次构建共用同一个归档上下文
        assert len(contexts) == 1
        context = contexts.pop()
        assert not context.startswith(str(repo)) and Path(env["TMPDIR"]) in Path(context).parents
        records = [line for line in log.splitlines() if "|context git=" in line]
        assert len(records) == 3
        assert all("git=no" in line and "local_only=0" in line for line in records)
        assert build_calls(log)[0].split(" -f ", 1)[1].startswith(f"{context}/metaweave/Dockerfile")
        data = json.loads(manifest.read_text())
        assert data["base_release_id"] is None
        assert data["source_sha"] == git(repo, "rev-parse", "HEAD")
        assert all(data["applications"][app]["build_input_sha256"] for app in ("metaweave", "nl2sql", "frontend"))
        # 候选预检首版保留三服务，用的是本次构建的镜像
        assert probe_images(log) == [f"insightweave/{app}:probe-rid" for app in ("metaweave", "nl2sql", "frontend")]
        assert all(f"--name ci-probe-{app}-probe-rid " in log for app in ("metaweave", "nl2sql", "frontend"))
        assert list(Path(env["TMPDIR"]).iterdir()) == []  # 构建后清理临时目录

    @pytest.mark.parametrize(
        ("path", "text", "apps"),
        [
            ("docs/note.md", "only documentation\n", ()),  # 只改根 docs/：零构建
            ("nl2sql/src/configs/model.yaml", "model: x\n", ("nl2sql",)),  # 只改 NL2SQL 模型 YAML
            ("nl2sql/README.md", "readme\n", ("nl2sql",)),
            ("metaweave/backend/example.py", "x = 1\n", ("metaweave",)),
            ("deploy/runtime/lifecycle.py", "# shared\n", ("metaweave", "nl2sql")),  # 两个后端共用
            ("deploy/nginx/default.conf", "# nginx\n", ("frontend",)),
            ("deploy/scripts/ci.sh", "# common rule\n", ("metaweave", "nl2sql", "frontend")),  # 共同摘要
            (".gitattributes", "*.png binary\n", ("metaweave", "nl2sql", "frontend")),
        ],
    )
    def test_base_release_builds_only_apps_whose_build_inputs_changed(
        self, tmp_path, path, text, apps
    ):
        """以现场 current 为基线：输入摘要相同的应用复用它的镜像，不提交构建。"""
        expected = [f"insightweave/{app}:next-rid" for app in apps]
        repo, calls, env = make_ci_repo(tmp_path)
        registered_baseline(tmp_path, repo, env)
        if path == "deploy/scripts/ci.sh":  # 保持脚本可用：在末尾追加一行注释
            (repo / path).write_text((repo / path).read_text() + "\n# common rule\n", encoding="utf-8")
        else:
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(text, encoding="utf-8")
        commit(repo, "change")
        calls.unlink()
        manifest = tmp_path / "candidate.json"
        result = run_ci_script(
            repo / "deploy/scripts/ci.sh",
            {**env, "CI_BUILD_EXIT": "0", "MANIFEST_OUT": str(manifest)},
            "next-rid", "--base-release", "base-rid",
        )
        assert result.returncode == 0, result.stderr
        log = calls.read_text()
        assert build_images(log) == expected
        data = json.loads(manifest.read_text())
        base = json.loads((Path(env["DEPLOY_ROOT"]) / "releases/base-rid/manifest.json").read_text())
        assert data["base_release_id"] == "base-rid"
        for app in apps:
            assert data["applications"][app]["image"] == f"insightweave/{app}:next-rid"
        for app in {"metaweave", "nl2sql", "frontend"} - set(apps):  # 复用：沿用基线的镜像引用、ID 和构建输入摘要
            assert data["applications"][app] == base["applications"][app]
        # 候选预检保留三服务，改用清单选出的实际镜像（本次构建的或复用的）
        assert probe_images(log) == [data["applications"][app]["image"] for app in ("metaweave", "nl2sql", "frontend")]

    def test_base_release_builds_frontend_when_a_vite_address_changes(self, tmp_path):
        repo, calls, env = make_ci_repo(tmp_path)
        registered_baseline(tmp_path, repo, env)
        path = Path(env["INSIGHTWEAVE_PROD_CONFIG_ROOT"]) / "frontend.env"
        path.write_text(
            'VITE_API_BASE_URL="http://127.0.0.1:18081"\nVITE_NL2SQL_API_BASE_URL=http://127.0.0.1:18083\n',
            encoding="utf-8",
        )
        calls.unlink()
        manifest = tmp_path / "candidate.json"
        result = run_ci_script(
            repo / "deploy/scripts/ci.sh", {**env, "CI_BUILD_EXIT": "0", "MANIFEST_OUT": str(manifest)},
            "next-rid", "--base-release", "base-rid",
        )
        assert result.returncode == 0, result.stderr
        log = calls.read_text()
        assert build_images(log) == ["insightweave/frontend:next-rid"]
        assert "--build-arg VITE_NL2SQL_API_BASE_URL=http://127.0.0.1:18083" in build_calls(log)[0]
        # 源码没有变化：APP_GIT_SHA 仍是这次检出的提交，后端不因此重新构建
        assert f"--build-arg APP_GIT_SHA={git(repo, 'rev-parse', 'HEAD')}" in build_calls(log)[0]

    def test_changes_missed_by_a_failed_release_are_included_in_the_next_plan(self, tmp_path):
        """上一次发布失败、没有登记：下一次以现有部署的摘要为准，把此前未发布的改动一并带入，
        不依赖上一笔 Git 提交是否发布过。"""
        repo, calls, env = make_ci_repo(tmp_path)
        registered_baseline(tmp_path, repo, env)
        (repo / "nl2sql/src/configs").mkdir(parents=True, exist_ok=True)
        (repo / "nl2sql/src/configs/model.yaml").write_text(
            "model: missed by a failed release\n", encoding="utf-8"
        )
        commit(repo, "nl2sql change whose release failed")
        (repo / "frontend/src/App.vue").write_text("<template>x</template>\n", encoding="utf-8")
        commit(repo, "later frontend change")
        calls.unlink()
        result = run_ci_script(
            repo / "deploy/scripts/ci.sh",
            {**env, "CI_BUILD_EXIT": "0", "MANIFEST_OUT": str(tmp_path / "candidate.json")},
            "next-rid", "--base-release", "base-rid",
        )
        assert result.returncode == 0, result.stderr
        assert build_images(calls.read_text()) == [
            "insightweave/nl2sql:next-rid", "insightweave/frontend:next-rid",
        ]
        data = json.loads((tmp_path / "candidate.json").read_text())
        assert data["applications"]["metaweave"]["image"] == "insightweave/metaweave:base-rid"

    def test_unchanged_inputs_build_nothing_and_the_plan_is_visible_in_the_log(self, tmp_path):
        repo, calls, env = make_ci_repo(tmp_path)
        registered_baseline(tmp_path, repo, env)
        calls.unlink()
        result = run_ci_script(
            repo / "deploy/scripts/ci.sh", {**env, "CI_BUILD_EXIT": "0", "MANIFEST_OUT": str(tmp_path / "candidate.json")},
            "next-rid", "--base-release", "base-rid",
        )
        assert result.returncode == 0, result.stderr
        assert build_calls(calls.read_text()) == []
        for line in (
            "计划 metaweave：reuse insightweave/metaweave:base-rid",
            "计划 nl2sql：reuse insightweave/nl2sql:base-rid",
            "计划 frontend：reuse insightweave/frontend:base-rid",
            "本次不构建镜像",
        ):
            assert line in result.stdout, result.stdout

    @pytest.mark.parametrize(
        "fault", ["missing_deploy_root", "missing_env_file", "unreadable", "not_ready", "empty_current",
                  "other_current", "maintenance", "pending", "bad_base_id", "snapshot", "image", "upstream"]
    )
    def test_base_release_checks_stop_before_tests_and_builds(self, tmp_path, fault):
        """手动与自动发布共用：基线不符、有维护标记或待恢复配置、快照无效或本地镜像不符，都在测试和构建前停止。"""
        repo, calls, env = make_ci_repo(tmp_path)
        deploy_root = registered_baseline(tmp_path, repo, env)
        state = deploy_root / "state/deployment.json"
        data = json.loads(state.read_text())
        expected, base = "基线", "base-rid"
        if fault == "missing_deploy_root":
            env.pop("DEPLOY_ROOT"); expected = "DEPLOY_ROOT"
        elif fault == "missing_env_file":
            env.pop("ENV_FILE"); expected = "ENV_FILE"
        elif fault == "unreadable":
            state.write_text("not json", encoding="utf-8")
        elif fault == "not_ready":
            data["phase"] = "recovery_required"; expected = "ready"
        elif fault == "empty_current":
            data["current"] = None; expected = "current"
        elif fault == "other_current":
            data["current"] = "other-rid"; expected = "基线不符"
        elif fault == "maintenance":
            (deploy_root / "control").mkdir(); (deploy_root / "control/maintenance").touch(); expected = "维护标记"
        elif fault == "pending":
            data["pending_config_release_id"] = "x"; expected = "待恢复"
        elif fault == "bad_base_id":
            base, expected = "../escape", "无效的基线"
        elif fault == "snapshot":
            (deploy_root / "releases/base-rid/manifest.json").unlink()
        elif fault == "image":
            path = deploy_root / "releases/base-rid/manifest.json"
            manifest = json.loads(path.read_text())
            manifest["applications"]["nl2sql"]["image_id"] = "sha256:" + "9" * 64
            path.write_text(json.dumps(manifest))
        else:
            (deploy_root / "deploy.env").write_text(
                "POSTGRES_IMAGE=p@1\nNEO4J_IMAGE=n@1\nMILVUS_IMAGE=m@1\nATTU_IMAGE=a@2\n", encoding="utf-8"
            )
        if fault in ("not_ready", "empty_current", "other_current", "pending"):
            state.write_text(json.dumps(data), encoding="utf-8")
        calls.unlink()
        result = run_ci_script(
            repo / "deploy/scripts/ci.sh", {**env, "CI_BUILD_EXIT": "0", "MANIFEST_OUT": str(tmp_path / "candidate.json")},
            "next-rid", "--base-release", base,
        )
        assert result.returncode != 0
        assert expected in result.stderr, result.stderr
        # 没有运行任何测试、依赖安装或构建；调用日志里只可能有基线核对自己的那一次解释器调用
        log = calls.read_text() if calls.exists() else ""
        assert not [line for line in log.splitlines() if any(token in line for token in (" -m pytest ", "uv sync", "buildx build", "npm ci"))]
        assert not (tmp_path / "candidate.json").exists()
        assert list(Path(env["TMPDIR"]).iterdir()) == []

    def test_baseline_without_digests_builds_all_three_apps(self, tmp_path):
        """按 doc 16 登记的快照可以直接作为首次启用的基线：没有摘要的应用首轮构建一次。"""
        repo, calls, env = make_ci_repo(tmp_path)
        deploy_root = registered_baseline(tmp_path, repo, env)
        path = deploy_root / "releases/base-rid/manifest.json"
        manifest = json.loads(path.read_text())
        for entry in manifest["applications"].values():
            entry.pop("build_input_sha256")
        path.write_text(json.dumps(manifest))
        calls.unlink()
        result = run_ci_script(
            repo / "deploy/scripts/ci.sh", {**env, "CI_BUILD_EXIT": "0", "MANIFEST_OUT": str(tmp_path / "candidate.json")},
            "next-rid", "--base-release", "base-rid",
        )
        assert result.returncode == 0, result.stderr
        assert len(build_images(calls.read_text())) == 3
        assert "基线没有该应用的构建输入摘要" in result.stdout

    @pytest.mark.parametrize("path", ["nl2sql/README.md", "frontend/public", ".dockerignore"])
    def test_missing_required_build_input_stops_before_docker(self, tmp_path, path):
        """git ls-tree 对不存在的路径会略过并成功退出：按返回的路径集合确认必需输入，缺失即在构建前报错。"""
        repo, calls, env = make_ci_repo(tmp_path)
        target = repo / path
        shutil.rmtree(target) if target.is_dir() else target.unlink()
        commit(repo, "missing input")
        calls.unlink(missing_ok=True)
        result = run_ci_script(repo / "deploy/scripts/ci.sh", env, "probe-rid", "--bootstrap")
        assert result.returncode != 0
        assert path in result.stderr
        assert build_calls(calls.read_text() if calls.exists() else "") == []

    def test_failed_candidate_precheck_leaves_no_manifest(self, tmp_path):
        repo, calls, env = make_ci_repo(tmp_path)
        env["CI_BUILD_EXIT"] = "0"
        env["CI_PRECHECK_FAIL"] = "1"
        result = run_ci_script(repo / "deploy/scripts/ci.sh", env, "probe-rid", "--bootstrap")
        assert result.returncode != 0 and "候选预检失败" in result.stderr
        assert not (repo / "deploy/candidate-probe-rid.json").exists()
        assert "rm -f ci-probe-metaweave-probe-rid" in calls.read_text()  # 探测容器已清理


class TestCheckSh:
    """check.sh 套件入口（doc 15 §7.1）：真实脚本 + 命令替身，按调用记录断言行为。"""

    def test_default_selector_runs_exactly_what_all_runs(self, tmp_path):
        repo, calls, env = make_ci_repo(tmp_path, scripts=("check.sh",))
        script = repo / "deploy/scripts/check.sh"
        assert run_ci_script(script, env).returncode == 0
        default = calls.read_text().splitlines()
        calls.unlink()
        assert run_ci_script(script, env, "all").returncode == 0
        via_all = calls.read_text().splitlines()
        assert via_all and via_all == default

    @pytest.mark.parametrize("selector", SUITES)
    def test_selector_runs_only_its_suite(self, tmp_path, selector):
        repo, calls, env = make_ci_repo(tmp_path, scripts=("check.sh",))
        result = run_ci_script(repo / "deploy/scripts/check.sh", env, selector)
        assert result.returncode == 0, result.stderr
        assert suites_run(repo, calls.read_text().splitlines()) == [selector]

    def test_metaweave_suite_injects_its_own_platform_db_shape(self, tmp_path):
        """云端 metaweave job 不经过其他套件：create_app 在导入时就要求平台库配置
        形状完整（不连库），这份哑配置必须由该套件自己初始化。"""
        repo, calls, env = make_ci_repo(tmp_path, scripts=("check.sh",))
        result = run_ci_script(repo / "deploy/scripts/check.sh", env, "metaweave")
        assert result.returncode == 0, result.stderr
        shapes = [
            line
            for line in calls.read_text().splitlines()
            if "|env-for-pytest " in line
        ]
        assert shapes == [
            f"{repo}/metaweave|env-for-pytest PLATFORM_DB_HOST=127.0.0.1 "
            "PLATFORM_DB_USER=postgres PLATFORM_DB_PASSWORD=set"
        ]

    def test_all_reuses_the_suite_commands_in_fixed_order(self, tmp_path):
        repo, calls, env = make_ci_repo(tmp_path, scripts=("check.sh",))
        script = repo / "deploy/scripts/check.sh"
        result = run_ci_script(script, env, "all")
        assert result.returncode == 0, result.stderr
        everything = calls.read_text().splitlines()
        assert suites_run(repo, everything) == list(SUITES)
        expected = []
        for selector in SUITES:
            solo = tmp_path / f"{selector}.log"
            env["CI_PROBE_CALLS"] = str(solo)
            result = run_ci_script(script, env, selector)
            assert result.returncode == 0, result.stderr
            expected += solo.read_text().splitlines()
        # all 不增不减：与逐个执行是同一套命令、同一顺序
        assert everything == expected

    @pytest.mark.parametrize("args", [["bogus"], ["ALL"], ["all", "frontend"], [""]])
    def test_unknown_selector_is_rejected_before_any_tool_runs(self, tmp_path, args):
        repo, calls, env = make_ci_repo(tmp_path, scripts=("check.sh",))
        result = run_ci_script(repo / "deploy/scripts/check.sh", env, *args)
        assert result.returncode != 0
        assert "未知 selector" in result.stderr
        assert not calls.exists() or calls.read_text() == ""

    def test_dirty_tree_refused(self, tmp_path):
        repo, calls, env = make_ci_repo(tmp_path, scripts=("check.sh",))
        (repo / "untracked.txt").write_text("x", encoding="utf-8")
        result = run_ci_script(repo / "deploy/scripts/check.sh", env, "all")
        assert result.returncode != 0
        assert "不干净" in result.stderr
        assert not calls.exists()

    def test_frontend_does_not_prepare_backend_dependencies(self, tmp_path):
        repo, calls, env = make_ci_repo(tmp_path, scripts=("check.sh",))
        env.pop("INSIGHTWEAVE_CI_PYTHON")  # 纯前端 job 不被后端 Python 配置阻塞
        result = run_ci_script(repo / "deploy/scripts/check.sh", env, "frontend")
        assert result.returncode == 0, result.stderr
        commands = calls.read_text().splitlines()
        assert suites_run(repo, commands) == ["frontend"]
        assert not [
            line for line in commands if re.search(r"\|(uv|python|ci-python) ", line)
        ]

    @pytest.mark.parametrize(
        "selector", ["all", "nl2sql", "agent_core", "deploy_tests", "metaweave"]
    )
    def test_python_suites_refuse_missing_ci_python(self, tmp_path, selector):
        repo, calls, env = make_ci_repo(tmp_path, scripts=("check.sh",))
        env.pop("INSIGHTWEAVE_CI_PYTHON")
        result = run_ci_script(repo / "deploy/scripts/check.sh", env, selector)
        assert result.returncode != 0
        assert "INSIGHTWEAVE_CI_PYTHON" in result.stderr
        assert not calls.exists()

    def test_inherited_python_bin_does_not_override_the_ci_interpreter(self, tmp_path):
        """环境里残留的 PYTHON_BIN（其他运维脚本的注入入口）顶替不了 CI 解释器：
        版本探测与 uv sync 必须针对同一个 INSIGHTWEAVE_CI_PYTHON。"""
        repo, calls, env = make_ci_repo(tmp_path, scripts=("check.sh",))
        other = tmp_path / "bin" / "other-python"  # 任何探测都失败的另一个解释器
        other.write_text(
            '#!/bin/bash\necho "$PWD|$(basename "$0") $*" >> "$CI_PROBE_CALLS"\nexit 1\n',
            encoding="utf-8",
        )
        other.chmod(0o755)
        env["PYTHON_BIN"] = str(other)
        result = run_ci_script(repo / "deploy/scripts/check.sh", env, "nl2sql")
        assert result.returncode == 0, result.stderr
        commands = calls.read_text().splitlines()
        assert suites_run(repo, commands) == ["nl2sql"]
        assert not [line for line in commands if "|other-python " in line]

    def test_python_bin_alone_does_not_satisfy_the_ci_python_requirement(self, tmp_path):
        repo, calls, env = make_ci_repo(tmp_path, scripts=("check.sh",))
        env["PYTHON_BIN"] = env.pop("INSIGHTWEAVE_CI_PYTHON")  # 只给 PYTHON_BIN
        result = run_ci_script(repo / "deploy/scripts/check.sh", env, "nl2sql")
        assert result.returncode != 0
        assert "INSIGHTWEAVE_CI_PYTHON" in result.stderr
        assert not calls.exists()  # 缺必填变量时在安装依赖前拒绝

    def test_wrong_python_version_stops_python_suites_but_not_frontend(self, tmp_path):
        repo, calls, env = make_ci_repo(tmp_path, scripts=("check.sh",))
        script = repo / "deploy/scripts/check.sh"
        env["CI_PY_EXIT"] = "1"
        result = run_ci_script(script, env, "nl2sql")
        assert result.returncode != 0 and "Python 3.12" in result.stderr
        assert not real_work(calls.read_text())  # 版本不符时不准备依赖、不跑测试
        calls.unlink()
        result = run_ci_script(script, env, "frontend")
        assert result.returncode == 0, result.stderr
        assert suites_run(repo, calls.read_text().splitlines()) == ["frontend"]

    def test_wrong_node_version_stops_frontend_before_install(self, tmp_path):
        repo, calls, env = make_ci_repo(tmp_path, scripts=("check.sh",))
        env["CI_NODE_VERSION"] = "v20.19.0"
        result = run_ci_script(repo / "deploy/scripts/check.sh", env, "frontend")
        assert result.returncode != 0 and "Node 22" in result.stderr
        assert not real_work(calls.read_text())  # 只做了版本探测，没有安装依赖

    def test_force_added_env_or_extra_production_files_fail_in_check_sh(self, tmp_path):
        """忽略规则挡不住 git add -f：check.sh 必须在跑任何套件之前拒绝已跟踪实值（doc 18 §4）。"""
        for index, bad_rel in enumerate(
            [
                "deploy/env/production/frontend.env",
                "deploy/env/production/metaweave.env",
                "deploy/env/production/nl2sql.env",
                "deploy/env/production/overrides/metaweave.env",
                "deploy/env/production/overrides/nl2sql.env",
                "deploy/env/production/other.env.example",
                "deploy/env/production/notes.txt",
                "metaweave/.env",
                "nl2sql/.env.local",
                "config/custom.env",
            ]
        ):
            case_dir = tmp_path / f"case-{index}"
            case_dir.mkdir()
            repo, calls, case_env = make_ci_repo(case_dir)
            (repo / ".gitignore").write_text("*.env\n", encoding="utf-8")
            git(repo, "add", ".gitignore")
            git(repo, "commit", "-qm", "ignore env")
            target = repo / bad_rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("DUMMY=s3cret-must-not-leak\n", encoding="utf-8")
            git(repo, "add", "-f", bad_rel)
            git(repo, "commit", "-qm", "force add env")
            result = run_ci_script(
                repo / "deploy/scripts/check.sh", case_env, "nl2sql"
            )
            assert result.returncode != 0
            assert bad_rel in result.stderr, result.stderr
            assert "s3cret-must-not-leak" not in result.stdout + result.stderr
            assert not calls.exists()  # 未进入任何套件或外部工具调用

    @pytest.mark.parametrize(
        "bad_rel",
        [
            "deploy/env/production/测试.env",
            "部署/服务.env",
            "deploy/env/production/说明.txt",
            'deploy/env/production/双"引号.env',
            "deploy/env/production/反\\斜杠.env",
            "deploy/env/production/带 空格/值.env",
            "deploy/env/production/换\n行.env",
        ],
    )
    def test_non_ascii_and_special_tracked_paths_cannot_bypass_gate(self, tmp_path, bad_rel):
        """git ls-files 默认对非 ASCII、双引号等路径加引号转义；必须按 -z 原始路径逐条检查。"""
        repo, calls, case_env = make_ci_repo(tmp_path)
        (repo / ".gitignore").write_text("*.env\n", encoding="utf-8")
        git(repo, "add", ".gitignore")
        git(repo, "commit", "-qm", "ignore env")
        target = repo / bad_rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("DUMMY=s3cret-special-value\n", encoding="utf-8")
        git(repo, "add", "-f", bad_rel)
        git(repo, "commit", "-qm", "force add special env path")
        result = run_ci_script(repo / "deploy/scripts/check.sh", case_env, "nl2sql")
        assert result.returncode != 0, f"应拒绝已跟踪路径：{bad_rel!r}"
        assert bad_rel in result.stderr
        assert "s3cret-special-value" not in result.stdout + result.stderr
        assert not calls.exists()
        assert list(Path(case_env["TMPDIR"]).iterdir()) == []  # 失败退出后临时列表已清理

    def test_git_ls_files_failure_blocks_before_suites_and_cleans_temp(self, tmp_path):
        repo, calls, env = make_ci_repo(tmp_path, scripts=("check.sh",))
        fake_bin = tmp_path / "fake-git-bin"
        fake_bin.mkdir()
        real_git = shutil.which("git")
        wrapper = fake_bin / "git"
        wrapper.write_text(
            '#!/usr/bin/env bash\n'
            'if [ "${1:-}" = "ls-files" ]; then\n'
            '  echo "simulated ls-files failure" >&2\n'
            "  exit 128\n"
            "fi\n"
            f'exec "{real_git}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        env["PATH"] = f"{fake_bin}:{env['PATH']}"
        result = run_ci_script(repo / "deploy/scripts/check.sh", env, "nl2sql")
        assert result.returncode != 0
        assert "无法读取 Git 已跟踪文件列表" in result.stderr
        assert "simulated ls-files failure" in result.stderr
        assert not calls.exists()
        assert list(Path(env["TMPDIR"]).iterdir()) == []

    def test_allowed_templates_pass_check_sh_tracked_file_gate(self, tmp_path):
        repo, calls, env = make_ci_repo(tmp_path, scripts=("check.sh",))
        for rel in (
            "deploy/env/production/frontend.env.example",
            "deploy/env/production/metaweave.env.example",
            "deploy/env/production/nl2sql.env.example",
            "deploy/env/production/overrides/metaweave.env.example",
            "deploy/env/production/overrides/nl2sql.env.example",
            "frontend/.env.example",
            "metaweave/.env.template",
            "部署目录/普通配置.txt",
        ):
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("# placeholder\n", encoding="utf-8")
        commit(repo, "add allowed templates")
        result = run_ci_script(repo / "deploy/scripts/check.sh", env, "nl2sql")
        assert result.returncode == 0, result.stderr
        assert suites_run(repo, calls.read_text().splitlines()) == ["nl2sql"]


# ---------------------------------------------------------------- 任务 2B


def _compose() -> dict:
    return yaml.safe_load(
        (REPO_ROOT / "deploy" / "compose.yaml").read_text(encoding="utf-8")
    )


class TestComposeSevenServices:
    def test_exactly_seven_services(self):
        services = _compose()["services"]
        assert set(services) == {
            "frontend",
            "metaweave",
            "nl2sql",
            "postgres",
            "neo4j",
            "milvus",
            "attu",
        }

    def test_upstream_images_pinned_by_digest(self):
        services = _compose()["services"]
        # compose 引用 deploy.env 变量；digest pin 由 TestEnvTemplates 钉死
        for name, var in (
            ("postgres", "${POSTGRES_IMAGE}"),
            ("neo4j", "${NEO4J_IMAGE}"),
            ("milvus", "${MILVUS_IMAGE}"),
            ("attu", "${ATTU_IMAGE}"),
        ):
            assert services[name]["image"] == var, name
            assert services[name].get("platform") == "linux/amd64", name

    def test_apps_use_local_images_never_pull(self):
        services = _compose()["services"]
        for name in ("metaweave", "nl2sql", "frontend"):
            assert services[name].get("pull_policy") == "never", name
            assert "${" in services[name]["image"], f"{name} 镜像须经 deploy.env 插值"

    def test_backend_env_files_are_read_in_raw_format(self):
        """doc 16 §4：两个后端的 env 文件由发布程序生成，Compose 必须按 raw 读取，
        否则值里的 $ 会被 Compose 插值、引号会被当成语法而不是字面值。"""
        services = _compose()["services"]
        for name, var in (
            ("metaweave", "METAWEAVE_ENV_FILE"),
            ("nl2sql", "NL2SQL_ENV_FILE"),
        ):
            assert services[name]["env_file"] == [
                {"path": f"${{{var}:?deploy.env 需提供 {var}}}", "format": "raw"}
            ], name

    def test_exactly_five_loopback_port_mappings(self):
        expected = {
            "frontend": {"127.0.0.1:18080:80"},
            "attu": {"127.0.0.1:3000:3000"},
            "neo4j": {"127.0.0.1:7474:7474", "127.0.0.1:7687:7687"},
            "postgres": {"127.0.0.1:6432:5432"},
        }
        for name, svc in _compose()["services"].items():
            ports = {str(p) for p in svc.get("ports", [])}
            assert ports == expected.get(name, set()), f"{name}: {ports}"
        from deploy.scripts.release_manifest import HOST_PORTS

        precheck = {}
        for service, host, internal in HOST_PORTS:
            precheck.setdefault(service, set()).add(
                f"127.0.0.1:{host}:{internal.removesuffix('/tcp')}"
            )
        assert precheck == expected, "端口预检表必须与 Compose 的五项映射一致"

    def test_all_services_clear_proxy_env(self):
        cleared = {
            "HTTP_PROXY": "",
            "HTTPS_PROXY": "",
            "ALL_PROXY": "",
            "http_proxy": "",
            "https_proxy": "",
            "all_proxy": "",
        }
        for name, svc in _compose()["services"].items():
            env = svc.get("environment") or {}
            assert isinstance(env, dict), f"{name} environment 应为映射"
            for key in cleared:
                assert env.get(key) == "", f"{name} 未清空 {key}"

    def test_milvus_embedded_config(self):
        svc = _compose()["services"]["milvus"]
        assert "seccomp:unconfined" in svc.get("security_opt", [])
        env = svc["environment"]
        assert env.get("ETCD_USE_EMBED") == "true"
        assert env.get("COMMON_STORAGETYPE") == "local"
        assert svc["command"] == ["milvus", "run", "standalone"]
        volumes = [str(v) for v in svc.get("volumes", [])]
        assert any(
            v.endswith("embedEtcd.yaml:/milvus/configs/embedEtcd.yaml:ro")
            for v in volumes
        )
        assert any(
            v.endswith("user.yaml:/milvus/configs/user.yaml:ro") for v in volumes
        )
        assert any(v.endswith(":/var/lib/milvus") for v in volumes)

    def test_postgres_init_script_mounted_readonly(self):
        svc = _compose()["services"]["postgres"]
        volumes = [str(v) for v in svc.get("volumes", [])]
        assert any("01-create-databases.sh" in v and v.endswith(":ro") for v in volumes)
        assert any(v.endswith(":/var/lib/postgresql") for v in volumes)
        health = svc["healthcheck"]["test"]
        assert any("pg_isready" in part for part in health)

    @pytest.mark.parametrize(
        ("name", "minimum_seconds"),
        [("postgres", 60), ("neo4j", 60), ("milvus", 30)],
    )
    def test_database_stop_grace_period_covers_measured_shutdown(self, name, minimum_seconds):
        value = _compose()["services"][name].get("stop_grace_period")
        assert isinstance(value, str) and value.endswith("s"), f"{name} 缺少停止宽限期"
        assert int(value[:-1]) >= minimum_seconds, (
            f"{name} 停止宽限期 {value} 低于实测下限 {minimum_seconds}s"
        )

    def test_backends_graceful_shutdown_and_gate_mount(self):
        services = _compose()["services"]
        for name, health_url in (
            ("metaweave", "http://127.0.0.1:8001/openapi.json"),
            ("nl2sql", "http://127.0.0.1:8008/api/v2/health"),
        ):
            svc = services[name]
            assert svc.get("stop_grace_period") == "150s", name
            cmd = (
                " ".join(svc["command"])
                if isinstance(svc["command"], list)
                else svc["command"]
            )
            assert "timeout-graceful-shutdown" in cmd and "120" in cmd, name
            assert any("1200" not in cmd for _ in [0])
            health = " ".join(svc["healthcheck"]["test"])
            assert health_url in health, f"{name} healthcheck 应探 {health_url}"
            volumes = [str(v) for v in svc.get("volumes", [])]
            assert any(
                v.endswith(":/run/insightweave-deploy:ro") for v in volumes
            ), name
            assert (
                svc.get("depends_on", {}).get("postgres", {}).get("condition")
                == "service_healthy"
            )

    def test_restart_and_log_rotation_everywhere(self):
        for name, svc in _compose()["services"].items():
            assert svc.get("restart") == "unless-stopped", name
            logging = svc.get("logging", {})
            assert logging.get("driver") == "json-file", name
            assert logging.get("options", {}).get("max-size") == "10m"
            assert logging.get("options", {}).get("max-file") == "3"

    def test_stable_named_volumes(self):
        volumes = _compose().get("volumes", {})
        compose_managed = {
            "pg-data",
            "neo4j-data",
            "neo4j-logs",
            "milvus-data",
            "metaweave-output",
            "metaweave-logs",
            "nl2sql-workspace",
            "nl2sql-logs",
        }
        assert compose_managed <= set(volumes), sorted(compose_managed - set(volumes))
        assert volumes.get("neo4j-plugins", {}).get("external") is True
        assert volumes["neo4j-plugins"]["name"] == "insightweave-local_neo4j-plugins"


class TestNginxConf:
    def test_routes_and_guards(self):
        conf = (REPO_ROOT / "deploy" / "nginx" / "default.conf").read_text(
            encoding="utf-8"
        )
        assert "proxy_pass http://nl2sql:8008" in conf
        assert "proxy_pass http://metaweave:8001" in conf
        # /api/v2/_deploy/ 与 /api/_deploy/ 先于通用代理被拒绝
        assert re.search(r"location\s+/api/v2/_deploy/", conf)
        assert re.search(r"location\s+/api/_deploy/", conf)
        assert "403" in conf
        assert "proxy_read_timeout 600s" in conf
        assert "proxy_set_header Host $http_host" in conf
        assert "try_files $uri $uri/ /index.html" in conf


class TestDockerfiles:
    BACKEND_DIGEST = "docker.io/library/python:3.12.16-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df"
    NODE_DIGEST = "docker.io/library/node:22-bookworm-slim@sha256:e9f565d32859f0cbfb52125eafe8be39390f24dac302dc3cdf566e8ba3ab21ee"
    NGINX_DIGEST = "docker.io/library/nginx:1.30.6-trixie@sha256:42c68eab6f7e22611786a9fe1d1c019e275c50185bd54b8f75dc2b9184322703"

    def test_backend_dockerfiles(self):
        for name in ("metaweave", "nl2sql"):
            text = (REPO_ROOT / name / "Dockerfile").read_text(encoding="utf-8")
            assert f"FROM {self.BACKEND_DIGEST}" in text, name
            for pkg in ("ca-certificates", "curl", "tzdata", "libstdc++6", "libgcc-s1"):
                assert pkg in text, f"{name} 缺系统包 {pkg}"
            assert "uv==0.11.2" in text, name
            for rel in (
                "deploy/runtime/",
                "deploy/contract.json",
                "deploy/scripts/init_platform.py",
                "deploy/scripts/smoke.py",
            ):
                assert f"COPY {rel}" in text or re.search(
                    rf"COPY.*{re.escape(rel)}", text
                ), f"{name} 未复制 {rel}"
            assert "uv sync --frozen --no-dev" in text, name
            assert "PYTHONPATH" in text and "/app" in text, name
            assert '"--timeout-graceful-shutdown"' in text and '"120"' in text, name
            # 不烘焙代理
            assert "http_proxy" not in text.lower()

    def test_metaweave_platform_extra(self):
        text = (REPO_ROOT / "metaweave" / "Dockerfile").read_text(encoding="utf-8")
        assert "--extra platform" in text

    def test_frontend_dockerfile(self):
        text = (REPO_ROOT / "frontend" / "Dockerfile").read_text(encoding="utf-8")
        assert f"FROM {self.NODE_DIGEST}" in text
        assert f"FROM {self.NGINX_DIGEST}" in text
        assert "npm ci --include=dev" in text
        for key in ("VITE_API_BASE_URL", "VITE_NL2SQL_API_BASE_URL"):
            assert re.findall(rf"(?m)^ARG {key}(.*)$", text) == [""]
        assert "deploy/nginx/default.conf" in text
        assert "--from=build" in text

    def test_dependencies_are_installed_before_readme_and_source(self):
        """doc 17 §2.1、§2.2：依赖层只复制依赖声明，README 与源码在其后复制，改动时复用依赖层。"""
        from deploy.scripts import release_inputs

        sources = {
            "nl2sql": ("README.md", "src"),
            "metaweave": ("README.md", "metaweave", "backend", "services", "configs", "db", "scripts"),
        }
        for name, copied in sources.items():
            instructions = release_inputs.dockerfile_instructions(
                (REPO_ROOT / name / "Dockerfile").read_text(encoding="utf-8")
            )
            copies = [i for i, line in enumerate(instructions) if line.startswith("COPY")]
            syncs = [i for i, line in enumerate(instructions) if "uv sync" in line]
            # 第一条 COPY 只有依赖声明；README 与原有源码目录都在依赖安装之后
            assert instructions[copies[0]] == f"COPY {name}/pyproject.toml {name}/uv.lock ./"
            later = copies[1:1 + len(copied)]
            assert all(
                any(token in instructions[i] for token in (f"{name}/{path} ", f"{name}/{path}\n", f" {path}"))
                for i, path in zip(later, copied)
            ), instructions
            if name == "metaweave":  # 根包在第二步才安装，全部源码都在它之前复制
                assert syncs[0] < later[0] and later[-1] < syncs[1]
            else:  # NL2SQL 是 virtual 项目，依赖装完再复制 README 和源码即可
                assert len(syncs) == 1 and syncs[0] < later[0]
            # 包缓存挂载只用于依赖安装；UV_LINK_MODE 只在那一条 RUN 内生效，不写进镜像环境
            layer = instructions[syncs[0]]
            assert "--mount=type=cache,target=/root/.cache/uv" in layer and "UV_LINK_MODE=copy" in layer
            assert sum("--mount=type=cache" in line for line in instructions) == 1
            assert "UV_LINK_MODE" not in "\n".join(line for line in instructions if line != layer)
        nl2sql = release_inputs.dockerfile_instructions((REPO_ROOT / "nl2sql/Dockerfile").read_text(encoding="utf-8"))
        assert sum("uv sync" in line for line in nl2sql) == 1

    def test_metaweave_installs_the_root_package_with_the_dependency_layer_setuptools(self):
        """doc 17 §2.2：第一步 --no-install-project；第二步断网、关闭根包的构建隔离、不读写包缓存。"""
        from deploy.scripts import release_inputs

        instructions = release_inputs.dockerfile_instructions(
            (REPO_ROOT / "metaweave" / "Dockerfile").read_text(encoding="utf-8")
        )
        first, second = [line for line in instructions if "uv sync" in line]
        assert "--extra platform" in first and "--no-install-project" in first
        assert "--no-build-isolation-package" not in first and "--no-cache" not in first
        assert second.startswith("RUN --network=none uv sync --frozen --no-dev --extra platform")
        for flag in ("--no-python-downloads", "--no-build-isolation-package metaweave", "--no-cache"):
            assert flag in second
        for unexpected in ("--mount", "--no-install-project", "UV_LINK_MODE"):
            assert unexpected not in second
        source_copies = [i for i, line in enumerate(instructions) if line.startswith("COPY") and "deploy/" not in line]
        runtime_copies = [i for i, line in enumerate(instructions) if line.startswith("COPY") and "deploy/" in line]
        assert max(source_copies) < instructions.index(second) < min(runtime_copies)
        assert '"metaweave"' not in second.split("uv sync", 1)[1].replace("--no-build-isolation-package metaweave", "")


class TestMetaweaveBuildBackend:
    """doc 17 §2.2 的契约检查：MetaWeave 的根包在第二步用第一步 .venv 里的 setuptools 构建，
    所以锁定的第一步依赖里，适用于构建目标的 setuptools 版本必须满足 [build-system].requires。
    依赖变化导致构建后端丢失时，这里先于镜像构建失败。"""

    @staticmethod
    def pinned_uv():
        dockerfiles = [
            re.search(r"uv==([0-9.]+)", (REPO_ROOT / name / "Dockerfile").read_text(encoding="utf-8"))
            for name in ("metaweave", "nl2sql")
        ]
        workflow = yaml.safe_load(
            (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        )
        ci_versions = {
            step["with"]["version"]
            for job in workflow["jobs"].values()
            for step in job.get("steps", [])
            if str(step.get("uses", "")).startswith("astral-sh/setup-uv@")
            and step.get("with", {}).get("version")
        }
        assert all(dockerfiles), "后端 Dockerfile 须固定 uv 版本"
        assert ci_versions, "ci.yml 须为 uv 固定版本"
        return {match.group(1) for match in dockerfiles} | set(ci_versions)

    def test_images_and_ci_pin_the_same_uv(self):
        """导出结果来自 uv 的锁定文件解析，镜像和 CI 必须用同一个版本。"""
        assert len(self.pinned_uv()) == 1

    def test_locked_dependencies_satisfy_the_build_backend(self):
        import tomllib

        from packaging.requirements import Requirement

        pinned = next(iter(self.pinned_uv()))
        running = subprocess.run(["uv", "--version"], capture_output=True, text=True, check=False)
        if not running.stdout.startswith(f"uv {pinned} "):
            pytest.skip(f"契约检查使用 CI 固定的 uv {pinned}，本机是：{running.stdout.strip() or running.stderr.strip()}")
        result = subprocess.run(
            ["uv", "export", "--offline", "--frozen", "--no-dev", "--extra", "platform",
             "--no-emit-project", "--no-hashes"],
            cwd=REPO_ROOT / "metaweave", capture_output=True, text=True, check=False, timeout=300,
        )
        assert result.returncode == 0, result.stderr
        project = tomllib.loads((REPO_ROOT / "metaweave/pyproject.toml").read_text(encoding="utf-8"))
        required = [Requirement(text) for text in project["build-system"]["requires"]]
        target = {"python_version": "3.12", "python_full_version": "3.12.16", "sys_platform": "linux"}
        locked = [
            Requirement(line) for line in result.stdout.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
            and line.split(";", 1)[0].split("==")[0].strip().split()[0] == "setuptools"
        ]
        applicable = [
            requirement for requirement in locked
            if requirement.marker is None or requirement.marker.evaluate(target)
        ]
        assert applicable, "导出的第一步依赖里没有适用于构建目标的 setuptools"
        versions = {spec.version for requirement in applicable for spec in requirement.specifier}
        for constraint in (requirement for requirement in required if requirement.name == "setuptools"):
            assert all(constraint.specifier.contains(version, prereleases=True) for version in versions), (
                versions, str(constraint.specifier)
            )


class TestDockerignore:
    def test_excludes_secrets_and_host_artifacts(self):
        text = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
        for pattern in (
            ".git",
            ".env",
            ".venv",
            "node_modules",
            "logs",
            "output",
            "dist",
        ):
            assert pattern in text, f"缺少排除 {pattern}"
        for needed in (
            "deploy",
            "deploy/scripts",
            "metaweave/db",
            "uv.lock",
            "package-lock.json",
            ".env.example",
        ):
            assert not re.search(
                rf"^{re.escape(needed)}/?$", text, re.MULTILINE
            ), f"误排除 {needed} 整目录"
        lines = text.splitlines()
        assert "**/*.env" in lines
        assert "deploy/env/production/" in lines


PRODUCTION_TEMPLATES = (
    "deploy/env/production/frontend.env.example",
    "deploy/env/production/metaweave.env.example",
    "deploy/env/production/nl2sql.env.example",
    "deploy/env/production/overrides/metaweave.env.example",
    "deploy/env/production/overrides/nl2sql.env.example",
)
PRODUCTION_REAL_FILES = tuple(p[: -len(".example")] for p in PRODUCTION_TEMPLATES)


class TestEnvTemplates:
    def test_deploy_env_declares_pins_and_paths(self):
        text = (REPO_ROOT / "deploy" / "env" / "deploy.env.example").read_text(
            encoding="utf-8"
        )
        for key in (
            "POSTGRES_IMAGE",
            "NEO4J_IMAGE",
            "MILVUS_IMAGE",
            "ATTU_IMAGE",
            "METAWEAVE_IMAGE",
            "NL2SQL_IMAGE",
            "FRONTEND_IMAGE",
            "METAWEAVE_ENV_FILE",
            "NL2SQL_ENV_FILE",
            "DEPLOY_CONTROL_DIR",
        ):
            assert key in text, key
        for digest in ("1090bc3a", "a7500373", "7208f04c", "709bb38b"):
            assert digest in text, digest
        # 代理与 CI 解释器只声明变量名，不写机器实值
        for key in (
            "INSIGHTWEAVE_WSL_PROXY_URL",
            "INSIGHTWEAVE_BUILD_PROXY_URL",
            "INSIGHTWEAVE_CI_PYTHON",
        ):
            assert key in text, key

    def _override_template(self, name):
        """用同步工具同一个解析器读取覆盖文件模板，返回变量字典。"""
        import io

        from dotenv.parser import parse_stream

        path = (
            REPO_ROOT
            / "deploy"
            / "env"
            / "production"
            / "overrides"
            / f"{name}.env.example"
        )
        bindings = parse_stream(io.StringIO(path.read_text(encoding="utf-8")))
        assert not any(binding.error for binding in bindings), name
        return {
            binding.key: binding.value
            for binding in parse_stream(io.StringIO(path.read_text(encoding="utf-8")))
            if binding.key is not None
        }

    def test_backend_env_templates_list_only_docker_specific_variables(self):
        """doc 16 §2、§4：两个模板是 Docker 覆盖文件的模板，只列 Docker 部署专用的变量；
        应用变量（LLM 密钥、业务库连接、日志级别）来自开发 .env，由发布程序合并生成。"""
        shared = {
            "PLATFORM_DB_HOST", "PLATFORM_DB_PORT", "PLATFORM_DB_NAME",
            "PLATFORM_DB_USER", "PLATFORM_DB_PASSWORD", "SOURCE_CREDENTIAL_KEY",
            "NEO4J_URI", "NEO4J_USER", "NEO4J_PASSWORD", "NEO4J_DATABASE",
            "MILVUS_HOST", "MILVUS_PORT", "MILVUS_DATABASE", "MILVUS_USER",
            "MILVUS_PASSWORD", "DEPLOY_CONTROL_ENABLED", "DEPLOY_CONTROL_TOKEN",
        }
        for name, extra in (
            ("metaweave", {"PLATFORM_CORS_ORIGINS"}),
            (
                "nl2sql",
                {
                    "LANGGRAPH_DB_HOST", "LANGGRAPH_DB_PORT", "LANGGRAPH_DB_NAME",
                    "LANGGRAPH_DB_USER", "LANGGRAPH_DB_PASSWORD",
                    "NL2SQL_CORS_ORIGINS", "NL2SQL_ALLOWED_HOSTS",
                },
            ),
        ):
            values = self._override_template(name)
            assert set(values) == shared | extra, name

    def test_backend_env_templates_pin_browser_and_control_settings(self):
        for name, cors_key in (
            ("metaweave", "PLATFORM_CORS_ORIGINS"),
            ("nl2sql", "NL2SQL_CORS_ORIGINS"),
        ):
            values = self._override_template(name)
            assert values[cors_key] == "http://localhost:18080,http://127.0.0.1:18080", name
            assert values["DEPLOY_CONTROL_ENABLED"] == "1", name
            # 不配置运行期代理
            assert not any(
                key.upper() in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"} and value
                for key, value in values.items()
            ), name
        assert self._override_template("nl2sql")["NL2SQL_ALLOWED_HOSTS"] == (
            "localhost,127.0.0.1"
        )

    def test_five_templates_exist_and_base_templates_are_valid_and_disjoint(self):
        from deploy.scripts.prepare_app_env import load_parser, read_env_file

        env_dir = REPO_ROOT / "deploy" / "env"
        assert sorted(p.name for p in env_dir.iterdir()) == ["deploy.env.example", "production"]
        for rel in PRODUCTION_TEMPLATES:
            assert (REPO_ROOT / rel).is_file(), rel
        parse_stream = load_parser()
        for service in ("metaweave", "nl2sql"):
            prod_dir = REPO_ROOT / "deploy" / "env" / "production"
            base = read_env_file(
                parse_stream,
                service,
                prod_dir / f"{service}.env.example",
                "生产基础模板",
            )
            assert base, service
            override = self._override_template(service)
            assert not (set(base) & set(override)), service
        frontend = read_env_file(
            parse_stream,
            "frontend",
            REPO_ROOT / "deploy" / "env" / "production" / "frontend.env.example",
            "前端生产模板",
        )
        assert set(frontend) == {"VITE_API_BASE_URL", "VITE_NL2SQL_API_BASE_URL"}
        assert all(v.startswith("http") for v in frontend.values())

    def test_gitignore_allows_only_five_production_templates(self, tmp_path):
        """只查 check-ignore 非零退出码（-q，不带 -v）：模板不被忽略，实值与其他文件都被忽略。"""
        repo = tmp_path / "ignore-check"
        repo.mkdir()
        (repo / ".gitignore").write_text(
            (REPO_ROOT / ".gitignore").read_text(encoding="utf-8"), encoding="utf-8"
        )
        git(repo, "init")
        other_untracked = (
            "deploy/env/production/other.env.example",
            "deploy/env/production/notes.txt",
            "deploy/env/production/overrides/other.txt",
            "frontend/.env",
            "metaweave/.env",
            "nested/deep/custom.env",
        )
        for rel in (*PRODUCTION_REAL_FILES, *PRODUCTION_TEMPLATES, *other_untracked):
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("PLACEHOLDER=1\n", encoding="utf-8")

        for rel in (*PRODUCTION_REAL_FILES, *other_untracked):
            ignored = subprocess.run(
                ["git", "-C", str(repo), "check-ignore", "-q", "--", rel],
                check=False,
            ).returncode
            assert ignored == 0, f"应被忽略：{rel}"
        for rel in (*PRODUCTION_TEMPLATES, ".gitignore"):
            ignored = subprocess.run(
                ["git", "-C", str(repo), "check-ignore", "-q", "--", rel],
                check=False,
            ).returncode
            assert ignored != 0, f"不应被忽略：{rel}"

        others = subprocess.run(
            ["git", "-C", str(repo), "ls-files", "--others", "--exclude-standard"],
            check=True, capture_output=True, text=True,
        ).stdout.splitlines()
        assert sorted(others) == sorted((*PRODUCTION_TEMPLATES, ".gitignore"))
        git(repo, "add", "-A")
        tracked = subprocess.run(
            ["git", "-C", str(repo), "ls-files"],
            check=True, capture_output=True, text=True,
        ).stdout.splitlines()
        assert sorted(tracked) == sorted((*PRODUCTION_TEMPLATES, ".gitignore"))
