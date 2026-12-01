"""构建输入摘要、构建计划与归档上下文（doc 17 §3.2、§4.3）：真实的临时 Git 仓库和真实脚本，Docker 用替身。"""

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from deploy.scripts import release_inputs, release_manifest  # noqa: E402

APPS = release_inputs.APPS
ARGS = {"VITE_API_BASE_URL": "http://127.0.0.1:18080", "VITE_NL2SQL_API_BASE_URL": "http://127.0.0.1:18080"}
GIT = ["git", "-c", "user.name=T", "-c", "user.email=t@e.invalid", "-c", "commit.gpgsign=false"]


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        [*GIT, "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(repo: Path, message: str = "change") -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


def write(path: Path, text: str = "x\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def make_repo(tmp_path: Path) -> Path:
    """含全部必需构建输入的临时仓库：目录输入里放一个占位文件；可选输入默认不存在。"""
    repo = tmp_path / "repo"
    for app in APPS:
        for path, _required in release_inputs.build_inputs(app):
            target = repo / path
            if (REPO_ROOT / path).is_dir():
                write(target / "placeholder.txt", f"content of {path}\n")
            else:
                write(target, f"content of {path}\n")
    write(repo / "docs" / "note.md", "与构建无关的内容\n")
    git(repo, "init", "-q")
    commit(repo, "init")
    return repo


def digests(repo: Path, sha: str) -> dict[str, str]:
    return release_inputs.compute_digests(repo, sha, ARGS)


def changed(before: dict[str, str], after: dict[str, str]) -> list[str]:
    return [app for app in APPS if before[app] != after[app]]


def test_digests_are_stable_and_distinct_per_app(tmp_path):
    repo = make_repo(tmp_path)
    sha = git(repo, "rev-parse", "HEAD")
    first = digests(repo, sha)
    assert set(first) == set(APPS) and digests(repo, sha) == first
    assert all(len(value) == 64 and int(value, 16) >= 0 for value in first.values())
    assert len(set(first.values())) == 3


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("nl2sql/src/configs/model.yaml", ["nl2sql"]),  # 只改 NL2SQL 模型 YAML
        ("nl2sql/README.md", ["nl2sql"]),
        ("metaweave/backend/example.py", ["metaweave"]),
        ("frontend/src/App.vue", ["frontend"]),
        ("deploy/nginx/default.conf", ["frontend"]),
        ("deploy/runtime/lifecycle.py", ["metaweave", "nl2sql"]),  # 两个后端共用
        ("deploy/scripts/init_platform.py", ["metaweave", "nl2sql"]),
        ("deploy/scripts/smoke.py", ["metaweave", "nl2sql"]),
        ("deploy/scripts/ci.sh", list(APPS)),  # 共同摘要
        (".dockerignore", list(APPS)),
        ("docs/note.md", []),  # 与构建无关
    ],
)
def test_content_change_recomputes_only_the_affected_apps(tmp_path, path, expected):
    repo = make_repo(tmp_path)
    before = digests(repo, git(repo, "rev-parse", "HEAD"))
    write(repo / path, "changed\n")
    after = digests(repo, commit(repo))
    assert changed(before, after) == expected


def test_deletion_addition_and_rename_inside_a_directory_change_the_digest(tmp_path):
    repo = make_repo(tmp_path)
    write(repo / "nl2sql/src/another.py")
    before = digests(repo, commit(repo, "two files"))
    (repo / "nl2sql/src/another.py").unlink()  # 删除
    removed = digests(repo, commit(repo, "remove"))
    write(repo / "nl2sql/src/added.py")  # 新增
    added = digests(repo, commit(repo, "add"))
    git(repo, "mv", "nl2sql/src/added.py", "nl2sql/src/renamed.py")  # 改名：内容不变
    renamed = digests(repo, commit(repo, "rename"))
    assert len({before["nl2sql"], removed["nl2sql"], added["nl2sql"], renamed["nl2sql"]}) == 4
    assert before["metaweave"] == renamed["metaweave"] and before["frontend"] == renamed["frontend"]


