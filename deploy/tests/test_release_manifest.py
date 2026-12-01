"""版本清单/快照：真实文件与 CLI，只有 Docker 边界使用受控替身。"""

import errno
import hashlib
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = Path(__file__).resolve().parents[1] / "scripts/release_manifest.py"
SHA = "a" * 40
IDS = {
    "metaweave": "sha256:" + "1" * 64,
    "nl2sql": "sha256:" + "2" * 64,
    "frontend": "sha256:" + "3" * 64,
}
FILES = (
    "compose.yaml",
    "contract.json",
    "postgres/01-create-databases.sh",
    "milvus/embedEtcd.yaml",
    "milvus/user.yaml",
)


@pytest.fixture
def release(tmp_path):
    source = tmp_path / "source"
    for name in FILES:
        p = source / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            '{"deployment_contract_version":1}'
            if name == "contract.json"
            else f"original {name}\n"
        )
    env_file = tmp_path / "deploy.env"
    env_file.write_text(
        "POSTGRES_IMAGE=p@1\nNEO4J_IMAGE=n@1\nMILVUS_IMAGE=m@1\nATTU_IMAGE=a@1\n"
        "METAWEAVE_IMAGE=insightweave/metaweave:OLD\nSECRET=must-not-copy\n"
    )
    state = tmp_path / "docker.json"
    state.write_text(
        json.dumps(
            {
                "images": {
                    **{f"insightweave/{app}:R1": value for app, value in IDS.items()},
                    **{
                        ref: "sha256:" + digit * 64
                        for ref, digit in (
                            ("p@1", "4"),
                            ("n@1", "5"),
                            ("m@1", "6"),
                            ("a@1", "7"),
                        )
                    },
                },
                "containers": {
                    **{f"cid-{app}": value for app, value in IDS.items()},
                    **{
                        f"cid-{app}": "sha256:" + digit * 64
                        for app, digit in (
                            ("postgres", "4"),
                            ("neo4j", "5"),
                            ("milvus", "6"),
                            ("attu", "7"),
                        )
                    },
                },
            }
        )
    )
    docker = tmp_path / "docker"
    docker.write_text(f"#!{sys.executable}\n" + """import json,os,sys,time
a=sys.argv[1:]; d=json.load(open(os.environ['DOCKER_STATE']))
with open(os.environ['DOCKER_CALLS'],'a') as f: f.write(json.dumps(a)+'\\n')
VARS=('METAWEAVE_IMAGE','NL2SQL_IMAGE','FRONTEND_IMAGE')
def interpolate():
 # 与真实 Compose 一致：config --no-interpolate 之外的子命令都先插值整份文件，三个应用镜像变量缺一不可。
 # REQUIRE_IMAGE_VARS=1 时照此拒绝；每次调用把三个变量在 Docker 进程里看到的值记到 DOCKER_ENV_LOG。
 if os.environ.get('REQUIRE_IMAGE_VARS')=='1' and not all(os.environ.get(k) for k in VARS):
  sys.stderr.write('required variable METAWEAVE_IMAGE is missing a value\\\\n'); sys.exit(15)
 if os.environ.get('DOCKER_ENV_LOG'):
  with open(os.environ['DOCKER_ENV_LOG'],'a') as f: f.write(json.dumps({k:os.environ.get(k) for k in VARS})+'\\n')
if a[:2]==['image','inspect']:
 print(d['images'][a[-1]])
elif a[0]=='inspect':
 if a[2]=='{{.State.Running}}': print('false' if a[-1] in d.get('stopped',[]) else 'true')
 else: print(d['containers'][a[-1]])
elif a[0]=='compose' and 'ps' in a:
 interpolate()
 # 与真实的 compose ps 一致：不带 --all 时只列出运行中的容器
 print('' if a[-1] in d.get('absent',[]) or ('cid-'+a[-1]) in d.get('stopped',[]) and '--all' not in a else 'cid-'+a[-1])
elif a[0]=='compose' and 'config' in a:
 # 规范化渲染的替身：按 Compose 文件所在目录的名字取测试预置的渲染结果，没有则失败
 print(json.dumps(d['compose_config'][os.path.basename(os.path.dirname(a[a.index('-f')+1]))]))
elif a[0]=='compose' and 'exec' in a:
 interpolate()
 app=a[a.index('exec')+2]
 if app in d.get('control_failure',[]): sys.exit(8)
 value=d.get('control',{}).get(app,{'deployment_contract_version':1,'maintaining':False,'active':3})
 print(value if isinstance(value,str) else json.dumps(value))
elif a[0]=='compose' and 'run' in a:
 interpolate()
 service=a[a.index('--entrypoint')+2]
 if '-c' in a:
  if service in d.get('config_failure',[]):
   print('private config details',file=sys.stderr); sys.exit(1)
  print('configuration parsed'); sys.exit(0)
 time.sleep(d.get('infra_sleep',0))
 if d.get('infra_failure'):
  print('postgres: do-not-leak-password',file=sys.stderr); sys.exit(1)
 print('infra passed')
elif a[0]=='rm': pass
else:
 sys.exit(9)
""")
    docker.chmod(0o755)
    env = {
        **os.environ,
        "DOCKER_BIN": str(docker),
        "DOCKER_STATE": str(state),
        "DOCKER_CALLS": str(tmp_path / "calls.jsonl"),
        "DOCKER_ENV_LOG": str(tmp_path / "env.jsonl"),
        "REQUIRE_IMAGE_VARS": "1",  # 替身像真实 Compose 一样要求三个应用镜像变量
    }
    # 不允许调用者已有的镜像变量覆盖受控 fixture（包括三个应用镜像变量）。
    for key in (
        "POSTGRES_IMAGE", "NEO4J_IMAGE", "MILVUS_IMAGE", "ATTU_IMAGE",
        "METAWEAVE_IMAGE", "NL2SQL_IMAGE", "FRONTEND_IMAGE",
    ):
        env.pop(key, None)
    candidate = tmp_path / "candidate.json"
    snapshots = tmp_path / "releases"

    def run(command, *args, overrides=None):
        return subprocess.run(
            [sys.executable, str(SCRIPT), command, *map(str, args)],
            env={**env, **(overrides or {})},
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

    def build():
        r = run(
            "candidate",
            "--release-id",
            "R1",
            "--source-sha",
            SHA,
            "--contract",
            source / "contract.json",
            "--output",
            candidate,
        )
        assert r.returncode == 0, r.stderr

    def snapshot():
        return run(
            "snapshot",
            "--release-id",
            "R1",
            "--source-sha",
            SHA,
            "--candidate",
            candidate,
            "--compose-file",
            source / "compose.yaml",
            "--env-file",
            env_file,
            "--releases-dir",
            snapshots,
        )

    return {
        "run": run,
        "build": build,
        "snapshot": snapshot,
        "source": source,
        "candidate": candidate,
        "target": snapshots / "R1",
        "state": state,
        "env_file": env_file,
        "tmp": tmp_path,
        "env": env,
    }


def test_candidate_records_actual_images_and_full_source(release):
    release["build"]()
    d = json.loads(release["candidate"].read_text())
    assert d["source_sha"] == SHA
    assert d["release_id"] == "R1"
    assert d["deployment_contract_version"] == 1
    assert d["applications"]["metaweave"] == {
        "image": "insightweave/metaweave:R1",
        "image_id": IDS["metaweave"],
    }


def test_snapshot_uses_candidate_not_stale_env_and_survives_source_removal(release):
    release["build"]()
    assert release["snapshot"]().returncode == 0
    d = json.loads((release["target"] / "manifest.json").read_text())
    assert d["applications"]["metaweave"]["image"] == "insightweave/metaweave:R1"
    assert d["upstream_images"]["ATTU_IMAGE"] == "a@1"
    assert set(d["config_hashes"]) == set(FILES)
    assert "must-not-copy" not in (release["target"] / "manifest.json").read_text()
    for name in FILES:
        (release["source"] / name).unlink()
    r = release["run"](
        "load", "--snapshot", release["target"], "--env-file", release["env_file"]
    )
    assert r.returncode == 0, r.stderr
    assert str(release["target"] / "compose.yaml") in r.stdout
    assert not (release["target"] / "deploy.env").exists()


@pytest.mark.parametrize(
    "mutation", ["missing", "source", "release", "id", "contract", "application"]
)
def test_bad_candidate_fails_before_snapshot_publication(release, mutation):
    release["build"]()
    d = json.loads(release["candidate"].read_text())
    if mutation == "missing":
        release["candidate"].unlink()
    else:
        if mutation == "source":
            d["source_sha"] = "b" * 40
        if mutation == "release":
            d["release_id"] = "OTHER"
        if mutation == "id":
            d["applications"]["nl2sql"]["image_id"] = "sha256:" + "9" * 64
        if mutation == "contract":
            d["deployment_contract_version"] = 99
        if mutation == "application":
            del d["applications"]["frontend"]
        release["candidate"].write_text(json.dumps(d))
    r = release["snapshot"]()
    assert r.returncode != 0
    assert not release["target"].exists()


@pytest.mark.parametrize("mutation", ["config", "image", "upstream"])
def test_load_rejects_modified_snapshot_or_retagged_image(release, mutation):
    release["build"]()
    assert release["snapshot"]().returncode == 0
    if mutation == "config":
        (release["target"] / "compose.yaml").write_text("changed")
    elif mutation == "image":
        d = json.loads(release["state"].read_text())
        d["images"]["insightweave/nl2sql:R1"] = "sha256:" + "9" * 64
        release["state"].write_text(json.dumps(d))
    else:
        with release["env_file"].open("a") as f:
            f.write("ATTU_IMAGE=changed\n")
    assert (
        release["run"](
            "load", "--snapshot", release["target"], "--env-file", release["env_file"]
        ).returncode
        != 0
    )


# contract.json 的 deployment_contract_version 只接受整数 1（doc 15 §7.4）。
# bool 是 int 的子类、1.0 与 1 相等，只写 != 1 会把 true 和 1.0 放行。
_MISSING = object()
CONTRACT_VERSION_INPUTS = (
    pytest.param(1, True, id="int-1"),
    pytest.param(True, False, id="true"),
    pytest.param(1.0, False, id="float-1"),
    pytest.param("1", False, id="string-1"),
    pytest.param(False, False, id="false"),
    pytest.param(0, False, id="zero"),
    pytest.param(2, False, id="two"),
    pytest.param(None, False, id="null"),
    pytest.param(_MISSING, False, id="missing"),
)


def write_contract(path, value):
    data = {} if value is _MISSING else {"deployment_contract_version": value}
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize("value, accepted", CONTRACT_VERSION_INPUTS)
def test_candidate_contract_version_accepts_only_integer_one(release, value, accepted):
    """入口一 validate_candidate：候选清单的版本取自 contract.json。"""
    contract = release["source"] / "contract.json"
    write_contract(contract, value)
    r = release["run"](
        "candidate",
        "--release-id",
        "R1",
        "--source-sha",
        SHA,
        "--contract",
        contract,
        "--output",
        release["candidate"],
    )
    assert (r.returncode == 0) is accepted, r.stderr
    if accepted:
        version = json.loads(release["candidate"].read_text())[
            "deployment_contract_version"
        ]
        assert version == 1 and type(version) is int


@pytest.mark.parametrize("value, accepted", CONTRACT_VERSION_INPUTS)
def test_snapshot_contract_version_accepts_only_integer_one(release, value, accepted):
    """入口二 create_snapshot：直接读取源码目录的 contract.json，失败时不得发布快照。"""
    release["build"]()
    write_contract(release["source"] / "contract.json", value)
    r = release["snapshot"]()
    assert (r.returncode == 0) is accepted, r.stderr
    assert release["target"].exists() is accepted


@pytest.mark.parametrize("value, accepted", CONTRACT_VERSION_INPUTS)
def test_load_contract_version_accepts_only_integer_one(release, value, accepted):
    """入口三 load_snapshot：改写快照内的 contract.json 并同步配置哈希，测到的才是版本校验。"""
    release["build"]()
    assert release["snapshot"]().returncode == 0
    contract = release["target"] / "contract.json"
    write_contract(contract, value)
    manifest_path = release["target"] / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["config_hashes"]["contract.json"] = hashlib.sha256(
        contract.read_bytes()
    ).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    r = release["run"](
        "load", "--snapshot", release["target"], "--env-file", release["env_file"]
    )
    assert (r.returncode == 0) is accepted, r.stderr


def test_snapshot_reentry_is_immutable(release):
    release["build"]()
    assert release["snapshot"]().returncode == 0
    before = (release["target"] / "manifest.json").read_bytes()
    assert release["snapshot"]().returncode == 0
    (release["source"] / "compose.yaml").write_text("new configuration")
    assert release["snapshot"]().returncode != 0
    assert (release["target"] / "manifest.json").read_bytes() == before


def test_running_container_id_must_match_even_when_http_would_be_healthy(release):
    release["build"]()
    assert release["snapshot"]().returncode == 0
    args = (
        "--snapshot",
        release["target"],
        "--env-file",
        release["env_file"],
        "--project",
        "test-project",
    )
    assert release["run"]("verify-running", *args).returncode == 0
    d = json.loads(release["state"].read_text())
    d["containers"]["cid-nl2sql"] = "sha256:" + "9" * 64
    release["state"].write_text(json.dumps(d))
    r = release["run"]("verify-running", *args)
    assert r.returncode != 0 and "nl2sql" in r.stderr


def test_legacy_snapshot_is_not_silently_trusted(release):
    release["target"].mkdir(parents=True)
    (release["target"] / "manifest.env").write_text("METAWEAVE_IMAGE=old\n")
    r = release["run"](
        "load", "--snapshot", release["target"], "--env-file", release["env_file"]
    )
    assert r.returncode != 0
    assert "旧快照" in r.stderr or "快照缺失" in r.stderr


def preflight(release, **changes):
    release["build"]()
    assert release["snapshot"]().returncode == 0
    data = json.loads(release["state"].read_text())
    data.update(changes)
    release["state"].write_text(json.dumps(data))
    return (
        "--snapshot",
        release["target"],
        "--env-file",
        release["env_file"],
        "--project",
        "test-project",
    )


def test_preflight_accepts_busy_backends_and_runs_readonly_infra(release):
    args = preflight(release)
    result = release["run"]("preflight", *args)
    assert result.returncode == 0, result.stderr
    calls = [
        json.loads(line)
        for line in (release["tmp"] / "calls.jsonl").read_text().splitlines()
    ]
    run = next(
        c
        for c in calls
        if c[0] == "compose" and "run" in c and c[-2:] == ["--scope", "infra"]
    )
    assert "--no-deps" in run and "--rm" in run
    assert run[-2:] == ["--scope", "infra"]
    assert "initialize" not in run


@pytest.mark.parametrize(
    "state",
    [
        {"deployment_contract_version": 99, "maintaining": False, "active": 0},
        {"deployment_contract_version": 10, "maintaining": False, "active": 0},
        {"deployment_contract_version": "1", "maintaining": False, "active": 0},
        {"deployment_contract_version": True, "maintaining": False, "active": 0},
        {"deployment_contract_version": 1, "maintaining": False, "active": -1},
        {"deployment_contract_version": 1, "maintaining": False, "active": True},
        "not json",
        {},
    ],
)
def test_preflight_rejects_bad_control_before_infra(release, state):
    args = preflight(release, control={"nl2sql": state})
    result = release["run"]("preflight", *args)
    assert result.returncode != 0 and "nl2sql" in result.stderr
    assert not any(
        '"run"' in line
        for line in (release["tmp"] / "calls.jsonl").read_text().splitlines()
    )


@pytest.mark.parametrize("app", ["postgres", "neo4j", "milvus", "attu"])
def test_preflight_checks_each_upstream_container_identity(release, app):
    args = preflight(release)
    data = json.loads(release["state"].read_text())
    data["containers"][f"cid-{app}"] = "sha256:" + "9" * 64
    release["state"].write_text(json.dumps(data))
    result = release["run"]("preflight", *args)
    assert result.returncode != 0 and app in result.stderr


@pytest.mark.parametrize(
    "changes", [{"absent": ["nl2sql"]}, {"stopped": ["cid-nl2sql"]}]
)
def test_only_recovery_can_skip_confirmed_stopped_or_absent_backend(release, changes):
    args = preflight(release, **changes)
    assert release["run"]("preflight", *args).returncode != 0
    assert (
        release["run"]("preflight", *args, "--allow-missing-backends").returncode == 0
    )


def test_recovery_still_rejects_running_backend_with_unreachable_control(release):
    args = preflight(release, control_failure=["nl2sql"])
    result = release["run"]("preflight", *args, "--allow-missing-backends")
    assert result.returncode != 0


@pytest.mark.parametrize("service", ["metaweave", "nl2sql"])
def test_target_config_parse_failure_stops_before_infra_without_leaking_values(
    release, service
):
    args = preflight(release, config_failure=[service])
    result = release["run"]("preflight", *args)
    assert result.returncode != 0 and service in result.stderr
    assert "private config details" not in result.stdout + result.stderr
    calls = [
        json.loads(line)
        for line in (release["tmp"] / "calls.jsonl").read_text().splitlines()
    ]
    assert not any(c[-2:] == ["--scope", "infra"] for c in calls)


def test_both_target_configs_are_parsed_before_infra(release):
    args = preflight(release)
    result = release["run"]("preflight", *args)
    assert result.returncode == 0, result.stderr
    calls = [
        json.loads(line)
        for line in (release["tmp"] / "calls.jsonl").read_text().splitlines()
    ]
    runs = [c for c in calls if c[0] == "compose" and "run" in c]
    assert len(runs) == 3
    assert {c[c.index("--entrypoint") + 2] for c in runs[:-1]} == {
        "metaweave",
        "nl2sql",
    }
    assert all("-c" in c for c in runs[:-1])
    assert runs[-1][-2:] == ["--scope", "infra"]


@pytest.mark.parametrize("maintaining", [False, True])
def test_ready_verification_requires_open_backend_but_recovery_accepts_maintenance(
    release, maintaining
):
    args = preflight(
        release,
        control={
            "nl2sql": {
                "deployment_contract_version": 1,
                "maintaining": maintaining,
                "active": 0,
            }
        },
    )
    normal = release["run"]("preflight", *args, "--require-open-backends")
    assert (normal.returncode == 0) is (not maintaining)
    if maintaining:
        assert "维护" in normal.stderr
    recovery = release["run"]("preflight", *args, "--allow-missing-backends")
    assert recovery.returncode == 0, recovery.stderr


def test_infra_failure_is_nonzero_and_does_not_echo_exception_credentials(release):
    args = preflight(release, infra_failure=True)
    result = release["run"]("preflight", *args)
    assert result.returncode != 0 and "postgres" in result.stderr
    assert "do-not-leak-password" not in result.stdout + result.stderr


def test_infra_timeout_cleans_only_its_own_probe(release, monkeypatch):
    import runpy

    module = runpy.run_path(str(SCRIPT))
    preflight(release, infra_sleep=2)
    for key, value in release["env"].items():
        if key.startswith("DOCKER_"):
            monkeypatch.setenv(key, value)
    compose = ["compose", "-f", str(release["target"] / "compose.yaml")]
    with pytest.raises(ValueError, match="超时"):
        module["run_infra_check"](compose, "test-project", timeout=0.1)
    calls = [
        json.loads(line)
        for line in (release["tmp"] / "calls.jsonl").read_text().splitlines()
    ]
    probe = next(c[c.index("--name") + 1] for c in calls if "--name" in c)
    assert ["rm", "-f", probe] in calls
    assert probe.startswith("test-project-infra-check-")


@pytest.fixture
def port_case(monkeypatch):
    spec = importlib.util.spec_from_file_location("m01_manifest", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    module.HOST_PORTS = (("postgres", port, "5432/tcp"),)
    rows = []
    calls = []

    def docker(*args):
        calls.append(args)
        if args[0] == "ps":
            return "cid" if rows else ""
        assert args[0] == "inspect" and ".Env" not in args[2]
        return "\n".join(json.dumps(row) for row in rows)

    monkeypatch.setattr(module, "docker", docker)
    monkeypatch.setattr(module, "windows_listeners", lambda ports: set(), raising=False)
    try:
        yield module, listener, port, rows, calls
    finally:
        listener.close()


def port_record(port):
    return {
        "running": True,
        "project": "insightweave-local",
        "service": "postgres",
        "ports": {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(port)}]},
    }


