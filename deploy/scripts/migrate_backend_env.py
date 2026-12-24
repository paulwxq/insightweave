"""一次性把旧 runtime 的后端正式 env 与旧 overrides 迁移到生产配置目录（doc 18 §5 步骤 3）。

默认只验证不写入；加 --apply 才安装四份后端生产文件。任何目标文件已存在时整体拒绝，绝不覆盖。
源目录（--deploy-root）只读，不修改也不删除旧正式文件或旧 overrides。
日志与错误只报告路径、服务、行号、变量名、变量数和差异类型，不输出任何变量值。
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path

# 从干净源码检出运行本脚本时，不能因 import prepare_app_env 留下 __pycache__ 使检出变脏
sys.dont_write_bytecode = True

try:
    from . import prepare_app_env as env_sync
except ImportError:  # 直接作为脚本运行：只把脚本自身所在目录加入导入路径
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import prepare_app_env as env_sync

SERVICES = ("metaweave", "nl2sql")
TEMP_RELEASE_ID = "migrate-backend-once"
TARGET_RELPATHS = tuple(
    rel
    for service in SERVICES
    for rel in (f"{service}.env", f"overrides/{service}.env")
)


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def load_raw(path: Path, service: str) -> dict[str, str]:
    """按发布脚本的 raw 规则逐行读取：第一个 = 分隔，值保留首尾空格、#、引号和 $。

    正式文件应无注释外杂质、重复键或非法键名；报错只带行号和键名，不带值。
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise env_sync.SyncError(
            f"{service} 的配置无法读取：{path}（{type(exc).__name__}）"
        ) from None
    values: dict[str, str] = {}
    for lineno, line in enumerate(text.split("\n"), start=1):
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or not env_sync.KEY_RE.fullmatch(key):
            raise env_sync.SyncError(
                f"{service} 的 {path} 第 {lineno} 行不是合法的 KEY=VALUE 格式"
            )
        if key in values:
            raise env_sync.SyncError(
                f"{service} 的 {path} 第 {lineno} 行重复定义变量 {key}"
            )
        for char, name in env_sync.UNSUPPORTED:
            if char in value:
                raise env_sync.SyncError(
                    f"{service} 的变量 {key}（{path} 第 {lineno} 行）含有{name}"
                )
        values[key] = value
    return values


def encode_dotenv_value(value: str, service: str, key: str) -> str:
    """双引号包裹并转义 \\ 与 "；parse_stream 不插值，$ 保持字面值，可逐字往返 raw 值。"""
    for char, name in env_sync.UNSUPPORTED:
        if char in value:
            raise env_sync.SyncError(f"{service} 的变量 {key} 含有{name}，不能写入单行 dotenv")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _write_exclusive(path: Path, data: bytes, created: list[Path] | None = None) -> None:
    """以 0600 独占创建文件；成功后立即登记到 created，供失败回滚只删本次新建的文件。"""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    if created is not None:
        created.append(path)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        raise


def verify_with_release_tool(
    parse_stream, prod_dir: Path, formal_raw: dict[str, dict[str, str]]
) -> list[str]:
    """在临时目录用发布脚本真实的 merge_service + write_candidate 重合并并逐键比对 raw。"""
    diffs: list[str] = []
    with tempfile.TemporaryDirectory(prefix="iw-backend-migrate-") as tmp:
        runtime_root = Path(tmp) / "runtime"
        merged = {
            service: env_sync.merge_service(parse_stream, prod_dir, service)
            for service in SERVICES
        }
        candidate_dir = env_sync.write_candidate(runtime_root, TEMP_RELEASE_ID, merged)
        for service in SERVICES:
            candidate_raw = load_raw(candidate_dir / f"{service}.env", service)
            expected = formal_raw[service]
            for key in sorted(expected.keys() - candidate_raw.keys()):
                diffs.append(f"{service}: 变量 {key}（候选缺失）")
            for key in sorted(candidate_raw.keys() - expected.keys()):
                diffs.append(f"{service}: 变量 {key}（正式配置中不存在）")
            for key in sorted(expected.keys() & candidate_raw.keys()):
                if expected[key] != candidate_raw[key]:
                    diffs.append(f"{service}: 变量 {key}（有效值不一致）")
    return diffs


def plan_migration(
    parse_stream, deploy_root: Path
) -> tuple[dict[str, bytes], dict[str, dict[str, str]], dict[str, tuple[int, int]]]:
    planned: dict[str, bytes] = {}
    formal_raw: dict[str, dict[str, str]] = {}
    counts: dict[str, tuple[int, int]] = {}
    for service in SERVICES:
        formal_path = deploy_root / "config" / f"{service}.env"
        override_path = deploy_root / "config" / "overrides" / f"{service}.env"
        formal_raw[service] = load_raw(formal_path, service)
        override_values = env_sync.read_env_file(
            parse_stream, service, override_path, "旧 Docker 覆盖文件"
        )
        try:
            override_bytes = override_path.read_bytes()
        except OSError as exc:
            raise env_sync.SyncError(
                f"{service} 的旧 Docker 覆盖文件无法读取：{override_path}（{type(exc).__name__}）"
            ) from None
        base_values = {
            key: value
            for key, value in formal_raw[service].items()
            if key not in override_values
        }
        base_text = "".join(
            f"{key}={encode_dotenv_value(base_values[key], service, key)}\n"
            for key in sorted(base_values)
        )
        planned[f"{service}.env"] = base_text.encode("utf-8")
        planned[f"overrides/{service}.env"] = override_bytes
        counts[service] = (len(base_values), len(override_values))
    return planned, formal_raw, counts


