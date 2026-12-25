"""发布后依赖首次读取检查；只执行一次真实请求，不重试、不打印响应体或凭据。

读取不经过前端：数据库发布时前端可能尚未启动。请求在真实消费者自己的容器里发出，访问它自己的 HTTP 入口
（两个后端镜像里有 curl，Attu 镜像只有 Node）。数据源登记表在 MetaWeave，从发起读取的容器经应用网络访问。
"""

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

TOKEN_HEADER = "X-InsightWeave-Deploy-Token"
# 发请求的容器里用哪个客户端，以及这个服务自己的入口
CLIENTS = {
    "metaweave": ("curl", "http://127.0.0.1:8001"),
    "nl2sql": ("curl", "http://127.0.0.1:8008"),
    "attu": ("node", "http://127.0.0.1:3000"),
}
# Attu 镜像里没有 curl/wget：这段脚本在容器里用 Node 发一次请求，按 curl --write-out 的写法输出
# “响应体\\n状态码 耗时”，解析与 curl 相同。参数依次是方法、地址、请求头（JSON）、正文、超时秒数。
NODE_REQUEST = """const http = require("node:http");
const [method, url, headers, body, timeout] = process.argv.slice(1);
const started = Date.now();
const request = http.request(
  url,
  { method, headers: JSON.parse(headers), timeout: Number(timeout) * 1000 },
  (response) => {
    let data = "";
    response.setEncoding("utf8");
    response.on("data", (chunk) => { data += chunk; });
    response.on("end", () => {
      process.stdout.write(data + "\\n" + response.statusCode + " " + (Date.now() - started) / 1000);
    });
  },
);
request.on("timeout", () => request.destroy(new Error("timeout")));
request.on("error", () => process.exit(1));
request.end(body || undefined);
"""
# 没有已登记的数据源时 readiness 无从调用：重建后的新容器里，用镜像内已有的只读检查器核对目标库
CHECKER = (
    "from deploy.scripts.smoke import build_default_infra_checkers; "
    "build_default_infra_checkers()[{database!r}]()"
)


def compose_arguments(args) -> list[str]:
    return shlex.split(os.environ.get("DOCKER_BIN", "docker --context default")) + [
        "compose", "--project-directory", str(Path(args.compose_file).resolve().parent),
        "-f", str(Path(args.compose_file).resolve()), "--env-file", str(args.env_file),
        "--project-name", args.project,
    ]


def http_command(args, via: str, method: str, url: str, headers: dict[str, str], body: str | None) -> list[str]:
    """在 via 这个服务的容器里发一次 HTTP 请求的命令行；url 是完整地址。"""
    token = os.environ.get("DEPLOY_CONTROL_TOKEN", "")
    if not token:
        raise ValueError("缺少 DEPLOY_CONTROL_TOKEN")
    headers = {TOKEN_HEADER: token, **headers}
    client, _ = CLIENTS[via]
    if client == "curl":
        command = compose_arguments(args) + [
            "exec", "-T", via, "curl", "--silent", "--output", "-", "--write-out",
            "\n%{http_code} %{time_total}", "--noproxy", "*", "--max-time", str(args.timeout), "--request", method,
        ]
        for name, value in headers.items():
            command += ["--header", f"{name}: {value}"]
        command += ["--data", body] if body is not None else []
        return command + [url]
    return compose_arguments(args) + [
        "exec", "-T", via, "/usr/local/bin/node", "-e", NODE_REQUEST,
        method, url, json.dumps(headers), body or "", str(args.timeout),
    ]


def request(
    args, url: str, *, via: str, method: str = "GET", headers: dict[str, str] | None = None, body: str | None = None
) -> dict:
    if not url.startswith("http://"):
        url = CLIENTS[via][1] + url  # 相对路径是 via 这个服务自己的入口
    command = http_command(args, via, method, url, headers or {}, body)
    # compose exec -T 仍会读 stdin。发布脚本有自己的消费者列表要从这个输入继续读取。
    result = subprocess.run(
        command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=args.timeout + 20, check=False
    )
    response_body, _, tail = result.stdout.strip().rpartition("\n")
    parts = tail.split()
    code = int(parts[0]) if parts and parts[0].isdigit() else 0
    seconds = float(parts[1]) if len(parts) > 1 else None
    if result.returncode or seconds is None or seconds > args.timeout:
        raise ValueError(f"请求失败或超过 {args.timeout} 秒时限")
    try:
        payload = json.loads(response_body) if response_body else None
    except ValueError as exc:
        raise ValueError("依赖读取响应不是 JSON") from exc
    return {"http": code, "seconds": seconds, "payload": payload}