def test_port_check_allows_free_port(port_case):
    module, listener, _, _, _ = port_case
    listener.close()
    module.check_ports("insightweave-local")


def test_port_check_detects_tcp_listener_without_http_and_sends_no_data(port_case):
    module, listener, port, _, _ = port_case
    listener.listen()
    listener.settimeout(1)
    with pytest.raises(ValueError, match=str(port)):
        module.check_ports("insightweave-local")
    peer, _ = listener.accept()
    with peer:
        assert peer.recv(1) == b""


@pytest.mark.parametrize(
    "fault", ["none", "project", "service", "internal_port", "wildcard", "stopped"]
)
def test_port_check_requires_exact_running_project_service_mapping(port_case, fault):
    module, listener, port, rows, _ = port_case
    listener.listen()
    record = port_record(port)
    if fault == "project":
        record["project"] = "another-project"
    elif fault == "service":
        record["service"] = "frontend"
    elif fault == "internal_port":
        record["ports"]["80/tcp"] = record["ports"].pop("5432/tcp")
    elif fault == "wildcard":
        record["ports"]["5432/tcp"][0]["HostIp"] = "0.0.0.0"
    elif fault == "stopped":
        record["running"] = False
    rows.append(record)
    if fault == "none":
        module.check_ports("insightweave-local")
    else:
        with pytest.raises(ValueError, match=str(port)):
            module.check_ports("insightweave-local")


