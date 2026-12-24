"""migrate_backend_env.py 的离线测试（doc 18 §5 步骤 3）。

所有输入都是临时目录里的模拟 raw/dotenv 哑值；不读取真实配置，不调用 sudo、Docker 或网络。
断言零差异重合并、特殊字符逐字往返、防覆盖、失败回滚、临时文件清理和错误信息不泄露值。
"""

from __future__ import annotations

import argparse
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deploy.scripts import migrate_backend_env as mig  # noqa: E402
from deploy.scripts import prepare_app_env as env_sync  # noqa: E402

TOOL = REPO_ROOT / "deploy" / "scripts" / "migrate_backend_env.py"
PREPARE_TOOL = REPO_ROOT / "deploy" / "scripts" / "prepare_app_env.py"

BASE_SPECIAL = {
    "PLAIN": "plain-value",
    "DOLLAR": "literal $HOME ${DB_PASSWORD} $1 and $",
    "BACKSLASH": "C:\\temp\\new and \\r and \\\\ double",
    "TAIL_SLASH": "ends-with-backslash\\",
    "QUOTE": 'double " and single \' mixed',
    "BACKSLASH_QUOTE": 'trail-backslash-then-quote\\"',
    "SPACES": "  keep leading and trailing spaces  ",
    "EMPTY": "",
    "EQUALS": "a=b=c==tail",
    "HASH_INLINE": "prefix # not a comment",
    "HASH_START": "#value-starting-with-hash",
    "UNICODE": "中文配置-✓",
    "SHARED_KEY": "shared-from-override",
    "DEPLOY_CONTROL_TOKEN": "tok-formal-dummy",
}

OVERRIDES = {
    "metaweave": {
        "DEPLOY_CONTROL_TOKEN": "tok-formal-dummy",
        "SOURCE_CREDENTIAL_KEY": "shared-cred-key-dummy",
        "SHARED_KEY": "shared-from-override",
        "OVERRIDE_ONLY": "only-in-override",
    },
    "nl2sql": {
        "DEPLOY_CONTROL_TOKEN": "tok-nl-formal",
        "SOURCE_CREDENTIAL_KEY": "shared-cred-key-dummy",
        "OVERRIDE_ONLY_NL": "$LITERAL_NOT_INTERPOLATED",
    },
}


def formal_for(service: str) -> dict[str, str]:
    values = dict(BASE_SPECIAL)
    values.update(OVERRIDES[service])
    if service == "nl2sql":
        values["DEPLOY_CONTROL_TOKEN"] = "tok-nl-formal"
    return values


def write_raw(path: Path, values: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(f"{key}={values[key]}\n" for key in sorted(values)), encoding="utf-8"
    )


def write_dotenv_override(path: Path, values: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # 双引号转义写法与单引号/裸写混用，模拟维护者手写的 overrides
    lines = ["# Docker override dummy template"]
    for key in sorted(values):
        value = values[key]
        if key == "OVERRIDE_ONLY_NL":
            lines.append(f"{key}='{value}'")
        else:
            escaped = value.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'{key}="{escaped}"')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class Site:
    def __init__(self, tmp_path: Path):
        self.tmp_path = tmp_path
        self.deploy_root = tmp_path / "old-runtime"
        self.prod_root = tmp_path / "workspace" / "deploy" / "env" / "production"
        self.tmp_dir = tmp_path / "system-tmp"
        self.tmp_dir.mkdir()
        for service in ("metaweave", "nl2sql"):
            write_raw(
                self.deploy_root / "config" / f"{service}.env", formal_for(service)
            )
            write_dotenv_override(
                self.deploy_root / "config" / "overrides" / f"{service}.env",
                OVERRIDES[service],
            )
        # 模板文件可以预先存在于目标目录，迁移绝不能改动或删除它们
        (self.prod_root / "overrides").mkdir(parents=True)
        (self.prod_root / "metaweave.env.example").write_text("DB_HOST=PLACEHOLDER\n")

    def run_cli(self, *extra: str, prod_root=None, deploy_root=None):
        cmd = [
            sys.executable,  # 故意不加 -B，验证脚本自身不会留下 __pycache__
            str(TOOL),
            "--deploy-root", str(self.deploy_root if deploy_root is None else deploy_root),
            "--production-root", str(self.prod_root if prod_root is None else prod_root),
            *extra,
        ]
        env = {
            **os.environ,
            "TMPDIR": str(self.tmp_dir),
            "DB_PASSWORD": "ambient-must-not-interpolate",
            "LITERAL_NOT_INTERPOLATED": "ambient-override-value",
        }
        env.pop("PYTHONDONTWRITEBYTECODE", None)
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=60, check=False, env=env, cwd="/"
        )

    def assert_no_temp_left(self):
        assert list(self.tmp_dir.iterdir()) == []

    def source_snapshot(self) -> dict[Path, bytes]:
        return {
            p: p.read_bytes()
            for p in sorted((self.deploy_root / "config").rglob("*.env"))
        }


