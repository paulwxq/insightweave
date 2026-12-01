"""构建输入摘要、构建计划与归档构建上下文（doc 17 §3.2、§4.3）；只用标准库。

只读取目标提交的 Git 对象，不读工作区文件内容，也不需要旧提交，因此浅检出即可工作。
输入表是构建范围的唯一来源：deploy/tests 用它核对三个 Dockerfile 的 COPY 来源和构建参数。
新增镜像构建参数、COPY 来源，或引入其他读取构建上下文的语法时，同时扩展这里的规则和测试。

子命令：
  plan    计算三个应用的 build_input_sha256，对照基线清单决定构建或复用，写出计划 JSON；
          标准输出每个应用一行：<应用>\\t<build|reuse>\\t<镜像引用>
  export  用 git archive 导出整棵提交树作为构建上下文，并核对要构建的应用的必需输入在其中
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

try:  # 作为包模块（deploy.scripts.release_inputs）或直接作为脚本运行都可以
    from . import release_manifest as manifest_tool
except ImportError:  # pragma: no cover - 取决于加载方式
    import release_manifest as manifest_tool

APPS = manifest_tool.APPS
BACKENDS = ("metaweave", "nl2sql")
RULE_VERSION = 1  # 摘要规则变化时递增：所有应用重新计算并构建
PLATFORM = "linux/amd64"
COMMIT_RE = re.compile(r"[0-9a-f]{40}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")

# 三个应用共用的输入：根忽略规则，以及会改变构建语义的公共构建规则（规则版本和 ci.sh 计入摘要）
COMMON = (".dockerignore", "deploy/scripts/ci.sh")
# Git 归档规则：目标提交里所有已跟踪的 .gitattributes（含子目录）也是三个应用的共同输入，见 attribute_entries
GIT_ATTRIBUTES = b".gitattributes"
# 两个后端镜像都复制的部署运行时
BACKEND_SHARED = (
    "deploy/contract.json",
    "deploy/runtime",
    "deploy/scripts/init_platform.py",
    "deploy/scripts/smoke.py",
)
APP_INPUTS = {
    "metaweave": (
        "metaweave/Dockerfile",
        "metaweave/pyproject.toml",
        "metaweave/uv.lock",
        "metaweave/README.md",
        "metaweave/metaweave",
        "metaweave/backend",
        "metaweave/services",
        "metaweave/configs",
        "metaweave/db",
        "metaweave/scripts",
        *BACKEND_SHARED,
    ),
    "nl2sql": (
        "nl2sql/Dockerfile",
        "nl2sql/pyproject.toml",
        "nl2sql/uv.lock",
        "nl2sql/README.md",
        "nl2sql/src",
        *BACKEND_SHARED,
    ),
    "frontend": (
        "frontend/Dockerfile",
        "frontend/package.json",
        "frontend/package-lock.json",
        "frontend/index.html",
        "frontend/vite.config.ts",
        "frontend/tsconfig.json",
        "frontend/src",
        "frontend/public",
        "deploy/nginx/default.conf",
    ),
}
# 会影响产物、作为构建参数传入的外部输入。APP_GIT_SHA 只描述前端产物的版本，不计入摘要
BUILD_ARGS = {
    "metaweave": (),
    "nl2sql": (),
    "frontend": ("VITE_API_BASE_URL", "VITE_NL2SQL_API_BASE_URL"),
}
# 各 Dockerfile 允许声明的 ARG：只允许上面的构建参数，以及仅在前端实际构建时注入的 APP_GIT_SHA
DOCKERFILE_ARGS = {
    "metaweave": frozenset(),
    "nl2sql": frozenset(),
    "frontend": frozenset(BUILD_ARGS["frontend"]) | {"APP_GIT_SHA"},
}


def build_inputs(app: str) -> tuple[tuple[str, bool], ...]:
    """应用 app 的构建输入路径表：(路径, 是否必需)，顺序固定。目录以非递归的 tree 对象参与摘要。

    各 Dockerfile 专用的忽略文件是可选项：仓库里可以没有，按存在或缺失计入摘要。
    Git 归档规则不在表里，由 attribute_entries 单独取全部已跟踪的 .gitattributes。
    """
    if app not in APP_INPUTS:
        raise ValueError(f"未知的应用：{app}")
    dockerfile = next(path for path in APP_INPUTS[app] if path.endswith("/Dockerfile"))
    return (
        *((path, True) for path in COMMON),
        *((path, True) for path in APP_INPUTS[app]),
        (f"{dockerfile}.dockerignore", False),
    )


def valid_commit(source_sha: object) -> str:
    if not isinstance(source_sha, str) or not COMMIT_RE.fullmatch(source_sha):
        raise ValueError("缺少完整源码 SHA")
    return source_sha


def _git(repo: Path, *args: str) -> bytes:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            check=False,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("读取提交的 Git 对象失败") from exc
    if result.returncode:
        raise ValueError("读取提交的 Git 对象失败")
    return result.stdout


def _parse_ls_tree(output: bytes) -> list[tuple[bytes, bytes, bytes, bytes]]:
    entries = []
    for record in output.split(b"\0"):
        if not record:
            continue
        meta, _, path = record.partition(b"\t")
        mode, kind, object_id = meta.split(b" ")
        entries.append((mode, kind, object_id, path))
    return entries


def tree_entries(
    repo: Path, source_sha: str, paths: list[str]
) -> list[tuple[bytes, bytes, bytes, bytes]]:
    """目标提交里这些路径的 (mode, 类型, 对象 ID, 路径)。不存在的路径被 Git 略过，由调用方核对。"""
    return _parse_ls_tree(_git(repo, "ls-tree", "-z", valid_commit(source_sha), "--", *paths))


def attribute_entries(repo: Path, source_sha: str) -> list[tuple[bytes, bytes, bytes, bytes]]:
    """目标提交里所有已跟踪的 .gitattributes（含子目录），按路径排序。

    构建上下文来自 git archive，归档里有哪些文件、内容如何转换都由这些规则决定：任何目录下的
    规则都可能影响到某个应用的 COPY 来源（export-ignore 会让文件消失，text/eol 会改写内容而对象 ID
    不变），所以它们是三个应用的共同输入。仓库里可以没有这样的文件，此时返回空列表。
    """
    return sorted(
        (
            entry
            for entry in _parse_ls_tree(
                _git(repo, "ls-tree", "-z", "-r", "--full-tree", valid_commit(source_sha))
            )
            if entry[3] == GIT_ATTRIBUTES or entry[3].endswith(b"/" + GIT_ATTRIBUTES)
        ),
        key=lambda entry: entry[3],
    )


def input_digest(
    app: str,
    entries: list[tuple[bytes, bytes, bytes, bytes]],
    absent: list[bytes],
    arguments: list[tuple[str, str]],
) -> str:
    """固定顺序、以 NUL 分界的编码；摘要随规则版本、平台、对象身份和构建参数变化。

    entries 是输入表里的对象和全部已跟踪的 .gitattributes；absent 是表里可选而仓库中没有的路径。
    """
    digest = hashlib.sha256()
    for part in (
        b"insightweave-build-input",
        str(RULE_VERSION).encode(),
        app.encode(),
        PLATFORM.encode(),
    ):
        digest.update(part + b"\0")
    for mode, kind, object_id, path in sorted(entries, key=lambda entry: entry[3]):
        for part in (b"entry", mode, kind, object_id, path):
            digest.update(part + b"\0")
    for path in sorted(absent):
        digest.update(b"absent\0" + path + b"\0")
    for name, value in arguments:
        digest.update(b"arg\0" + name.encode() + b"\0" + value.encode() + b"\0")
    return digest.hexdigest()


def frontend_arguments(api_url: str, nl2sql_api_url: str) -> dict[str, str]:
    values = {"VITE_API_BASE_URL": api_url, "VITE_NL2SQL_API_BASE_URL": nl2sql_api_url}
    if any(not isinstance(value, str) or not value for value in values.values()):
        raise ValueError("缺少前端 API 地址构建参数")
    return values


def compute_digests(
    repo: Path, source_sha: str, arguments: dict[str, str]
) -> dict[str, str]:
    """三个应用的构建输入摘要；任一必需输入缺失即在构建前报错。"""
    frontend_arguments(arguments["VITE_API_BASE_URL"], arguments["VITE_NL2SQL_API_BASE_URL"])
    attributes = attribute_entries(repo, source_sha)  # Git 归档规则：三个应用共用
    digests = {}
    for app in APPS:
        table = build_inputs(app)
        entries = tree_entries(repo, source_sha, [path for path, _ in table])
        found = {path for _, _, _, path in entries}
        missing = [
            path for path, required in table if required and path.encode() not in found
        ]
        if missing:
            raise ValueError(f"{app} 缺少必需的构建输入：{'、'.join(missing)}")
        absent = [
            path.encode() for path, required in table if not required and path.encode() not in found
        ]
        digests[app] = input_digest(
            app, entries + attributes, absent, [(name, arguments[name]) for name in BUILD_ARGS[app]]
        )
    return digests


def make_plan(
    repo: Path,
    release_id: str,
    source_sha: str,
    arguments: dict[str, str],
    base_snapshot: Path | None,
) -> dict:
    """构建计划：输入摘要与基线相同的应用复用基线镜像，其余构建并使用本次 release_id 标签。"""
    digests = compute_digests(repo, source_sha, arguments)
    base = manifest_tool.read_json(base_snapshot / "manifest.json") if base_snapshot else None
    applications = {}
    for app in APPS:
        entry = {"build_input_sha256": digests[app]}
        base_entry = (base or {}).get("applications", {}).get(app)
        if base_entry and base_entry.get("build_input_sha256") == digests[app]:
            entry.update(
                action="reuse",
                reason="构建输入与基线相同",
                image=base_entry["image"],
                image_id=base_entry["image_id"],
            )
        else:
            if base is None:
                reason = "首次安装，没有基线"
            elif not (base_entry or {}).get("build_input_sha256"):
                reason = "基线没有该应用的构建输入摘要"
            else:
                reason = "构建输入与基线不同"
            entry.update(action="build", reason=reason, image=f"insightweave/{app}:{release_id}")
        applications[app] = entry
    # 复用的镜像必须仍在本地，且 ID 与基线清单一致；不符时停止，不悄悄改为重建
    manifest_tool.verify_local_images(
        {
            "applications": {
                app: {"image": entry["image"], "image_id": entry["image_id"]}
                for app, entry in applications.items()
                if entry["action"] == "reuse"
            }
        }
    )
    return {
        "release_id": release_id,
        "source_sha": source_sha,
        "base_release_id": base["release_id"] if base else None,
        "applications": applications,
    }


def export_context(repo: Path, source_sha: str, destination: Path, apps: list[str]) -> None:
    """把已核验提交的整棵树归档并解包到空目录；归档或解包失败、必需输入不在其中都报错。

    解包时把权限位固定为 Git 记录的模式（0644/0755）。git archive 的 tar 条目带 0664/0775，解包时
    再套用执行者的 umask；而权限位参与 BuildKit 的 COPY 缓存键。Runner 服务和经 sudo 的交互 shell 的
    umask 可能不同（本机是 0022 和 0002），固定之后，预热和正式构建不因由谁导出而得到不同的层缓存。
    """
    destination.mkdir(parents=True, exist_ok=True)
    try:
        archive = subprocess.Popen(
            ["git", "-C", str(repo), "archive", "--format=tar", valid_commit(source_sha)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        raise ValueError("无法启动 git archive") from exc
    umask = os.umask(0o022)
    try:
        assert archive.stdout is not None
        extract = subprocess.run(
            [
                "tar", "-x",
                "--no-same-owner",  # 归入执行者名下，不沿用归档里的 root
                "--no-same-permissions",  # 套用 umask（对 root 也生效），得到 0644/0755
                "-C", str(destination),
            ],
            stdin=archive.stdout,
            capture_output=True,
            check=False,
            timeout=600,
        )
        archive.stdout.close()
        archive.communicate(timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        archive.kill()
        archive.communicate()
        raise ValueError("归档或解包构建上下文失败") from exc
    finally:
        os.umask(umask)
    if archive.returncode:
        raise ValueError("git archive 归档构建上下文失败")
    if extract.returncode:
        raise ValueError("解包构建上下文失败")
    missing = [
        path
        for app in apps
        for path, required in build_inputs(app)
        if required and not (destination / path).exists()
    ]
    if missing:
        raise ValueError(f"构建上下文缺少必需输入：{'、'.join(sorted(set(missing)))}")


# ---------------------------------------------------------------- Dockerfile 解析（测试用）

def dockerfile_instructions(text: str) -> list[str]:
    """拼合续行、去掉注释后的指令列表；每条以指令名开头。"""
    instructions: list[str] = []
    buffer: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            buffer.append(stripped[:-1].rstrip())  # 续行符之前的多余空白对 COPY 和 RUN 都没有意义
            continue
        buffer.append(stripped)
        instructions.append(" ".join(buffer))
        buffer = []
    if buffer:
        instructions.append(" ".join(buffer))
    return instructions


def context_sources(instruction: str) -> list[str] | None:
    """COPY 指令读取本地构建上下文的来源路径（已去掉结尾斜杠）。

    返回 None 表示这条指令不读取上下文（带 --from 的从镜像内阶段复制，或不是 COPY）。
    ADD 可以读取上下文以外的来源，出现即报错，由调用方改为显式扩展规则。
    """
    name, _, rest = instruction.partition(" ")
    name = name.upper()
    if name == "ADD":
        raise ValueError("Dockerfile 使用了 ADD：它会读取构建上下文以外的来源，须显式扩展构建输入规则")
    if name != "COPY" or not rest.strip():
        return None
    if rest.lstrip().startswith("["):
        parts = json.loads(rest)
    else:
        parts = shlex.split(rest)
    if any(part.startswith("--from") for part in parts):
        return None
    sources = [part for part in parts if not part.startswith("--")]
    return [source.rstrip("/") or "/" for source in sources[:-1]]


def dockerfile_arg_names(instructions: list[str]) -> set[str]:
    names = set()
    for instruction in instructions:
        name, _, rest = instruction.partition(" ")
        if name.upper() == "ARG":
            names.add(rest.split("=", 1)[0].strip())
    return names


def uncovered_sources(app: str, instructions: list[str]) -> list[str]:
    """列出该应用 Dockerfile 里没有被输入表覆盖的本地上下文来源。"""
    inputs = [path for path, _ in build_inputs(app)]
    uncovered = []
    for instruction in instructions:
        for source in context_sources(instruction) or []:
            if not any(source == path or source.startswith(path + "/") for path in inputs):
                uncovered.append(source)
    return uncovered


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan")
    plan.add_argument("--repo", type=Path, required=True)
    plan.add_argument("--release-id", required=True)
    plan.add_argument("--source-sha", required=True)
    plan.add_argument("--frontend-api-url", required=True)
    plan.add_argument("--frontend-nl2sql-api-url", required=True)
    plan.add_argument("--base-snapshot", type=Path)
    plan.add_argument("--output", type=Path, required=True)
    export = sub.add_parser("export")
    export.add_argument("--repo", type=Path, required=True)
    export.add_argument("--source-sha", required=True)
    export.add_argument("--destination", type=Path, required=True)
    export.add_argument("--build", required=True, help="要构建的应用，逗号分隔")
    args = parser.parse_args()
    try:
        if args.command == "plan":
            data = make_plan(
                args.repo,
                args.release_id,
                valid_commit(args.source_sha),
                frontend_arguments(args.frontend_api_url, args.frontend_nl2sql_api_url),
                args.base_snapshot,
            )
            manifest_tool.write_json(args.output, data)
            for app in APPS:
                entry = data["applications"][app]
                print(
                    f"{app}\t{entry['action']}\t{entry['image']}\t{entry['reason']}"
                )
        else:
            apps = args.build.split(",")
            if not apps or any(app not in APPS for app in apps):
                raise ValueError("--build 只接受 metaweave、nl2sql、frontend")
            export_context(args.repo, args.source_sha, args.destination, apps)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        label = "构建上下文导出失败" if args.command == "export" else "构建计划失败"
        print(f"{label}：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
