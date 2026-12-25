import importlib.util
import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/dependency_read.py"
CLI = ["--compose-file", "/tmp/deploy/compose.yaml", "--env-file", "/tmp/deploy/deploy.env", "--project", "test"]


@pytest.fixture
def module():
    spec = importlib.util.spec_from_file_location("dependency_read", SCRIPT)
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


def args(**changes):
    values = {
        "compose_file": Path("/tmp/deploy/compose.yaml"),
        "env_file": Path("/tmp/deploy/deploy.env"),
        "project": "test",
        "database": "neo4j",
        "consumer": "nl2sql",
        "milvus_database": "project_vectors",
        "timeout": 60,
        "healthy_after": "2026-12-02T09:20:04+00:00",
        "baseline": "",
        "rebuilt": False,
    }
    values.update(changes)
    return SimpleNamespace(**values)


def readiness_payload(checked_at="2026-12-02T09:19:00+00:00"):
    return {
        "http": 503,
        "seconds": 1.2,
        "payload": {"data": {"checked_at": checked_at, "checks": [{"name": "rel_graph", "state": "pass"}]}},
    }


def recording_run(monkeypatch, stdout_for):
    """替身 subprocess.run：记录命令，按 stdout_for(命令) 给出输出。"""
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout_for(command), "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("DEPLOY_CONTROL_TOKEN", "dummy")
    return calls


def service_exercised(command):
    """docker compose … exec -T <服务> <客户端 …> 里被 exec 的服务名。"""
    return command[command.index("exec") + 2]


def source(source_id: str, *, active: bool = True, published: str | None = "2098-01-01T00:00:00+00:00") -> dict:
    """MetaWeave 数据源列表里的一项（只列这里用到的字段）。"""
    return {"source_id": source_id, "is_active": active, "last_published_at": published}


def registry_with(*sources):
    return json.dumps({"items": list(sources)}) + "\n200 0.01"


def test_stale_readiness_cannot_pass_as_post_switch_evidence(module, monkeypatch):
    def request(_args, url, **kwargs):
        if url.endswith("/api/data-sources"):
            return {"http": 200, "seconds": 0.1, "payload": {"items": [source("db_real")]}}
        return readiness_payload()

    monkeypatch.setattr(module, "request", request)
    with pytest.raises(ValueError, match="checked_at"):
        module.read(args())


def test_readiness_goes_to_a_source_usable_for_verification(module, monkeypatch):
    requests = []

    def request(_args, url, **kwargs):
        requests.append((kwargs["via"], url))
        if url.endswith("/api/data-sources"):
            # 登记表正常包含停用的源和还没有发布记录的源，它们都不能用来证明读取
            items = [source("db_old", active=False), source("db_new", published=None), source("db_real")]
            return {"http": 200, "seconds": 0.1, "payload": {"items": items}}
        return readiness_payload("2026-12-02T09:21:00+00:00")

    monkeypatch.setattr(module, "request", request)
    module.read(args())
    # 数据源登记表在 MetaWeave，从 NL2SQL 容器经应用网络读；readiness 是 NL2SQL 自己的入口。都不经过前端
    assert requests == [
        ("nl2sql", "http://metaweave:8001/api/data-sources"),
        ("nl2sql", "/api/v2/sources/db_real/readiness"),
    ]


def test_failed_first_request_is_not_retried(module, monkeypatch):
    calls = recording_run(monkeypatch, lambda command: "{}\n503 0.01")
    with pytest.raises(ValueError):
        module.read(args(database="postgres", healthy_after=""))
    assert len(calls) == 1


# ---------------------------------------------------------------- 读取落在真实消费者自己的容器里