def install_planned(planned: dict[str, bytes], production_root: Path) -> None:
    conflicts = [
        str(production_root / rel)
        for rel in TARGET_RELPATHS
        if (production_root / rel).exists() or (production_root / rel).is_symlink()
    ]
    for directory in (production_root, production_root / "overrides"):
        if directory.exists() and not directory.is_dir():
            conflicts.append(str(directory))
    if conflicts:
        raise env_sync.SyncError(
            "目标已存在，拒绝覆盖且未写入任何文件：" + "、".join(conflicts)
        )

    created: list[Path] = []
    prod_existed = production_root.exists()
    ovr_existed = (production_root / "overrides").exists()
    try:
        (production_root / "overrides").mkdir(mode=0o755, parents=True, exist_ok=True)
        for rel in TARGET_RELPATHS:
            _write_exclusive(production_root / rel, planned[rel], created)
        for directory in (production_root, production_root / "overrides"):
            _fsync_dir(directory)
    except OSError as exc:
        for path in reversed(created):
            path.unlink(missing_ok=True)
        if not ovr_existed and (production_root / "overrides").exists():
            try:
                (production_root / "overrides").rmdir()
            except OSError:
                pass
        if not prod_existed and production_root.exists():
            try:
                production_root.rmdir()
            except OSError:
                pass
        raise env_sync.SyncError(
            f"安装生产文件失败，已清理本次新建文件（{type(exc).__name__}）"
        ) from None


def run(args: argparse.Namespace) -> str:
    if not args.deploy_root.is_absolute():
        raise env_sync.SyncError("--deploy-root 必须是绝对路径")
    if not args.production_root.is_absolute():
        raise env_sync.SyncError("--production-root 必须是绝对路径")

    parse_stream = env_sync.load_parser()
    planned, formal_raw, counts = plan_migration(parse_stream, args.deploy_root)

    # 先在私有临时目录写出计划文件并用发布脚本重合并，验证零差异后才碰目标目录
    with tempfile.TemporaryDirectory(prefix="iw-backend-migrate-") as tmp:
        staging_prod = Path(tmp) / "production"
        (staging_prod / "overrides").mkdir(parents=True)
        for rel in TARGET_RELPATHS:
            _write_exclusive(staging_prod / rel, planned[rel])
        diffs = verify_with_release_tool(parse_stream, staging_prod, formal_raw)

    if diffs:
        for line in diffs:
            print(f"[migrate_backend_env] 差异：{line}", file=sys.stderr)
        raise env_sync.SyncError(
            "后端候选与正式配置未达到逐键零差异，未写入任何目标文件"
        )

    summary = "，".join(
        f"{svc} 基础 {counts[svc][0]} 个/覆盖 {counts[svc][1]} 个变量" for svc in SERVICES
    )
    if not args.apply:
        return f"验证通过（未写入任何文件）：{summary}"

    prod_existed = args.production_root.exists()
    ovr_existed = (args.production_root / "overrides").exists()
    try:
        install_planned(planned, args.production_root)
    except OSError as exc:
        raise env_sync.SyncError(f"安装生产文件失败（{type(exc).__name__}）") from None

    def _rollback_installed() -> None:
        for rel in TARGET_RELPATHS:
            try:
                (args.production_root / rel).unlink(missing_ok=True)
            except OSError:
                pass
        for directory, existed in (
            (args.production_root / "overrides", ovr_existed),
            (args.production_root, prod_existed),
        ):
            if not existed:
                try:
                    directory.rmdir()
                except OSError:
                    pass

    try:
        post_diffs = verify_with_release_tool(
            parse_stream, args.production_root, formal_raw
        )
        for rel in TARGET_RELPATHS:
            if (args.production_root / rel).read_bytes() != planned[rel]:
                post_diffs.append(f"{rel}（安装后文件内容与已验证内容不一致）")
    except BaseException:
        _rollback_installed()
        raise

    if post_diffs:
        _rollback_installed()
        raise env_sync.SyncError(
            "安装后复核未达到零差异，已移除本次安装的四份后端文件："
            + "；".join(post_diffs)
        )

    return (
        f"已安装四份后端生产文件（当前权限 0600，未修改源目录）：{summary}。"
        "发布前请按 Doc 18 §4 执行 sudo chown paul:iw-runner、chmod 0640 并逐份核对 iw-runner 可读"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--deploy-root",
        required=True,
        type=Path,
        help="旧部署根目录绝对路径（只读 config/<服务>.env 与 config/overrides/<服务>.env）",
    )
    parser.add_argument(
        "--production-root",
        required=True,
        type=Path,
        help="目标生产配置目录绝对路径（安装 <服务>.env 与 overrides/<服务>.env）",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="实际安装文件；不加时只做零差异验证，不写目标目录",
    )
    args = parser.parse_args(argv)
    try:
        message = run(args)
    except env_sync.SyncError as exc:
        print(f"[migrate_backend_env] 错误：{exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"[migrate_backend_env] 错误：文件操作失败（{type(exc).__name__}）", file=sys.stderr)
        return 1
    print(f"[migrate_backend_env] {message}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
