# Doc 18 开发环境与 Compose 生产配置隔离方案

> 实施状态：第 7 节阶段 1–4 的代码、测试与文档改造已完成；第 5 节真机迁移与切换按发布清单和部署手册「首次迁移后端生产配置」授权执行。本文中的“生产环境”指本机用于验证发布流程的 Docker Compose 环境，项目尚未正式上线。

## 1. 两种使用方式

**日常开发只改三个模块各自的 `.env`。需要发布 Docker 时，统一在项目内的 `deploy/env/production/` 维护五份生产配置。**

| 场景 | 操作 | 对发布的影响 |
| --- | --- | --- |
| 日常开发 | 按需启动开发数据库，手工运行前端、MetaWeave 和 NL2SQL | 无需启动整套 Compose。本地修改和提交到本地 `main` 不会触发 GitHub 部署 |
| 准备发布 | 检查本机 Compose 服务和 Runner，从待发布的本地提交创建功能分支，推送并发起 PR | 合并 PR 更新 GitHub 上的 `main` 后，该次推送的 CI 成功就会自动通知私有部署仓。只改文档也一样 |

真机阶段 5 切换前，两个后端把开发 `.env` 与 runtime 中的 overrides 合并用于发布，前端构建还要读取 `frontend/.env.docker.local`。开发试验可能随下一次合并进入 Compose。改造只调整配置来源，保留现有 CI/CD 触发方式，发布频率由维护者决定。

两种方式可以交替使用。配置分开后，数据库和宿主机端口仍需按[现有约定](13_项目Docker容器化与本地CI_CD发布设计.md)安排，不能据此假定数据已经隔离或两套服务能同时运行。

## 2. 配置放在哪里

```text
/opt/projects/insightweave/
├── frontend/.env                       # 前端本地开发
├── metaweave/.env                      # MetaWeave 本地开发
├── nl2sql/.env                         # NL2SQL 本地开发
└── deploy/env/production/
    ├── frontend.env                    # 前端镜像构建
    ├── metaweave.env                   # MetaWeave 生产基础配置
    ├── nl2sql.env                      # NL2SQL 生产基础配置
    └── overrides/
        ├── metaweave.env               # MetaWeave 容器专用配置
        └── nl2sql.env                  # NL2SQL 容器专用配置
```

目录树只列实值。五份生产文件各有一份同目录的 `.env.example` 模板。

- 将 `deploy/env/` 下的 `metaweave.env.example` 和 `nl2sql.env.example` 移到 `deploy/env/production/overrides/`，更新文件头的复制路径和配置来源，同步修改 [TestEnvTemplates](../deploy/tests/test_deployment_contract.py) 中的路径。
- 在 `deploy/env/production/` 下新增前端和两个后端基础模板，只填占位值。`deploy/env/deploy.env.example` 保留原位。

继续使用 `/home/iw-runner/insightweave-runtime/` 保存宿主机 `deploy.env`、生成的后端配置、快照和发布状态。无需手工编辑 `runtime/config/*.env`，不新增项目外的配置目录。

| 要调整的内容 | 维护位置 |
| --- | --- |
| 前端访问两个后端的地址 | 本地用 `frontend/.env`，Docker 构建用 `deploy/env/production/frontend.env`。两者都填写 `VITE_API_BASE_URL` 和 `VITE_NL2SQL_API_BASE_URL` |
| 生产业务库 `DB_*`、模型供应商、API Key、LangSmith、日志级别 | 对应后端的生产基础文件 |
| 容器内平台库、LangGraph、Neo4j、Milvus 连接，CORS、Host、数据源加密密钥和部署控制参数 | 对应后端的 `overrides/` 文件。同一变量尽量只维护一处 |

本地 `npm run dev` 和 `npm run build` 在没有额外覆盖时都使用 `frontend/.env`。Docker 镜像独立构建，不使用本地 `dist/`。前端地址会写入浏览器可见的静态文件，不能包含密码或令牌。

## 3. 发布如何读取配置

本机自动发布、手动发布和首次初始化统一使用两个绝对路径。