def test_foreign_docker_binding_blocks_even_without_tcp_response(port_case):
    module, listener, port, rows, _ = port_case
    listener.close()
    record = port_record(port)
    record["project"] = "other"
    record["ports"]["5432/tcp"][0]["HostIp"] = "0.0.0.0"
    rows.append(record)
    with pytest.raises(ValueError, match=str(port)):
        module.check_ports("insightweave-local")


def test_windows_only_listener_blocks_when_wsl_loopback_is_free(port_case, monkeypatch):
    module, listener, port, _, _ = port_case
    listener.close()
    monkeypatch.setattr(module, "windows_listeners", lambda ports: {port})
    with pytest.raises(ValueError, match=str(port)):
        module.check_ports("insightweave-local")


@pytest.mark.parametrize(
    "failure", ["docker", "windows", "tcp_timeout", "tcp_permission", "bad_json"]
)
def test_unknown_port_state_never_counts_as_free(port_case, monkeypatch, failure):
    module, listener, _, _, _ = port_case
    listener.close()
    if failure in ("docker", "bad_json"):

        def docker(*args):
            if failure == "docker":
                raise ValueError("Docker unavailable")
            return "cid" if args[0] == "ps" else "not json"

        monkeypatch.setattr(module, "docker", docker)
    elif failure == "windows":

        def windows(ports):
            raise ValueError("Windows query failed")

        monkeypatch.setattr(module, "windows_listeners", windows)
    else:

        def connect(*args, **kwargs):
            if failure == "tcp_timeout":
                raise TimeoutError("timed out")
            raise PermissionError(errno.EACCES, "denied")

        monkeypatch.setattr(module.socket, "create_connection", connect)
    with pytest.raises(ValueError):
        module.check_ports("insightweave-local")


