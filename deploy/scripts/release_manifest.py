"""本机发布清单与快照；仅使用标准库，不读取或保存应用凭据。"""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
from datetime import datetime
import uuid
from pathlib import Path
from typing import Any

APPS = ("metaweave", "nl2sql", "frontend")
BACKENDS = ("metaweave", "nl2sql")
UPSTREAMS = ("POSTGRES_IMAGE", "NEO4J_IMAGE", "MILVUS_IMAGE", "ATTU_IMAGE")
UPSTREAM_SERVICES = dict(zip(("postgres", "neo4j", "milvus", "attu"), UPSTREAMS))
# doc 17.1：四个基础服务里前三个是数据库，按服务决定是否重建；替换范围覆盖全部七个服务
DATABASES = ("postgres", "neo4j", "milvus")
INFRA_SERVICES = ("postgres", "neo4j", "milvus", "attu")
SERVICES = (*DATABASES, "attu", *APPS)
# 快照必然登记的两份文件；其余按 Compose 里相对路径的 bind 挂载收集（doc 17.1 §3.1 第 3 点）
ALWAYS_FILES = ("compose.yaml", "contract.json")
DEFAULT_PROJECT = "insightweave-local"
# doc 17.1 之前登记的快照没有 bind_files：它们只挂载这三份文件
LEGACY_BIND_FILES = ("postgres/01-create-databases.sh", "milvus/embedEtcd.yaml", "milvus/user.yaml")
# 运行中容器实际挂载的只读清单：类型|卷名|容器内路径，逐项以分号分隔（deploy.sh 与测试替身共用）
MOUNTS_FORMAT = "{{range .Mounts}}{{.Type}}|{{.Name}}|{{.Destination}};{{end}}"
RELEASE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}")
INPUT_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
_MISSING = object()
# 首版固定宿主映射；与 compose.yaml 的五项回环映射共同由契约测试约束。
HOST_PORTS = (
    ("frontend", 18080, "80/tcp"),
    ("attu", 3000, "3000/tcp"),
    ("neo4j", 7474, "7474/tcp"),
    ("neo4j", 7687, "7687/tcp"),
    ("postgres", 6432, "5432/tcp"),
)
AUTOSTART_SERVICES = ("postgres", "neo4j", "milvus", "metaweave", "nl2sql", "attu")
LINK_CONSUMERS = {
    "postgres": ("metaweave", "nl2sql"),
    "neo4j": ("metaweave", "nl2sql"),
    "milvus": ("metaweave", "nl2sql", "attu"),
}
_CONTROL_CONFIG_CHECK = (
    "import os; from deploy.runtime.lifecycle import load_contract_version; "
    "assert os.environ.get('DEPLOY_CONTROL_ENABLED') == '1'; "
    "assert os.environ.get('DEPLOY_CONTROL_TOKEN'); assert load_contract_version() == 1; "
)
TARGET_CONFIG_CHECKS = {
    "metaweave": _CONTROL_CONFIG_CHECK
    + (
        "from backend.persistence.platform_db import load_platform_settings_from_env; "
        "from backend.api.cors import parse_cors_origins; "
        "load_platform_settings_from_env(); parse_cors_origins(os.getenv('PLATFORM_CORS_ORIGINS'))"
    ),
    "nl2sql": _CONTROL_CONFIG_CHECK
    + (
        "from src.modules.db_deepagent.config import load_base_db_agent_config; "
        "load_base_db_agent_config()"
    ),
}


def docker(*args: str) -> str:
    command = shlex.split(os.environ.get("DOCKER_BIN", "docker --context default"))
    try:
        return subprocess.check_output(
            command + list(args), text=True, stderr=subprocess.PIPE, timeout=30
        ).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"Docker 身份核验失败（{args[0]}）") from exc


def windows_listeners(ports: list[int]) -> set[int]:
    """WSL 回环不一定能看到 Windows 监听；只读查询宿主 TCP，不查询进程或改配置。"""
    if not ports or "microsoft" not in platform.release().lower():
        return set()
    executable = shutil.which("powershell.exe")
    if not executable:
        fallback = Path("/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")
        if not fallback.is_file():
            raise ValueError(
                "Windows TCP 监听查询不可用：需要 WSL 的 PowerShell 互操作"
            )
        executable = str(fallback)
    wanted = ",".join(str(port) for port in ports)
    script = (
        '[Console]::OutputEncoding=[Text.UTF8Encoding]::new();$ErrorActionPreference="Stop";'
        f"$ports=@({wanted});"
        "$found=@(Get-NetTCPConnection -State Listen -ErrorAction Stop | "
        'Where-Object {$_.LocalPort -in $ports -and $_.LocalAddress -in @("127.0.0.1","0.0.0.0","::")} | '
        "Select-Object -ExpandProperty LocalPort -Unique);"
        "ConvertTo-Json -InputObject $found -Compress"
    )
    try:
        result = subprocess.run(
            [
                executable,
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                script,
            ],
            # 查询不读取项目文件。WSL 只在当前目录的每一级都能被默认用户穿过时才能启动
            # Windows 程序；从 iw-runner 的目录（如 Runner 的 _work）里启动会报
            # Invalid argument，所以不继承调用者的工作目录，固定从 /tmp 启动。
            cwd="/tmp",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
        if result.returncode:
            raise ValueError("Windows TCP 监听查询失败")
        found = json.loads(result.stdout.lstrip("\ufeff").strip())
        if not isinstance(found, list) or any(
            type(p) is not int or p not in ports for p in found
        ):
            raise ValueError("Windows TCP 监听查询响应无效")
        return set(found)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        raise ValueError("Windows TCP 监听查询失败或超时") from exc


def check_ports(project: str) -> None:
    """只放行本项目正确服务的实际映射；未知监听/读取失败均阻止变更。"""
    ids = docker("ps", "--quiet").split()
    records = []
    if ids:
        fields = (
            '{"running":{{json .State.Running}},'
            '"project":{{json (index .Config.Labels "com.docker.compose.project")}},'
            '"service":{{json (index .Config.Labels "com.docker.compose.service")}},'
            '"ports":{{json .NetworkSettings.Ports}}}'
        )
        lines = docker("inspect", "--format", fields, *ids).splitlines()
        if len(lines) != len(ids):
            raise ValueError("Docker 端口归属读取不完整")
        records = [json.loads(line) for line in lines]
    wanted = {port: (service, internal) for service, port, internal in HOST_PORTS}
    owned = set()
    for record in records:
        if not isinstance(record, dict) or type(record.get("running")) is not bool:
            raise ValueError("Docker 容器运行状态无效")
        if not record["running"]:
            continue
        published = record.get("ports")
        if published is None:
            continue
        if not isinstance(published, dict):
            raise TypeError("Docker 发布端口响应无效")
        for internal, bindings in published.items():
            if not internal.endswith("/tcp") or bindings is None:
                continue
            if not isinstance(bindings, list):
                raise TypeError("Docker 端口绑定响应无效")
            for binding in bindings:
                if not isinstance(binding, dict):
                    raise TypeError("Docker 端口绑定响应无效")
                port = int(binding["HostPort"])
                address = binding["HostIp"]
                if port not in wanted or address not in (
                    "127.0.0.1",
                    "0.0.0.0",
                    "",
                    "::",
                ):
                    continue
                service, expected = wanted[port]
                if (
                    record.get("project") != project
                    or record.get("service") != service
                    or internal != expected
                    or address != "127.0.0.1"
                ):
                    raise ValueError(
                        f"宿主端口 127.0.0.1:{port} 不属于本项目 {service} 的预期映射；请释放端口后重试"
                    )
                owned.add(port)
    unowned = [port for port in wanted if port not in owned]
    occupied_windows = windows_listeners(unowned)
    for port in unowned:
        if port in occupied_windows:
            raise ValueError(f"Windows 宿主端口 127.0.0.1:{port} 已被其他程序占用")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                pass
        except OSError as exc:
            if exc.errno == errno.ECONNREFUSED:
                continue
            raise ValueError(f"无法确认宿主端口 127.0.0.1:{port} 的 TCP 状态") from exc
        raise ValueError(f"宿主端口 127.0.0.1:{port} 已被其他程序占用")


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"清单/快照缺失或无效：{path}；旧快照须人工核验补齐") from exc
    if not isinstance(data, dict):
        raise TypeError(f"清单必须是 JSON 对象：{path}")
    return data