def read_raw_pairs(path: Path) -> dict[str, str]:
    """测试侧独立 raw 解析：按第一个 = 拆分，保留空值和首尾空格。"""
    result = {}
    for line in path.read_text(encoding="utf-8").split("\n"):
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        assert sep
        result[key] = value
    return result


class TestRoundTrip:
    def test_special_characters_zero_diff_dry_run_writes_nothing_to_target(self, tmp_path):
        site = Site(tmp_path)
        before = site.source_snapshot()
        result = site.run_cli()
        assert result.returncode == 0, result.stderr
        assert "验证通过" in result.stdout and "未写入" in result.stdout
        assert not (site.prod_root / "metaweave.env").exists()
        assert not (site.prod_root / "overrides/metaweave.env").exists()
        assert (site.prod_root / "metaweave.env.example").read_text() == "DB_HOST=PLACEHOLDER\n"
        assert site.source_snapshot() == before
        site.assert_no_temp_left()

    def test_apply_installs_four_files_and_real_prepare_tool_reproduces_formal_raw(self, tmp_path):
        site = Site(tmp_path)
        before = site.source_snapshot()
        result = site.run_cli("--apply")
        assert result.returncode == 0, result.stderr
        assert "已安装四份后端生产文件" in result.stdout
        assert "chown paul:iw-runner" in result.stdout and "chmod 0640" in result.stdout

        for rel in mig.TARGET_RELPATHS:
            path = site.prod_root / rel
            assert stat.S_IMODE(path.stat().st_mode) == 0o600

        parse_stream = env_sync.load_parser()
        for service in ("metaweave", "nl2sql"):
            base = env_sync.read_env_file(
                parse_stream, service, site.prod_root / f"{service}.env", "生产基础配置"
            )
            assert not (set(base) & set(OVERRIDES[service])), "基础文件不得保留 overrides 管理的键"
            for key, value in base.items():
                assert value == formal_for(service)[key]
            # 写入基础文件的每个值都用双引号包裹，避免点号开头的特殊字符或 # 被解析器误读
            for line in (site.prod_root / f"{service}.env").read_text().splitlines():
                assert line.partition("=")[2].startswith('"')

            override_bytes = (
                site.deploy_root / "config" / "overrides" / f"{service}.env"
            ).read_bytes()
            assert (site.prod_root / "overrides" / f"{service}.env").read_bytes() == override_bytes

        # 用真实的 prepare_app_env.py 子进程从迁移后的四份文件生成候选，逐键 raw 零差异
        target_runtime = tmp_path / "verify-runtime"
        prep = subprocess.run(
            [
                sys.executable, "-B", str(PREPARE_TOOL),
                "--production-root", str(site.prod_root),
                "--deploy-root", str(target_runtime),
                "--release-id", "post-migration-check",
            ],
            capture_output=True, text=True, timeout=60, check=False, cwd="/",
        )
        assert prep.returncode == 0, prep.stderr
        for service in ("metaweave", "nl2sql"):
            candidate = read_raw_pairs(
                target_runtime / "config/.pending/post-migration-check" / f"{service}.env"
            )
            assert candidate == read_raw_pairs(
                site.deploy_root / "config" / f"{service}.env"
            )

        assert site.source_snapshot() == before
        site.assert_no_temp_left()

    def test_no_bytecode_cache_created_in_script_directory(self, tmp_path):
        script_dir = tmp_path / "clean-source" / "deploy" / "scripts"
        script_dir.mkdir(parents=True)
        for name in ("migrate_backend_env.py", "prepare_app_env.py"):
            shutil.copyfile(REPO_ROOT / "deploy/scripts" / name, script_dir / name)

        site = Site(tmp_path)
        result = subprocess.run(
            [
                sys.executable,
                str(script_dir / "migrate_backend_env.py"),
                "--deploy-root", str(site.deploy_root),
                "--production-root", str(site.prod_root),
            ],
            capture_output=True, text=True, timeout=60, check=False, cwd="/",
        )
        assert result.returncode == 0, result.stderr
        assert not (script_dir / "__pycache__").exists()
        site.assert_no_temp_left()