@pytest.mark.parametrize("failure", [False, True])
def test_windows_listener_query_is_bounded_and_checks_exit_code(monkeypatch, failure):
    spec = importlib.util.spec_from_file_location("m01_windows", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    port = 43210
    monkeypatch.setattr(module.platform, "release", lambda: "microsoft-standard-WSL2")
    monkeypatch.setattr(module.shutil, "which", lambda name: "/windows/powershell.exe")

    def run(command, **kwargs):
        assert 0 < kwargs["timeout"] <= 15
        assert "Get-NetTCPConnection" in command[-1]
        return subprocess.CompletedProcess(
            command, 1 if failure else 0, json.dumps([port]), "private diagnostic"
        )

    monkeypatch.setattr(module.subprocess, "run", run)
    if failure:
        with pytest.raises(ValueError, match="Windows"):
            module.windows_listeners([port])
    else:
        assert module.windows_listeners([port]) == {port}


def _windows_query_module(monkeypatch):
    spec = importlib.util.spec_from_file_location("m01_windows_query", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.platform, "release", lambda: "microsoft-standard-WSL2")
    monkeypatch.setattr(module.shutil, "which", lambda name: "/windows/powershell.exe")
    return module


def test_windows_listener_query_starts_from_tmp_not_the_callers_directory(monkeypatch):
    """以 iw-runner 身份在 /home/iw-runner 下执行时，WSL 无法从调用者的目录启动 Windows
    程序（Invalid argument）。查询不读取项目文件，子进程固定从 WSL 默认用户可访问的
    /tmp 启动，而不是继承部署脚本所在目录。"""
    module = _windows_query_module(monkeypatch)
    seen = {}

    def run(command, **kwargs):
        seen["command"] = command
        seen.update(kwargs)
        return subprocess.CompletedProcess(command, 0, json.dumps([]), "")

    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.chdir("/")
    assert module.windows_listeners([43211]) == set()
    assert seen.get("cwd") == "/tmp"
    # 查询内容不随工作目录改变：仍由 -Command 传入并包含所问端口，不在 /tmp 落任何脚本。
    assert seen["command"][-2] == "-Command" and "43211" in seen["command"][-1]


@pytest.mark.parametrize(
    "outcome", ["timeout", "invalid-json", "not-a-list", "port-not-requested"]
)
def test_windows_listener_query_rejects_unusable_answers(monkeypatch, outcome):
    """查询失败不能解释为端口空闲：超时或响应无效一律拒绝。"""
    module = _windows_query_module(monkeypatch)
    answers = {
        "invalid-json": "not json",
        "not-a-list": json.dumps({"port": 43212}),
        "port-not-requested": json.dumps([43299]),
    }

    def run(command, **kwargs):
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return subprocess.CompletedProcess(command, 0, answers[outcome], "")

    monkeypatch.setattr(module.subprocess, "run", run)
    with pytest.raises(ValueError, match="Windows TCP 监听查询"):
        module.windows_listeners([43212])


# ---------------------------------------------------------------- doc 17：构建输入摘要、复用镜像与基线

APPS = ("metaweave", "nl2sql", "frontend")
BASE_DIGEST = {app: digit * 64 for app, digit in zip(APPS, "123")}
NEW_DIGEST = {app: letter * 64 for app, letter in zip(APPS, "abc")}


def entry(image_id, digest=None):
    data = {"image_id": image_id}
    if digest is not None:
        data["build_input_sha256"] = digest
    return data


def release_entry(app, tag, digest=None):
    return {"image": f"insightweave/{app}:{tag}", **entry(IDS[app], digest)}


def write_plan(release, name, *, release_id, base, reuse=()):
    """release_inputs.py plan 会写出的构建计划：reuse 里的应用沿用基线镜像，其余本次构建。"""
    base_manifest = (
        json.loads((release["tmp"] / "releases" / base / "manifest.json").read_text())
        if base
        else {"applications": {}}
    )
    applications = {}
    for app in APPS:
        if app in reuse:
            kept = base_manifest["applications"][app]
            applications[app] = {
                "action": "reuse", "reason": "构建输入与基线相同", "image": kept["image"],
                "image_id": kept["image_id"],
                "build_input_sha256": kept["build_input_sha256"],
            }
        else:
            applications[app] = {
                "action": "build", "reason": "构建输入与基线不同",
                "image": f"insightweave/{app}:{release_id}",
                "build_input_sha256": NEW_DIGEST[app],
            }
    path = release["tmp"] / name
    path.write_text(
        json.dumps(
            {
                "release_id": release_id, "source_sha": SHA, "base_release_id": base,
                "applications": applications,
            }
        )
    )
    return path


def candidate_from_plan(release, plan, release_id="R1"):
    candidate = release["tmp"] / f"candidate-{release_id}.json"
    result = release["run"](
        "candidate", "--release-id", release_id, "--source-sha", SHA,
        "--contract", release["source"] / "contract.json", "--plan", plan,
        "--output", candidate,
    )
    assert result.returncode == 0, result.stderr
    return candidate


def register(release, candidate, release_id):
    result = release["run"](
        "snapshot", "--release-id", release_id, "--source-sha", SHA, "--candidate", candidate,
        "--compose-file", release["source"] / "compose.yaml", "--env-file", release["env_file"],
        "--releases-dir", release["tmp"] / "releases",
    )
    assert result.returncode == 0, result.stderr
    return release["tmp"] / "releases" / release_id


@pytest.fixture
def mixed(release):
    """已登记的基线 R0（doc 17 的首次安装：三个应用都是本次构建并带摘要），以及以它为基线的候选 R1：
    metaweave 本次构建，nl2sql 和 frontend 复用 R0 的镜像。"""
    state = json.loads(release["state"].read_text())
    state["images"].update(
        {f"insightweave/{app}:R0": value for app, value in IDS.items()}
    )
    release["state"].write_text(json.dumps(state))
    base = register(release, candidate_from_plan(release, write_plan(
        release, "plan-R0.json", release_id="R0", base=None), "R0"), "R0")
    plan = write_plan(release, "plan-R1.json", release_id="R1", base="R0", reuse=("nl2sql", "frontend"))
    return release, base, candidate_from_plan(release, plan)


def check(release, candidate, current="R0", release_id="R1"):
    return release["run"](
        "check-candidate", "--candidate", candidate, "--release-id", release_id,
        "--source-sha", SHA, "--base-snapshot", release["tmp"] / "releases" / current,
        "--env-file", release["env_file"],
    )


def test_plan_based_candidate_records_three_actual_images_digests_and_base(mixed):
    release, base, candidate = mixed
    data = json.loads(candidate.read_text())
    assert data["base_release_id"] == "R0"
    assert data["applications"]["metaweave"] == {
        **release_entry("metaweave", "R1"), "build_input_sha256": NEW_DIGEST["metaweave"]
    }
    for app in ("nl2sql", "frontend"):  # 复用的镜像沿用原标签，不为了换标签而重建
        assert data["applications"][app] == json.loads((base / "manifest.json").read_text())[
            "applications"
        ][app]


def test_first_install_candidate_has_no_base_and_builds_all_three(release):
    data = json.loads(
        candidate_from_plan(
            release, write_plan(release, "plan.json", release_id="R1", base=None)
        ).read_text()
    )
    assert data["base_release_id"] is None
    assert all(data["applications"][app]["image"] == f"insightweave/{app}:R1" for app in APPS)
    assert all("build_input_sha256" in data["applications"][app] for app in APPS)


def test_check_candidate_accepts_a_mixed_release_and_names_each_decision(mixed):
    release, _, candidate = mixed
    result = check(release, candidate)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        f"metaweave\tbuild\tinsightweave/metaweave:R1",
        f"nl2sql\treuse\tinsightweave/nl2sql:R0",
        f"frontend\treuse\tinsightweave/frontend:R0",
    ]


@pytest.mark.parametrize("field", ["image", "image_id", "build_input_sha256"])
def test_check_candidate_rejects_reused_image_that_differs_from_current(mixed, field):
    """复用镜像的引用、ID、构建输入摘要三项都必须等于锁内的 current 清单。"""
    release, _, candidate = mixed
    data = json.loads(candidate.read_text())
    data["applications"]["nl2sql"][field] = {
        "image": "insightweave/nl2sql:R9",  # 伪造的复用标签：不在 current 里
        "image_id": "sha256:" + "9" * 64,  # 错配 ID
        "build_input_sha256": "f" * 64,
    }[field]
    candidate.write_text(json.dumps(data))
    result = check(release, candidate)
    assert result.returncode != 0 and "nl2sql" in result.stderr


def test_check_candidate_rejects_stale_candidate_built_against_another_base(mixed):
    """构建期间 current 被其他发布或回退改动：候选的基线不再是现场的 current。"""
    release, _, candidate = mixed
    result = check(release, candidate, current="R1")  # 现场已经是 R1
    assert result.returncode != 0
    assert "R0" in result.stderr and "R1" in result.stderr and "过期" in result.stderr


def test_check_candidate_rejects_first_install_candidate(mixed):
    release, _, _ = mixed
    candidate = candidate_from_plan(
        release, write_plan(release, "plan.json", release_id="R1", base=None)
    )
    result = check(release, candidate)
    assert result.returncode != 0 and "bootstrap" in result.stderr


def test_bootstrap_mode_accepts_only_a_first_install_candidate(mixed):
    """首次安装的候选核对（doc 17 §4.1）：没有发布基线，三个镜像都是本次标签；
    基于已有版本、复用了镜像的普通发布候选不能借 bootstrap 绕过 release 的基线核验。"""
    release, _, release_candidate = mixed
    state = json.loads(release["state"].read_text())
    state["images"].update({f"insightweave/{app}:B1": value for app, value in IDS.items()})
    release["state"].write_text(json.dumps(state))
    first_install = candidate_from_plan(
        release, write_plan(release, "plan-first-install.json", release_id="B1", base=None), "B1"
    )
    bootstrap = (
        "check-candidate", "--candidate", first_install, "--release-id", "B1", "--source-sha", SHA, "--bootstrap"
    )
    assert release["run"](*bootstrap).returncode == 0  # bootstrap 模式接受首次安装的候选
    release_style = (
        "check-candidate", "--candidate", release_candidate, "--release-id", "R1", "--source-sha", SHA, "--bootstrap"
    )
    result = release["run"](*release_style)
    assert result.returncode != 0 and "bootstrap" in result.stderr and "Traceback" not in result.stderr
    assert result.stdout == ""  # 被拒的候选不输出任何计划
    del state["images"]["insightweave/metaweave:B1"]  # 本次镜像已不在本地：同样拒绝
    release["state"].write_text(json.dumps(state))
    result = release["run"](*bootstrap)
    assert result.returncode != 0 and "metaweave" in result.stderr


def test_bootstrap_mode_requires_three_digests_and_an_explicit_null_base(mixed):
    """doc 17 §4.1：新栈的基线要带三个构建输入摘要（base_release_id 为 null），否则此后每次发布
    只能全部重建。缺摘要、只缺一个、摘要格式不对、没有显式的 base_release_id: null，都拒绝。"""
    release, _, _ = mixed
    state = json.loads(release["state"].read_text())
    state["images"].update({f"insightweave/{app}:B1": value for app, value in IDS.items()})
    release["state"].write_text(json.dumps(state))
    candidate = candidate_from_plan(
        release, write_plan(release, "plan-first-install.json", release_id="B1", base=None), "B1"
    )
    original = json.loads(candidate.read_text())
    bootstrap = ("check-candidate", "--candidate", candidate, "--release-id", "B1", "--source-sha", SHA, "--bootstrap")
    assert release["run"](*bootstrap).returncode == 0  # ci.sh --bootstrap 生成的候选：带三个摘要和 null 基线
    for mutation in ("no-digests", "one-digest", "bad-digest", "no-base-key"):
        data = json.loads(json.dumps(original))
        if mutation == "no-digests":
            for entry in data["applications"].values():
                entry.pop("build_input_sha256")
        elif mutation == "one-digest":
            data["applications"]["nl2sql"].pop("build_input_sha256")
        elif mutation == "bad-digest":
            data["applications"]["nl2sql"]["build_input_sha256"] = "short"
        else:
            del data["base_release_id"]
        candidate.write_text(json.dumps(data))
        result = release["run"](*bootstrap)
        assert result.returncode != 0, mutation
        assert "Traceback" not in result.stderr and result.stdout == "", mutation
    candidate.write_text(json.dumps(original))
    assert release["run"](*bootstrap).returncode == 0