def contract_version_supported(version: object) -> bool:
    """契约版本只接受整数 1：bool 是 int 的子类，1.0 与 1 相等，都不能放行。"""
    return type(version) is int and version == 1


def _application_entries(data: dict) -> dict:
    apps = data.get("applications")
    if not isinstance(apps, dict) or set(apps) != set(APPS):
        raise ValueError("清单须包含三个应用")
    return apps


def _validate_release(
    data: dict, release_id: str, source_sha: str | None, *, what: str
) -> dict[str, bool]:
    """清单或快照的公共字段；返回每个应用是否沿用较早发布的镜像（doc 17 §4.1）。

    镜像引用须属于对应应用且标签合法：一次发布可以由不同构建版本的镜像组成，
    没有构建输入摘要的旧快照只用原有字段核验。候选的额外要求见 validate_candidate。
    """
    if not RELEASE_ID_RE.fullmatch(release_id):
        raise ValueError("非法 release_id")
    if data.get("release_id") != release_id:
        raise ValueError(f"{what} release_id 不匹配")
    if not re.fullmatch(r"[0-9a-f]{40}", str(data.get("source_sha", ""))):
        raise ValueError("缺少完整源码 SHA")
    if source_sha is not None and data["source_sha"] != source_sha:
        raise ValueError("候选 source_sha 与本次 checkout 不一致")
    if not contract_version_supported(data.get("deployment_contract_version")):
        raise ValueError("不支持的 deployment_contract_version")
    reused = {}
    for app, entry in _application_entries(data).items():
        if not isinstance(entry, dict):
            raise ValueError(f"应用镜像引用不匹配：{app}")
        _, separator, tag = str(entry.get("image", "")).rpartition(":")
        if (
            not separator
            or entry["image"] != f"insightweave/{app}:{tag}"
            or not RELEASE_ID_RE.fullmatch(tag)
        ):
            raise ValueError(f"应用镜像引用不匹配：{app}")
        if not IMAGE_ID_RE.fullmatch(str(entry.get("image_id", ""))):
            raise ValueError(f"应用缺少实际 image ID：{app}")
        if "build_input_sha256" in entry and not INPUT_DIGEST_RE.fullmatch(
            str(entry["build_input_sha256"])
        ):
            raise ValueError(f"应用构建输入摘要无效：{app}")
        reused[app] = tag != release_id
    return reused


def validate_candidate(
    data: dict, release_id: str, source_sha: str | None = None
) -> dict[str, bool]:
    """ci.sh 产出的候选清单：指明基线，三个应用都带构建输入摘要，复用的镜像沿用基线的标签。

    不带摘要、三个镜像都是本次 release_id 的清单仍可用 `candidate` 命令手工生成，
    只用于按部署手册为历史版本补登记快照。
    """
    reused = _validate_release(data, release_id, source_sha, what="候选")
    base = data.get("base_release_id")
    if base is not None and (
        not isinstance(base, str) or not RELEASE_ID_RE.fullmatch(base)
    ):
        raise ValueError("候选 base_release_id 无效")
    digests = [
        _application_entries(data)[app].get("build_input_sha256") for app in APPS
    ]
    if any(digest is not None for digest in digests) != all(
        digest is not None for digest in digests
    ):
        raise ValueError("候选须为三个应用同时提供构建输入摘要")
    if base is not None and digests[0] is None:
        raise ValueError("候选缺少构建输入摘要：请用实现 doc 17 的 ci.sh 生成")
    if base is None and any(reused.values()):
        raise ValueError(f"应用镜像引用不匹配：{next(app for app in APPS if reused[app])}")
    return reused


def check_candidate(args: argparse.Namespace) -> None:
    """锁内核对候选（doc 17 §3.3、§4.1）。

    普通发布：基线就是现场的 current，复用的镜像引用、image ID 和构建输入摘要三项都等于 current 清单，
    其余镜像是本次新构建的。标准输出每个应用一行：<应用>\\t<build|reuse>\\t<镜像引用>。
    首次安装（--bootstrap）：候选须是 ci.sh --bootstrap 生成的，没有发布基线，三个镜像都是本次构建的
    且都带构建输入摘要；不能拿基于已有版本或不带摘要的候选绕过普通发布的基线核验，也不能让新栈的基线缺摘要。
    """
    data = read_json(args.candidate)
    reused = validate_candidate(data, args.release_id, args.source_sha)
    if args.bootstrap:
        # 首次安装（doc 17 §4.1）：候选须是 ci.sh --bootstrap 生成的——没有发布基线，三个镜像都是本次构建的，
        # 三个应用都带构建输入摘要。新栈的基线缺了摘要，此后的日常发布就无从比较、只能每次全部重建。
        # 为历史版本补登记快照的手工路径（不带摘要的 candidate / snapshot）不经过这里。
        if (
            "base_release_id" not in data
            or data["base_release_id"] is not None
            or any(reused.values())
        ):
            raise ValueError(
                "bootstrap 只接受首次安装的候选：没有发布基线，三个镜像都是本次构建的；"
                "基于已有版本的候选请用 release"
            )
        if any(
            _application_entries(data)[app].get("build_input_sha256") is None for app in APPS
        ):
            raise ValueError(
                "首次安装的候选缺少构建输入摘要：请用 ci.sh <release_id> --bootstrap 生成"
            )
        verify_local_images(data)
        return
    if args.base_snapshot is None or args.env_file is None:
        raise ValueError("普通发布的候选核对需要 --base-snapshot 和 --env-file；首次安装请加 --bootstrap")
    base = data.get("base_release_id")
    current_name = args.base_snapshot.resolve().name
    if base is None:
        raise ValueError("普通发布的候选没有指明基线；首次安装请用 bootstrap")
    if base != current_name:
        raise ValueError(
            f"候选基于 {base}，现场 current 是 {current_name or '未知'}："
            "候选已过期，须按当前基线重新构建"
        )
    base_data = load_snapshot(args.base_snapshot, args.env_file)
    for app in APPS:
        entry, base_entry = data["applications"][app], base_data["applications"][app]
        if reused[app] and any(
            entry.get(key) != base_entry.get(key)
            for key in ("image", "image_id", "build_input_sha256")
        ):
            raise ValueError(f"候选复用的镜像与 current 不符：{app}")
    verify_local_images(data)
    for app in APPS:
        print(f"{app}\t{'reuse' if reused[app] else 'build'}\t{data['applications'][app]['image']}")


def compose_config(compose_file: Path, env_file: Path, project: str) -> dict:
    """Compose 文件的规范化定义：同一项目名，项目目录取该文件所在的目录，不插值、不展开 env_file、
    不解析相对路径。因此镜像引用、env 路径和文件所在目录不同都不会被当成配置变化，输出里也没有密钥。
    """
    compose_file = Path(compose_file)
    command = shlex.split(os.environ.get("DOCKER_BIN", "docker --context default")) + [
        "compose",
        "--project-directory",
        str(compose_file.parent),
        "-f",
        str(compose_file),
        "--env-file",
        str(env_file),
        "--project-name",
        project,
        "config",
        "--no-interpolate",
        "--no-env-resolution",
        "--no-path-resolution",
        "--format",
        "json",
    ]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=60, check=False
        )
        rendered = json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Compose 配置渲染失败") from exc
    except ValueError:
        rendered = None
    if not isinstance(rendered, dict) or not isinstance(rendered.get("services"), dict):
        raise ValueError("Compose 配置渲染失败")
    return rendered


def _flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    """把渲染后的定义摊平成 {路径: 值}：字典按键、列表按下标，便于逐字段比较并给出原因。"""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            out.update(_flatten(item, f"{prefix}.{key}" if prefix else str(key)))
        return out
    if isinstance(value, list):
        out = {}
        for index, item in enumerate(value):
            out.update(_flatten(item, f"{prefix}[{index}]"))
        return out
    return {prefix: value}