def fresh(checked_at: str, healthy_after: str) -> bool:
    try:
        checked = datetime.fromisoformat(checked_at.replace("Z", "+00:00"))
        healthy = datetime.fromisoformat(healthy_after.replace("Z", "+00:00"))
    except ValueError:
        return False
    return checked >= healthy


# readiness 以这些检查项的这些错误码提前返回时，还没有读目标数据库：问题在数据源本身，可以换下一个源
SOURCE_UNUSABLE = {
    "registry": {"source_not_found", "source_inactive"},
    "publish_records": {"knowledge_missing"},
}


def readiness_problem(result: dict, database: str, healthy_after: str) -> tuple[str, bool] | None:
    """保留的 NL2SQL 进程对目标数据库的 readiness 有没有问题。

    返回 (问题, 是否只是这个数据源不适合读取验证)，没有问题时返回 None。只是数据源不适合（停用、不存在、
    没有成功且当前的发布记录）时可以换下一个源；目标数据库的检查项已经做过却没有通过、结果不新鲜、
    其他检查失败，都是真实的依赖故障或证据不足，不换源。
    """
    if result["http"] in (404, 409, 422):  # 源不存在、已停用、登记配置不合法：readiness 没有读目标数据库
        return "readiness 拒绝了这个数据源（不存在、已停用或登记配置不合法）", True
    data = result["payload"].get("data") if isinstance(result["payload"], dict) else None
    readiness = data.get("readiness") if isinstance(data, dict) and isinstance(data.get("readiness"), dict) else data
    items = (readiness or {}).get("checks") if isinstance(readiness, dict) else None
    checks = {item.get("name"): item for item in items if isinstance(item, dict)} if isinstance(items, list) else {}
    required = "rel_graph" if database == "neo4j" else "table_schema"
    if result["http"] not in (200, 503) or not fresh((readiness or {}).get("checked_at", ""), healthy_after):
        return "readiness 状态或 checked_at 不符合本次切换", False
    if (checks.get(required) or {}).get("state") == "pass":
        return None
    if required not in checks and any(
        (checks.get(name) or {}).get("state") == "fail" and (checks.get(name) or {}).get("error_code") in codes
        for name, codes in SOURCE_UNUSABLE.items()
    ):
        return "readiness 对这个数据源提前返回，没有读取目标数据库", True
    return f"readiness 的 {required} 未通过", False


METAWEAVE_READERS = {
    "neo4j": """from services.db.neo4j_connection import Neo4jConnectionManager
import os
manager = Neo4jConnectionManager({
    'uri': os.environ['NEO4J_URI'], 'user': os.environ['NEO4J_USER'],
    'password': os.environ['NEO4J_PASSWORD'], 'database': os.environ.get('NEO4J_DATABASE', 'neo4j'),
})
ok = manager.test_connection()
manager.close()
assert ok, 'Neo4j client read failed'
""",
    "milvus": """from services.vector_db.milvus_client import MilvusClient
import os
client = MilvusClient({
    'host': os.environ['MILVUS_HOST'], 'port': os.environ.get('MILVUS_PORT', '19530'),
    'database': os.environ.get('MILVUS_DATABASE', 'metaweave'),
})
ok = client.test_connection()
client.close()
assert ok, 'Milvus client read failed'
""",
}


def metaweave_read(args) -> dict:
    started = time.monotonic()
    command = compose_arguments(args) + [
        "exec", "-T", "metaweave", "python", "-c", METAWEAVE_READERS[args.database]
    ]
    result = subprocess.run(
        command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=args.timeout + 20, check=False
    )
    if result.returncode:
        raise ValueError(f"MetaWeave 容器内 {args.database} 客户端读取失败")
    return {"exec": True, "seconds": time.monotonic() - started}


def registered_sources(args, via: str = "metaweave") -> list:
    """MetaWeave 登记的数据源列表。空列表是正常的空业务数据；读不到登记表（HTTP 失败、契约不符）才报错。

    从别的服务容器里读取时经应用网络按服务名访问 MetaWeave。
    """
    result = request(args, "http://metaweave:8001/api/data-sources" if via != "metaweave" else "/api/data-sources", via=via)
    items = result["payload"].get("items") if isinstance(result["payload"], dict) else None
    if result["http"] != 200 or not isinstance(items, list):
        raise ValueError("读不到已登记的数据源")
    return items