def test_check_candidate_needs_a_base_or_bootstrap_mode(mixed):
    release, _, candidate = mixed
    result = release["run"](
        "check-candidate", "--candidate", candidate, "--release-id", "R1", "--source-sha", SHA
    )
    assert result.returncode != 0 and "--bootstrap" in result.stderr
    assert "Traceback" not in result.stderr


def test_check_candidate_rejects_missing_built_image(mixed):
    """本次构建的镜像已不在本地（丢失镜像）：不能登记。"""
    release, _, candidate = mixed
    state = json.loads(release["state"].read_text())
    del state["images"]["insightweave/metaweave:R1"]
    release["state"].write_text(json.dumps(state))
    result = check(release, candidate)
    assert result.returncode != 0 and "metaweave" in result.stderr


def test_check_candidate_rejects_reused_image_missing_locally(mixed):
    release, _, candidate = mixed
    state = json.loads(release["state"].read_text())
    del state["images"]["insightweave/frontend:R0"]
    release["state"].write_text(json.dumps(state))
    result = check(release, candidate)
    assert result.returncode != 0 and "frontend" in result.stderr


@pytest.mark.parametrize(
    "mutation", ["foreign-image", "bad-tag", "digest", "partial-digest", "base", "wrong-source"]
)
def test_candidate_with_base_must_be_complete_and_consistent(mixed, mutation):
    release, _, candidate = mixed
    data = json.loads(candidate.read_text())
    if mutation == "foreign-image":
        data["applications"]["nl2sql"]["image"] = "insightweave/frontend:R0"
    elif mutation == "bad-tag":
        data["applications"]["nl2sql"]["image"] = "insightweave/nl2sql:not legal"
    elif mutation == "digest":
        del data["applications"]["metaweave"]["build_input_sha256"]
    elif mutation == "partial-digest":
        data["applications"]["metaweave"]["build_input_sha256"] = "short"
    elif mutation == "base":
        del data["base_release_id"]
    else:
        data["source_sha"] = "b" * 40
    candidate.write_text(json.dumps(data))
    result = check(release, candidate)
    assert result.returncode != 0


def test_candidate_rejects_plan_that_reuses_an_image_whose_local_id_changed(mixed):
    """构建计划选定复用的镜像，在本机已被换成别的 image ID（错配）：不生成候选。"""
    release, _, _ = mixed
    plan = write_plan(release, "plan-R1.json", release_id="R1", base="R0", reuse=("nl2sql", "frontend"))
    state = json.loads(release["state"].read_text())
    state["images"]["insightweave/nl2sql:R0"] = "sha256:" + "9" * 64
    release["state"].write_text(json.dumps(state))
    result = release["run"](
        "candidate", "--release-id", "R1", "--source-sha", SHA,
        "--contract", release["source"] / "contract.json", "--plan", plan,
        "--output", release["tmp"] / "rejected.json",
    )
    assert result.returncode != 0 and "nl2sql" in result.stderr
    assert not (release["tmp"] / "rejected.json").exists()


def test_mixed_snapshot_loads_and_rolls_back_without_the_snapshot_it_reused_from(mixed):
    """已登记的组合可独立加载：回退时无需再读取它最早复用自哪份快照（doc 17 §4.1）。"""
    release, base, candidate = mixed
    target = register(release, candidate, "R1")
    shutil.rmtree(base)  # 基线快照已清理
    result = release["run"]("load", "--snapshot", target, "--env-file", release["env_file"])
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[:3] == [
        "insightweave/metaweave:R1", "insightweave/nl2sql:R0", "insightweave/frontend:R0"
    ]


@pytest.mark.parametrize(
    "image", ["insightweave/frontend:R0", "insightweave/nl2sql", "insightweave/nl2sql:", "other/nl2sql:R0"]
)
def test_registered_snapshot_rejects_image_that_does_not_belong_to_the_app(release, image):
    release["build"]()
    assert release["snapshot"]().returncode == 0
    path = release["target"] / "manifest.json"
    data = json.loads(path.read_text())
    data["applications"]["nl2sql"]["image"] = image
    path.write_text(json.dumps(data))
    result = release["run"]("load", "--snapshot", release["target"], "--env-file", release["env_file"])
    assert result.returncode != 0 and "nl2sql" in result.stderr


def test_registered_snapshot_rejects_invalid_build_input_digest(release):
    release["build"]()
    assert release["snapshot"]().returncode == 0
    path = release["target"] / "manifest.json"
    data = json.loads(path.read_text())
    data["applications"]["nl2sql"]["build_input_sha256"] = "not-a-digest"
    path.write_text(json.dumps(data))
    assert release["run"]("load", "--snapshot", release["target"], "--env-file", release["env_file"]).returncode != 0


def test_legacy_snapshot_without_digests_still_loads(release):
    """按 doc 16 登记的快照可以直接作为首次启用的基线：没有摘要的应用首轮构建一次。"""
    release["build"]()
    assert release["snapshot"]().returncode == 0
    data = json.loads((release["target"] / "manifest.json").read_text())
    assert "build_input_sha256" not in data["applications"]["nl2sql"]
    result = release["run"]("load", "--snapshot", release["target"], "--env-file", release["env_file"])
    assert result.returncode == 0, result.stderr


def test_manual_registration_of_a_historical_version_still_works_without_digests(release):
    """部署手册里为历史版本补登记快照的路径：不带 --plan 的 candidate / snapshot 照常工作，
    登记出来的快照可以 load、verify-running 和 preflight。这条路径不经过 deploy.sh bootstrap。"""
    release["build"]()
    data = json.loads(release["candidate"].read_text())
    assert data["base_release_id"] is None
    assert all("build_input_sha256" not in entry for entry in data["applications"].values())
    assert release["snapshot"]().returncode == 0
    snapshot = ("--snapshot", release["target"], "--env-file", release["env_file"])
    assert release["run"]("load", *snapshot).returncode == 0
    for command in ("verify-running", "preflight"):
        assert release["run"](command, *snapshot, "--project", "test-project").returncode == 0, command


def verify_running(release, *flags):
    return release["run"](
        "verify-running", "--snapshot", release["target"], "--env-file", release["env_file"],
        "--project", "test-project", *flags,
    )


@pytest.mark.parametrize("fault", ["absent", "stopped", "image"])
def test_backend_only_running_check_leaves_the_frontend_to_the_release_script(release, fault):
    """doc 17 §3.3：发布前的运行身份核对只针对两个后端；前端由发布脚本按目标镜像决定保留或替换。"""
    release["build"]()
    assert release["snapshot"]().returncode == 0
    data = json.loads(release["state"].read_text())
    if fault == "absent":
        data["absent"] = ["frontend"]
    elif fault == "stopped":
        data["stopped"] = ["cid-frontend"]
    else:
        data["containers"]["cid-frontend"] = "sha256:" + "9" * 64
    release["state"].write_text(json.dumps(data))
    assert verify_running(release).returncode != 0  # 收尾的整套核验仍然覆盖三个应用
    assert verify_running(release, "--backends-only").returncode == 0


@pytest.mark.parametrize("fault", ["absent", "stopped", "image"])
@pytest.mark.parametrize("app", ["metaweave", "nl2sql"])
def test_backend_only_running_check_rejects_bad_backend(release, app, fault):
    release["build"]()
    assert release["snapshot"]().returncode == 0
    data = json.loads(release["state"].read_text())
    if fault == "absent":
        data["absent"] = [app]
    elif fault == "stopped":
        data["stopped"] = [f"cid-{app}"]
    else:
        data["containers"][f"cid-{app}"] = "sha256:" + "9" * 64
    release["state"].write_text(json.dumps(data))
    result = verify_running(release, "--backends-only")
    assert result.returncode != 0 and app in result.stderr


# ---------------------------------------------------------------- doc 17 §3.3：运行身份核验时的 Compose 插值

SNAPSHOT_IMAGES = {
    "METAWEAVE_IMAGE": "insightweave/metaweave:R1",
    "NL2SQL_IMAGE": "insightweave/nl2sql:R0",
    "FRONTEND_IMAGE": "insightweave/frontend:R0",
}