def _changed_paths(before: Any, after: Any) -> list[str]:
    left, right = _flatten(before), _flatten(after)
    return sorted(
        path
        for path in set(left) | set(right)
        if left.get(path, _MISSING) != right.get(path, _MISSING)
    )


def _is_file_mount(mount: Any) -> bool:
    """相对路径文件挂载的唯一定义：规范化渲染里 type 为 bind，源路径不以 /、$、~ 开头。

    宿主绝对路径、变量插值和 ~ 路径照旧排除。短语法里不带 ./ 或 ../ 的名字是命名卷，渲染成 type: volume；
    长语法写 type: bind 时源路径原样保留（--no-path-resolution），可以是 settings.conf 这样的裸相对路径。
    """
    source = str((mount or {}).get("source") or "") if isinstance(mount, dict) else ""
    return (
        isinstance(mount, dict)
        and mount.get("type") == "bind"
        and bool(source)
        and not source.startswith(("/", "$", "~"))
    )


def _file_mounts(service: dict | None) -> dict[str, list[str]]:
    """相对路径文件挂载按规范化源路径分组，保留目标、只读等有效挂载定义。"""
    out: dict[str, list[str]] = {}
    for mount in (service or {}).get("volumes") or []:
        if not _is_file_mount(mount):
            continue
        normalized = {**mount, "source": os.path.normpath(str(mount["source"]))}
        out.setdefault(normalized["source"], []).append(
            json.dumps(normalized, sort_keys=True, ensure_ascii=False)
        )
    return {source: sorted(items) for source, items in out.items()}


def _other_mounts(rendered: dict, service: str, project: str) -> list[str]:
    """文件挂载以外的挂载；命名卷按实际 Docker 卷名比较，别名改名不算换绑。"""
    definition = (rendered.get("services") or {}).get(service) or {}
    top = rendered.get("volumes") or {}
    mounts = []
    for mount in definition.get("volumes") or []:
        if _is_file_mount(mount):
            continue
        normalized = dict(mount)
        if mount.get("type") == "volume":
            source = str(mount.get("source") or "")
            normalized["source"] = _volume_name(top.get(source), source, project)
        mounts.append(json.dumps(normalized, sort_keys=True, ensure_ascii=False))
    return sorted(mounts)


# 文本扫描只补充渲染没有给出长格式挂载的服务（测试替身、旧输入），并且只认 ./ 或 ../ 开头的写法：
# 不带这两个前缀的名字是命名卷，裸相对路径的 bind 只由上面基于渲染的 _is_file_mount 判定。
_BIND_SHORT = re.compile(r"^\s*-\s+[\"']?(\.{1,2}/[^\s:\"'#]+):")
_BIND_LONG = re.compile(r"^\s+source:\s+[\"']?(\.{1,2}/[^\s\"'#]+)")


def scan_relative_binds(compose_file: Path) -> dict[str, list[str]]:
    """静态扫描 Compose 文本里各服务 ./ 或 ../ 开头的 bind 挂载源（短语法列表项和长语法的 source）。

    只在渲染没有给出某个服务的长格式挂载时为该服务补充，见 file_mounts。只认 services 下各服务块里的行。
    """
    out: dict[str, set[str]] = {}
    top = service = None
    in_volumes = False
    for raw in compose_file.read_text(encoding="utf-8").splitlines():
        stripped = raw.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(stripped)
        if indent == 0:
            top, service = stripped.split(":", 1)[0].strip(), None
            in_volumes = False
            continue
        if top != "services":
            continue
        if indent == 2:
            service = stripped.split(":", 1)[0].strip()
            in_volumes = False
            continue
        if indent == 4:
            in_volumes = stripped == "volumes:"
            continue
        if service is not None and in_volumes:
            match = _BIND_SHORT.match(raw) or _BIND_LONG.match(raw)
            if match:
                out.setdefault(service, set()).add(match.group(1))
    return {name: sorted(values) for name, values in sorted(out.items())}


def _git(*args: str) -> int:
    return subprocess.run(
        ["git", *args], capture_output=True, text=True, timeout=60, check=False
    ).returncode


def _git_tracked(base: Path, relative: str) -> bool:
    """挂载文件须由目标 Git 提交跟踪：索引和 HEAD 里都有它。

    不在 Git 仓库里的目录无从判断，视为已核对：deploy.sh 自己只能在检出里运行
    （它用 git rev-parse HEAD 取来源提交），两个入口的 Compose 也都来自该检出。
    """
    if _git("-C", str(base), "rev-parse", "--show-toplevel") != 0:
        return True
    return _git("-C", str(base), "ls-files", "--error-unmatch", "--", relative) == 0 and _git(
        "-C", str(base), "cat-file", "-e", f"HEAD:./{relative}"
    ) == 0


def _typed_mounts(service: Any) -> list[dict]:
    """服务规范化定义里的长格式挂载；测试替身和旧输入的渲染可能没有。"""
    if not isinstance(service, dict):
        return []
    return [mount for mount in service.get("volumes") or [] if isinstance(mount, dict) and mount.get("type")]


def file_mounts(compose_file: Path, rendered: dict) -> dict[str, dict[str, list[str]]]:
    """{服务: {源路径: [挂载定义]}}：创建快照和比较定义共用的相对路径文件挂载识别结果。

    以 Compose 规范化渲染为准，由 _is_file_mount 判定。渲染没有给出长格式挂载的服务（测试替身、旧输入，
    或渲染里没有这个服务）才用文本扫描补充，补上的条目没有挂载定义。源路径都按同一种方式规范化。
    """
    services = rendered.get("services") or {}
    out: dict[str, dict[str, list[str]]] = {
        name: _file_mounts(service if isinstance(service, dict) else None)
        for name, service in sorted(services.items())
    }
    for name, sources in scan_relative_binds(Path(compose_file)).items():
        if _typed_mounts(services.get(name)):
            continue  # 渲染已给出这个服务的长格式挂载，不再看文本
        mounts = out.setdefault(name, {})
        for source in sources:
            mounts.setdefault(os.path.normpath(source), [])
    return out


def _relative_mount_path(base: Path, service: str, source: str) -> str:
    """相对路径文件挂载源在 Compose 所在目录内的路径（解析符号链接）；创建快照和加载快照共用这一解析。"""
    path = (base / source).resolve()
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        raise ValueError(f"挂载文件路径超出 Compose 所在目录：{service} {source}") from None


def collect_mount_files(
    compose_file: Path, rendered: dict, mounts: dict[str, dict[str, list[str]]] | None = None
) -> dict[str, list[str]]:
    """返回 {服务: [相对路径]}：各服务的相对路径文件挂载，识别见 file_mounts（可传入已算好的结果，不重复扫描）。

    逐项校验并点名服务和路径：在 Compose 所在目录内、存在、是可读的普通文件、由目标 Git 提交跟踪。
    """
    compose_file = Path(compose_file).resolve()
    base = compose_file.parent
    identified = file_mounts(compose_file, rendered) if mounts is None else mounts
    out: dict[str, list[str]] = {}
    for name, sources in sorted(identified.items()):
        paths = []
        for source in sorted(sources):
            relative = _relative_mount_path(base, name, source)
            path = base / relative
            if not path.exists():
                raise ValueError(f"挂载文件缺失：{name} {relative}")
            if not path.is_file():
                raise ValueError(f"被当作文件挂载的路径不是普通文件（目录或其他）：{name} {relative}")
            if not os.access(path, os.R_OK):
                raise ValueError(f"挂载文件不可读：{name} {relative}")
            if not _git_tracked(base, relative):
                raise ValueError(f"挂载文件未被目标 Git 提交跟踪：{name} {relative}")
            paths.append(relative)
        if paths:
            out[name] = sorted(set(paths))
    return out


def compose_file_mounts(compose_file: Path, env_file: Path, project: str) -> dict[str, str]:
    """{相对路径: 服务}：这份 Compose 按规范化渲染实际声明的相对路径文件挂载。

    与创建快照用同一个渲染、同一个识别（file_mounts）和同一个路径解析。加载快照时据此独立确定应存在的文件，
    不只看清单登记了什么。
    """
    compose_file = Path(compose_file).resolve()
    rendered = compose_config(compose_file, env_file, project)
    declared: dict[str, str] = {}
    for service, sources in file_mounts(compose_file, rendered).items():
        for source in sources:
            declared.setdefault(_relative_mount_path(compose_file.parent, service, source), service)
    return declared