def test_file_mode_and_type_changes_change_the_digest(tmp_path):
    repo = make_repo(tmp_path)
    before = digests(repo, git(repo, "rev-parse", "HEAD"))
    (repo / "frontend/vite.config.ts").chmod(0o755)  # 权限位
    executable = digests(repo, commit(repo, "mode"))
    assert changed(before, executable) == ["frontend"]
    shutil.rmtree(repo / "metaweave/db")  # 目录变成文件：对象类型变化
    write(repo / "metaweave/db")
    replaced = digests(repo, commit(repo, "type"))
    assert executable["metaweave"] != replaced["metaweave"]


@pytest.mark.parametrize(
    ("path", "remove"),
    [
        ("nl2sql/README.md", "unlink"),
        ("metaweave/uv.lock", "unlink"),
        ("frontend/public", "rmtree"),
        (".dockerignore", "unlink"),
        ("deploy/runtime", "rmtree"),
        ("deploy/scripts/ci.sh", "unlink"),
    ],
)
def test_missing_required_input_is_reported_before_any_build(tmp_path, path, remove):
    repo = make_repo(tmp_path)
    target = repo / path
    target.unlink() if remove == "unlink" else shutil.rmtree(target)
    sha = commit(repo, "missing")
    with pytest.raises(ValueError, match=path.split("/")[-1]):
        digests(repo, sha)


def test_optional_inputs_are_recorded_as_present_or_absent(tmp_path):
    repo = make_repo(tmp_path)
    absent = digests(repo, git(repo, "rev-parse", "HEAD"))
    write(repo / ".gitattributes", "*.png binary\n")  # Git 归档规则：仓库里可以没有
    present = digests(repo, commit(repo, "attributes"))
    assert changed(absent, present) == list(APPS)
    write(repo / ".gitattributes", "*.jpg binary\n")
    assert changed(present, digests(repo, commit(repo))) == list(APPS)
    before = digests(repo, git(repo, "rev-parse", "HEAD"))
    write(repo / "nl2sql/Dockerfile.dockerignore", "README.md\n")  # Dockerfile 专用的忽略文件
    assert changed(before, digests(repo, commit(repo))) == ["nl2sql"]


@pytest.mark.parametrize(
    ("path", "rule"),
    [
        ("frontend/.gitattributes", "index.html export-ignore\n"),  # 归档里不再有必需输入
        ("nl2sql/.gitattributes", "src/placeholder.txt text eol=crlf\n"),  # 对象 ID 不变，归档内容变了
    ],
)
def test_tracked_git_attributes_in_any_directory_are_common_inputs(tmp_path, path, rule):
    """Git 归档规则不只在根目录：任何已跟踪的 .gitattributes 都会改变 git archive 的输出（doc 17 §3.2）。
    它们是三个应用的共同输入，因为任何目录下的规则都可能影响到某个应用的 COPY 来源。"""
    repo = make_repo(tmp_path)
    before = digests(repo, git(repo, "rev-parse", "HEAD"))
    write(repo / path, rule)
    sha = commit(repo, "nested attributes")
    assert changed(before, digests(repo, sha)) == list(APPS)
    archive = subprocess.run(  # 用真实的 git archive 证实规则确实生效
        [*GIT, "-C", str(repo), "archive", "--format=tar", sha], check=True, capture_output=True
    ).stdout
    if path.startswith("frontend/"):
        assert b"frontend/index.html" not in archive
        with pytest.raises(ValueError, match="构建上下文缺少必需输入：frontend/index.html"):
            export(repo, sha, tmp_path / "context")  # 首轮三个应用都重建，导出上下文时在构建前报错
    else:
        assert b"content of nl2sql/src\r\n" in archive  # blob 还是原来的 LF，归档出来已经是 CRLF
    (repo / path).unlink()
    assert digests(repo, commit(repo, "remove attributes")) == before