def env_without_app_images(release):
    """deploy.env 只含四项上游镜像引用，没有三个应用镜像变量。"""
    path = release["tmp"] / "deploy-without-app-images.env"
    path.write_text(
        "POSTGRES_IMAGE=p@1\nNEO4J_IMAGE=n@1\nMILVUS_IMAGE=m@1\nATTU_IMAGE=a@1\n", encoding="utf-8"
    )
    return path


def test_stub_refuses_to_interpolate_without_the_app_images(release):
    """替身确实照真实 Compose 的规则拒绝：这条前提成立，后面几条测试才有意义。"""
    docker = Path(release["env"]["DOCKER_BIN"])  # fixture 的环境里没有三个应用镜像变量
    refused = subprocess.run(
        [str(docker), "compose", "ps", "-q", "metaweave"], env=release["env"], capture_output=True, text=True
    )
    assert refused.returncode == 15 and "METAWEAVE_IMAGE is missing a value" in refused.stderr
    accepted = subprocess.run(
        [str(docker), "compose", "ps", "-q", "metaweave"], env={**release["env"], **SNAPSHOT_IMAGES},
        capture_output=True, text=True,
    )
    assert accepted.returncode == 0
    loose = subprocess.run(  # config --no-interpolate 之外的开关不影响：关掉 REQUIRE_IMAGE_VARS 就只是不检查
        [str(docker), "compose", "ps", "-q", "metaweave"],
        env={**release["env"], "REQUIRE_IMAGE_VARS": "0"}, capture_output=True, text=True,
    )
    assert loose.returncode == 0


@pytest.mark.parametrize("backends_only", [True, False], ids=["backends-only", "all-apps"])
def test_running_check_lets_compose_interpolate_from_the_target_snapshot(mixed, backends_only):
    """Compose 执行任何子命令前先插值整份文件，三个应用镜像变量缺一不可。它们由已核验的目标快照提供，
    deploy.env 里可以没有；混合镜像快照逐项取 applications[app].image，不拼本次 release_id；
    调用方环境里带着旧的应用镜像变量时，也以目标快照为准。"""
    release, _, candidate = mixed
    target = register(release, candidate, "R1")
    args = ["--snapshot", target, "--env-file", env_without_app_images(release), "--project", "test-project"]
    args += ["--backends-only"] if backends_only else []
    stale = {key: value.replace(":R", ":STALE-") for key, value in SNAPSHOT_IMAGES.items()}
    result = release["run"]("verify-running", *args, overrides=stale)
    assert result.returncode == 0, result.stderr
    seen = [json.loads(line) for line in (release["tmp"] / "env.jsonl").read_text().splitlines()]
    assert seen == [SNAPSHOT_IMAGES] * (2 if backends_only else 3)


@pytest.mark.parametrize("command", ["preflight", "verify-running"])
def test_image_variables_come_from_the_snapshot_not_the_env_file_or_the_caller(release, command):
    """env 文件和调用方环境里都是旧标签：Compose 进程看到的是目标快照（R1 的三个新镜像）。"""
    release["build"]()
    assert release["snapshot"]().returncode == 0
    args = ("--snapshot", release["target"], "--env-file", release["env_file"], "--project", "test-project")
    stale = {key: f"insightweave/{key.split('_')[0].lower()}:STALE" for key in SNAPSHOT_IMAGES}
    result = release["run"](command, *args, overrides=stale)
    assert result.returncode == 0, result.stderr
    expected = {key: f"insightweave/{key.split('_')[0].lower()}:R1" for key in SNAPSHOT_IMAGES}
    seen = [json.loads(line) for line in (release["tmp"] / "env.jsonl").read_text().splitlines()]
    assert seen and all(line == expected for line in seen)


def real_compose_available():
    docker = shutil.which("docker")
    if not docker:
        return False
    help_text = subprocess.run(
        [docker, "compose", "config", "--help"], capture_output=True, text=True, check=False
    ).stdout
    return all(flag in help_text for flag in ("--no-interpolate", "--no-env-resolution", "--no-path-resolution"))


REAL_COMPOSE_WRAPPER = """#!/usr/bin/env python3
import hashlib, json, os, subprocess, sys

args = sys.argv[1:]
if args[:2] == ["image", "inspect"]:
    print("sha256:" + hashlib.sha256(args[-1].encode()).hexdigest())
elif args[0] == "compose":
    with open(os.environ["PROBE_LOG"], "a") as handle:  # Docker 进程里看到的三个应用镜像变量
        names = ("METAWEAVE_IMAGE", "NL2SQL_IMAGE", "FRONTEND_IMAGE")
        handle.write(json.dumps({name: os.environ.get(name) for name in names}) + "\\n")
    index = args.index("ps")
    # 真实 Compose 按这份环境和 env 文件插值整份快照里的 compose.yaml：缺变量会在这里失败
    subprocess.run(["docker", "--context", "default", *args[:index], "config", "--quiet"], check=True)
    print("cid-" + args[-1])
elif args[0] == "inspect":
    tags = json.loads(os.environ["PROBE_TAGS"])
    app = args[-1].removeprefix("cid-")
    print("sha256:" + hashlib.sha256(f"insightweave/{app}:{tags[app]}".encode()).hexdigest())
else:
    sys.exit(9)
"""


@pytest.mark.skipif(not real_compose_available(), reason="本机没有支持三个规范化开关的 docker compose")
class TestComposeInterpolationWithRealCompose:
    """用真实 docker compose 的插值规则验证运行身份核验：Docker 替身只回答镜像和容器的身份，
    compose 调用交给真实 Compose 渲染配置（config --quiet），不创建容器。"""

    TAGS = {"metaweave": "R1", "nl2sql": "R0", "frontend": "R0"}  # 混合镜像：NL2SQL 与前端复用较早的标签

    @pytest.fixture
    def snapshot(self, tmp_path):
        for name in FILES:  # 真实的 Compose 及其相对文件
            target = tmp_path / "deploy" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO_ROOT / "deploy" / name, target)
        (tmp_path / "metaweave.env").touch()
        (tmp_path / "nl2sql.env").touch()
        (tmp_path / "control").mkdir()
        env_file = tmp_path / "deploy.env"  # 没有三个应用镜像变量
        env_file.write_text(
            "POSTGRES_IMAGE=p@1\nNEO4J_IMAGE=n@1\nMILVUS_IMAGE=m@1\nATTU_IMAGE=a@1\n"
            "POSTGRES_USER=u\nPOSTGRES_PASSWORD=must-not-render\nNEO4J_PASSWORD=must-not-render\n"
            f"METAWEAVE_ENV_FILE={tmp_path}/metaweave.env\nNL2SQL_ENV_FILE={tmp_path}/nl2sql.env\n"
            f"DEPLOY_CONTROL_DIR={tmp_path}/control\n",
            encoding="utf-8",
        )
        candidate = tmp_path / "candidate.json"
        candidate.write_text(
            json.dumps(
                {
                    "release_id": "R1",
                    "source_sha": SHA,
                    "deployment_contract_version": 1,
                    "base_release_id": "R0",
                    "applications": {
                        app: {
                            "image": f"insightweave/{app}:{tag}",
                            "image_id": "sha256:" + hashlib.sha256(f"insightweave/{app}:{tag}".encode()).hexdigest(),
                            "build_input_sha256": digit * 64,
                        }
                        for (app, tag), digit in zip(self.TAGS.items(), "abc")
                    },
                }
            )
        )
        wrapper = tmp_path / "docker"
        wrapper.write_text(REAL_COMPOSE_WRAPPER, encoding="utf-8")
        wrapper.chmod(0o755)
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("METAWEAVE_IMAGE", "NL2SQL_IMAGE", "FRONTEND_IMAGE", "DOCKER_BIN")
        }
        env.update(DOCKER_BIN=str(wrapper), PROBE_LOG=str(tmp_path / "probe.jsonl"), PROBE_TAGS=json.dumps(self.TAGS))

        def run(*command, **variables):
            return subprocess.run(
                [sys.executable, str(SCRIPT), *map(str, command)], env={**env, **variables},
                capture_output=True, text=True, timeout=60, check=False,
            )

        registered = run(
            "snapshot", "--release-id", "R1", "--source-sha", SHA, "--candidate", candidate,
            "--compose-file", tmp_path / "deploy/compose.yaml", "--env-file", env_file,
            "--releases-dir", tmp_path / "releases",
        )
        assert registered.returncode == 0, registered.stderr
        return tmp_path / "releases/R1", env_file, env, tmp_path / "probe.jsonl", run

    def compose(self, snapshot, *arguments):
        """直接调用真实 Compose，环境里没有三个应用镜像变量。"""
        target, env_file, env, _, _ = snapshot
        return subprocess.run(
            ["docker", "--context", "default", "compose", "--project-directory", str(target), "-f",
             str(target / "compose.yaml"), "--env-file", str(env_file), "--project-name", "drill", *arguments],
            env=env, capture_output=True, text=True, timeout=60, check=False,
        )

    def test_real_compose_needs_the_app_images_unless_interpolation_is_off(self, snapshot):
        interpolating = self.compose(snapshot, "config", "--quiet")
        assert interpolating.returncode != 0
        # 真实 Compose 报出它遇到的第一个缺失的必需变量（三个应用镜像变量之一）
        assert "required variable" in interpolating.stderr and "_IMAGE is missing a value" in interpolating.stderr
        normalized = self.compose(
            snapshot, "config", "--no-interpolate", "--no-env-resolution", "--no-path-resolution", "--format", "json"
        )
        assert normalized.returncode == 0, normalized.stderr  # 定义比较不依赖这三个变量
        rendered = json.loads(normalized.stdout)
        assert rendered["services"]["metaweave"]["image"] == "${METAWEAVE_IMAGE:?deploy.env 需提供 METAWEAVE_IMAGE}"
        assert "must-not-render" not in normalized.stdout

    @pytest.mark.parametrize("backends_only", [True, False], ids=["backends-only", "all-apps"])
    def test_running_check_passes_when_the_env_file_lacks_the_app_images(self, snapshot, backends_only):
        target, env_file, _, probe, run = snapshot
        command = ["verify-running", "--snapshot", target, "--env-file", env_file, "--project", "drill"]
        command += ["--backends-only"] if backends_only else []
        result = run(*command)
        assert result.returncode == 0, result.stderr
        expected = {f"{app.upper()}_IMAGE": f"insightweave/{app}:{tag}" for app, tag in self.TAGS.items()}
        assert [json.loads(line) for line in probe.read_text().splitlines()] == [expected] * (2 if backends_only else 3)

    def test_running_check_ignores_stale_app_images_in_the_callers_environment(self, snapshot):
        target, env_file, _, probe, run = snapshot
        result = run(
            "verify-running", "--snapshot", target, "--env-file", env_file, "--project", "drill", "--backends-only",
            METAWEAVE_IMAGE="insightweave/metaweave:STALE", NL2SQL_IMAGE="insightweave/nl2sql:STALE",
            FRONTEND_IMAGE="insightweave/frontend:STALE",
        )
        assert result.returncode == 0, result.stderr
        seen = probe.read_text()
        assert "STALE" not in seen
        assert [json.loads(line) for line in seen.splitlines()] == [
            {f"{app.upper()}_IMAGE": f"insightweave/{app}:{tag}" for app, tag in self.TAGS.items()}
        ] * 2

    def test_running_check_still_rejects_a_backend_running_another_image(self, snapshot):
        target, env_file, env, _, run = snapshot
        env["PROBE_TAGS"] = json.dumps({**self.TAGS, "nl2sql": "OTHER"})  # 现场 nl2sql 是别的镜像
        result = run("verify-running", "--snapshot", target, "--env-file", env_file, "--project", "drill", "--backends-only")
        assert result.returncode != 0 and "nl2sql" in result.stderr