def snapshot_mount_files(data: dict) -> dict[str, list[str]]:
    """清单登记的相对路径挂载文件：创建快照时由 file_mounts 识别后登记的 bind_files；旧快照按当时固定的三份。

    加载快照时这是应核对文件的一部分，另一部分按快照内的 Compose 独立确定（compose_file_mounts）。
    """
    recorded = data.get("bind_files")
    out: dict[str, set[str]] = {}
    if isinstance(recorded, dict):
        for name, items in recorded.items():
            out[str(name)] = {str(item) for item in items or []}
    else:
        out["-"] = set(LEGACY_BIND_FILES)
    return {name: sorted(values) for name, values in out.items()}


def _volume_name(entry: dict | None, alias: str, project: str) -> str:
    """命名卷的实际 Docker 卷名：顶层定义给了 name 就用它，否则是 项目名_别名。"""
    name = (entry or {}).get("name")
    return str(name) if name else f"{project}_{alias}"


def _named_volumes(rendered: dict, service: str, project: str) -> dict[str, str]:
    """服务引用的持久命名卷：{实际卷名: 容器内挂载点}。宿主提供的运行时挂载（控制目录等）不算。"""
    out: dict[str, str] = {}
    top = rendered.get("volumes") or {}
    definition = (rendered.get("services") or {}).get(service) or {}
    for mount in definition.get("volumes") or []:
        if not isinstance(mount, dict) or mount.get("type") != "volume":
            continue
        source = str(mount.get("source") or "")
        if source.startswith(("$", "/", "~", "./", "../")):
            continue
        out[_volume_name(top.get(source), source, project)] = str(mount.get("target"))
    return out


def _volume_definition(rendered: dict, actual: str, project: str) -> dict | None:
    """实际卷名对应的顶层定义，去掉 name：卷别名改名而实际卷名不变时，定义仍然相等。"""
    for alias, entry in (rendered.get("volumes") or {}).items():
        if _volume_name(entry, str(alias), project) == actual:
            return {key: value for key, value in (entry or {}).items() if key != "name"}
    return None


def _network_name(entry: dict | None, alias: str, project: str) -> str:
    name = (entry or {}).get("name")
    return str(name) if name else f"{project}_{alias}"


def _service_networks(rendered: dict, service: str, project: str) -> dict[str, Any]:
    """服务连接的实际网络及连接设置；别名改名但实际名称不变时不算有效差异。"""
    networks = ((rendered.get("services") or {}).get(service) or {}).get("networks")
    if isinstance(networks, dict):
        items = networks.items()
    elif isinstance(networks, list):
        items = ((item, None) for item in networks)
    else:
        items = (("default", None),)
    top = rendered.get("networks") or {}
    return {
        _network_name(top.get(str(alias)), str(alias), project): settings
        for alias, settings in items
    }


def _network_definitions(rendered: dict, project: str) -> dict[str, dict]:
    out = {f"{project}_default": {}}
    for alias, entry in (rendered.get("networks") or {}).items():
        definition = {key: value for key, value in (entry or {}).items() if key != "name"}
        out[_network_name(entry, str(alias), project)] = definition
    return out


def compose_changes(
    current: Path, candidate_compose: Path, env_file: Path, project: str
) -> dict[str, Any]:
    """doc 17.1 §3.1：当前快照与候选按服务比较，返回三部分。

    changed     {服务: [原因]}      规范化定义有变化的服务：字段路径、文件挂载的新增/移除/内容变化、挂载定义、网络连接
    mount_files {服务: [相对路径]}  候选里的文件挂载（已逐项校验），只有引用它们的服务因此进入替换范围
    blocked     [dict]              不能随普通发布生效的变化：服务集合、基础服务的 image 字段、
                                     现有持久卷的换绑/移除/挂载点/定义变化、现有网络的定义变化
    顶层 volumes 和 networks 沿每个服务的引用解析成实际名称，差异归到引用它的服务；共享锚点按展开后的定义计算。
    候选就是实际指定的 Compose 文件本身（可以不叫 compose.yaml）。与快照登记（create_snapshot）一样先解析
    符号链接，文件挂载按真实文件所在的目录核对。
    """
    current = Path(current)
    candidate_compose = Path(candidate_compose).resolve()
    current_compose = (current / "compose.yaml").resolve()
    before = compose_config(current_compose, env_file, project)
    after = compose_config(candidate_compose, env_file, project)
    before_services, after_services = before["services"], after["services"]
    # 文件挂载的识别与快照登记（create_snapshot）共用 file_mounts，两边各算一次
    old_file_mounts = file_mounts(current_compose, before)
    new_file_mounts = file_mounts(candidate_compose, after)
    blocked: list[dict[str, str]] = []
    for name in sorted(set(before_services) ^ set(after_services)):
        state = "新增" if name in after_services else "删除"
        blocked.append(
            {
                "kind": "service_set",
                "service": name,
                "detail": f"服务集合变化（{state} {name}）；普通发布只处理现有的七个服务",
            }
        )
    for name in INFRA_SERVICES:
        if name in before_services and name in after_services:
            old_image = (before_services[name] or {}).get("image") if isinstance(before_services[name], dict) else None
            new_image = (after_services[name] or {}).get("image") if isinstance(after_services[name], dict) else None
            if old_image != new_image:
                blocked.append(
                    {
                        "kind": "image",
                        "service": name,
                        "detail": f"基础服务的 Compose image 字段变化：{name} {old_image} → {new_image}；镜像升级走维护流程",
                    }
                )
    changed: dict[str, list[str]] = {}
    for name in sorted(set(before_services) & set(after_services)):
        left = before_services[name] if isinstance(before_services[name], dict) else {}
        right = after_services[name] if isinstance(after_services[name], dict) else {}
        reasons = [
            f"字段 {path}"
            for path in _changed_paths(
                {key: value for key, value in left.items() if key not in ("volumes", "networks")},
                {key: value for key, value in right.items() if key not in ("volumes", "networks")},
            )
        ]
        old_mounts = old_file_mounts.get(name, {})
        new_mounts = new_file_mounts.get(name, {})
        old_files, new_files = set(old_mounts), set(new_mounts)
        for source in sorted(old_files | new_files):
            if source not in new_files:
                reasons.append(f"挂载 {source}（移除）")
            elif source not in old_files:
                reasons.append(f"挂载 {source}（新增）")
            else:
                if old_mounts.get(source, []) != new_mounts.get(source, []):
                    reasons.append(f"挂载定义 {source}")
                if file_hash(current / source) != file_hash(candidate_compose.parent / source):
                    reasons.append(f"文件 {source}")
        if _other_mounts(before, name, project) != _other_mounts(after, name, project):
            reasons.append("挂载定义")
        if _service_networks(before, name, project) != _service_networks(after, name, project):
            reasons.append("网络连接")
        if reasons:
            changed[name] = reasons
        old_volumes = _named_volumes(before, name, project)
        new_volumes = _named_volumes(after, name, project)
        for volume, target in sorted(old_volumes.items()):
            if volume not in new_volumes:
                blocked.append(
                    {
                        "kind": "volume",
                        "service": name,
                        "detail": f"现有持久卷被换绑或移除：{name} 的 {volume}（{target}）在目标配置里不再挂载",
                    }
                )
            elif new_volumes[volume] != target:
                blocked.append(
                    {
                        "kind": "volume",
                        "service": name,
                        "detail": f"现有持久卷的挂载点变化：{name} 的 {volume} {target} → {new_volumes[volume]}",
                    }
                )
            elif _volume_definition(before, volume, project) != _volume_definition(
                after, volume, project
            ):
                blocked.append(
                    {
                        "kind": "volume",
                        "service": name,
                        "detail": f"现有持久卷的驱动或选项变化：{name} 引用的 {volume}",
                    }
                )
        after_networks = _network_definitions(after, project)
        for network in _service_networks(before, name, project):
            if network not in after_networks or _network_definitions(before, project)[network] != after_networks[network]:
                blocked.append(
                    {
                        "kind": "network",
                        "service": name,
                        "detail": f"现有网络的定义变化（名称、驱动或地址分配）：{name} 引用的 {network}",
                    }
                )
    return {
        "changed": changed,
        "mount_files": collect_mount_files(candidate_compose, after, new_file_mounts),
        "blocked": blocked,
    }