def test_root_git_attributes_is_just_one_of_the_tracked_attribute_files(tmp_path):
    """仓库里没有 .gitattributes 时不计入任何条目；出现和删除根目录的那一份都改变摘要。"""
    repo = make_repo(tmp_path)
    none = digests(repo, git(repo, "rev-parse", "HEAD"))
    write(repo / ".gitattributes", "*.png binary\n")
    present = digests(repo, commit(repo))
    assert changed(none, present) == list(APPS)
    (repo / ".gitattributes").unlink()
    assert digests(repo, commit(repo, "remove")) == none


@pytest.mark.parametrize("name", ["VITE_API_BASE_URL", "VITE_NL2SQL_API_BASE_URL"])
def test_vite_addresses_belong_to_the_frontend_digest(tmp_path, name):
    repo = make_repo(tmp_path)
    sha = git(repo, "rev-parse", "HEAD")
    before = digests(repo, sha)
    after = release_inputs.compute_digests(repo, sha, {**ARGS, name: "http://127.0.0.1:18081"})
    assert changed(before, after) == ["frontend"]


@pytest.mark.parametrize("value", ["", None])
def test_missing_vite_address_is_refused(tmp_path, value):
    repo = make_repo(tmp_path)
    with pytest.raises(ValueError, match="前端 API 地址"):
        release_inputs.compute_digests(repo, git(repo, "rev-parse", "HEAD"), {**ARGS, "VITE_API_BASE_URL": value})


def test_rule_version_and_platform_are_part_of_every_digest(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    sha = git(repo, "rev-parse", "HEAD")
    before = digests(repo, sha)
    monkeypatch.setattr(release_inputs, "RULE_VERSION", release_inputs.RULE_VERSION + 1)
    assert changed(before, digests(repo, sha)) == list(APPS)


def test_invalid_commit_is_refused(tmp_path):
    repo = make_repo(tmp_path)
    with pytest.raises(ValueError, match="源码 SHA"):
        digests(repo, "HEAD --output=/tmp/x")
    with pytest.raises(ValueError):
        digests(repo, "0" * 40)  # 对象不存在的提交


def test_shallow_checkout_yields_the_same_digests(tmp_path):
    """Runner 上是浅检出：摘要只读目标提交的对象，与完整检出的结果相同。"""
    repo = make_repo(tmp_path)
    write(repo / "nl2sql/src/second.py")
    sha = commit(repo, "second")
    shallow = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", f"file://{repo}", str(shallow)],
        check=True, capture_output=True, text=True,
    )
    assert (shallow / ".git" / "shallow").is_file()
    assert git(shallow, "rev-parse", "HEAD") == sha
    assert digests(shallow, sha) == digests(repo, sha)


# ---------------------------------------------------------------- 构建计划


def image_id(image: str) -> str:
    return "sha256:" + hashlib.sha256(image.encode()).hexdigest()


@pytest.fixture
def docker(monkeypatch):
    calls = []

    def run(*args):
        calls.append(args)
        if args[:2] == ("image", "inspect"):
            return image_id(args[-1])
        raise AssertionError(f"unexpected docker call: {args}")

    monkeypatch.setattr(release_manifest, "docker", run)
    return calls


def baseline(tmp_path, repo, sha, digests_in_snapshot=True):
    """已登记的基线快照：镜像与摘要取自提交 sha；digests_in_snapshot=False 模拟 doc 17 之前的快照。"""
    directory = tmp_path / "releases" / "base-rid"
    entries = {}
    for app in APPS:
        image = f"insightweave/{app}:base-rid"
        entries[app] = {"image": image, "image_id": image_id(image)}
        if digests_in_snapshot:
            entries[app]["build_input_sha256"] = digests(repo, sha)[app]
    (directory / "manifest.json").parent.mkdir(parents=True)
    (directory / "manifest.json").write_text(
        json.dumps({"release_id": "base-rid", "applications": entries})
    )
    return directory