# ---------------------------------------------------------------- doc 17：Compose 定义比较

RENDER = {
    "name": "test-project",
    "services": {
        "postgres": {"image": "${POSTGRES_IMAGE}", "mem_limit": "2g"},
        "neo4j": {"image": "${NEO4J_IMAGE}"},
        "milvus": {"image": "${MILVUS_IMAGE}"},
        "attu": {"image": "${ATTU_IMAGE}"},
        "metaweave": {"image": "${METAWEAVE_IMAGE}", "mem_limit": "2g"},
        "nl2sql": {"image": "${NL2SQL_IMAGE}"},
        "frontend": {"image": "${FRONTEND_IMAGE}"},
    },
    "volumes": {"pg-data": {}, "neo4j-plugins": {"external": True}},
}


def compose_case(release, candidate_render=None, asset=None):
    """当前快照 R1 已登记；候选目录是另一份部署配置。返回 compose-diff 的参数。"""
    release["build"]()
    assert release["snapshot"]().returncode == 0
    candidate = release["tmp"] / "candidate-deploy"
    for name in FILES:
        (candidate / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(release["source"] / name, candidate / name)
    if asset:
        (candidate / asset).write_text("changed\n")
    state = json.loads(release["state"].read_text())
    state["compose_config"] = {
        "R1": RENDER,
        "candidate-deploy": RENDER if candidate_render is None else candidate_render,
    }
    release["state"].write_text(json.dumps(state))
    return (
        "compose-diff", "--current", release["target"], "--candidate", candidate / "compose.yaml",
        "--env-file", release["env_file"], "--project", "test-project",
    )


def changed_service(name, **changes):
    render = json.loads(json.dumps(RENDER))
    render["services"][name].update(changes)
    return render


def test_identical_compose_definitions_change_no_application(release):
    result = release["run"](*compose_case(release))
    assert result.returncode == 0, result.stderr
    assert result.stdout == "APPS_CHANGED=\n"


def test_changed_application_definition_only_names_the_application(release):
    render = changed_service("metaweave", mem_limit="4g")
    result = release["run"](*compose_case(release, render))
    assert result.returncode == 0, result.stderr
    assert result.stdout == "APPS_CHANGED=metaweave\n"


@pytest.mark.parametrize("service", ["postgres", "neo4j", "milvus", "attu"])
def test_changed_infrastructure_service_is_rejected(release, service):
    result = release["run"](*compose_case(release, changed_service(service, mem_limit="1g")))
    assert result.returncode != 0 and service in result.stderr
    assert "退出普通应用发布" in result.stderr


def test_changed_shared_resource_is_rejected(release):
    render = json.loads(json.dumps(RENDER))
    del render["volumes"]["pg-data"]
    result = release["run"](*compose_case(release, render))
    assert result.returncode != 0 and "volumes" in result.stderr


@pytest.mark.parametrize("change", ["added", "removed", "removed-app"])
def test_changed_service_set_is_rejected(release, change):
    """服务集合的变化一律拒绝：新增未知服务、删掉基础服务，或删掉一个应用服务（不能当作"应用定义变化"）。"""
    render = json.loads(json.dumps(RENDER))
    if change == "added":
        render["services"]["minio"] = {"image": "x"}
    else:
        del render["services"]["attu" if change == "removed" else "frontend"]
    result = release["run"](*compose_case(release, render))
    assert result.returncode != 0
    assert ("minio" in result.stderr or "attu" in result.stderr or "frontend" in result.stderr)
    assert "退出普通应用发布" in result.stderr


@pytest.mark.parametrize(
    "asset", ["postgres/01-create-databases.sh", "milvus/embedEtcd.yaml", "milvus/user.yaml"]
)
def test_changed_infrastructure_mount_asset_is_rejected(release, asset):
    result = release["run"](*compose_case(release, asset=asset))
    assert result.returncode != 0 and asset in result.stderr


def symlink_case(release):
    """候选 Compose 是符号链接：candidate-deploy 里留着没改的资产副本，compose.alias.yaml 指向
    elsewhere/compose.yaml（定义相同），Postgres 初始化脚本的改动只在 elsewhere 里。返回 compose-diff
    的参数（候选是别名路径）和真实目录。"""
    args = compose_case(release)
    candidate = release["tmp"] / "candidate-deploy"
    real = release["tmp"] / "elsewhere"
    shutil.copytree(candidate, real)
    (candidate / "compose.yaml").unlink()
    alias = candidate / "compose.alias.yaml"
    alias.symlink_to(real / "compose.yaml")
    (real / "postgres" / "01-create-databases.sh").write_text("changed\n")
    state = json.loads(release["state"].read_text())
    state["compose_config"]["elsewhere"] = RENDER  # 解析符号链接之后渲染的是真实文件
    release["state"].write_text(json.dumps(state))
    index = args.index("--candidate") + 1
    return args[:index] + (alias,) + args[index + 1 :], real


def test_symlinked_candidate_compose_is_checked_against_the_real_files_assets(release):
    """快照登记（create_snapshot）先解析符号链接、再从真实文件所在目录复制资产；比较必须核对同一处，
    否则别名目录里没改的副本会让挂载文件的变化绕过去。"""
    args, real = symlink_case(release)
    result = release["run"](*args)
    assert result.returncode != 0
    assert "postgres/01-create-databases.sh" in result.stderr and "退出普通应用发布" in result.stderr
    shutil.copy2(release["source"] / "postgres/01-create-databases.sh", real / "postgres/01-create-databases.sh")
    assert release["run"](*args).returncode == 0  # 真实目录里的资产没改：通过


def test_snapshot_registers_the_files_behind_a_symlinked_compose(release):
    """这条不变量是上一条测试的前提：登记快照时，Compose 文件和相对资产都取符号链接指向的那一份。"""
    release["build"]()
    candidate = release["tmp"] / "candidate-deploy"
    real = release["tmp"] / "elsewhere"
    for name in FILES:
        (real / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(release["source"] / name, real / name)
    (real / "postgres/01-create-databases.sh").write_text("changed\n")
    candidate.mkdir()
    alias = candidate / "compose.alias.yaml"
    alias.symlink_to(real / "compose.yaml")
    shutil.copy2(release["source"] / "postgres/01-create-databases.sh", candidate / "postgres-x")  # 别名目录里的副本
    result = release["run"](
        "snapshot", "--release-id", "R1", "--source-sha", SHA, "--candidate", release["candidate"],
        "--compose-file", alias, "--env-file", release["env_file"], "--releases-dir", release["tmp"] / "releases",
    )
    assert result.returncode == 0, result.stderr
    assert (release["target"] / "postgres/01-create-databases.sh").read_text() == "changed\n"
    assert (release["target"] / "compose.yaml").read_bytes() == (real / "compose.yaml").read_bytes()


def test_failed_compose_render_is_rejected_without_echoing_output(release):
    args = compose_case(release)
    state = json.loads(release["state"].read_text())
    del state["compose_config"]["candidate-deploy"]
    state["render_leak"] = "SECRET=must-not-copy"
    release["state"].write_text(json.dumps(state))
    result = release["run"](*args)
    assert result.returncode != 0 and "Compose 配置渲染失败" in result.stderr
    assert "must-not-copy" not in result.stdout + result.stderr


@pytest.mark.skipif(not real_compose_available(), reason="本机没有支持三个规范化开关的 docker compose")
class TestComposeDiffWithRealCompose:
    """用真实的 docker compose config 渲染部署配置（哑值 env），不创建任何容器。"""

    @pytest.fixture
    def deploy_root(self, tmp_path):
        root = tmp_path / "deploy"
        for name in FILES:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO_ROOT / "deploy" / name, root / name)
        env_file = tmp_path / "deploy.env"
        env_file.write_text(
            "POSTGRES_IMAGE=p@1\nNEO4J_IMAGE=n@1\nMILVUS_IMAGE=m@1\nATTU_IMAGE=a@1\n"
            "POSTGRES_USER=u\nPOSTGRES_PASSWORD=must-not-render\nNEO4J_PASSWORD=must-not-render\n"
            "METAWEAVE_IMAGE=insightweave/metaweave:R1\nNL2SQL_IMAGE=insightweave/nl2sql:R1\n"
            "FRONTEND_IMAGE=insightweave/frontend:R1\n"
            "METAWEAVE_ENV_FILE=/x/config/metaweave.env\nNL2SQL_ENV_FILE=/x/config/nl2sql.env\n"
            "DEPLOY_CONTROL_DIR=/x/control\n"
        )
        current = root / "current"
        candidate = root / "candidate"
        for target in (current, candidate):
            shutil.copytree(root, target, ignore=shutil.ignore_patterns("current", "candidate"))
        # 已登记的快照清单：挂载资产以文件哈希登记
        (current / "manifest.json").write_text(
            json.dumps(
                {"config_hashes": {name: hashlib.sha256((current / name).read_bytes()).hexdigest() for name in FILES}}
            )
        )
        return root, current, candidate, env_file

    def difference(self, deploy_root, candidate=None):
        """candidate：实际指定的候选 Compose 文件；缺省是候选目录里的 compose.yaml。"""
        _, current, default, env_file = deploy_root
        spec = importlib.util.spec_from_file_location("m17_manifest", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.compose_changes(current, candidate or default / "compose.yaml", env_file, "insightweave-local")

    def test_identical_files_in_different_directories_are_not_a_change(self, deploy_root):
        assert self.difference(deploy_root) == {"infra": [], "apps": [], "shared": [], "assets": []}

    def test_comparison_reads_the_named_candidate_file_not_the_default_name(self, deploy_root):
        """候选 Compose 可以不叫 compose.yaml：比较读的是指定的那个文件，挂载资产仍按它所在的目录核对。"""
        _, current, candidate, _ = deploy_root
        named = candidate / "compose.other.yaml"
        text = (candidate / "compose.yaml").read_text(encoding="utf-8")
        named.write_text(text.replace("max-size: 10m", "max-size: 20m"), encoding="utf-8")
        assert self.difference(deploy_root) == {"infra": [], "apps": [], "shared": [], "assets": []}
        difference = self.difference(deploy_root, named)
        assert set(difference["infra"]) == {"postgres", "neo4j", "milvus", "attu"} and difference["shared"] == ["x-logging"]
        (candidate / "milvus" / "user.yaml").write_text("changed\n", encoding="utf-8")
        assert self.difference(deploy_root, named)["assets"] == ["milvus/user.yaml"]

    def test_symlinked_candidate_compose_is_checked_against_the_real_files_assets(self, deploy_root):
        """候选 Compose 是符号链接：定义相同，挂载资产的改动只在它指向的目录里。"""
        _, current, candidate, _ = deploy_root
        real = deploy_root[0].parent / "elsewhere"
        shutil.copytree(candidate, real)
        (candidate / "compose.yaml").unlink()
        alias = candidate / "compose.alias.yaml"
        alias.symlink_to(real / "compose.yaml")
        original = (real / "postgres" / "01-create-databases.sh").read_bytes()
        (real / "postgres" / "01-create-databases.sh").write_text("changed\n", encoding="utf-8")
        difference = self.difference(deploy_root, alias)
        assert difference["assets"] == ["postgres/01-create-databases.sh"]
        assert difference["infra"] == [] and difference["shared"] == [] and difference["apps"] == []
        (real / "postgres" / "01-create-databases.sh").write_bytes(original)
        assert self.difference(deploy_root, alias) == {"infra": [], "apps": [], "shared": [], "assets": []}

    def test_comment_and_layout_changes_are_not_a_change(self, deploy_root):
        compose = deploy_root[2] / "compose.yaml"
        text = compose.read_text(encoding="utf-8")
        compose.write_text("# 只多了一条注释\n\n" + text.replace("    platform: linux/amd64\n", "    platform : linux/amd64\n", 1), encoding="utf-8")
        assert self.difference(deploy_root) == {"infra": [], "apps": [], "shared": [], "assets": []}

    def test_x_logging_change_reaches_infrastructure_and_is_rejected(self, deploy_root):
        """x-logging 由七个服务共用：改它等于改了四个基础服务的定义。"""
        compose = deploy_root[2] / "compose.yaml"
        text = compose.read_text(encoding="utf-8")
        assert "max-size: 10m" in text
        compose.write_text(text.replace("max-size: 10m", "max-size: 20m"), encoding="utf-8")
        difference = self.difference(deploy_root)
        assert set(difference["infra"]) == {"postgres", "neo4j", "milvus", "attu"}
        assert set(difference["apps"]) == {"metaweave", "nl2sql", "frontend"}
        # 渲染结果保留扩展字段本身，日志里会同时列出 x-logging
        assert difference["shared"] == ["x-logging"] and difference["assets"] == []

    def test_application_service_change_is_allowed(self, deploy_root):
        compose = deploy_root[2] / "compose.yaml"
        text = compose.read_text(encoding="utf-8")
        head, _, tail = text.partition("  metaweave:\n")
        before, separator, rest = tail.partition("    mem_limit: 2g\n")
        assert separator
        compose.write_text(
            head + "  metaweave:\n" + before + "    mem_limit: 3g\n" + rest, encoding="utf-8"
        )
        assert self.difference(deploy_root) == {"infra": [], "apps": ["metaweave"], "shared": [], "assets": []}

    def test_postgres_mounted_script_change_is_rejected(self, deploy_root):
        script = deploy_root[2] / "postgres" / "01-create-databases.sh"
        script.write_text(script.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
        difference = self.difference(deploy_root)
        assert difference["assets"] == ["postgres/01-create-databases.sh"] and difference["infra"] == []

    def test_milvus_config_change_is_rejected(self, deploy_root):
        config = deploy_root[2] / "milvus" / "user.yaml"
        config.write_text(config.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
        assert self.difference(deploy_root)["assets"] == ["milvus/user.yaml"]

    def test_postgres_service_change_is_rejected(self, deploy_root):
        compose = deploy_root[2] / "compose.yaml"
        text = compose.read_text(encoding="utf-8")
        compose.write_text(text.replace("    mem_limit: 2g\n", "    mem_limit: 4g\n", 1), encoding="utf-8")
        assert self.difference(deploy_root)["infra"] == ["postgres"]

    def test_candidate_that_cannot_be_rendered_is_rejected(self, deploy_root):
        (deploy_root[2] / "compose.yaml").write_text("services: [broken\n", encoding="utf-8")
        with pytest.raises(ValueError, match="Compose 配置渲染失败"):
            self.difference(deploy_root)

    def test_rendered_definitions_keep_secrets_unexpanded(self, deploy_root):
        _, current, _, env_file = deploy_root
        spec = importlib.util.spec_from_file_location("m17_render", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        rendered = json.dumps(module.compose_config(current / "compose.yaml", env_file, "insightweave-local"))
        assert "must-not-render" not in rendered
        assert rendered.count('"image"') == 7 and "${POSTGRES_IMAGE}" in rendered
