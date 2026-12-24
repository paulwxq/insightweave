"""prepare_app_env.py 的离线测试（doc 16 §4「读取源文件」「生成和注入」，§5；doc 18 §3）。

运行真实脚本；输入全部是临时目录里的哑值，断言退出码、候选文件内容、权限和错误输出。
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "scripts" / "prepare_app_env.py"


def write(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


class Site:
    """生产配置目录与部署根目录的哑值布局（doc 18 §2）。

    同时放入旧路径诱饵文件（开发 .env、runtime overrides、runtime 正式文件）：
    任何回退读取旧来源的行为都会改变候选内容而在测试里暴露。
    """

    def __init__(self, tmp_path: Path):
        self.prod = tmp_path / "production"
        self.deploy = tmp_path / "runtime"
        self.dev_root = tmp_path / "dev"
        self.base_env = {
            svc: self.prod / f"{svc}.env" for svc in ("metaweave", "nl2sql")
        }
        self.override = {
            svc: self.prod / "overrides" / f"{svc}.env"
            for svc in ("metaweave", "nl2sql")
        }
        self.dev_env = {
            svc: self.dev_root / svc / ".env" for svc in ("metaweave", "nl2sql")
        }
        self.old_override = {
            svc: self.deploy / "config" / "overrides" / f"{svc}.env"
            for svc in ("metaweave", "nl2sql")
        }
        write(self.base_env["metaweave"], ["APP_NAME=metaweave", "KEEP=from-prod"])
        write(self.base_env["nl2sql"], ["APP_NAME=nl2sql"])
        write(self.override["metaweave"], ["DEPLOY_CONTROL_TOKEN=t0k-metaweave"])
        write(self.override["nl2sql"], ["DEPLOY_CONTROL_TOKEN=t0k-nl2sql"])
        for svc in ("metaweave", "nl2sql"):
            write(self.dev_env[svc], [f"DECOY_DEV_{svc}=do-not-read", "KEEP=legacy-dev"])
            write(self.old_override[svc], [f"DECOY_OVR_{svc}=do-not-read"])
            write(self.deploy / "config" / f"{svc}.env", ["DECOY_FORMAL=do-not-read"])

    def run(
        self, release_id="rel-1", extra_env=None, umask=0o022,
        production_root=None, cwd="/",
    ):
        env = {**os.environ, **(extra_env or {})}
        cmd = [
            sys.executable,
            str(TOOL),
            "--production-root",
            str(self.prod if production_root is None else production_root),
            "--deploy-root",
            str(self.deploy),
            f"--release-id={release_id}",
        ]
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=60, check=False,
            env=env, cwd=cwd, umask=umask,
        )

    def candidate(self, release_id="rel-1") -> Path:
        return self.deploy / "config" / ".pending" / release_id


def assert_stopped_before_writing(result, site: Site, *needles: str) -> str:
    assert result.returncode != 0, result.stdout + result.stderr
    assert result.stdout == ""  # 失败时标准输出不输出任何内容
    for needle in needles:
        assert needle in result.stderr, result.stderr
    assert not site.candidate().exists()
    pending = site.deploy / "config" / ".pending"
    assert not pending.exists() or list(pending.iterdir()) == []  # 不留临时目录
    return result.stderr


class TestGenerate:
    def test_values_are_written_literally_and_override_wins(self, tmp_path):
        """开发文件里的各种写法按 python-dotenv 语义取值，再逐行原样写入 raw 文件。"""
        site = Site(tmp_path)
        write(
            site.base_env["metaweave"],
            [
                "# 开发文件里的各种写法",
                "DOLLAR=$HOME",
                "HASH=value # 行内注释",
                'QUOTED="a # not comment"',
                "QUOTED_SINGLE='single $VALUE'",
                "BACKSLASH=C:\\dir\\",
                'PADDED="  padded  "',
                "EQUALS=a=b=c",
                "EMPTY=",
                "HASH_FIRST=#not-a-comment",
                'INNER="say \\"hi\\""',
                "KEEP=from-dev",
            ],
        )
        write(
            site.override["metaweave"],
            ["# Docker 覆盖：同名变量优先", "HASH=overridden", "ADDED_BY_OVERRIDE=1",
             "DEPLOY_CONTROL_TOKEN=t0k-metaweave"],
        )
        result = site.run(umask=0)  # 宽松 umask 下也必须收紧权限
        assert result.returncode == 0, result.stderr
        expected = "\n".join(
            [
                "ADDED_BY_OVERRIDE=1",
                "BACKSLASH=C:\\dir\\",
                "DEPLOY_CONTROL_TOKEN=t0k-metaweave",
                "DOLLAR=$HOME",
                "EMPTY=",
                "EQUALS=a=b=c",
                "HASH=overridden",
                "HASH_FIRST=#not-a-comment",
                'INNER=say "hi"',
                "KEEP=from-dev",
                "PADDED=  padded  ",
                "QUOTED=a # not comment",
                "QUOTED_SINGLE=single $VALUE",
            ]
        ) + "\n"
        candidate = site.candidate()
        assert (candidate / "metaweave.env").read_text(encoding="utf-8") == expected

    def test_services_do_not_share_variables(self, tmp_path):
        site = Site(tmp_path)
        write(site.base_env["nl2sql"], ["ONLY_NL=1", "DEPLOY_CONTROL_TOKEN=from-dev"])
        write(site.override["nl2sql"], ["DEPLOY_CONTROL_TOKEN=t0k-nl2sql"])
        assert site.run().returncode == 0
        candidate = site.candidate()
        assert (candidate / "nl2sql.env").read_text(encoding="utf-8") == (
            "DEPLOY_CONTROL_TOKEN=t0k-nl2sql\nONLY_NL=1\n"
        )
        assert (candidate / "metaweave.env").read_text(encoding="utf-8") == (
            "APP_NAME=metaweave\nDEPLOY_CONTROL_TOKEN=t0k-metaweave\nKEEP=from-prod\n"
        )

    def test_last_assignment_wins_including_an_empty_one(self, tmp_path):
        site = Site(tmp_path)
        write(
            site.base_env["metaweave"],
            ["A=first", "B=keep", "A=second", "B=", "C=dev"],
        )
        write(site.override["metaweave"], ["A="])
        assert site.run().returncode == 0
        assert (site.candidate() / "metaweave.env").read_text(encoding="utf-8") == (
            "A=\nB=\nC=dev\n"
        )

    def test_removed_keys_stay_removed_and_override_keys_survive(self, tmp_path):
        """每次发布都从两份生产源文件重建：基础文件里删掉的变量不出现在候选里（上一份正式配置
        里还有它也不继承）；覆盖文件定义的变量不依赖基础文件，同名变量仍按覆盖值生效。"""
        site = Site(tmp_path)
        write(
            site.base_env["metaweave"],
            ["PINNED=changed-in-dev", "KEEP=from-dev"],
        )
        write(
            site.override["metaweave"],
            ["PINNED=from-override", "OVERRIDE_ONLY=1", "DEPLOY_CONTROL_TOKEN=t0k-metaweave"],
        )
        # 上一份正式配置：开发文件后来删掉了 DEV_ONLY，KEEP 被改名
        write(
            site.deploy / "config" / "metaweave.env",
            ["DEV_ONLY=1", "KEEP=old-name", "STALE_IN_FORMAL=1"],
        )
        assert site.run().returncode == 0
        assert (site.candidate() / "metaweave.env").read_text(encoding="utf-8") == (
            "DEPLOY_CONTROL_TOKEN=t0k-metaweave\n"
            "KEEP=from-dev\n"
            "OVERRIDE_ONLY=1\n"
            "PINNED=from-override\n"
        )

    def test_candidate_is_private_even_under_a_permissive_umask(self, tmp_path):
        site = Site(tmp_path)
        # 父目录已存在且权限过宽时，也要收紧到 0700
        pending = site.deploy / "config" / ".pending"
        pending.mkdir(parents=True)
        pending.chmod(0o755)
        assert site.run(umask=0).returncode == 0
        assert mode(pending) == 0o700
        assert mode(site.candidate()) == 0o700
        for svc in ("metaweave", "nl2sql"):
            assert mode(site.candidate() / f"{svc}.env") == 0o600

    def test_values_come_only_from_files_never_from_the_environment(self, tmp_path):
        site = Site(tmp_path)
        write(site.base_env["metaweave"], ["DOLLAR=$HOME", "ENV_ONLY="])
        assert site.run(extra_env={"HOME": "/elsewhere", "ENV_ONLY": "from-env"}).returncode == 0
        text = (site.candidate() / "metaweave.env").read_text(encoding="utf-8")
        assert "DOLLAR=$HOME\n" in text and "ENV_ONLY=\n" in text

    def test_success_output_reports_counts_but_no_values(self, tmp_path):
        site = Site(tmp_path)
        result = site.run()
        assert result.returncode == 0, result.stderr
        assert str(site.candidate()) in result.stdout
        for svc in ("metaweave", "nl2sql"):
            assert svc in result.stdout
        for value in ("t0k-metaweave", "t0k-nl2sql", "from-prod", "do-not-read"):
            assert value not in result.stdout + result.stderr


class TestStopsBeforeWriting:
    def test_missing_base_file_names_service_and_file_and_never_reads_dev_env(self, tmp_path):
        site = Site(tmp_path)
        assert site.dev_env["nl2sql"].is_file()  # 旧开发文件仍在也不补值
        site.base_env["nl2sql"].unlink()
        assert_stopped_before_writing(
            site.run(), site, "nl2sql", str(site.base_env["nl2sql"])
        )

    def test_missing_override_file_names_service_and_file_and_never_reads_old_override(self, tmp_path):
        site = Site(tmp_path)
        assert site.old_override["metaweave"].is_file()  # 旧 overrides 仍在也不补值
        site.override["metaweave"].unlink()
        assert_stopped_before_writing(
            site.run(), site, "metaweave", str(site.override["metaweave"])
        )

    @pytest.mark.skipif(os.geteuid() == 0, reason="root 无视文件权限")
    def test_unreadable_dev_file_is_reported(self, tmp_path):
        site = Site(tmp_path)
        site.base_env["metaweave"].chmod(0)
        try:
            assert_stopped_before_writing(
                site.run(), site, "metaweave", str(site.base_env["metaweave"])
            )
        finally:
            site.base_env["metaweave"].chmod(0o600)

    @pytest.mark.parametrize(
        ("bad_lines", "needle"),
        [
            (["A=1", "BAREKEY", "C=2"], "BAREKEY"),  # 没有 = 的裸键（第 2 行）
            # 未闭合的引号：报错给出等号前的变量名，但不带出等号后的值
            (["A=1", "BROKEN='s3cret-value-two", "C=2"], "BROKEN"),
            (["A=1", "BAD.KEY=1"], "BAD.KEY"),  # 不是合法的环境变量名
        ],
    )
    def test_invalid_line_reports_file_line_and_name_only(self, tmp_path, bad_lines, needle):
        site = Site(tmp_path)
        write(site.base_env["metaweave"], bad_lines)
        stderr = assert_stopped_before_writing(
            site.run(), site, str(site.base_env["metaweave"]), "2"
        )
        assert needle in stderr
        assert "s3cret" not in stderr

    @pytest.mark.parametrize(
        ("line", "name"),
        [
            ("MULTI='first\nsecond'", "MULTI"),  # 文件里真实的换行
            ('ESCAPED="first\\nsecond"', "ESCAPED"),  # 双引号里的 \n 被解析成换行
            ("CARRIED='first\r\nsecond'", "CARRIED"),  # 回车
        ],
    )
    def test_multiline_values_are_rejected_before_any_candidate_exists(self, tmp_path, line, name):
        site = Site(tmp_path)
        write(site.base_env["metaweave"], ["A=1", line])
        assert_stopped_before_writing(
            site.run(), site, name, str(site.base_env["metaweave"])
        )

    def test_another_variable_value_never_appears_in_the_error(self, tmp_path):
        site = Site(tmp_path)
        write(
            site.base_env["nl2sql"],
            ["SECRET_ONE=s3cret-value-one", "BROKEN='unterminated"],
        )
        stderr = assert_stopped_before_writing(
            site.run(), site, "BROKEN", str(site.base_env["nl2sql"])
        )
        assert "s3cret-value-one" not in stderr

    @pytest.mark.parametrize("release_id", ["../escape", "has space", "-leading", ".dot"])
    def test_release_id_outside_the_allowed_charset_writes_nothing(self, tmp_path, release_id):
        site = Site(tmp_path)
        result = site.run(release_id=release_id)
        assert result.returncode != 0
        assert "--release-id" in result.stderr
        assert not (site.deploy / "config" / ".pending").exists()
        assert (tmp_path / "escape").exists() is False

    @pytest.mark.parametrize("occupied", [True, False])
    def test_existing_candidate_directory_is_never_overwritten(self, tmp_path, occupied):
        """目录里有东西时操作系统会拒绝改名；空目录则能被改名覆盖，必须由脚本自己拦住。"""
        site = Site(tmp_path)
        site.candidate().mkdir(parents=True)
        keep = site.candidate() / "keep.txt"
        if occupied:
            write(keep, ["previous attempt"])
        result = site.run()
        assert result.returncode != 0
        assert str(site.candidate()) in result.stderr
        names = [p.name for p in site.candidate().iterdir()]
        assert names == (["keep.txt"] if occupied else [])
        if occupied:
            assert keep.read_text(encoding="utf-8") == "previous attempt\n"

    @pytest.mark.parametrize("fault", ["missing", "version"])
    def test_missing_or_pinned_mismatched_python_dotenv_stops(self, tmp_path, fault):
        """同步工具固定 python-dotenv==1.2.4：导入不了或版本不符都在写任何文件之前停止。"""
        site = Site(tmp_path)
        shadow = tmp_path / "shadow"
        if fault == "missing":
            write(shadow / "dotenv.py", ['raise ImportError("shadowed for the test")'])
        else:
            info = shadow / "python_dotenv-0.0.0.dist-info"
            info.mkdir(parents=True)
            (info / "METADATA").write_text(
                "Metadata-Version: 2.1\nName: python-dotenv\nVersion: 0.0.0\n",
                encoding="utf-8",
            )
        assert_stopped_before_writing(
            site.run(extra_env={"PYTHONPATH": str(shadow)}), site, "python-dotenv"
        )

    @pytest.mark.parametrize("arg", ["--production-root", "--deploy-root", "--release-id"])
    def test_each_argument_is_required(self, tmp_path, arg):
        site = Site(tmp_path)
        argv = [
            "--production-root", str(site.prod),
            "--deploy-root", str(site.deploy), "--release-id=rel-1",
        ]
        del argv[argv.index(next(item for item in argv if item.startswith(arg))) :]
        result = subprocess.run(
            [sys.executable, str(TOOL), *argv],
            capture_output=True, text=True, check=False, cwd="/",
        )
        assert result.returncode != 0
        assert arg in result.stderr
        assert not (site.deploy / "config" / ".pending").exists()


class TestProductionSourceIsolation:
    @pytest.mark.parametrize("arg", ["", ".", "production", "./production", "sub/../production"])
    def test_relative_or_empty_production_root_is_rejected_even_when_files_exist(
        self, tmp_path, arg
    ):
        site = Site(tmp_path)
        result = site.run(
            production_root=arg, cwd=str(tmp_path)
        )
        assert result.returncode != 0
        assert result.stdout == ""
        assert "--production-root" in result.stderr
        assert "绝对路径" in result.stderr
        assert not site.candidate().exists()
        assert not (site.deploy / "config" / ".pending").exists()

    def test_editing_or_removing_development_and_old_files_never_changes_candidates(
        self, tmp_path
    ):
        site = Site(tmp_path)
        first = site.run(release_id="rel-a")
        assert first.returncode == 0, first.stderr
        snapshots = {
            svc: (site.candidate("rel-a") / f"{svc}.env").read_bytes()
            for svc in ("metaweave", "nl2sql")
        }

        # 修改、删除开发 .env、旧 overrides、runtime 正式文件与前端旧文件，并设置旧环境变量
        site.dev_env["metaweave"].write_text("KEEP=evil-changed\n", encoding="utf-8")
        site.dev_env["nl2sql"].unlink()
        site.old_override["metaweave"].unlink()
        write(site.old_override["nl2sql"], ["DEPLOY_CONTROL_TOKEN=evil-token"])
        for path in (site.deploy / "config" / "metaweave.env",):
            path.write_text("APP_NAME=evil-formal\n", encoding="utf-8")
        write(
            site.dev_root / "frontend" / ".env.docker.local",
            ["VITE_API_BASE_URL=http://127.0.0.1:1"],
        )

        second = site.run(
            release_id="rel-b",
            extra_env={"INSIGHTWEAVE_DEV_PROJECT_ROOT": str(site.dev_root)},
        )
        assert second.returncode == 0, second.stderr
        for svc in ("metaweave", "nl2sql"):
            assert (site.candidate("rel-b") / f"{svc}.env").read_bytes() == snapshots[svc]
            assert b"DECOY_" not in snapshots[svc] and b"evil" not in snapshots[svc]

    def test_old_dev_root_flag_is_no_longer_accepted(self, tmp_path):
        site = Site(tmp_path)
        result = subprocess.run(
            [
                sys.executable,
                str(TOOL),
                "--dev-root",
                str(site.dev_root),
                "--production-root",
                str(site.prod),
                "--deploy-root",
                str(site.deploy),
                "--release-id=rel-x",
            ],
            capture_output=True,
            text=True,
            check=False,
            cwd="/",
        )
        assert result.returncode != 0
        assert not site.candidate("rel-x").exists()