def plugin_volume(rendered: dict, project: str) -> str | None:
    """Neo4j 的 /plugins 实际挂载的卷名；部署脚本的 APOC 核验用的是固定的那个名字。"""
    for mount in ((rendered.get("services") or {}).get("neo4j") or {}).get("volumes") or []:
        if isinstance(mount, dict) and mount.get("target") == "/plugins" and mount.get("type") == "volume":
            source = str(mount.get("source") or "")
            return _volume_name((rendered.get("volumes") or {}).get(source), source, project)
    return None


def running_volume_problem(
    compose: list[str], project: str, rendered: dict, service: str
) -> str | None:
    """正在运行的容器实际使用的持久卷须与 current 一致；没有运行中的容器时不核对（由其余预检处理）。"""
    expected = _named_volumes(rendered, service, project)
    if not expected:
        return None
    cid = running_container(compose, service)
    if not cid:
        return None
    mounts: set[tuple[str, ...]] = set()
    for item in docker("inspect", "--format", MOUNTS_FORMAT, cid).split(";"):
        parts = item.split("|")
        if len(parts) == 3:
            mounts.add(tuple(parts))
    for volume, target in sorted(expected.items()):
        if ("volume", volume, target) not in mounts:
            return f"正在运行的 {service} 容器实际使用的卷与 current 不符：{volume} → {target}"
    return None