def plan(repo, sha, base=None, release_id="next-rid"):
    return release_inputs.make_plan(repo, release_id, sha, ARGS, base)


def test_plan_without_a_baseline_builds_all_three(tmp_path, docker):
    repo = make_repo(tmp_path)
    sha = git(repo, "rev-parse", "HEAD")
    result = plan(repo, sha)
    assert result["base_release_id"] is None
    assert docker == []  # 没有可复用的镜像，不查询 Docker
    for app in APPS:
        assert result["applications"][app] == {
            "build_input_sha256": digests(repo, sha)[app],
            "action": "build",
            "reason": "首次安装，没有基线",
            "image": f"insightweave/{app}:next-rid",
        }


def test_plan_reuses_only_the_apps_whose_inputs_are_unchanged(tmp_path, docker):
    repo = make_repo(tmp_path)
    base = baseline(tmp_path, repo, git(repo, "rev-parse", "HEAD"))
    write(repo / "nl2sql/src/configs/model.yaml", "model: changed\n")
    sha = commit(repo, "yaml only")
    result = plan(repo, sha, base)
    assert result["base_release_id"] == "base-rid"
    assert result["applications"]["nl2sql"] == {
        "build_input_sha256": digests(repo, sha)["nl2sql"], "action": "build",
        "reason": "构建输入与基线不同", "image": "insightweave/nl2sql:next-rid",
    }
    for app in ("metaweave", "frontend"):  # 沿用基线的镜像引用和 ID，不为了换标签而重建
        assert result["applications"][app] == {
            "build_input_sha256": digests(repo, sha)[app], "action": "reuse",
            "reason": "构建输入与基线相同",
            "image": f"insightweave/{app}:base-rid", "image_id": image_id(f"insightweave/{app}:base-rid"),
        }
    assert sorted(call[-1] for call in docker) == ["insightweave/frontend:base-rid", "insightweave/metaweave:base-rid"]


def test_unchanged_inputs_reuse_all_three_images(tmp_path, docker):
    repo = make_repo(tmp_path)
    sha = git(repo, "rev-parse", "HEAD")
    result = plan(repo, sha, baseline(tmp_path, repo, sha))
    assert {entry["action"] for entry in result["applications"].values()} == {"reuse"}


def test_baseline_without_digests_builds_once_per_app(tmp_path):
    """按 doc 16 登记的快照可以直接作为首次启用的基线：没有摘要的应用首轮构建一次。"""
    repo = make_repo(tmp_path)
    sha = git(repo, "rev-parse", "HEAD")
    result = plan(repo, sha, baseline(tmp_path, repo, sha, digests_in_snapshot=False))
    assert all(entry["action"] == "build" for entry in result["applications"].values())
    assert all(entry["reason"] == "基线没有该应用的构建输入摘要" for entry in result["applications"].values())


def test_reusable_image_that_no_longer_matches_its_id_stops_the_plan(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    sha = git(repo, "rev-parse", "HEAD")

    def retagged(*args):
        assert args[:2] == ("image", "inspect")
        return "sha256:" + "9" * 64 if args[-1] == "insightweave/nl2sql:base-rid" else image_id(args[-1])

    monkeypatch.setattr(release_manifest, "docker", retagged)
    with pytest.raises(ValueError, match="nl2sql"):
        plan(repo, sha, baseline(tmp_path, repo, sha))


def test_plan_cli_writes_the_plan_and_prints_one_line_per_app(tmp_path):
    repo = make_repo(tmp_path)
    sha = git(repo, "rev-parse", "HEAD")
    output = tmp_path / "plan.json"
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "deploy/scripts/release_inputs.py"), "plan",
         "--repo", str(repo), "--source-sha", sha, "--release-id", "next-rid",
         "--frontend-api-url", ARGS["VITE_API_BASE_URL"],
         "--frontend-nl2sql-api-url", ARGS["VITE_NL2SQL_API_BASE_URL"], "--output", str(output)],
        capture_output=True, text=True, check=False, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert [line.split("\t")[:2] for line in result.stdout.splitlines()] == [
        ["metaweave", "build"], ["nl2sql", "build"], ["frontend", "build"]
    ]
    assert json.loads(output.read_text()) == plan(repo, sha)