def candidate_sources(items: list) -> list[str]:
    """可能可用于读取验证的已登记数据源：活跃、有过发布运行，最近发布的在前（发布时间相同的保持登记表里的顺序）。

    只是候选，不是可用的证明：列表里的 last_published_at 是最近一次发布运行的创建时间，不要求成功，
    而 NL2SQL 的 readiness 对没有成功且当前发布记录的源会在读目标数据库之前返回。能不能用由 readiness 的结果判定。
    """
    usable = [
        (str(item["last_published_at"]), str(item["source_id"]))
        for item in items
        if isinstance(item, dict) and item.get("source_id")
        and item.get("is_active") is True and item.get("last_published_at")
    ]
    return [source_id for _, source_id in sorted(usable, key=lambda entry: entry[0], reverse=True)]


BEGINNING = "1970-01-01T00:00:00+00:00"  # 任何 checked_at 都不早于它：只问现在读得到吗，不问结果新不新
KNOWLEDGE_DATABASES = ("neo4j", "milvus")  # NL2SQL 的知识库：readiness 里对应 rel_graph 和 table_schema 两个检查项


def container_read(args, service: str, database: str) -> dict:
    """在重建后的新容器里，用镜像内已有的只读检查器读取目标数据库。"""
    started = time.monotonic()
    command = compose_arguments(args) + ["exec", "-T", service, "python", "-c", CHECKER.format(database=database)]
    result = subprocess.run(
        command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=args.timeout + 20, check=False
    )
    if result.returncode:
        raise ValueError(f"{service} 新容器内读取 {database} 未通过")
    return {"exec": True, "database": database, "seconds": time.monotonic() - started}


def first_readable_source(
    args, databases: tuple[str, ...], healthy_after: str
) -> tuple[str | None, dict | None, list[str], bool]:
    """保留的 NL2SQL 进程经它自己的 readiness 读到了给定数据库时，返回 (那个数据源, readiness 的结果, [], False)。

    按候选顺序逐个调用 readiness，对每个数据库用同一个判定（readiness_problem）。只是数据源不适合验证
    （停用、不存在、没有成功且当前的发布记录，readiness 还没有读目标数据库）就换下一个；目标数据库的检查项
    已经做过却没有通过、结果不新鲜、其他检查失败，属于真实的依赖故障或证据不足，立即停止，不换源。
    没有可用的数据源时前两项为 None，第三项是沿途遇到的问题，第四项为 True 表示是因真实的失败或证据不足而停止。
    """
    candidates = candidate_sources(registered_sources(args, via="nl2sql"))
    problems = [] if candidates else ["没有活跃且有发布记录的已登记数据源"]
    for source_id in candidates:
        result = request(args, f"/api/v2/sources/{source_id}/readiness", via="nl2sql")
        problem = next(
            (found for found in (readiness_problem(result, database, healthy_after) for database in databases) if found is not None),
            None,
        )
        if problem is None:
            return source_id, result, [], False
        problems.append(f"{source_id}（{problem[0]}）")
        if not problem[1]:
            return None, None, problems, True
    return None, None, problems, False


def retained_readiness(args) -> dict:
    """保留的 NL2SQL 旧进程对目标数据库的真实读取：在第一个读到了目标数据库的候选源上，用它的 readiness 判定。

    结果是否新鲜由调用方保证（维护开始后等旧进程的成功结果缓存过期），这里核对 checked_at 不早于 healthy_after。
    能不能保留在进入维护之前已经用同一个判定探测过（usable-source）；这里是切换之后的那次真实读取。
    """
    source_id, result, problems, failed = first_readable_source(args, (args.database,), args.healthy_after)
    if source_id is None:
        if failed:
            raise ValueError("；".join(problems))
        raise ValueError("保留的 NL2SQL 无法经 readiness 证明能读取；应联动重建：" + "；".join(problems))
    return result