def stop_timeout_seconds(service: dict | None) -> int | None:
    """服务声明的 stop_grace_period 折成整秒（向上取整）；没有声明返回 None。"""
    text = str((service or {}).get("stop_grace_period") or "")
    if not text:
        return None
    pieces = re.findall(r"(\d+(?:\.\d+)?)(ms|h|m|s)", text)
    if not pieces or re.sub(r"(\d+(?:\.\d+)?)(ms|h|m|s)", "", text).strip():
        raise ValueError(f"stop_grace_period 无法解析：{text}")
    total = sum(float(number) * {"h": 3600, "m": 60, "s": 1, "ms": 0.001}[unit] for number, unit in pieces)
    return max(1, int(-(-total // 1)))


def verify_local_images(data: dict) -> None:
    for app, entry in data["applications"].items():
        try:
            actual = docker("image", "inspect", "--format", "{{.Id}}", entry["image"])
        except ValueError as exc:
            raise ValueError(f"本地镜像不存在或无法读取：{app}") from exc
        if actual != entry["image_id"]:
            raise ValueError(f"本地镜像 ID 不匹配：{app}")


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".manifest-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def upstream_images(env_file: Path) -> dict[str, str]:
    values = {}
    for line in env_file.read_text(encoding="utf-8").splitlines():
        key, separator, value = line.partition("=")
        if separator and key in UPSTREAMS:
            values[key] = value.strip().strip("\"'")
    for key in UPSTREAMS:
        if key in os.environ:
            values[key] = os.environ[key]
        if not values.get(key):
            raise ValueError(f"缺少上游镜像引用：{key}")
    return values


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_snapshot(path: Path, env_file: Path, project: str = DEFAULT_PROJECT) -> dict:
    data = read_json(path / "manifest.json")
    _validate_release(data, path.name, None, what="快照")
    hashes = data.get("config_hashes")
    if not isinstance(hashes, dict):
        raise ValueError("快照相对配置文件不完整")
    # doc 17.1 §3.1：应核对的文件 = Compose、契约，清单登记的 bind_files，再加上按快照内的 Compose 独立确定的相对路径
    # 文件挂载。后者与创建快照用同一个渲染和识别，不只信清单：清单漏登某个声明时，照样要求它的条目、文件和哈希。
    required = set(ALWAYS_FILES) | set(compose_file_mounts(path / "compose.yaml", env_file, project))
    required |= {name for names in snapshot_mount_files(data).values() for name in names}
    if set(hashes) != required:
        missing = sorted(required - set(hashes))
        extra = sorted(set(hashes) - required)
        raise ValueError(
            "快照相对配置文件不完整"
            + (f"，缺少 {', '.join(missing)}" if missing else "")
            + (f"，多出 {', '.join(extra)}" if extra else "")
        )
    for name, expected in sorted(hashes.items()):
        if not (path / name).is_file():
            raise ValueError(f"快照配置文件缺失：{name}")
        if file_hash(path / name) != expected:
            raise ValueError(f"快照配置哈希不匹配：{name}")
    if not contract_version_supported(
        read_json(path / "contract.json").get("deployment_contract_version")
    ):
        raise ValueError("快照契约不支持")
    current = upstream_images(env_file)
    for key in UPSTREAMS:
        if data.get("upstream_images", {}).get(key) != current[key]:
            raise ValueError(f"上游镜像引用不一致：{key}")
    verify_local_images(data)
    return data


def create_snapshot(args: argparse.Namespace) -> None:
    data = read_json(args.candidate)
    validate_candidate(data, args.release_id, args.source_sha)
    verify_local_images(data)
    compose_file = args.compose_file.resolve()
    source = compose_file.parent
    if not contract_version_supported(
        read_json(source / "contract.json").get("deployment_contract_version")
    ):
        raise ValueError("当前配置契约不支持")
    # doc 17.1 §3.1 第 3 点：从 Compose 的声明收集文件挂载（以规范化渲染为准，见 file_mounts），
    # 逐项校验后按原相对路径复制并登记；归属它的服务记在清单的 bind_files 里，加载时按这份登记核对。
    mounts = collect_mount_files(
        compose_file, compose_config(compose_file, args.env_file, args.project)
    )
    names = sorted({name for names in mounts.values() for name in names})
    sources = {
        "compose.yaml": compose_file,
        "contract.json": source / "contract.json",
        **{name: source / name for name in names},
    }
    data["config_hashes"] = {name: file_hash(path) for name, path in sorted(sources.items())}
    data["bind_files"] = mounts
    data["upstream_images"] = upstream_images(args.env_file)
    destination = args.releases_dir / args.release_id
    if destination.exists():
        if load_snapshot(destination, args.env_file, args.project) != data:
            raise ValueError("已有快照与本次输入不一致，拒绝覆盖")
        return
    args.releases_dir.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".snapshot-", dir=args.releases_dir))
    try:
        for name, path in sources.items():
            target = staging / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            if file_hash(target) != data["config_hashes"][name]:
                raise ValueError(f"准备快照时源配置变化：{name}")
        write_json(staging / "manifest.json", data)
        os.rename(staging, destination)
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def use_snapshot_images(data: dict) -> None:
    """让 Compose 的插值使用已核验的目标快照里的三个应用镜像引用（只影响本辅助进程）。

    Compose 执行任何子命令前都先插值整份文件，即使只查询一个服务也需要全部三个应用镜像变量；
    deploy.env 里可以没有它们，也可能还是早先安装时的标签。逐项取 applications[app].image，
    不拼本次 release_id：一次发布的快照可以复用较早发布的镜像。
    """
    for app in APPS:
        os.environ[app.upper() + "_IMAGE"] = data["applications"][app]["image"]


# ---------------------------------------------------------------- doc 18.2：依赖联动名单与原容器自动启动


def validate_pending_rebuilds(data: dict) -> dict[str, list[str]]:
    """严格校验 pending_dependency_rebuilds：缺失或 {} 返回空字典，非法抛出 ValueError，不当作空名单。"""
    if not isinstance(data, dict):
        raise ValueError("deployment.json 必须是 JSON 对象")
    if "pending_dependency_rebuilds" not in data:
        return {}
    raw = data["pending_dependency_rebuilds"]
    if not isinstance(raw, dict):
        raise ValueError("pending_dependency_rebuilds 必须是 JSON 对象（{} 或省略）")
    by_db: dict[str, list[str]] = {}
    for db, consumers in raw.items():
        if db not in LINK_CONSUMERS:
            raise ValueError(f"pending_dependency_rebuilds 含未知数据库服务：{db}")
        if not isinstance(consumers, list) or not consumers:
            raise ValueError(f"pending_dependency_rebuilds.{db} 必须是非空数组")
        picked: list[str] = []
        for consumer in consumers:
            if not isinstance(consumer, str) or consumer not in LINK_CONSUMERS[db]:
                raise ValueError(
                    f"pending_dependency_rebuilds.{db} 含非直接依赖该库的服务：{consumer}"
                )
            if consumer not in picked:
                picked.append(consumer)
        by_db[db] = [c for c in LINK_CONSUMERS[db] if c in picked]
    return {db: by_db[db] for db in DATABASES if db in by_db}


def merge_pending_rebuilds(old: dict[str, list[str]], new: dict[str, list[str]]) -> dict[str, list[str]]:
    merged: dict[str, list[str]] = {}
    for db in DATABASES:
        consumers = [c for c in LINK_CONSUMERS[db] if c in (old.get(db, []) + new.get(db, []))]
        if consumers:
            merged[db] = consumers
    return merged


def read_deployment_state(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except OSError as exc:
        raise ValueError(f"deployment.json 不可读（{type(exc).__name__}）") from exc
    except ValueError as exc:
        raise ValueError("deployment.json 不是合法 JSON，拒绝改写") from exc
    if not isinstance(data, dict):
        raise ValueError("deployment.json 不是 JSON 对象，拒绝改写")
    validate_pending_rebuilds(data)
    return data


def pending_rebuilds_command(path: Path, merge_json: str | None) -> dict[str, list[str]]:
    data = read_deployment_state(path)
    current = validate_pending_rebuilds(data)
    if merge_json is None:
        return current
    try:
        parsed = json.loads(merge_json)
    except ValueError as exc:
        raise ValueError("待合并的依赖联动名单不是合法 JSON") from exc
    new_map = validate_pending_rebuilds({"pending_dependency_rebuilds": parsed})
    merged = merge_pending_rebuilds(current, new_map)
    stored = data.get("pending_dependency_rebuilds", {})
    if merged and merged != stored:
        data["pending_dependency_rebuilds"] = merged
        data["updated_at"] = datetime.now().isoformat(timespec="seconds")
        write_json(path, data)
    return merged


def _compose_argv(path: Path, env_file: Path, project: str) -> list[str]:
    return [
        "compose", "--project-directory", str(path),
        "-f", str(path / "compose.yaml"),
        "--env-file", str(env_file),
        "--project-name", project,
    ]


def query_dependency_containers(compose: list[str], project: str) -> dict[str, dict[str, str]]:
    """六个依赖/应用原容器的 ID 与 .State.Status：各唯一匹配一个且只能是 running 或 exited。"""
    out: dict[str, dict[str, str]] = {}
    for service in AUTOSTART_SERVICES:
        try:
            raw = docker(*compose, "ps", "--all", "-q", service)
        except ValueError as exc:
            raise ValueError(f"{service} 容器状态查询失败：{exc}") from exc
        ids = raw.split()
        if len(ids) != 1:
            raise ValueError(f"{service} 容器缺失或重复（匹配到 {len(ids)} 个），拒绝自动启动")
        cid = ids[0]
        try:
            labels = json.loads(docker("inspect", "--format", "{{json .Config.Labels}}", cid) or "{}")
        except ValueError as exc:
            raise ValueError(f"{service} 容器标签读取失败") from exc
        if (
            not isinstance(labels, dict)
            or labels.get("com.docker.compose.project") != project
            or labels.get("com.docker.compose.service") != service
        ):
            raise ValueError(f"{service} 容器的 Compose 项目或服务标签不符：{cid}")
        status = docker("inspect", "--format", "{{.State.Status}}", cid)
        if status not in ("running", "exited"):
            raise ValueError(f"{service} 容器状态为 {status or '空'}，仅 running/exited 可普通发布")
        out[service] = {"id": cid, "status": status}
    return out


def _mounts_set_for_cid(cid: str) -> set[tuple[str, ...]]:
    mounts: set[tuple[str, ...]] = set()
    for item in docker("inspect", "--format", MOUNTS_FORMAT, cid).split(";"):
        parts = item.split("|")
        if len(parts) == 3:
            mounts.add(tuple(parts))
    return mounts


def precheck_autostart(path: Path, env_file: Path, project: str, expected_states: dict) -> None:
    """首次 docker start 前对六个原容器核对 ID、状态与初查一致，以及镜像 ID、持久卷名/挂载点和卷存在性（只读，不建卷）。"""
    if not isinstance(expected_states, dict) or set(expected_states) != set(AUTOSTART_SERVICES):
        raise ValueError("precheck-autostart 需要全部六个服务的预期容器状态")
    for service, entry in expected_states.items():
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("id"), str)
            or not entry["id"]
            or any(ch.isspace() for ch in entry["id"])
            or entry.get("status") not in ("running", "exited")
        ):
            raise ValueError(f"{service} 预期容器 ID 或状态无效")
    data = load_snapshot(path, env_file, project)
    use_snapshot_images(data)
    compose = _compose_argv(path, env_file, project)
    states = query_dependency_containers(compose, project)
    for service in AUTOSTART_SERVICES:
        expected = expected_states[service]
        now = states[service]
        if now["id"] != expected["id"] or now["status"] != expected["status"]:
            raise ValueError(
                f"{service} 容器 ID 或状态与初查不一致（{expected['status']} -> {now['status']}），拒绝按本次启动处理"
            )
    rendered = compose_config(path / "compose.yaml", env_file, project)
    for service in AUTOSTART_SERVICES:
        cid = expected_states[service]["id"]
        actual_image = docker("inspect", "--format", "{{.Image}}", cid)
        if service in BACKENDS:
            expected_image = data["applications"][service]["image_id"]
        else:
            ref = data["upstream_images"][UPSTREAM_SERVICES[service]]
            expected_image = docker("image", "inspect", "--format", "{{.Id}}", ref)
        if actual_image != expected_image:
            raise ValueError(f"{service} 原容器实际镜像 ID 与 current/上游镜像不符，拒绝启动")
        expected_vols = _named_volumes(rendered, service, project)
        if expected_vols:
            mounts = _mounts_set_for_cid(cid)
            for volume, target in sorted(expected_vols.items()):
                if ("volume", volume, target) not in mounts:
                    raise ValueError(f"{service} 原容器持久卷挂载不符：{volume} → {target}")
                try:
                    docker("volume", "inspect", volume)
                except ValueError as exc:
                    raise ValueError(f"{service} 持久卷不存在或不可读：{volume}") from exc


def running_container(compose: list[str], service: str) -> str:
    """不存在/已退出返回空；Docker 读取失败或状态未知明确报错。"""
    cid = docker(*compose, "ps", "--all", "-q", service)
    if not cid:
        return ""
    running = docker("inspect", "--format", "{{.State.Running}}", cid)
    if running not in ("true", "false"):
        raise ValueError(f"容器运行状态未知：{service}")
    return cid if running == "true" else ""