class TestOverwriteProtection:
    @pytest.mark.parametrize("existing_rel", mig.TARGET_RELPATHS)
    def test_each_existing_target_file_blocks_whole_install_without_overwrite(
        self, tmp_path, existing_rel
    ):
        site = Site(tmp_path)
        existing = site.prod_root / existing_rel
        existing.parent.mkdir(parents=True, exist_ok=True)
        existing.write_text("EXISTING_REAL_VALUE=must-not-overwrite\n", encoding="utf-8")

        result = site.run_cli("--apply")
        assert result.returncode != 0
        assert "拒绝覆盖" in result.stderr
        assert "must-not-overwrite" not in result.stdout + result.stderr
        assert existing.read_text(encoding="utf-8") == "EXISTING_REAL_VALUE=must-not-overwrite\n"
        for rel in mig.TARGET_RELPATHS:
            path = site.prod_root / rel
            if rel != existing_rel:
                assert not path.exists()
        assert (site.prod_root / "metaweave.env.example").is_file()
        site.assert_no_temp_left()

    def test_dry_run_also_refuses_nothing_or_warns_but_apply_preserves_symlink_target(self, tmp_path):
        site = Site(tmp_path)
        outside = tmp_path / "outside.env"
        outside.write_text("KEEP_ME=1\n", encoding="utf-8")
        link = site.prod_root / "overrides" / "nl2sql.env"
        link.symlink_to(outside)
        result = site.run_cli("--apply")
        assert result.returncode != 0
        assert link.is_symlink() and outside.read_text() == "KEEP_ME=1\n"
        assert not (site.prod_root / "nl2sql.env").exists()