| 变量 | 本机取值 |
| --- | --- |
| `INSIGHTWEAVE_PROD_CONFIG_ROOT`（新增） | `/opt/projects/insightweave/deploy/env/production` |
| `DEPLOY_ROOT`（沿用） | `/home/iw-runner/insightweave-runtime` |

- **前端**由 [ci.sh](../deploy/scripts/ci.sh) 在 `check.sh all` 之前用现有 `env_sync_python` 和 `read_env_file` 读取一次生产目录的 `frontend.env`，检查两个地址均非空。用 `node --input-type=module -e` 直接导入 [validateApiBaseUrl](../frontend/src/api/apiBaseUrl.ts)，从标准输入接收两个地址的 JSON 数组并逐一校验。校验失败立即停止，构建摘要和 Docker 构建参数使用同一组已校验的值。
- **后端**由 [prepare_app_env.py](../deploy/scripts/prepare_app_env.py) 分服务合并生产基础文件与 overrides，同名键以 override 为准。沿用 [Doc 16](16_后端环境配置随发布同步设计.md) 的 raw 候选生成、受保护变量检查、验收和正式配置更新流程。
- **生产配置路径**必须是绝对路径。`ci.sh` 和 `prepare_app_env.py` 只从指定的生产目录读取五份实值。路径无效、文件缺失、不可读或解析失败时在构建前停止，不从模块开发文件、旧 overrides、模板或 Runner 源码检出目录补值。
- **公开 CI** 继续使用模板和测试哑配置，无需本机生产目录或生产路径变量。

保存生产文件不会触发部署。下一次自动发布或经授权的完整重跑会重新读取这五份文件。仅修改配置时，按[现有规则](17.1_七服务按变更发布修订方案.md)处理。前端地址改变会重建前端镜像和容器，后端配置改变只替换对应容器并复用镜像。

回退和冒烟沿用[部署手册](../deploy/README.md)。前端地址随目标镜像切换，后端继续使用 runtime 当前正式配置，回退不会改写项目内的五份源文件。

## 4. 文件保护

本机五份生产实值文件统一设为 `paul:iw-runner`、`0640`，`production/` 和 `overrides/` 目录设为 `0755`。本机 `paul` 不属于 `iw-runner` 组，设置属组需用 `sudo`。新建、复制、替换或恢复实值文件后，对每个变动的文件执行以下命令，`$file` 为该文件的绝对路径。

```bash
sudo chown paul:iw-runner "$file" &&
  chmod 0640 "$file" &&
  sudo -u iw-runner test -r "$file"
```

全部通过后再发布。检查和报错时不输出实值。开发文件和 runtime 生成文件的权限保持不变。

重新克隆只能恢复模板。清理或重建工作区前，按部署手册「五份生产配置文件的单独备份与恢复」（`deploy/README.md`）将五份文件手工备份到工作区外的受限目录，保留 `overrides/` 相对路径；恢复时不覆盖已有实值，并按本节恢复权限与 `iw-runner` 可读核对。该备份无需停服、不碰容器或数据卷。保留现有发布中断恢复备份，不增加定时任务。

根 `.gitignore` 保留现有规则，在 `!deploy/env/*.example` 后追加以下内容。生产目录只跟踪五个占位模板。

```gitignore
*.env
!deploy/env/production/
deploy/env/production/*
!deploy/env/production/frontend.env.example
!deploy/env/production/metaweave.env.example
!deploy/env/production/nl2sql.env.example
!deploy/env/production/overrides/
deploy/env/production/overrides/*
!deploy/env/production/overrides/metaweave.env.example
!deploy/env/production/overrides/nl2sql.env.example
```

`check.sh` 用 `git ls-files -z` 写入临时文件并按 NUL 逐条读取原始路径（不经过 Bash 变量存 NUL，也避开 `git ls-files` 默认对中文、引号等路径的引号转义漏检），`git ls-files` 失败或读到违规路径均在套件运行前阻断。CI 检查已跟踪路径，拒绝强制加入的实值文件。