def run_check_container(
    compose: list[str],
    project: str,
    service: str,
    arguments: list[str],
    *,
    kind: str,
    timeout: float,
) -> subprocess.CompletedProcess:
    """短时纯检查容器共用限时/清理边界，不执行 API 启动或初始化。"""
    probe = f"{project}-{kind}-check-{uuid.uuid4().hex[:12]}"
    command = shlex.split(os.environ.get("DOCKER_BIN", "docker --context default"))
    try:
        result = subprocess.run(
            command
            + compose
            + [
                "run",
                "--rm",
                "--no-deps",
                "--pull",
                "never",
                "-T",
                "--name",
                probe,
                "--entrypoint",
                "python",
                service,
            ]
            + arguments,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return result
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"部署预检超时（{timeout}s）：{probe}") from exc
    finally:
        # --rm 负责正常退出；超时终止 Docker 客户端后仍须清理已创建的检查容器。
        try:
            subprocess.run(
                command + ["rm", "-f", probe],
                capture_output=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            print(f"检查容器清理受阻，请核对：{probe}", file=sys.stderr)


# 只核对一个数据库（手工恢复后的交接）：在应用网络上的一次性检查容器里，复用 smoke.py 里对应的只读检查器。
# smoke.py 是两个后端镜像的构建输入，不为这个入口改它。
_ONLY_CHECK = (
    "from deploy.scripts.smoke import build_default_infra_checkers; "
    "build_default_infra_checkers()[{database!r}]()"
)


def run_infra_check(
    compose: list[str], project: str, *, timeout: float = 60, only: str | None = None
) -> None:
    if only is not None:
        if only not in DATABASES:
            raise ValueError(f"未知数据库：{only}")
        result = run_check_container(
            compose,
            project,
            "metaweave",
            ["-c", _ONLY_CHECK.format(database=only)],
            kind=f"infra-{only}",
            timeout=timeout,
        )
        if result.returncode:
            # 与下面的整套检查一样，只报告失败组件，不回显原始异常/凭据。
            raise ValueError(f"基础设施预检失败：{only}")
        return
    result = run_check_container(
        compose,
        project,
        "metaweave",
        ["/app/deploy/scripts/smoke.py", "--scope", "infra"],
        kind="infra",
        timeout=timeout,
    )
    if result.returncode:
        # SDK 异常可能含连接信息，只报告失败组件，不回显原始异常/凭据。
        failed = [
            name
            for name in ("postgres", "neo4j", "milvus")
            if any(line.startswith(name + ":") for line in result.stderr.splitlines())
        ]
        raise ValueError("基础设施预检失败：" + (", ".join(failed) or "检查器执行异常"))


def parse_control_state(text: str, *, maintaining: bool | None = None) -> dict:
    try:
        state = json.loads(text)
    except ValueError as exc:
        raise ValueError("控制状态不是合法 JSON") from exc
    if (
        not isinstance(state, dict)
        or type(state.get("deployment_contract_version")) is not int
        or state["deployment_contract_version"] != 1
        or type(state.get("maintaining")) is not bool
        or type(state.get("active")) is not int
        or state["active"] < 0
    ):
        raise ValueError("控制状态/契约不支持")
    if maintaining is not None and state["maintaining"] is not maintaining:
        raise ValueError("后端维护状态与当前阶段不符")
    return state


def preflight(
    data: dict,
    compose: list[str],
    project: str,
    allow_missing: bool,
    require_open: bool = False,
    skip: tuple[str, ...] = (),
) -> None:
    skipped = set(skip)
    unknown = skipped - set(SERVICES)
    if unknown:
        raise ValueError(f"跳过预检的服务未知：{', '.join(sorted(unknown))}")
    for service, key in UPSTREAM_SERVICES.items():
        if service in skipped:
            continue
        cid = running_container(compose, service)
        if not cid or docker("inspect", "--format", "{{.Image}}", cid) != docker(
            "image", "inspect", "--format", "{{.Id}}", data["upstream_images"][key]
        ):
            raise ValueError(f"上游容器未运行或镜像 ID 不匹配：{service}")
    for service, port, prefix in (
        ("metaweave", 8001, "/api/_deploy"),
        ("nl2sql", 8008, "/api/v2/_deploy"),
    ):
        if service in skipped:
            continue
        if not running_container(compose, service):
            if allow_missing:
                continue
            raise ValueError(f"当前后端未运行：{service}；请使用恢复入口")
        text = docker(
            *compose,
            "exec",
            "-T",
            service,
            "sh",
            "-eu",
            "-c",
            ': "${DEPLOY_CONTROL_TOKEN:?缺少控制令牌}"; '
            'printf "X-InsightWeave-Deploy-Token: %s\\n" "$DEPLOY_CONTROL_TOKEN" | '
            'curl --noproxy "*" --fail --silent --show-error --connect-timeout 3 '
            f"--max-time 10 --header @- http://127.0.0.1:{port}{prefix}/state",
        )
        try:
            state = parse_control_state(text)
        except ValueError as exc:
            raise ValueError(f"{service}：{exc}") from exc
        if require_open and state["maintaining"]:
            raise ValueError(f"后端仍处于维护：{service}")
    for service, code in TARGET_CONFIG_CHECKS.items():
        if service in skipped:
            continue
        result = run_check_container(
            compose,
            project,
            service,
            ["-c", code],
            kind=f"config-{service}",
            timeout=30,
        )
        if result.returncode:
            raise ValueError(f"目标配置预检失败：{service}")
    compose_file = Path(compose[compose.index("-f") + 1])
    env_file = Path(compose[compose.index("--env-file") + 1])
    rendered = compose_config(compose_file, env_file, project)
    for service in SERVICES:
        if service in skipped:
            continue
        problem = running_volume_problem(compose, project, rendered, service)
        if problem:
            raise ValueError(problem)
    if not skipped.intersection(DATABASES):
        run_infra_check(compose, project)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("active")
    ports = sub.add_parser("ports")
    ports.add_argument("--project", required=True)
    candidate = sub.add_parser("candidate")
    candidate.add_argument("--release-id", required=True)
    candidate.add_argument("--source-sha", required=True)
    candidate.add_argument("--contract", type=Path, required=True)
    candidate.add_argument("--output", type=Path, required=True)
    candidate.add_argument(
        "--plan",
        type=Path,
        help="release_inputs.py plan 写出的构建计划；省略时三个镜像都按本次 release_id 生成（补登记历史版本用）",
    )
    checked = sub.add_parser("check-candidate")
    checked.add_argument("--candidate", type=Path, required=True)
    checked.add_argument("--release-id", required=True)
    checked.add_argument("--source-sha", required=True)
    checked.add_argument("--base-snapshot", type=Path, help="普通发布：现场 current 的快照目录")
    checked.add_argument("--env-file", type=Path, help="普通发布：deploy.env，用来加载基线快照")
    checked.add_argument(
        "--bootstrap",
        action="store_true",
        help="首次安装：候选须没有发布基线，三个镜像都是本次构建的",
    )
    difference = sub.add_parser("compose-diff")
    difference.add_argument("--current", type=Path, required=True, help="现场 current 的快照目录")
    difference.add_argument(
        "--candidate", type=Path, required=True, help="实际指定的候选 Compose 文件本身（不是目录）"
    )
    difference.add_argument("--env-file", type=Path, required=True)
    difference.add_argument("--project", required=True)
    pending = sub.add_parser("pending-rebuilds")
    pending.add_argument("--state", type=Path, required=True)
    pending.add_argument("--merge", default=None)
    dep_containers = sub.add_parser("dependency-containers")
    dep_containers.add_argument("--snapshot", type=Path, required=True)
    dep_containers.add_argument("--env-file", type=Path, required=True)
    dep_containers.add_argument("--project", required=True)
    precheck_auto = sub.add_parser("precheck-autostart")
    precheck_auto.add_argument("--snapshot", type=Path, required=True)
    precheck_auto.add_argument("--env-file", type=Path, required=True)
    precheck_auto.add_argument("--project", required=True)
    precheck_auto.add_argument("--expected-states", required=True)
    timeout = sub.add_parser("stop-timeout")
    timeout.add_argument("--compose-file", type=Path, required=True)
    timeout.add_argument("--env-file", type=Path, required=True)
    timeout.add_argument("--project", required=True)
    timeout.add_argument("--service", choices=DATABASES, required=True)
    plugin = sub.add_parser("plugin-volume")
    plugin.add_argument("--compose-file", type=Path, required=True)
    plugin.add_argument("--env-file", type=Path, required=True)
    plugin.add_argument("--project", required=True)
    snapshot = sub.add_parser("snapshot")
    snapshot.add_argument("--release-id", required=True)
    snapshot.add_argument("--source-sha", required=True)
    snapshot.add_argument("--candidate", type=Path, required=True)
    snapshot.add_argument("--compose-file", type=Path, required=True)
    snapshot.add_argument("--releases-dir", type=Path, required=True)
    snapshot.add_argument("--env-file", type=Path, required=True)
    snapshot.add_argument("--project", default=DEFAULT_PROJECT)
    for command in ("load", "verify-running", "preflight", "infra", "mounts"):
        action = sub.add_parser(command)
        action.add_argument("--snapshot", type=Path, required=True)
        action.add_argument("--env-file", type=Path, required=True)
        if command != "load":
            action.add_argument("--project", required=True)
        else:
            # load 的现有调用者不传项目名；它只用于规范化渲染快照 Compose，不影响相对路径 bind 的识别
            action.add_argument("--project", default=DEFAULT_PROJECT)
        if command == "verify-running":
            action.add_argument("--backends-only", action="store_true")
            action.add_argument(
                "--only", choices=APPS, help="只核验这一个应用的运行身份（doc 17.1 §3.3 同版本恢复时逐个应用判断）"
            )
        if command == "preflight":
            action.add_argument("--allow-missing-backends", action="store_true")
            action.add_argument("--require-open-backends", action="store_true")
            action.add_argument("--skip-services", default="", help="恢复时已开始重建、允许缺失的服务，逗号分隔")
        if command == "infra":
            action.add_argument("--only", choices=DATABASES, help="只核对这一个数据库（手工恢复后的交接）")
    args = parser.parse_args()
    try:
        if args.command == "active":
            print(parse_control_state(sys.stdin.read(), maintaining=True)["active"])
        elif args.command == "ports":
            check_ports(args.project)
        elif args.command == "candidate":
            contract = read_json(args.contract)
            plan = read_json(args.plan) if args.plan else None
            if plan is not None and (
                plan.get("release_id") != args.release_id
                or plan.get("source_sha") != args.source_sha
            ):
                raise ValueError("构建计划与本次发布不一致")
            planned = (plan or {}).get("applications", {})
            if plan is not None and (
                not isinstance(planned, dict) or set(planned) != set(APPS)
            ):
                raise ValueError("构建计划须包含三个应用")
            # 没有构建计划：三个镜像都是本次 release_id（为历史版本补登记快照用，doc 17 之前的格式）
            applications = {}
            for app in APPS:
                if plan is None:
                    entry = {"image": f"insightweave/{app}:{args.release_id}"}
                else:
                    selected = planned[app]
                    if not isinstance(selected, dict) or selected.get("action") not in (
                        "build",
                        "reuse",
                    ):
                        raise ValueError(f"构建计划无效：{app}")
                    entry = {
                        "image": selected.get("image"),
                        "build_input_sha256": selected.get("build_input_sha256"),
                    }
                if not isinstance(entry["image"], str):
                    raise ValueError(f"构建计划缺少镜像引用：{app}")
                entry["image_id"] = docker(
                    "image", "inspect", "--format", "{{.Id}}", entry["image"]
                )
                applications[app] = entry
            for app in APPS:  # 复用的镜像须仍是计划选定的那一个
                if planned.get(app, {}).get("action") == "reuse" and applications[app][
                    "image_id"
                ] != planned[app].get("image_id"):
                    raise ValueError(f"复用的镜像 ID 与基线不符：{app}")
            data = {
                "release_id": args.release_id,
                "source_sha": args.source_sha,
                "base_release_id": (plan or {}).get("base_release_id"),
                "deployment_contract_version": contract["deployment_contract_version"],
                "applications": applications,
            }
            validate_candidate(data, args.release_id)
            write_json(args.output, data)
        elif args.command == "snapshot":
            create_snapshot(args)
        elif args.command == "check-candidate":
            check_candidate(args)
        elif args.command == "stop-timeout":
            rendered = compose_config(args.compose_file, args.env_file, args.project)
            service = (rendered.get("services") or {}).get(args.service)
            if not isinstance(service, dict):
                raise ValueError(f"Compose 中没有服务：{args.service}")
            seconds = stop_timeout_seconds(service)
            print("" if seconds is None else seconds)
        elif args.command == "plugin-volume":
            rendered = compose_config(args.compose_file, args.env_file, args.project)
            volume = plugin_volume(rendered, args.project)
            if not volume:
                raise ValueError("Neo4j 的 /plugins 未挂载命名卷")
            print(volume)
        elif args.command == "pending-rebuilds":
            result = pending_rebuilds_command(args.state, args.merge)
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        elif args.command == "dependency-containers":
            path = args.snapshot.resolve()
            data = load_snapshot(path, args.env_file, args.project)
            use_snapshot_images(data)
            states = query_dependency_containers(_compose_argv(path, args.env_file, args.project), args.project)
            print(json.dumps(states, ensure_ascii=False, sort_keys=True))
        elif args.command == "precheck-autostart":
            try:
                expected_states = json.loads(args.expected_states)
            except ValueError as exc:
                raise ValueError("--expected-states 不是合法 JSON") from exc
            precheck_autostart(args.snapshot.resolve(), args.env_file, args.project, expected_states)
        elif args.command == "compose-diff":
            difference = compose_changes(
                args.current, args.candidate, args.env_file, args.project
            )
            if difference["blocked"]:
                raise ValueError(
                    "；".join(item["detail"] for item in difference["blocked"])
                )
            print(json.dumps(difference, ensure_ascii=False, sort_keys=True))
        else:
            path = args.snapshot.resolve()
            data = load_snapshot(path, args.env_file, args.project)
            # 一次性检查和运行身份核验都让 Compose 按目标快照插值，不用 deploy.env 或调用方环境里可能缺失、过期的标签
            if args.command in ("preflight", "verify-running", "infra", "mounts"):
                use_snapshot_images(data)
            if args.command == "load":
                for app in APPS:
                    print(data["applications"][app]["image"])
                print(path / "compose.yaml")
            elif args.command == "preflight":
                compose = [
                    "compose",
                    "--project-directory",
                    str(path),
                    "-f",
                    str(path / "compose.yaml"),
                    "--env-file",
                    str(args.env_file),
                    "--project-name",
                    args.project,
                ]
                preflight(
                    data,
                    compose,
                    args.project,
                    args.allow_missing_backends,
                    args.require_open_backends,
                    tuple(filter(None, args.skip_services.split(","))),
                )
            elif args.command == "mounts":
                compose = [
                    "compose", "--project-directory", str(path), "-f", str(path / "compose.yaml"),
                    "--env-file", str(args.env_file), "--project-name", args.project,
                ]
                rendered = compose_config(path / "compose.yaml", args.env_file, args.project)
                for service in SERVICES:
                    problem = running_volume_problem(compose, args.project, rendered, service)
                    if problem:
                        raise ValueError(problem)
            elif args.command == "infra":
                compose = [
                    "compose", "--project-directory", str(path), "-f", str(path / "compose.yaml"),
                    "--env-file", str(args.env_file), "--project-name", args.project,
                ]
                run_infra_check(compose, args.project, only=getattr(args, "only", None))
            else:
                # --backends-only：doc 17 §3.3 发布前只核验两个后端的运行身份，前端由发布脚本按目标镜像判断
                # --only：doc 17.1 §3.3 同版本恢复时逐个应用核验，只把身份不符、缺失或无法确认的应用纳入恢复
                for app in (args.only,) if args.only else (BACKENDS if args.backends_only else APPS):
                    cid = docker(
                        "compose",
                        "--project-directory",
                        str(path),
                        "-f",
                        str(path / "compose.yaml"),
                        "--env-file",
                        str(args.env_file),
                        "--project-name",
                        args.project,
                        "ps",
                        "-q",
                        app,
                    )
                    if (
                        not cid
                        or docker("inspect", "--format", "{{.Image}}", cid)
                        != data["applications"][app]["image_id"]
                    ):
                        raise ValueError(f"运行容器 image ID 不匹配：{app}")
    except (ValueError, OSError, KeyError, TypeError) as exc:
        label = {
            "ports": "宿主端口预检失败",
            "check-candidate": "候选清单核验失败",
            "compose-diff": "Compose 定义比较未通过",
            "pending-rebuilds": "依赖联动名单处理失败",
            "dependency-containers": "原容器状态查询失败",
            "precheck-autostart": "自动启动前预检失败",
        }.get(args.command, "发布快照核验失败")
        print(f"{label}：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