# ---------------------------------------------------------------- 归档构建上下文


def export(repo: Path, sha: str, destination: Path, apps=APPS):
    release_inputs.export_context(repo, sha, destination, list(apps))


def test_export_is_the_whole_commit_without_working_tree_files(tmp_path):
    repo = make_repo(tmp_path)
    write(repo / ".gitignore", "local-only.txt\n")
    sha = commit(repo, "gitignore")
    write(repo / "local-only.txt", "ignored local file\n")
    write(repo / "untracked.txt", "untracked file\n")
    context = tmp_path / "context"
    export(repo, sha, context)
    assert (context / "docs/note.md").is_file()  # 整棵提交树，不传路径清单
    assert (context / "metaweave/metaweave/placeholder.txt").read_text() == "content of metaweave/metaweave\n"
    assert not (context / "local-only.txt").exists() and not (context / "untracked.txt").exists()
    assert not (context / ".git").exists()
    assert (context / ".gitignore").is_file()


def test_export_fails_when_archive_rules_exclude_a_required_input(tmp_path):
    repo = make_repo(tmp_path)
    write(repo / ".gitattributes", "nl2sql/README.md export-ignore\n")
    sha = commit(repo, "export-ignore")
    with pytest.raises(ValueError, match="构建上下文缺少必需输入：nl2sql/README.md"):
        export(repo, sha, tmp_path / "context")
    assert not (tmp_path / "context/nl2sql/README.md").exists()


@pytest.mark.parametrize("umask", [0o022, 0o002, 0o077])
def test_exported_context_modes_do_not_depend_on_the_umask(tmp_path, umask):
    """解包后的权限位固定为 Git 记录的模式。权限位参与 BuildKit 的 COPY 缓存键，不能随执行者的 umask
    变化：Runner 服务是 022，经 sudo 的交互 shell 可能是 002，否则预热过的层正式构建命不中。"""
    repo = make_repo(tmp_path)
    (repo / "frontend/index.html").chmod(0o755)  # 提交里记一个可执行位（100755）
    sha = commit(repo, "executable bit")
    previous = os.umask(umask)
    try:
        export(repo, sha, tmp_path / "context", apps=["frontend"])
    finally:
        os.umask(previous)
    context = tmp_path / "context"
    modes = {path.relative_to(context).as_posix(): stat.S_IMODE(path.stat().st_mode) for path in context.rglob("*")}
    assert modes["frontend/index.html"] == 0o755  # 100755
    assert modes["frontend/package.json"] == 0o644  # 100644
    assert modes["frontend/src"] == 0o755 and modes["deploy"] == 0o755  # 目录
    assert modes["docs/note.md"] == 0o644


def test_export_checks_only_the_apps_that_will_be_built(tmp_path):
    repo = make_repo(tmp_path)
    write(repo / ".gitattributes", "frontend/src export-ignore\n")
    sha = commit(repo)
    export(repo, sha, tmp_path / "backend-context", apps=["metaweave", "nl2sql"])
    with pytest.raises(ValueError, match="frontend/src"):
        export(repo, sha, tmp_path / "frontend-context", apps=["frontend"])


def test_export_rejects_an_unknown_app(tmp_path):
    repo = make_repo(tmp_path)
    with pytest.raises(ValueError, match="未知的应用"):
        export(repo, git(repo, "rev-parse", "HEAD"), tmp_path / "context", apps=["postgres"])


# ---------------------------------------------------------------- Dockerfile 解析与输入表