def read(args) -> dict:
    if args.consumer == "metaweave" and args.database == "postgres":
        result = request(args, "/api/data-sources", via="metaweave")
        items = result["payload"].get("items") if isinstance(result["payload"], dict) else None
        if result["http"] != 200 or not isinstance(items, list):
            raise ValueError("MetaWeave 数据源首次读取未通过")
    elif args.consumer == "metaweave":
        result = metaweave_read(args)
    elif args.consumer == "nl2sql" and args.database == "postgres":
        result = request(args, "/api/v2/sessions?limit=1", via="nl2sql")
        data = result["payload"].get("data") if isinstance(result["payload"], dict) else None
        if result["http"] != 200 or not isinstance(data, dict) or type(data.get("total_all")) is not int:
            raise ValueError("NL2SQL PostgreSQL 首次读取未通过")
    elif args.consumer == "nl2sql" and args.database in ("neo4j", "milvus"):
        if args.rebuilt:
            # 本次已重建的 NL2SQL：直接在它的新容器里用已有的只读检查器核对目标库，
            # 不依赖登记数据、发布记录，也不依赖 readiness 用到的 LLM / embedding 是否可用。
            return container_read(args, "nl2sql", args.database)
        if not args.healthy_after:
            raise ValueError("readiness 检查需要 --healthy-after")
        result = retained_readiness(args)
    elif args.consumer == "attu" and args.database == "milvus":
        baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
        if not baseline["names"] and not args.rebuilt:
            # 空列表证明不了旧连接还在读目标库：Attu 对未知的 clientId 也返回空列表。保留的旧 Attu 不能据此通过；
            # 重建后的 Attu 刚重新建立连接，正常的空集合列表可以通过。
            raise ValueError("Attu 基线是空列表，无法证明保留的旧连接仍读取目标库；应联动重建")
        result = request(
            args, "/api/v1/collections/names", via="attu", headers={"milvus-client-id": baseline["client_id"]}
        )
        names = result["payload"].get("data") if isinstance(result["payload"], dict) else None
        # 与基线一致时通过；成功读取但与基线不同、或没有成功读到列表，都不通过
        if result["http"] != 200 or not isinstance(names, list) or sorted(names) != sorted(baseline["names"]):
            raise ValueError("Attu 集合首次读取与基线不符")
    else:
        raise ValueError(f"没有已登记的依赖读取入口：{args.database} / {args.consumer}")
    return {"http": result.get("http"), "seconds": result["seconds"], **(
        {"exec": True} if result.get("exec") else {}
    )}


def prepare_attu(args) -> str:
    """为保留的 Attu 采集基线；返回 empty 或 nonempty。

    空列表证明不了旧连接还在读目标库，调用方据此把 Attu 并入本次联动；非空列表在重建前后一致才是读取证据。
    """
    if not args.milvus_database.strip():
        raise ValueError("prepare-attu 需要 MetaWeave 有效配置中的 MILVUS_DATABASE")
    connected = request(
        args, "/api/v1/milvus/connect", via="attu", method="POST",
        headers={"Content-Type": "application/json"},
        body=json.dumps({"address": "milvus:19530", "username": "", "password": "", "database": args.milvus_database}),
    )
    data = connected["payload"].get("data") if isinstance(connected["payload"], dict) else None
    client_id = (data or {}).get("clientId")
    if connected["http"] != 200 or not client_id:
        raise ValueError("Attu 连接准备失败")
    result = request(args, "/api/v1/collections/names", via="attu", headers={"milvus-client-id": client_id})
    names = result["payload"].get("data") if isinstance(result["payload"], dict) else None
    if result["http"] != 200 or not isinstance(names, list):
        raise ValueError("Attu 集合基线读取失败")
    path = Path(args.baseline)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"client_id": client_id, "names": sorted(names)}, handle)
    return "nonempty" if names else "empty"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare-attu", "read", "usable-source"))
    parser.add_argument("--compose-file", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--database", choices=("postgres", "neo4j", "milvus"))
    parser.add_argument("--consumer", choices=("metaweave", "nl2sql", "attu"))
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument("--healthy-after", default="")
    parser.add_argument("--baseline", default="")
    parser.add_argument("--milvus-database", default="", help="采集 Attu 基线时使用的 MetaWeave 有效 Milvus 库名")
    parser.add_argument(
        "--rebuilt", action="store_true",
        help="消费者在本次切换中已重建：NL2SQL 改在它的新容器里用已有的只读检查器核对目标库，Attu 接受正常的空集合列表",
    )
    args = parser.parse_args(argv)
    try:
        if args.action == "prepare-attu":
            if not args.baseline:
                raise ValueError("prepare-attu 需要 --baseline")
            print(prepare_attu(args))  # empty：旧连接无法由列表证明，调用方把 Attu 并入联动
        elif args.action == "usable-source":
            # 进入维护前的探测：保留的 NL2SQL 现在能不能经它自己的 readiness 读到两个知识库。输出一行
            # “usable <数据源>”或“unusable <原因>”。发布脚本据此决定保留它，还是并入联动重建。
            source_id, _, problems, _ = first_readable_source(args, KNOWLEDGE_DATABASES, BEGINNING)
            print(f"usable {source_id}" if source_id else "unusable " + "；".join(problems))
        else:
            if not args.database or not args.consumer:
                raise ValueError("read 需要 --database 和 --consumer")
            result = read(args)
            print(json.dumps(result))
    except (ValueError, OSError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        print(f"依赖读取失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