根 `.dockerignore` 保留开发配置排除规则，增加 `**/*.env` 和 `deploy/env/production/`。正式构建继续使用 Git 归档。由于 [构建摘要](../deploy/scripts/release_inputs.py) 包含 `.dockerignore` 和 `ci.sh`，首次切换预计会重建三个应用镜像。

## 5. 一次性迁移与切换

实施时遵循[发布清单](../deploy/AGENT_RELEASE_CHECKLIST.md)和维护者授权。以下步骤只在首次切换时执行，日常发布无需重复。

1. **准备。** 按清单暂停自动发布并确认没有未决任务。先落实忽略规则，手工备份 `frontend/` 下的 `.env.local`、`.env.development.local` 和 `.env.docker.local`，以及两份正式后端配置和两份旧 overrides（runtime 内四份文件可由维护者用 sudo 复制到 `paul` 私有的 `0700` 临时目录保管，权限 `0600`，不在聊天或日志打印内容）。
2. **归并前端。** 确认前两份开发文件只有两个地址且取值一致后，手工将这两行写入 `frontend/.env`。如有其他变量或差异，按开发模式的有效值逐项保留。移走前两份旧文件，排除 shell 同名变量覆盖后运行 `npm run dev`，核对两个页面的请求地址。将 `.env.docker.local` 的两个生产地址复制到生产 `frontend.env` 并核对一致，旧 Docker 文件暂留原位。
3. **迁移后端。** 用一次性脚本 [`deploy/scripts/migrate_backend_env.py`](../deploy/scripts/migrate_backend_env.py)（默认只验证，`--apply` 才安装且拒绝覆盖已有目标文件）将两份旧 overrides 复制到生产目录的 `overrides/`，按 raw 规则读取已验证的正式配置，去掉 overrides 已管理的键。
   - 写入基础文件时，对每个单行值先将 `\` 替换为 `\\`，再将 `"` 替换为 `\"`，最后用双引号包住整个值。`parse_stream` 不做变量插值，`$` 保持原样。
   - 用 `mktemp -d` 创建 `0700` 临时目录（位于工作区外），退出时清理。由于 `/home/iw-runner` 为 `iw-runner` `0700` 而生产目录为 `paul` `0755`，迁移由 **`paul` 身份**执行：先用 `sudo install -m 0600 -o paul -g paul` 把 runtime 四份源文件复制进临时目录的 `config/` 与 `config/overrides/`（保留相对结构、源文件不动），再用 `paul` 可访问且已断言 `python-dotenv==1.2.4` 的解释器（本机 `/opt/projects/insightweave/nl2sql/.venv/bin/python`）先干跑、确认后 `--apply` 到生产目录。不用 root 运行工作区 Python 脚本，也不放宽生产目录权限。具体命令以部署手册「首次迁移后端生产配置」为准。
   - 脚本与发布脚本用同一合并规则在临时目录重新合并，将候选和正式 raw 文件的每条赋值按第一个 `=` 拆分，逐键比较原值，保留空值和首尾空格。避免用 `docker compose config` 的输出比对，以免 `$` 的显示转义造成误判。**必须零差异才切换**，有差异只报告服务名、变量名和差异类型。
   - 安装后五份文件的权限核对循环使用 `set -euo pipefail` 并逐行执行 `sudo chown paul:iw-runner`、`chmod 0640`、`sudo -u iw-runner test -r`，任一步失败立即退出，不继续后续步骤。手动构建 `ci.sh` 时传本机运维 README 登记的已核实 `RUNNER_PATH`（保证 `iw-runner` 可用 `node`、`uv`），不要传 `paul` 的 `PATH`（`paul` 的 node 位于 `0700` 的 `/home/paul` 下）。