class TestFailuresAndCleanup:
    def test_mismatch_reports_service_key_and_diff_type_only_without_values(self, tmp_path):
        site = Site(tmp_path)
        secret_formal = "formal-secret-9f8e7d"
        secret_override = "override-secret-1a2b3c"
        # 让 override 管理键在旧正式配置中的 raw 值与当前 override 不一致，触发零差异拒绝
        override_path = site.deploy_root / "config/overrides/metaweave.env"
        override_path.write_text(
            override_path.read_text().replace("tok-formal-dummy", secret_override),
            encoding="utf-8",
        )
        formal_path = site.deploy_root / "config/metaweave.env"
        formal_path.write_text(
            formal_path.read_text().replace("tok-formal-dummy", secret_formal),
            encoding="utf-8",
        )
        before = site.source_snapshot()
        result = site.run_cli("--apply")
        assert result.returncode != 0
        combined = result.stdout + result.stderr
        assert "DEPLOY_CONTROL_TOKEN" in combined
        assert "metaweave" in combined
        assert "有效值不一致" in combined
        assert secret_formal not in combined and secret_override not in combined
        assert not (site.prod_root / "metaweave.env").exists()
        assert not (site.prod_root / "overrides/nl2sql.env").exists()
        assert site.source_snapshot() == before
        site.assert_no_temp_left()

    def test_diff_types_for_missing_and_extra_keys(self, tmp_path):
        site = Site(tmp_path)
        staging = tmp_path / "staging"
        (staging / "overrides").mkdir(parents=True)
        planned, _, _ = mig.plan_migration(env_sync.load_parser(), site.deploy_root)
        for rel, data in planned.items():
            (staging / rel).write_bytes(data)
        formal = {svc: formal_for(svc) for svc in mig.SERVICES}
        formal["metaweave"]["MISSING_KEY_SECRET"] = "super-secret-value-aaa"
        # nl2sql 基础里手工塞入一个正式配置没有的键
        nl_base = staging / "nl2sql.env"
        nl_base.write_text(
            nl_base.read_text() + 'EXTRA_IN_CANDIDATE_SECRET="xyz-extra-secret"\n',
            encoding="utf-8",
        )
        diffs = mig.verify_with_release_tool(env_sync.load_parser(), staging, formal)
        joined = "\n".join(diffs)
        assert "metaweave: 变量 MISSING_KEY_SECRET（候选缺失）" in joined
        assert "nl2sql: 变量 EXTRA_IN_CANDIDATE_SECRET（正式配置中不存在）" in joined
        assert "super-secret-value-aaa" not in joined and "xyz-extra-secret" not in joined

    def test_post_install_verification_failure_rolls_back_installed_files_and_dirs(
        self, tmp_path, monkeypatch
    ):
        site = Site(tmp_path)
        shutil.rmtree(site.prod_root)  # 让 production_root 也由本次安装新建
        calls = []
        real_verify = mig.verify_with_release_tool

        def fake_verify(parse_stream, prod_dir, formal_raw):
            calls.append(prod_dir)
            if len(calls) == 2:
                return ["nl2sql: 变量 SECRET_KEY（有效值不一致）"]
            return real_verify(parse_stream, prod_dir, formal_raw)

        monkeypatch.setattr(mig, "verify_with_release_tool", fake_verify)
        args = argparse.Namespace(
            deploy_root=site.deploy_root,
            production_root=site.prod_root,
            apply=True,
        )
        with pytest.raises(env_sync.SyncError, match="安装后复核未达到零差异"):
            mig.run(args)
        assert not site.prod_root.exists()

    def test_partial_install_oserror_cleans_up_created_files(self, tmp_path, monkeypatch):
        site = Site(tmp_path)
        shutil.rmtree(site.prod_root)
        real_write = mig._write_exclusive
        count = 0

        def flaky_write(path, data, created=None):
            nonlocal count
            count += 1
            # 前 4 次写入 staging 临时目录成功，安装到目标目录的第 3 份文件时注入失败
            if count == 7:
                raise OSError("simulated disk error with secret payload")
            return real_write(path, data, created)

        monkeypatch.setattr(mig, "_write_exclusive", flaky_write)
        args = argparse.Namespace(
            deploy_root=site.deploy_root,
            production_root=site.prod_root,
            apply=True,
        )
        with pytest.raises(env_sync.SyncError) as excinfo:
            mig.run(args)
        assert "simulated disk error" not in str(excinfo.value)
        assert not site.prod_root.exists()

    @pytest.mark.parametrize(
        ("rel", "mutator", "forbidden"),
        [
            (
                "config/metaweave.env",
                lambda text: text + "\nthis-line-has-no-equals-s3cret-leak\n",
                "this-line-has-no-equals-s3cret-leak",
            ),
            (
                "config/metaweave.env",
                lambda text: text + "DUP=one\nDUP=two-secret-value\n",
                "two-secret-value",
            ),
            (
                "config/metaweave.env",
                lambda text: text + "CR_VALUE=abc\rdef\n",
                "abc",
            ),
            (
                "config/overrides/nl2sql.env",
                lambda text: text + "BROKEN_QUOTE='unterminated-secret-value\n",
                "unterminated-secret-value",
            ),
        ],
    )
    def test_invalid_source_files_stop_without_leaking_values(
        self, tmp_path, rel, mutator, forbidden
    ):
        site = Site(tmp_path)
        path = site.deploy_root / rel
        path.write_text(mutator(path.read_text()), encoding="utf-8", newline="")
        result = site.run_cli("--apply")
        assert result.returncode != 0
        assert forbidden not in result.stdout + result.stderr
        assert not (site.prod_root / "metaweave.env").exists()
        assert not (site.prod_root / "nl2sql.env").exists()
        site.assert_no_temp_left()

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("deploy_root", "relative/runtime"),
            ("prod_root", "relative/production"),
            ("deploy_root", ""),
            ("prod_root", "."),
        ],
    )
    def test_relative_or_empty_roots_rejected(self, tmp_path, field, value):
        site = Site(tmp_path)
        kwargs = {field: Path(value) if value != "." else Path(".")}
        result = site.run_cli(**kwargs)
        assert result.returncode != 0
        assert "绝对路径" in result.stderr
        assert not (site.deploy_root / "config/.pending").exists()