@pytest.mark.parametrize(
    ("database", "consumer", "requests"),
    [
        ("postgres", "metaweave", ["http://127.0.0.1:8001/api/data-sources"]),
        ("postgres", "nl2sql", ["http://127.0.0.1:8008/api/v2/sessions?limit=1"]),
        (
            "neo4j",
            "nl2sql",
            [
                "http://metaweave:8001/api/data-sources",
                "http://127.0.0.1:8008/api/v2/sources/db_src_1/readiness",
            ],
        ),
    ],
)
def test_requests_run_inside_the_real_consumer_container_with_curl(module, monkeypatch, database, consumer, requests):
    """数据库发布时前端可能还没启动：依赖读取不经过前端，在消费者自己的容器里用 curl 访问它自己的入口。"""

    def stdout_for(command):
        if "/api/data-sources" in command[-1] and "metaweave:8001" in command[-1]:
            return registry_with(source("db_src_1"))
        if "/readiness" in command[-1]:
            return (
                '{"data":{"checked_at":"2099-01-01T00:00:00+00:00","checks":'
                '[{"name":"rel_graph","state":"pass"},{"name":"table_schema","state":"pass"}]}}\n503 1.0'
            )
        if "/api/v2/sessions" in command[-1]:
            return '{"data":{"total_all":0}}\n200 0.01'
        return '{"items":[]}\n200 0.01'

    calls = recording_run(monkeypatch, stdout_for)
    module.read(
        args(database=database, consumer=consumer, healthy_after="" if database == "postgres" else args().healthy_after)
    )
    assert [command[-1] for command in calls] == requests
    assert {service_exercised(command) for command in calls} == {consumer}
    assert all("curl" in command and "frontend" not in command for command in calls)


def test_attu_requests_use_node_inside_the_attu_container(module, monkeypatch, tmp_path):
    """Attu 镜像里没有 curl，只有 Node：请求在 Attu 容器里用 Node 访问它自己的入口。"""
    baseline = tmp_path / "attu.json"
    baseline.write_text(json.dumps({"client_id": "client", "names": ["known"]}))
    calls = recording_run(monkeypatch, lambda command: '{"data":["known"]}\n200 0.01')
    result = module.read(args(database="milvus", consumer="attu", baseline=str(baseline), healthy_after=""))
    (command,) = calls
    assert service_exercised(command) == "attu" and "curl" not in command
    assert command[command.index("-e") + 1] == module.NODE_REQUEST
    assert command[-5:] == [
        "GET",
        "http://127.0.0.1:3000/api/v1/collections/names",
        json.dumps({"X-InsightWeave-Deploy-Token": "dummy", "milvus-client-id": "client"}),
        "",
        "60",
    ]
    assert result["http"] == 200


SEEN: list = []  # 本机临时服务收到的请求：(方法, 路径, 请求头, 正文)