def instructions(app):
    return release_inputs.dockerfile_instructions(
        (REPO_ROOT / app / "Dockerfile").read_text(encoding="utf-8")
    )


@pytest.mark.parametrize("app", list(APPS))
def test_every_local_context_copy_source_is_a_build_input(app):
    """三个 Dockerfile 读取本地构建上下文的每个来源都要在输入表里；新增 COPY 来源时须同步扩展规则。"""
    assert release_inputs.uncovered_sources(app, instructions(app)) == []


@pytest.mark.parametrize("app", list(APPS))
def test_dockerfiles_declare_only_known_build_arguments(app):
    """新增镜像构建参数时须同步扩展摘要规则和这张表。"""
    assert release_inputs.dockerfile_arg_names(instructions(app)) <= release_inputs.DOCKERFILE_ARGS[app]


def test_input_table_matches_the_documented_rules():
    """doc 17 §3.2 的输入表：路径逐项对应。表里的可选项只有各 Dockerfile 专用的忽略文件；
    Git 归档规则（全部已跟踪的 .gitattributes）不在表里，由 attribute_entries 单独计入共同摘要。"""
    table = {app: dict(release_inputs.build_inputs(app)) for app in APPS}
    assert [path for path, _ in release_inputs.build_inputs("nl2sql")] == [
        ".dockerignore", "deploy/scripts/ci.sh",
        "nl2sql/Dockerfile", "nl2sql/pyproject.toml", "nl2sql/uv.lock", "nl2sql/README.md", "nl2sql/src",
        "deploy/contract.json", "deploy/runtime", "deploy/scripts/init_platform.py", "deploy/scripts/smoke.py",
        "nl2sql/Dockerfile.dockerignore",
    ]
    assert [path for path, _ in release_inputs.build_inputs("metaweave")][2:12] == [
        "metaweave/Dockerfile", "metaweave/pyproject.toml", "metaweave/uv.lock", "metaweave/README.md",
        "metaweave/metaweave", "metaweave/backend", "metaweave/services", "metaweave/configs",
        "metaweave/db", "metaweave/scripts",
    ]
    assert [path for path, _ in release_inputs.build_inputs("frontend")][2:-1] == [
        "frontend/Dockerfile", "frontend/package.json", "frontend/package-lock.json", "frontend/index.html",
        "frontend/vite.config.ts", "frontend/tsconfig.json", "frontend/src", "frontend/public",
        "deploy/nginx/default.conf",
    ]
    optional = {path for app in APPS for path, required in table[app].items() if not required}
    assert optional == {f"{app}/Dockerfile.dockerignore" for app in APPS}
    assert all(table[app][".dockerignore"] and table[app]["deploy/scripts/ci.sh"] for app in APPS)


def test_copy_parser_handles_continuations_json_flags_and_build_stages():
    text = (
        "# comment\n"
        "COPY --chown=a:b \\\n    dir1 dir2 dest\n"
        'COPY ["a b", "c", "dest"]\n'
        "COPY --from=build /app/dist /usr/share/nginx/html\n"
        "RUN echo \\\n  hi\n"
    )
    parsed = release_inputs.dockerfile_instructions(text)
    assert parsed == [
        "COPY --chown=a:b dir1 dir2 dest",
        'COPY ["a b", "c", "dest"]',
        "COPY --from=build /app/dist /usr/share/nginx/html",
        "RUN echo hi",
    ]
    assert [release_inputs.context_sources(line) for line in parsed] == [
        ["dir1", "dir2"], ["a b", "c"], None, None,
    ]


def test_add_and_unlisted_sources_are_reported():
    with pytest.raises(ValueError, match="ADD"):
        release_inputs.context_sources("ADD https://example.com/x /tmp/x")
    assert release_inputs.uncovered_sources(
        "nl2sql", ["COPY deploy/scripts/other.py /app/x"]
    ) == ["deploy/scripts/other.py"]