4. **切换入口。** 按第 4 节设置并核对五份生产文件的权限。私有仓 `scripts/release_local.sh`、手动发布和初始化入口统一向后端传入 `--production-root "$INSIGHTWEAVE_PROD_CONFIG_ROOT"`，替代 `--dev-root`。前端读取同一个生产目录。
   - 手动发布和初始化时，先在调用方 shell 中按第 3 节设置 `INSIGHTWEAVE_PROD_CONFIG_ROOT`。每次通过 `sudo -u iw-runner env` 启动 `ci.sh` 时，都要在 `env` 参数中显式加入 `INSIGHTWEAVE_PROD_CONFIG_ROOT="$INSIGHTWEAVE_PROD_CONFIG_ROOT"`。前一步传给 `prepare_app_env.py` 的参数不会传到本次构建。部署手册和运维 README 中的手动命令同步更新。
   - 在 `/home/iw-runner/actions-runner/.env` 中加入 `INSIGHTWEAVE_PROD_CONFIG_ROOT=/opt/projects/insightweave/deploy/env/production`，暂时保留 `INSIGHTWEAVE_DEV_PROJECT_ROOT`。
   - 确认通知仍暂停且 Runner 空闲后，执行一次 `sudo systemctl restart actions.runner.paulwxq-insightweave-deploy.aithink.service`。确认 Runner 重新在线并核对两仓版本。日常只修改五份生产文件无需重启 Runner。
5. **验收收尾。** 按清单恢复通知。确认没有重复请求后，经授权完整重跑目标 `main` 提交的来源 CI，验证新入口。验收通过且无在途任务后，再移走旧 `frontend/.env.docker.local` 和 `runtime/config/overrides/` 下两份旧文件，清理仅供旧入口使用的变量。失败时保留原输入和备份，按部署手册恢复。

实施时同步两仓入口测试和说明、[服务启动指南](1_服务启动指南.md)、[开发与提交备忘录](102_开发与提交备忘录.md)、部署手册、发布清单及 Doc 13、13.1、16、17.1 中的旧配置路径。

## 6. 核心验收

| 场景 | 预期结果 |
| --- | --- |
| 手工开发 | 三个模块各用一份开发 `.env` 即可启动，前端两个页面访问预期的本地后端 |
| 开发配置隔离 | 在测试副本中修改或移除三个开发 `.env`，前端构建摘要和两份后端候选均不变 |
| 首次迁移 | 前端生产地址及两份后端有效配置与迁移前一致，首次发布通过现有预检和冒烟 |
| 分别修改生产配置 | 仅改前端地址时只重建前端。仅改 NL2SQL 日志级别时只替换 NL2SQL 容器，三个镜像均复用。后端同名键仍以 override 为准 |
| 缺少生产输入 | 本机发布在构建前停止，不回退读取开发文件。公开 CI 仍可使用哑配置运行 |
| 文件保护 | 五个生产模板可入库，实值文件被 Git 和 Docker 排除，Runner 可读生产输入 |

## 7. 开发实施计划

前四个阶段可以在本地 `main` 上提交，用临时目录和测试配置验证，暂不更新两仓的远端 `main`。第 5 阶段再按第 5 节暂停自动发布、迁移本机配置并协调两仓合并，避免新旧入口混用。

| 阶段 | 修改范围 | 完成条件 |
| --- | --- | --- |
| 1. 配置目录与模板 | 按第 2、4 节移动旧模板、新增基础模板，调整 `.gitignore` 和 `.dockerignore` | 生产目录只有五份模板可入库，测试用实值文件均被 Git 和 Docker 排除 |
| 2. 公开仓改造 | 修改 `prepare_app_env.py` 和 `ci.sh`，编写一次性后端迁移脚本 | 移除开发配置后仍能生成相同的后端候选和前端构建摘要，缺少生产输入时在构建前停止 |
| 3. 私有仓改造 | 修改 `scripts/release_local.sh`，统一自动发布、手动发布和初始化的参数 | 三个入口都向后端传入 `--production-root`，前端从同一目录读取配置，无需旧开发路径变量 |
| 4. 测试与文档 | 补齐两仓自动化测试，更新第 5 节列出的手册、清单和设计文档 | 两仓相关测试通过，公开 CI 无需本机生产目录，文档中的路径和命令与新入口一致 |
| 5. 本机迁移与验收 | 经授权按第 5 节迁移实值、切换入口并验证首次发布 | 迁移前后有效配置零差异，第 6 节六项验收通过后再移走旧发布输入 |