class _Handler(BaseHTTPRequestHandler):
    """本机临时 HTTP 服务：记下收到的请求，/missing 以外的路径返回 200。"""

    def _respond(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode() if length else ""
        SEEN.append((self.command, self.path, dict(self.headers), body))
        payload = json.dumps({"ok": True}).encode()
        self.send_response(404 if self.path == "/missing" else 200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = _respond

    def log_message(self, format, *args):
        pass


def test_node_request_reports_status_body_and_time_like_curl(module):
    """Node 这段脚本真的执行一次（本机 node，不经过 Docker）：方法、头、正文送到对端，输出与 curl 的写法一致。"""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"

    def run(*values):
        return subprocess.run(
            ["node", "-e", module.NODE_REQUEST, *values], capture_output=True, text=True, check=False, timeout=20
        )

    SEEN.clear()
    try:
        posted = run("POST", f"{base}/connect", json.dumps({"X-InsightWeave-Deploy-Token": "t0k"}), '{"a":1}', "5")
        assert posted.returncode == 0, posted.stderr
        status, seconds = posted.stdout.strip().rsplit("\n", 1)[1].split()
        assert posted.stdout.startswith('{"ok": true}\n') and status == "200" and 0 <= float(seconds) < 5
        assert SEEN[-1][:2] == ("POST", "/connect")
        assert SEEN[-1][2]["X-InsightWeave-Deploy-Token"] == "t0k" and SEEN[-1][3] == '{"a":1}'
        got = run("GET", f"{base}/names", json.dumps({"milvus-client-id": "c"}), "", "5")
        assert got.stdout.startswith('{"ok": true}\n200 ') and SEEN[-1][:2] == ("GET", "/names")
        assert SEEN[-1][2]["milvus-client-id"] == "c"
        missing = run("GET", f"{base}/missing", "{}", "", "5")
        assert missing.returncode == 0 and missing.stdout.startswith('{"ok": true}\n404 ')
    finally:
        server.shutdown()
        server.server_close()
    refused = run("GET", f"{base}/names", "{}", "", "2")
    assert refused.returncode != 0 and refused.stdout == ""  # 连不上：非零退出，没有可解析的输出

# ---------------------------------------------------------------- 空业务数据与不适合验证的源

PASSING_CHECKS = ({"name": "rel_graph", "state": "pass"}, {"name": "table_schema", "state": "pass"})
# readiness 对停用的源、没有成功且当前发布记录的源会提前返回：目标数据库没有被读，检查项里也就没有它
EARLY_RETURN_CHECKS = (
    {"name": "registry", "required": True, "state": "pass"},
    {"name": "publish_records", "required": True, "state": "fail", "error_code": "knowledge_missing"},
)


def readiness_stdout(checks=PASSING_CHECKS, *, code=200, checked_at="2099-01-01T00:00:00+00:00"):
    return json.dumps({"data": {"checked_at": checked_at, "checks": list(checks)}}) + f"\n{code} 1.0"


def registry_stdout_for(registry, readiness):
    """按命令给出登记表与 readiness 的响应；readiness 是按源区分的字典，或所有源共用的一个响应。"""

    def stdout_for(command):
        if "/api/data-sources" in command[-1]:
            return registry
        source_id = command[-1].rsplit("/", 2)[-2]
        return readiness[source_id] if isinstance(readiness, dict) else readiness

    return stdout_for


PROBE = ["usable-source", *CLI]


def test_usable_source_probe_rejects_a_source_with_only_failed_publishes(module, monkeypatch, capsys):
    """进入维护前的探测：列表里一条活跃、有过发布运行的源，但只有失败的发布。列表里的 last_published_at 只说明
    有过发布运行；readiness 在读目标数据库之前就以 knowledge_missing 返回，它不能证明保留的 NL2SQL 能读取。"""
    calls = recording_run(
        monkeypatch,
        registry_stdout_for(registry_with(source("db_failed_publish")), {"db_failed_publish": readiness_stdout(EARLY_RETURN_CHECKS, code=503)}),
    )
    assert module.main(PROBE) == 0
    assert capsys.readouterr().out.strip() == (
        "unusable db_failed_publish（readiness 对这个数据源提前返回，没有读取目标数据库）"
    )
    assert len(calls) == 2  # 登记表一次，readiness 一次；没有别的源可试


def test_usable_source_probe_moves_on_to_a_source_that_really_reads_the_database(module, monkeypatch, capsys):
    calls = recording_run(
        monkeypatch,
        registry_stdout_for(
            # 停用的和没有发布运行的直接跳过；有过发布运行但 readiness 读不到目标库的换下一个
            registry_with(source("db_old", active=False), source("db_new", published=None), source("db_failed_publish"), source("db_real")),
            {"db_failed_publish": readiness_stdout(EARLY_RETURN_CHECKS), "db_real": readiness_stdout()},
        ),
    )
    assert module.main(PROBE) == 0
    assert capsys.readouterr().out.strip() == "usable db_real"
    assert [command[-1].rsplit("/", 2)[-2] for command in calls[1:]] == ["db_failed_publish", "db_real"]


def test_usable_source_probe_reports_when_no_registered_source_can_be_tried(module, monkeypatch, capsys):
    recording_run(monkeypatch, lambda command: registry_with())
    assert module.main(PROBE) == 0
    assert capsys.readouterr().out.strip() == "unusable 没有活跃且有发布记录的已登记数据源"


def test_usable_source_probe_does_not_require_a_fresh_result(module, monkeypatch, capsys):
    """探测只问“现在读得到目标数据库吗”，结果是不是刚产生的无所谓；切换后的首次读取才要求新鲜。"""
    recording_run(
        monkeypatch,
        registry_stdout_for(registry_with(source("db_src_1")), readiness_stdout(checked_at="2020-01-01T00:00:00+00:00")),
    )
    assert module.main(PROBE) == 0
    assert capsys.readouterr().out.strip() == "usable db_src_1"


def test_usable_source_probe_treats_an_unreadable_database_as_not_provable(module, monkeypatch, capsys):
    """目标数据库现在就读不到：保留无法证明，判为不可用（联动重建），不换源重试。"""
    failing = readiness_stdout(({"name": "registry", "state": "pass"}, {"name": "rel_graph", "state": "fail"}))
    calls = recording_run(
        monkeypatch, registry_stdout_for(registry_with(source("db_src_1"), source("db_src_2")), failing)
    )
    assert module.main(PROBE) == 0
    assert capsys.readouterr().out.strip() == "unusable db_src_1（readiness 的 rel_graph 未通过）"
    assert len(calls) == 2


def test_usable_source_probe_fails_when_the_registry_cannot_be_read(module, monkeypatch, capsys):
    recording_run(monkeypatch, lambda command: "{}\n500 0.01")
    assert module.main(PROBE) == 1
    assert capsys.readouterr().out.strip() == ""


# ---- 本次已重建的 NL2SQL：只在新容器里核对，不看登记数据


@pytest.mark.parametrize("registry", [registry_with(source("db_src_1")), registry_with(), "{}\n500 0.01"])
def test_rebuilt_nl2sql_is_checked_in_its_new_container_whatever_the_registry_says(module, monkeypatch, registry):
    """已重建的 NL2SQL 不因登记数据、发布记录或 embedding 可用性被阻断：
    只在它的新容器里用镜像内已有的只读检查器核对目标库，登记表读与不读都不影响。"""
    calls = recording_run(monkeypatch, lambda command: registry)
    result = module.read(args(database="milvus", rebuilt=True))
    (checker,) = calls
    assert service_exercised(checker) == "nl2sql"
    assert checker[-3:] == ["python", "-c", module.CHECKER.format(database="milvus")]
    assert "build_default_infra_checkers" in checker[-1] and "['milvus']()" in checker[-1]
    assert result["exec"] is True


def test_failed_check_inside_the_new_container_is_not_a_success(module, monkeypatch):
    monkeypatch.setattr(
        subprocess, "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 1, "", "milvus: unavailable"),
    )
    monkeypatch.setenv("DEPLOY_CONTROL_TOKEN", "dummy")
    with pytest.raises(ValueError, match="新容器内"):
        module.read(args(database="milvus", rebuilt=True))


# ---- 保留的 NL2SQL：只在可用于读取验证的源上走它自己的 readiness，且结果必须是这次切换之后的真实读取


def test_retained_nl2sql_cannot_pass_when_no_source_is_registered(module, monkeypatch):
    """没有已登记的数据源时 readiness 无从调用：保留的旧进程不能因此算作读取成功。"""
    calls = recording_run(monkeypatch, lambda command: registry_with())
    with pytest.raises(ValueError, match="应联动重建"):
        module.read(args())
    assert len(calls) == 1


def test_retained_nl2sql_fails_when_every_registered_source_is_unusable(module, monkeypatch):
    """只有停用的源、或还没有发布记录的源：readiness 对它们提前返回，连目标库都不读，不能拿来证明保留的进程能读取。"""
    calls = recording_run(
        monkeypatch, lambda command: registry_with(source("db_old", active=False), source("db_new", published=None))
    )
    with pytest.raises(ValueError, match="应联动重建"):
        module.read(args())
    assert len(calls) == 1  # 没有对不适用的源发 readiness


def test_retained_nl2sql_moves_on_when_readiness_returns_before_reading_the_database(module, monkeypatch):
    """列表里的发布时间只是最近一次发布运行的创建时间，成功与否由 readiness 判定：
    这个源没有成功且当前的发布记录，就换下一个活跃且有发布记录的源。"""
    calls = recording_run(
        monkeypatch,
        registry_stdout_for(
            registry_with(source("db_failed_publish"), source("db_real")),
            {"db_failed_publish": readiness_stdout(EARLY_RETURN_CHECKS), "db_real": readiness_stdout()},
        ),
    )
    result = module.read(args())
    assert [command[-1] for command in calls[1:]] == [
        "http://127.0.0.1:8008/api/v2/sources/db_failed_publish/readiness",
        "http://127.0.0.1:8008/api/v2/sources/db_real/readiness",
    ]
    assert result["http"] == 200


def test_retained_nl2sql_moves_on_when_readiness_rejects_the_source(module, monkeypatch):
    calls = recording_run(
        monkeypatch,
        registry_stdout_for(
            registry_with(source("db_gone"), source("db_real")),
            {"db_gone": '{"code":409,"message":"登记源已停用"}\n409 0.01', "db_real": readiness_stdout()},
        ),
    )
    module.read(args())
    assert [command[-1].rsplit("/", 2)[-2] for command in calls[1:]] == ["db_gone", "db_real"]


def test_target_database_failure_is_not_masked_by_trying_another_source(module, monkeypatch):
    failing = readiness_stdout(({"name": "registry", "state": "pass"}, {"name": "rel_graph", "state": "fail"}))
    calls = recording_run(
        monkeypatch, registry_stdout_for(registry_with(source("db_src_1"), source("db_src_2")), failing)
    )
    with pytest.raises(ValueError, match="rel_graph 未通过"):
        module.read(args())
    assert len(calls) == 2  # 目标库这一步已经做过而且没通过：真实的依赖故障，不换源


def test_stale_result_is_not_masked_by_trying_another_source(module, monkeypatch):
    stale = readiness_stdout(checked_at="2026-12-02T09:19:00+00:00")
    calls = recording_run(
        monkeypatch, registry_stdout_for(registry_with(source("db_src_1"), source("db_src_2")), stale)
    )
    with pytest.raises(ValueError, match="checked_at"):
        module.read(args())
    assert len(calls) == 2  # 结果不新鲜是证据不足，换一个源也补不上


def test_source_registry_read_failure_is_rejected_for_a_retained_consumer(module, monkeypatch):
    recording_run(monkeypatch, lambda command: "{}\n500 0.01")
    with pytest.raises(ValueError, match="已登记的数据源"):
        module.read(args())


def test_failing_readiness_check_is_rejected(module, monkeypatch):
    calls = recording_run(
        monkeypatch,
        registry_stdout_for(
            registry_with(source("db_src_1")),
            readiness_stdout(({"name": "registry", "state": "pass"}, {"name": "table_schema", "state": "fail"})),
        ),
    )
    with pytest.raises(ValueError, match="table_schema 未通过"):
        module.read(args(database="milvus"))
    assert len(calls) == 2


# ---- Attu


def test_retained_attu_with_an_empty_baseline_cannot_pass(module, monkeypatch, tmp_path):
    """空列表证明不了旧连接还在读目标库：Attu 对未知的 clientId 也返回空列表。保留的旧 Attu 不能据此通过。"""
    baseline = tmp_path / "attu.json"
    baseline.write_text(json.dumps({"client_id": "client", "names": []}))
    calls = recording_run(monkeypatch, lambda command: '{"data":[]}\n200 0.01')
    with pytest.raises(ValueError, match="应联动重建"):
        module.read(args(database="milvus", consumer="attu", baseline=str(baseline), healthy_after=""))
    assert calls == []  # 没有拿这个空结果去比对


def test_rebuilt_attu_accepts_an_empty_collection_list(module, monkeypatch, tmp_path):
    """重建后的 Attu 重新建立了连接：正常的空集合列表可以通过，业务库为空不阻断更新。"""
    baseline = tmp_path / "attu.json"
    baseline.write_text(json.dumps({"client_id": "client", "names": []}))
    recording_run(monkeypatch, lambda command: '{"data":[]}\n200 0.01')
    result = module.read(
        args(database="milvus", consumer="attu", baseline=str(baseline), healthy_after="", rebuilt=True)
    )
    assert result["http"] == 200


@pytest.mark.parametrize(("before", "after"), [(["known"], []), ([], ["new"]), ([], None), ([], ["x", "y"])])
def test_attu_still_rejects_a_result_different_from_the_baseline(module, monkeypatch, tmp_path, before, after):
    baseline = tmp_path / "attu.json"
    baseline.write_text(json.dumps({"client_id": "client", "names": before}))
    recording_run(monkeypatch, lambda command: json.dumps({"data": after}) + "\n200 0.01")
    with pytest.raises(ValueError, match="基线"):
        module.read(args(database="milvus", consumer="attu", baseline=str(baseline), healthy_after=""))


def test_attu_baseline_is_prepared_through_node_in_the_attu_container(module, monkeypatch, tmp_path):
    baseline = tmp_path / "attu.json"
    calls = recording_run(
        monkeypatch,
        lambda command: (
            '{"data":{"clientId":"cid"}}\n200 0.01' if "/milvus/connect" in command[-4] else '{"data":["known"]}\n200 0.01'
        ),
    )
    state = module.prepare_attu(args(database="milvus", consumer="attu", baseline=str(baseline), healthy_after=""))
    assert state == "nonempty"
    connect, names = calls
    assert {service_exercised(connect), service_exercised(names)} == {"attu"}
    assert connect[-5] == "POST" and connect[-4] == "http://127.0.0.1:3000/api/v1/milvus/connect"
    assert json.loads(connect[-2]) == {"address": "milvus:19530", "username": "", "password": "", "database": "project_vectors"}
    assert json.loads(baseline.read_text()) == {"client_id": "cid", "names": ["known"]}


@pytest.mark.parametrize(("names", "state"), [('{"data":[]}', "empty"), ('{"data":["known"]}', "nonempty")])
def test_prepare_attu_reports_whether_the_old_connection_is_proven(module, monkeypatch, capsys, tmp_path, names, state):
    """基线采集把列表是否为空报告给发布脚本：空列表时旧连接无法由列表证明，由脚本把 Attu 并入联动。"""
    recording_run(
        monkeypatch,
        lambda command: (
            '{"data":{"clientId":"cid"}}\n200 0.01' if "/milvus/connect" in command[-4] else names + "\n200 0.01"
        ),
    )
    baseline = tmp_path / "attu.json"
    assert module.main(["prepare-attu", *CLI, "--baseline", str(baseline), "--milvus-database", "project_vectors"]) == 0
    assert capsys.readouterr().out.strip() == state and baseline.exists()


def test_attu_baseline_still_requires_a_successful_connect_and_read(module, monkeypatch, tmp_path):
    baseline = tmp_path / "attu.json"
    calls = recording_run(
        monkeypatch,
        lambda command: '{"data":{}}\n200 0.01' if "/milvus/connect" in command[-4] else '{"data":null}\n500 0.01',
    )
    with pytest.raises(ValueError):
        module.prepare_attu(args(database="milvus", consumer="attu", baseline=str(baseline), healthy_after=""))
    assert not baseline.exists() and len(calls) == 1


def test_prepare_attu_rejects_a_missing_database_before_connecting(module, monkeypatch, tmp_path):
    def unexpected_request(*_args, **_kwargs):
        pytest.fail("开始连接之前应确认 Milvus 库名")

    monkeypatch.setattr(module, "request", unexpected_request)
    baseline = tmp_path / "attu.json"
    assert module.main(["prepare-attu", *CLI, "--baseline", str(baseline)]) == 1
    assert not baseline.exists()


def test_metaweave_uses_its_container_client_for_rebuilt_dependencies(module, monkeypatch):
    calls = recording_run(monkeypatch, lambda command: "ok\n")
    for database, client_name in (("neo4j", "Neo4jConnectionManager"), ("milvus", "MilvusClient")):
        result = module.read(args(database=database, consumer="metaweave", healthy_after=""))
        assert result["exec"] is True and client_name in calls[-1][-1]
    assert {service_exercised(command) for command in calls} == {"metaweave"}
