# InsightWeave 部署手册

> 对应设计：[doc 13](../docs/13_项目Docker容器化与本地CI_CD发布设计.md) / [doc 13.1](../docs/13.1_镜像与依赖安装明细.md)；发布入口与自动联动见 [doc 15](../docs/15_公开项目与私有部署仓库联动及CI_CD改造方案.md)。
> 首次实施：2026-11-17，六项任务已完成；发布入口按 doc 15 改造，旧入口 `local-release.yml` 已于 2026-11-24 停用并删除。
> 构建缓存与按服务发布见 [doc 17](../docs/17_容器构建缓存与按服务发布设计.md)：依赖层独立于源码，按构建输入摘要决定构建范围，按镜像与配置变化决定替换范围（见下文「构建范围与替换范围」）。
> 配置来源按 [doc 18](../docs/18_开发环境与Compose生产配置隔离方案.md) 改为生产目录 `deploy/env/production/` 的五份文件。真机完成迁移、权限、Runner `.env` 和重启（阶段 5）之前，现场若仍运行旧版公开或控制提交，发布仍读取旧开发路径；两仓合并到远端 `main` 与真机切换须协调执行，避免新旧入口混用。

## 架构概览

```
PR 合并到公开仓 paulwxq/insightweave 的 main
→ 云端 CI（.github/workflows/ci.yml：五个套件 + ci-required）
→ main 的 CI 成功后，notify-deploy.yml 请求私有部署仓 paulwxq/insightweave-deploy
→ 私有 deploy.yml 的 verify（托管 Runner）：核验维护者身份与来源
→ 私有 deploy.yml 的 release（本机 Runner，iw-runner 账号，WSL Debian）：复核后检出该源码提交
    → ci.sh --base-release <current>：基线核对 → 干净 checkout → 离线测试 → 构建计划 → 按服务构建 → 隔离预检
    → deploy.sh release：基线与运行身份核对 → 契约/依赖预检 → 排空 → 替换有变化的应用容器 → 两阶段冒烟 → 状态就绪
→ 私有 deploy.yml 的 finalize（托管 Runner）：确认本次确实部署成功
→ http://localhost:18080 提供完整服务
```

七服务：frontend（Nginx 静态+代理）、metaweave、nl2sql、postgres、neo4j、milvus、attu。

## 日常自动发布前置条件

当前宿主环境使用 Windows Docker Desktop 的 Linux 容器引擎。合并 PR 前，确认 Docker Desktop 已启动、引擎就绪，且 WSL 中实际执行发布的 `iw-runner` 账号能够通过既定 Docker context 访问它；仅打开 Docker Desktop 窗口不代表引擎已经可用。本机 Runner 也须在线。

普通 `deploy.sh release` 更新已有部署，要求：

- `deployment.json` 的 `phase` 为 `ready`，无维护标记，当前版本的可信快照可用，没有 `pending_config_release_id`（非空时须先 `rollback <current>` 恢复，不能与普通联动名单混淆）。可选字段 `pending_dependency_rebuilds` 非空且格式合法时不阻塞普通发布，由脚本自动补齐联动替换与读取验证；格式非法时发布和回退都在启动前报错。
- **Doc 18.2（自动发布执行待发布源码检出里的 `deploy.sh`，能否自动启动取决于本次执行的脚本是否含本方案，不要求此前部署的 `current` 已含该改动；本次执行的脚本不含本方案时仍要求四个基础服务和两个后端已运行）**：六个依赖/应用原容器（`postgres`、`neo4j`、`milvus`、`metaweave`、`nl2sql`、`attu`）各唯一匹配一个本项目原容器且状态为 `running` 或 `exited`。`running` 跳过启动，只有 `exited` 加入按 ID 启动清单；缺失、重复、`created`/`paused`/`restarting`/`removing`/`dead` 或状态未知、标签不符、实际镜像 ID 或持久卷挂载/卷存在性不符、五个宿主端口（`18080`、`3000`、`7474`、`7687`、`6432`）被占用，均在首次 `docker start` 前整批拒绝。单独调用 `preflight` 或 `verify-running` 时，对各自要求运行的服务仍严格核验。
- 启动原容器后，上游镜像、数据库及必要对象、后端控制接口与契约、目标配置解析仍须通过既有预检；排空、按需替换和两阶段冒烟规则不变。
- 候选 Compose 不改变服务集合、四个基础服务镜像、现有持久卷绑定或现有网络定义（禁止项在自动启动前比较并拒绝）；常规服务配置、相对路径挂载文件和现有网络连接变化按 Doc 17.1 发布。

这里要求运行的是**容器**；镜像是构建产物，没有“启动状态”。前端 `frontend` 不提前用旧镜像启动，沿用原发布按目标版本保留、补起或替换的规则。Docker Desktop 中其他项目的容器不需要启动，也不会被启动。

打开 Docker Desktop 本身不启动容器；只有普通 `release`（合并后的自动发布、只改配置后的完整重跑和手动 `release` 共用）会在锁内按需启动 `exited` 原容器。首次安装、回退和手工恢复不自动启动数据库。七个容器已被删除时仍见[恢复当前版本](#七个容器被删除后恢复当前版本)；容器处于 `created`/`paused` 等异常状态或卷/端口异常时，排除故障后重试或走对应恢复入口。

以上是运行环境前提，不能保证整个发布必然成功；来源核验、测试、构建、端口检查和冒烟等仍须通过。

## 部署目录

```
/home/iw-runner/insightweave-runtime/     ← DEPLOY_ROOT（持久，不入 Git）
├── deploy.env               # Compose 插值：数据库密码、镜像 tag
├── config/
│   ├── metaweave.env        # MetaWeave 运行环境（含 LLM key、业务库连接）；由发布程序生成，不手工编辑
│   ├── nl2sql.env           # NL2SQL 运行环境（同上 + LangGraph 持久化）；由发布程序生成，不手工编辑
│   └── .pending/<release_id>/   # 本次发布的候选配置与正式配置备份；发布结束后清理
├── control/                 # 维护标记（发布期间自动创建/移除）
├── state/deployment.json    # 当前/上一版本引用与 phase
├── releases/<release_id>/   # manifest.json、Compose、契约及必要相对配置
└── logs/                    # 部署日志（保留最近 20 次）
```

运行目录 `config/` 下的候选与正式 env 权限为 `0600`、属主 `iw-runner`，不入 Git、不进镜像。两份运行环境 env 自 [doc 16](../docs/16_后端环境配置随发布同步设计.md) 起由每次发布生成；自 [doc 18](../docs/18_开发环境与Compose生产配置隔离方案.md)（阶段 1–4 代码）起，`prepare_app_env.py` 改为读取生产配置目录的五份生产输入文件中的四份后端文件：

```
/opt/projects/insightweave/deploy/env/production/   ← INSIGHTWEAVE_PROD_CONFIG_ROOT（绝对路径）
├── frontend.env               # 前端镜像构建用的两个 VITE_* 地址
├── metaweave.env              # MetaWeave 生产基础配置
├── nl2sql.env                 # NL2SQL 生产基础配置
└── overrides/                 # Docker 专用覆盖：metaweave.env、nl2sql.env（同名键优先）
```

私有入口在构建前运行 `prepare_app_env.py --production-root "$INSIGHTWEAVE_PROD_CONFIG_ROOT"`，分别把生产基础文件与 `overrides/` 下同名覆盖文件合并（覆盖优先），写成本次 `release_id` 的候选配置；前端地址由 `ci.sh` 从同一生产目录的 `frontend.env` 读取。Compose 用 `format: raw` 读取正式/候选文件，值里的 `$`、引号和反斜杠原样进容器。五份实值模板为 `deploy/env/production/frontend.env.example`、`metaweave.env.example`、`nl2sql.env.example` 和 `deploy/env/production/overrides/metaweave.env.example`、`nl2sql.env.example`；实值文件统一设为 `paul:iw-runner`、`0640`（目录 `0755`），并对每个文件以 `sudo -u iw-runner test -r` 核对可读。代码不再读取开发 `.env`、`frontend/.env.docker.local` 或 `runtime/config/overrides/`；路径无效、文件缺失或解析失败时在构建前停止。`deploy.sh` 始终把运行目录下的 `config/metaweave.env`、`config/nl2sql.env` 当作正式配置：排空、恢复时的 Compose 调用，以及这两份文件的比对、更新和恢复用的是同一组路径，不取 `deploy.env` 里 `METAWEAVE_ENV_FILE`、`NL2SQL_ENV_FILE` 的值。这两项仍须保留并指向同一组文件，供手工执行 Compose 命令时使用。回退继续使用 runtime 当前正式配置，不改写项目内的五份生产源文件。

### 发布快照与旧格式过渡

CI 在三个应用镜像预检成功后生成 `deploy/candidate-<release_id>.json`：完整源码 SHA、统一契约版本、三个应用各自实际选中的镜像引用和 image ID、每个应用的构建输入摘要 `build_input_sha256`，以及本次发布所基于的 `base_release_id`（现场 `current`；首次安装为 `null`）。Actions 显式通过 `CANDIDATE_MANIFEST` 将该路径传给发布脚本；本机手动使用时也可指定此变量，默认查找仓库 `deploy/` 下的同名文件。清单必须与当前 checkout 的源码 SHA 一致。

发布前创建 `releases/<release_id>/manifest.json`，增加四项上游镜像引用、`compose.yaml` 和 `contract.json`，以及 Compose 声明的每个相对路径 bind 文件及其 SHA256；文件按原相对目录复制，归属服务登记在 `bind_files`。相对路径 bind 以 Compose 规范化渲染里的 `type: bind` 为准：短语法须以 `./` 或 `../` 开头，不带前缀的名字是命名卷；长语法写明 `type: bind` 时可以用裸相对路径（如 `source: settings.conf`）。加载快照时既核对清单登记的 `bind_files`，也按快照内的 Compose 用同一规则独立确定它声明的挂载，两部分都须有清单条目、同路径文件和一致的哈希；没有 `bind_files` 的旧快照按当时固定的三份文件核对。缺文件、目录挂载、路径越界或目标提交未跟踪都在登记前拒绝。先在同目录临时目录准备，再原子改名；同版本输入不一致时拒绝覆盖。真实应用 env 不复制、不计算凭据哈希。一次发布的快照可以由不同构建版本的镜像组成：复用的镜像沿用原标签，加载和回退只读取这份清单里的实际引用与 ID，不需要再查它最早来自哪次发布（doc 17）。doc 17 之前登记的快照没有构建输入摘要，仍按原有字段核验，可以直接作为首次启用的基线。

手动回退按两个快照的差异选择服务，发布失败后的自动恢复读取 `started_services` 并补入其中数据库的全部直接消费者；均固定原项目名、目标快照、原数据卷和当前受限 env 配置。实际容器 image ID、依赖读取与普通冒烟通过后才记录成功。仅有候选目录不授予回退资格，目标仍限于 current/previous；存在 `started_services` 时必须先 `rollback <current>`，不能直接回退 previous。

**已有 `manifest.env` 旧快照不会自动视为可信新快照。**如果当前成功版本尚无完整 `manifest.json`，新发布在维护前停止，不影响现有容器。首次使用此修复前，维护者须核对旧版本对应的成功 Actions/完整源码 SHA、三个运行容器和本地镜像的 ID，再从该 Git 提交取出上述五个配置文件（不能用当前 checkout 冒充旧配置）。用新 `release_manifest.py candidate` / `snapshot` 在独立临时目录生成快照，再以 `verify-running` 核验；确认四项上游与当前配置一致后，在持有 `state/.lock` 且 Runner 空闲时保留原目录备份、安装已验证的快照。不改 current/previous，不停容器，不猜测缺失信息。无法还原的历史版本保留为旧格式并明确拒绝自动恢复。

### 维护前的契约与依赖预检

日常 release 在写入 `deploying`、维护标记及调用 enter 之前，核验四项运行中上游容器的实际 image ID，并精确解析两个后端的控制状态：契约必须是整数 `1`，`maintaining` 必须是布尔值，`active` 必须是非负整数。`active > 0` 允许通过预检，在随后排空阶段等待；字符串 `"1"`、布尔值或版本 `10` 均不冒充契约 `1`。预检失败不关闭业务入口、不替换应用，也不改变成功版本引用。

随后分别使用目标 MetaWeave、NL2SQL 镜像及当前 env，调用已有的纯配置解析入口，检查平台数据库配置、MetaWeave CORS 及部署开关/令牌/契约；每项最多 30 秒，不启动 API、不连库或调用模型。两项通过后，再以 `docker compose run --rm --no-deps --pull never -T --entrypoint python metaweave /app/deploy/scripts/smoke.py --scope infra` 执行既有只读检查：两个 PG 库和必要对象、Neo4j/APOC、Milvus 目标库。上述短时检查容器不初始化数据、不发布宿主端口，完成后删除，不增加常驻服务；它们复用服务的卷挂载，检查代码不写这些卷。控制请求最多 10 秒，单次 Docker 状态读取最多 30 秒，infra 检查最多 60 秒；超时后按唯一容器名尝试清理，清理最多 10 秒。发布日志只报告失败组件，不回显配置解析或 SDK 原始异常及凭据。

doc 16 起，日常 `release` 的目标配置预检改用本次发布的候选配置，并在同一阶段多核对四件事：候选目录必须是 `$DEPLOY_ROOT/config/.pending/<release_id>` 且两份文件权限为 `0600`；当前快照和候选快照都按 `format: raw` 读取两个后端的 env；候选里的 `DEPLOY_CONTROL_TOKEN`、`SOURCE_CREDENTIAL_KEY` 必须与当前正式值一致；两个候选服务的 `SOURCE_CREDENTIAL_KEY` 必须非空且相同，否则 NL2SQL 解不开 MetaWeave 登记的数据源凭据（`bootstrap` 在任何变更之前对两份正式 env 做同样的核对，全新开发栈因此也受这一条约束）。日志只报告哪个服务的哪一项不符，不输出值。任一不符即停止，同样不关闭入口、不替换容器。

预检通过后，先用当前快照和正式 env 排空旧容器，再切到候选快照和候选配置重建容器；候选配置只用于目标配置预检、创建候选容器和验收。`bootstrap` 在写入 `deploying` 之前做同样的 raw 核对：它登记的快照就是此后发布的基线。

首次 bootstrap 在完成库表初始化、四项上游启动后执行完整预检，再启动前端并冒烟。手动回退与失败恢复允许跳过 Docker 已确认不存在/已停止的后端；仍在运行但控制接口不可达或契约不符时拒绝恢复。排空阶段重新读取容器状态，只对当时仍运行的后端 enter，不将读取失败当作已经停止。每次排空轮询复用同一严格 JSON 解析，并要求 `maintaining=true`；传输失败、截断 JSON 或尚未进入维护均不能当作活动数 0，不替换容器。

### 同版本核验与恢复

`bootstrap <current>` 只核验，不替换容器或重新初始化。除镜像身份和普通请求外，还要求无维护标记、两个后端均已开放；失败保留 current/previous 并标记 `recovery_required`，提示执行 `rollback <current>`。

doc 16 起 `release` 必须带本次发布的候选配置（`CANDIDATE_APP_CONFIG_DIR`），并且 `<release_id>` 不能等于当前 current：复用当前 ID 会直接报错，不替换容器、不改变状态引用。需要同版本只读核验时用 `bootstrap <current>` 或 ready 现场下的 `rollback <current>`。

`rollback <current>` 在 ready 且现场核验通过时不做替换。发现维护标记残留、门闩未开放、镜像不符或普通冒烟失败时，进入已有的预检、排空、应用恢复及两阶段冒烟流程；没有切换记录时只重建运行身份与 `current` 不符或已缺失的应用，健康且匹配的应用保留，定位不到具体服务的故障仍按三个应用全部重建处理；恢复当前版本不改变 previous。存活后端控制不可达时仍拒绝替换，不以恢复为理由强杀。

首次 bootstrap 即使没有旧容器，也先写维护标记，再启动服务并初始化。中断重试只排空已确认仍运行的后端，只有数据库容器的现场可以继续。排空超时不替换容器：正常发布尝试 leave 后，须核验原版本的镜像、开放状态和普通请求，全部通过才写回 ready；失败则保持/重新进入维护并标记 `recovery_required`。原先已处于维护的恢复现场，超时继续保持关闭。leave 或普通冒烟失败后，自动恢复先重新写维护标记、enter 并排空，再执行旧版本恢复预检；预检失败也不开放未知现场。本次已经开始的变更若异常退出，退出处理对尚未收尾的 deploying 重建维护标记、尽力 enter 存活后端，再记录 `recovery_required`，不自动标绿或改写版本引用；控制不可达时不能保证该进程已关闭入口，须人工处理。进程被强制终止仍可能保留 deploying，同属需要核验的非就绪现场。

正常发布保留前端时，要求容器的镜像引用与实际 image ID 均与目标一致；同标签但实际 ID 不符时强制重建。保留前端则在后端就绪后执行 `nginx -t` 和 reload，再做两阶段冒烟，不能只凭标签相同认定已恢复。失败恢复按 `started_services` 重建受影响服务及数据库直接消费者，手动回退按两个快照的实际差异选择服务；保留的前端同样 reload（Doc 17.1）。

### 自动启动已停止的原容器与依赖联动（Doc 18.2）

普通 `release` 在锁内先处理已停止原容器：自动发布执行的是**待发布源码检出里的 `deploy.sh`**，手动发布执行运维检出的 `deploy.sh`，所以能否自动启动取决于本次执行的脚本，不要求此前部署的 `current` 已含本方案。本次执行的脚本不含本方案时，自动启动不生效，仍按原前置条件要求容器已运行。

锁内顺序如下：

1. **基线与 Compose 比较**：核对 `phase=ready`、无维护标记、无 `pending_config_release_id`、`pending_dependency_rebuilds` 格式合法、候选配置目录归属与权限，以及当前快照加载、候选清单/基线/复用镜像核对；保存候选 Compose 路径并在主 Shell 先算 `compose_diff "$current"`，服务集合、基础镜像、持久卷换绑或网络定义变化在启动前拒绝（两份 Compose 的 `format: raw` 检查在后面的快照登记之后才执行）。
2. **查询与整批预检**：子 Shell 固定 `current` 快照 Compose 与镜像变量、正式配置，用快照 Compose 对六个原容器执行 `compose ps --all -q` 并核对项目/服务标签与 `.State.Status`（快照完整性由 `release_manifest.py` 的 `load_snapshot` 核对，不额外重复调用 CLI `load`）。需要启动时，在 `precheck-autostart` 中先对照初查同时复核六个容器 ID **和状态**未变，再核对后端对 `current` 清单、四个基础服务对上游镜像的实际 image ID，核对持久卷名、挂载点与 `volume inspect` 存在性（不调用 `volume create`），并复用 `precheck_ports` 检查全部五个端口。
3. **先记名单再分批启动**：按启动前状态算出本轮新联动（复用 `direct_consumers` 关系），与已有 `pending_dependency_rebuilds` 按库合并去重；有变化时先原子写入状态并在日志列出联动关系，写入失败在首次 `docker start` 前停止。第一条 `start` 前复核六个容器 ID 和状态与初查一致，并在每个目标 `docker start` 前再次确认仍是初查原 ID 且当前状态仍为 `exited`（外部已启动或状态变化一律拒绝，不把外部启动算作本次结果）；只用 `docker start` 按 ID 启动，不用 `compose up`、不拉镜像、不重建容器。只要 `to_start` 非空，第一批启动后（即使三个库本就 running）先等 `postgres`/`neo4j`/`milvus` 全部 healthy 才进入下一批，两批之间保留状态复核，启动第二批后再等 `metaweave`/`nl2sql`/`attu` 这一组（即使本批无启动项）全部 healthy，任一未通过即停止、不进入下一批或替换；健康时点只在 `wait_healthy` 通过后才写入。无启动但有旧联动名单时单独确认名单涉及的库健康；全部运行且无旧名单时不增加健康检查开销。本次启动了后端时，前端运行状态查询失败即停止（不用 `|| true` 当成未运行），原前端仍在运行则立即 `nginx -t` 与 reload；前端已停则留给原流程补起。子 Shell 以 stdout 返回合并名单与健康时点 JSON，诊断日志走 stderr。
4. **回到主 Shell 与原发布流程**：主 Shell 的候选 `COMPOSE_FILE` 未被改变，执行 `verify_running_backends "$current"` 后按已保存的 `diff` 计算初始 `replace`，随后 `snapshot_release` 创建候选快照，再加载候选快照并执行两份 `format: raw` 检查、受保护配置与共享密钥比较、配置差异计算、前端目标状态判断并把 `pending_dependency_rebuilds` 并入 `replace` 去重，之后才进入 `precheck_ports`、`preflight_existing_services`、`plan_consumer_links` 与 APOC/Attu 基线，再到 `state_write deploying`、排空与替换。

**联动只影响容器，不改构建范围**：七个容器全停或仅后端/Attu 停止时，补启动不新增联动名单。数据库因停止被补启动时，把首次启动前仍在运行的 `direct_consumers`（PostgreSQL/Neo4j → MetaWeave、NL2SQL；Milvus → MetaWeave、NL2SQL、Attu）并入 `replace` 并去重（同一应用只替换一次；数据库本身不因此加入 `replace`）。镜像仍按构建输入摘要复用或构建；Compose 变化导致的数据库重建仍走 Doc 17.1 原有联动表与保留读取规则。`docker start` 不计入 `started_services`，实际替换批次仍按原规则登记。

**`pending_dependency_rebuilds` 字段规则**（仅存于 `state/deployment.json`）：

- 示例 `{"postgres": ["metaweave", "nl2sql"]}`。缺失或 `{}` 视为空；字段存在时必须是 JSON 对象，键只能是 `postgres`/`neo4j`/`milvus`，值为非空数组且只含该库直接消费者（`attu` 只能出现在 `milvus` 下）。类型错误、空数组、未知库或不符的依赖关系在启动或改写前报错，不当成空名单；状态文件不可读、非 JSON 或名单非法时，`state_write` 也拒绝改写并保留原文件。
- 写入 `deploying`、`recovery_required`、`ready` 或只清除 `pending_config_release_id`（`--clear-pending`）时都显式保留该名单；`pending_config_release_id` 非空仍要求先恢复，两者语义严格区分。
- 在进入候选快照、维护或替换之前，自动启动子步骤已对所有联动名单涉及的库确认 `healthy` 并仅在确认后记录健康时点（失败保留原版本与名单，不进入维护、不执行 `up`）。替换后在开放入口前通过 `dependency_read` 的 `rebuilt` 路径验证每对名单关联（按 `(数据库, 消费者)` 去重；Attu 先按原流程建连接并采集基线再核对集合）。只有名单内应用全部完成替换、对应读库验证通过，且发布或原版本完整恢复验收成功后，才在写回 `ready` 的同一次原子写入中清除；恢复只覆盖部分联动应用时保留整份名单。

**失败、重试与回退**：自动启动不改写 `current`/`previous`、正式 env 或维护标记。在自动启动子步骤和随后的 `verify_running_backends` 阶段失败时（启动、健康等待、前端状态查询、Nginx 刷新或启动前预检失败），**不创建本次发布快照**、`phase` 保持 `ready`、不写 `deploying`、不动正式配置与维护标记，已启动的原容器保留不自动停回，联动名单保留。`snapshot_release` 之后的 `format: raw`、受保护配置、目标预检等阶段失败同样发生在 `deploying` 之前，但候选快照可能已登记。`ready` 只反映部署记录，不证明容器运行。重跑条件是现场 `ready`、无维护标记、无 `pending_config_release_id`、无在途发布且来源仍有效：优先完整重跑普通发布，只补启仍为 `exited` 的容器并自动完成剩余联动，不要求手工清空名单。

`rollback` 在锁内先校验名单，在改写正式配置或切换容器前判断：名单为空时沿用原流程；非空时 `rollback previous` 一律拒绝，`rollback current` 在 `ready` 且无其他待恢复事项时拒绝并提示重跑普通发布（不误报“同版本核验通过”）。现场处于 `deploying`/`recovery_required`、有 `started_services`、`pending_config_release_id` 或维护标记等需要恢复的情形允许恢复 `current`：若仅恢复正式配置（如 `ready` 下同时有 `pending_config_release_id` 且公共核验通过），只清除 `pending_config_release_id`，日志明确写明“仅恢复并核对了正式配置、仍需重跑普通发布”而不输出“同版本核验通过”，名单继续保留；部分容器恢复同样保留整份名单，只有全部联动应用重建且读库验证通过的恢复才清除。回退不会用 `docker start` 启动已停止数据库，不能用 `rollback <current>` 代替自动启动。

### 构建范围与替换范围（doc 17）

**基线。** 日常发布以 `deployment.json` 的 `current` 快照为基线。`ci.sh <release_id> --base-release <current>` 在测试和构建之前核对：`phase=ready`、`current` 等于传入的基线、没有维护标记、没有 `pending_config_release_id`，基线清单、快照文件和本地镜像有效。手动与自动发布共用这一处检查。首次安装用 `ci.sh <release_id> --bootstrap`，三个应用全部构建；两个模式必须二选一。缺少可信基线或基线镜像 ID 不符时停止，按现有恢复流程处理。

**构建范围。** [`deploy/scripts/release_inputs.py`](scripts/release_inputs.py) 按目标提交的 Git 对象为每个应用计算构建输入摘要 `build_input_sha256`。输入表以脚本为准：三个应用共用的根 `.dockerignore` 与 `ci.sh`；各应用的 Dockerfile、依赖声明、README 和源码目录；两个后端共用的 `deploy/contract.json`、`deploy/runtime/`、`init_platform.py`、`smoke.py`；前端的 `deploy/nginx/default.conf` 与两个 Vite API 地址。仓库里所有已跟踪的 `.gitattributes`（含子目录）和各 Dockerfile 专用的 `Dockerfile.dockerignore` 也计入摘要：前者决定 `git archive` 的输出，仓库里可以没有。摘要与基线相同的应用沿用基线镜像的引用和 ID；不同或基线没有摘要的应用构建并加本次 `release_id` 标签。计算只读取目标提交的对象，Runner 上可以是浅检出；上一次发布失败漏掉的改动，下一次按输入变化一并带入。把整个 `ci.sh` 计入共同摘要是首版的保守选择：改它会让三个应用一起重建。有镜像需要构建时，用 `git archive` 导出整棵提交树作为构建上下文，本机测试生成的文件和被忽略的本地文件不会混入镜像；解包时把权限位固定为 Git 记录的 0644/0755，因为权限位参与 BuildKit 的层缓存键，这样命中与否不随执行者的 umask 变化（本机 Runner 服务是 0022，经 sudo 的交互 shell 是 0002）。预热时也用 `release_inputs.py export` 导出同一提交的上下文，见「网络故障排查与重跑」。

首次安装用 `ci.sh <release_id> --bootstrap`，三个应用全部构建；`deploy.sh bootstrap` 只接受这种候选：没有发布基线，三个镜像都是本次构建的，三个应用都带构建输入摘要。基于已有版本、复用了镜像或不带摘要的候选只能走各自的既有路径（`release` 的基线核验，或为历史版本补登记快照的 `release_manifest.py candidate` / `snapshot`）。

**替换范围。** `deploy.sh release` 在部署锁内、创建候选快照之前核对三件事：候选的 `base_release_id` 等于现场的 `current`（构建期间 `current` 被其他发布或回退改动时拒绝过期候选，不创建它的快照目录）；复用的镜像与 `current` 清单的引用、ID、摘要一致；两个后端都以 `current` 记录的镜像在运行，否则停止并提示执行 `rollback <current>`。随后比较当前快照与候选的 Compose 定义，候选就是实际指定的那个 Compose 文件本身（`COMPOSE_FILE`，可以不叫 `compose.yaml`，与快照登记用的是同一个文件）。然后用候选与当前快照、候选与正式 env 决定 `replace` 集合：

| 变化 | 动作 |
|---|---|
| 应用镜像引用或 image ID 变化 | 替换该应用 |
| 某后端的候选 raw env 有新增、删除或有效值变化 | 替换该后端并注入候选 env；镜像摘要相同时复用现有镜像 |
| 任一服务的有效 Compose 定义或相对路径挂载文件变化 | 只替换受影响的服务；数据库另按实测联动表保留或重建消费者（Doc 17.1） |
| 前端未运行或实际镜像身份与目标不一致 | 补启动或替换前端 |
| 以上都没有变化 | 不进入维护、不排空；只读验收（整套镜像身份和公共冒烟）后登记新的 `current`，`previous` 保持 |

服务集合、四个基础服务镜像、现有持久卷换绑/移除/挂载点或定义变化、现有网络定义变化时，普通发布在创建候选快照前被拒绝，`current` 和运行容器保持不变，日志点名服务与资源。常规基础服务配置、PostgreSQL 初始化脚本、Milvus 配置文件、Attu 配置、共享锚点展开后的服务定义以及现有网络连接变化，均按实际受影响服务自动发布，沿用固定镜像和原数据卷（Doc 17.1）。

有容器需要替换时，仍按现有流程进入维护并排空两个后端，只对 `replace` 集合执行 `up -d --no-deps --no-build --pull never --force-recreate`。先逐个重建选中的 PostgreSQL、Milvus、Neo4j，按 Compose 与旧容器的较大值设置停止超时，健康后等待实测秒数并做独立 infra 与保留消费者首次读取；再重建后端和 Attu，最后处理前端。每批 `up` 前原子并入 `started_services`。两个后端的配置都没有变化时不改写正式文件。非空的替换集合成功后，原 `current` 成为 `previous`。切换失败按 `started_services` 和数据库全部直接消费者恢复，正常手动回退按两个快照的差异选择服务。发布日志记录构建、复用、保留、联动或替换的结果及原因，配置差异只记变量名和文件路径。依赖读取不经过前端：数据库重建后前端可能还没替换或补启动，请求在消费者自己的容器里发出（后端用镜像内的 curl，Attu 用镜像内的 Node）。本次重建的 NL2SQL 直接在它的新容器里用已有的检查器核对目标库，不看登记数据。保留的 NL2SQL 只能经它自己的 readiness 证明读取：进入维护前先探测一次，旧进程现在读得到两个知识库才保留，否则改为联动重建——新栈没有登记数据源、源停用或只有失败的发布都是正常状态，不要求先发布数据。

Attu 检查使用目标 MetaWeave 配置中的 `MILVUS_DATABASE`，与基础设施检查一致。发布时读取候选 env，回退和失败恢复时读取正式 env。

### APOC 文件校验（问题 7，已修正）

插件准备及同版本 bootstrap 的只读核验已接入；实施细节、修改文件及测试范围见 [doc 13.1 §2.2](../docs/13.1_镜像与依赖安装明细.md#22-apoc-离线准备首次启动与重启)。

`prepare_neo4j_plugin()` 从已核验快照读取 `NEO4J_IMAGE`，以镜像中唯一的 APOC Core JAR 为基准核对 SHA256。Neo4j 未运行且卷中没有 APOC 时才复制：先写卷内临时文件、设置 `0644`、校验，再改名为 `apoc.jar`。已有同 SHA 的 `apoc.jar` 保留不动；SHA 不同、重复版本或未知命名的 APOC 文件均停止并交由人工处理，不覆盖或清卷，不影响其他正常插件。建卷及文件操作失败会非零退出，不继续启动服务；失败只清理本次临时文件。

首次 bootstrap 和无成功版本的中断重试，在启动 Neo4j 前准备或核验；运行中的 Neo4j 只读检查其实际插件卷，缺失或冲突时报错，不写卷，状态未知同样停止。同版本 `bootstrap <current>` 也执行只读插件核验，失败标记 `recovery_required` 并保留版本引用。Doc 17.1 中计划重建 Neo4j 的 release/rollback 在写入 `deploying` 和进入维护前做同一只读核验；失败恢复涉及 Neo4j 时同样先核验，不重新安装或升级插件。

22 项专项回归已通过；另用固定 Neo4j 镜像和独立临时卷验证了首次准备、UID/GID `7474:7474` 只读校验、损坏 JAR 拒绝且原文件保留，临时资源已清理。文件 SHA 一致不能替代运行检查：首次启动及重启仍须验证 APOC 版本和应用所需过程。本轮未启动数据库进程，未修改现有 Neo4j 卷，也未执行正式部署故障注入。

### 宿主端口预检（M01）

端口预检使用 Python 标准库 TCP 探测，检查 `18080`、`3000`、`7474`、`7687`、`6432`，不发送 HTTP、SQL 或 Bolt 请求。先读取运行容器的 Compose 项目/服务标签和实际 TCP 发布映射：只有本项目正确服务的 `127.0.0.1:宿主端口 → 预期容器端口` 才放行。其他项目、错误服务、错误容器端口或通配地址发布都拒绝；不会因为“本项目有任一容器运行”而放行其他占用。读取只包含必要字段，不输出完整 inspect 或容器环境。

对未被合法映射占用的端口，WSL 还通过 Windows 自带 PowerShell 的 `Get-NetTCPConnection` 只读查询宿主回环/通配 TCP 监听，再检查 WSL 本地 TCP。实测 Windows 独立监听并不一定能从 WSL 的 `127.0.0.1` 连接到，所以两侧不能混为一个检查。Runner 账号须允许执行 Windows PowerShell：优先从 PATH 查找 `powershell.exe`，其次使用标准 `/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe`；查询限时 10 秒，不查询/停止进程、不修改 Windows 配置，也不经过代理。无法执行、返回失败或响应无效时停止发布，不按“端口空闲”处理。

TCP 连接被拒绝表示未发现监听；超时、权限错误或 Docker 状态不明均报错。预检在维护及替换前执行，实际 rollback 和失败恢复同样检查；同版本只读核验也检查归属，失败按原规则标记 `recovery_required` 并保留版本引用。发现冲突后由维护者释放端口，不自动停服务、清理容器或换端口。预检不锁定端口，也不能证明不存在非监听状态的占用/系统端口保留；随后 Docker 的真实绑定失败仍按现有失败恢复规则处理。

本轮已用随机临时端口验证 Windows 独立监听被识别、真实 Docker 正确项目/服务映射被放行且换项目后被拒绝；临时监听和容器均已清理。`iw-runner` 账号的只读 PowerShell 查询也已通过，未触发正式 Actions 发布。验证日志：`/tmp/iw-m01-live-probe.log`。

## 日常操作

### 发布（全自动）

```bash
git switch -c <分支>              # 在功能分支上提交
git push -u origin <分支>         # 开 PR；云端 CI 通过后合并，无需再点部署
```

合并后 main 的 CI 成功即自动部署。main 受分支保护：必须走 PR，必需检查 `ci-required` 成功才能合并；规则对维护者同样生效，不能直接推送 main。

### 追踪、重试与暂停

| 环节 | 在哪里看 |
|---|---|
| 来源 CI | 公开仓 Actions → `InsightWeave CI`（main 的 push 运行） |
| 通知 | 公开仓 Actions → `Notify private deployment`；摘要里有来源参数、通知编号和私有 run ID |
| 部署 | 私有仓 `paulwxq/insightweave-deploy` Actions → `Deploy verified source`（verify → release → finalize） |

通知为绿色只表示私有仓已受理，不表示服务已更新；以私有运行的 finalize 为准。

**重试**：先确认旧的执行已结束、本机现场是 `ready`，再按出问题的位置选**一个**运行完整重跑。三条命令不能连续执行，也不加 `--failed` 或 `--job`：

| 出问题的位置 | 命令 |
|---|---|
| 私有部署失败 | `gh run rerun <私有运行ID> --repo paulwxq/insightweave-deploy` |
| 通知明确未受理 | `gh run rerun <通知运行ID> --repo paulwxq/insightweave` |
| main 的来源 CI 需要完整重新验证 | `gh run rerun <来源运行ID> --repo paulwxq/insightweave` |

通知是否受理不明时先查清，不重复发送。完整重跑会生成新的 release_id，并可能再次构建和部署同一份源码。

**暂停自动发布**（维护或回退之前）：`gh workflow disable notify-deploy.yml --repo paulwxq/insightweave`，读回 `state` 为 `disabled_manually`。停用不取消已经在运行的部署，要等它正常收尾。维护结束并确认后，用 `gh workflow enable notify-deploy.yml --repo paulwxq/insightweave` 恢复。完整程序见 doc 15 §8.3、§8.5。

**只改配置时的发布**（[doc 16](../docs/16_后端环境配置随发布同步设计.md) §3.1、doc 18 §3）：改了生产目录的五份文件之一（前端改 `frontend.env`、后端应用变量改 `metaweave.env`/`nl2sql.env`、Docker 专用变量改 `overrides/` 下对应文件）之后，没有代码改动可以合并，须经维护者授权重跑一次私有部署。前提与重试相同：来源 CI 对当前 `main` 的最新 attempt 已成功，选定的私有运行已结束、绑定这个 attempt、使用实现 doc 18 的新入口控制提交与对应公开源码提交，本机现场是 `ready` 且没有未决发布。命令是上表第一行 `gh run rerun <私有运行ID> --repo paulwxq/insightweave-deploy`：完整重跑产生新的 attempt 和新的 `release_id`，重新读取当时的五份生产文件，照常排空、替换和冒烟。仅修改生产文件不会触发部署，下一次自动发布或经授权的完整重跑才会重新读取。没有新的代码改动时这次发布部署的仍是同一份源码；doc 17 起构建输入没有变化就不构建镜像，只替换配置有变化的后端容器（改的是前端两个地址时，只重建前端镜像和容器）。

**发布在更新正式配置时被打断**（doc 16 §3.3）：`deployment.json` 里会留下 `pending_config_release_id`，现场处于 `deploying` 或 `recovery_required`。处理方式与其它非 ready 现场相同：核实后执行 `deploy.sh rollback <current>`；它先从登记的备份（`config/.pending/<那个 release_id>/previous/`）恢复两份正式 env，再恢复当前版本，成功后清除这个字段并清理备份。不要手工删除被引用的 `.pending/` 目录。

发布日志在写入 `ready` 之后为两个服务各输出一行配置变更摘要，只列新增、修改、删除的变量名（没有变化时记"无变化"），不含任何值。

### 网络故障排查与重跑

私有部署出现 `early EOF`、下载超时或 `VERIFY_UNAVAILABLE` 时，先从该次 attempt 的日志定位第一处失败。确认旧运行已结束、相关发布没有排队或运行、现场为 `ready` 且当前版本健康。记录目标 `source_sha`、来源 CI 的 run ID 和 attempt。重跑前逐条核对下面三条路径。

1. **Runner 从 GitHub 检出源码。** 用 `iw-runner` 在临时仓库将 `origin` 指向发布使用的公开源码仓，按发布使用的网络路径执行 `git -c protocol.version=2 fetch --no-tags --depth=1 origin "$SOURCE_SHA"`，再核对 `git rev-parse FETCH_HEAD`。以完整传输成功为准。若 GitHub 连接能建立，但反复在传包途中断开，可经维护者授权，从可信本地检出预热闲置 Runner 的 Git 对象缓存。导入前确认这个 SHA 与远端 `main` 和成功的来源 CI 一致，导入后核对对象完整性。正式工作流仍从原 `origin` 检出并核对该 SHA。
2. **Docker 构建环境下载锁定依赖。** 用与发布构建相同的 Docker 网络路径，从构建日志和锁文件定位失败的依赖，测试完整下载并核对锁定哈希。宿主机、Runner 和 Docker 内的代理分别核对。`ci.sh` 通过 `INSIGHTWEAVE_BUILD_PROXY_URL` 向构建传递代理。若原线路不稳定，可经维护者授权使用已验证的直连或限目标站点的临时转发，用相同提交、Dockerfile、builder 和平台执行 `docker buildx build --output type=cacheonly` 预热构建缓存。doc 17 起正式构建的上下文是目标提交的归档，预热的上下文用同一份源码里的 `python3 deploy/scripts/release_inputs.py export --repo <源码根目录> --source-sha <完整 SHA> --destination <空目录> --build <应用>` 导出，才能与正式构建命中同一批层。发布时确认相应的依赖安装层命中缓存。
3. **Runner 调用 GitHub API 复核来源。** 用 `iw-runner` 和发布所用的 Python 运行私有仓 `scripts/verify_source_request.py recheck --sha "$SOURCE_SHA" --run-id "$SOURCE_RUN_ID" --attempt "$SOURCE_RUN_ATTEMPT"`。比较代理和直连，以该脚本实际读到目标 SHA 和来源最新 attempt 为准。正式发布会在构建前和切换前各复核一次。若需临时调整 Runner 代理，先取得授权并确认 Runner 空闲，只调整已验证的目标域名，在发布结束后恢复配置，确认 Runner 重新在线。

诊断和预热期间保留 TLS 校验、依赖锁定和来源核验，记录失败步骤、所用线路和验证结果。确认目标仍是远端 `main` 的 HEAD，且来源 CI 的最新 attempt 已成功并与原发布请求一致，再按上节完整重跑对应的私有部署。成功以 `finalize` 通过、现场为 `ready`、发布清单 SHA 与目标一致、三个应用容器均健康且实际镜像引用与本次快照清单的 `applications` 三项一致（复用的镜像可以保留较早发布的标签，核对命令见[发布清单](AGENT_RELEASE_CHECKLIST.md#51-现场核对)第 5.1 节）、站点返回 HTTP 200 为准。收尾时关闭临时转发并清理为本次重跑创建的临时 Git 引用。

#### NL2SQL 构建在 `uv sync` 下载 PyPI 依赖时反复超时

1. 用正式发布的 BuildKit 在 `RUN` 里分别验证构建代理和直连，完整下载失败的 wheel 并与 `uv.lock` 的 SHA-256 比对。单个 wheel 下载成功只证明该次请求可用。用旧镜像的 `docker run` 做对照时，先使用空虚拟环境和空 uv 缓存。
2. 如果 BuildKit 的完整安装仍超时，在 WSL 以 `iw-runner` 身份完整下载锁定的大 wheel 并核对哈希。确认 WSL 路线可用后，可经授权启动临时 HTTP CONNECT 转发，仅允许 `pypi.org:443` 和 `files.pythonhosted.org:443`，由 WSL 向原站发起连接，TLS 校验仍由构建容器完成。
3. 在 Runner 空闲时，以 `iw-runner` 身份执行下例。`SOURCE_SHA` 是本次核对过的完整提交 SHA（40 位），`PYPI_RELAY_URL` 是已验证的临时转发地址，两者都先在同一个 shell 里导出，后者本次只传给 NL2SQL 的预热命令；`SOURCE_ROOT` 是包含该提交的源码根目录（例如已固定到该提交的运维检出）。doc 17 起正式构建的上下文是目标提交的归档，所以先用同一份 `deploy/scripts/release_inputs.py` 把这个提交导出到临时目录，再用归档里的 Dockerfile 和归档目录预热，这样才能与正式构建命中同一批层。本例只适用于由 doc 17 的 `ci.sh` 构建的发布；doc 17 之前的源码由旧 `ci.sh` 用工作区作上下文构建，那一类发布预热时仍要用它的工作区作上下文（`-f nl2sql/Dockerfile .`）。下例适用于前置系统依赖层已命中缓存的情况。若日志先在 `apt-get` 等步骤失败，先排查该步骤所需的网络路径。

   ```bash
   (
     set -e
     : "${SOURCE_SHA:?需要本次核对过的完整提交 SHA（40 位）}" "${PYPI_RELAY_URL:?需要已验证的临时转发地址}"
     SOURCE_ROOT=/home/iw-runner/insightweave-ops/source
     CONTEXT_DIR=$(mktemp -d)
     trap 'rm -rf -- "$CONTEXT_DIR"' EXIT
     python3 -B "$SOURCE_ROOT/deploy/scripts/release_inputs.py" export \
       --repo "$SOURCE_ROOT" --source-sha "$SOURCE_SHA" --destination "$CONTEXT_DIR" --build nl2sql
     docker --context default buildx build --builder default --platform linux/amd64 \
       --output type=cacheonly --progress=plain \
       --build-arg "HTTP_PROXY=${PYPI_RELAY_URL:?需要已验证的临时转发地址}" \
       --build-arg "HTTPS_PROXY=$PYPI_RELAY_URL" \
       --build-arg 'NO_PROXY=localhost,127.0.0.1,::1,postgres,neo4j,milvus,metaweave,nl2sql,attu,host.docker.internal' \
       -f "$CONTEXT_DIR/nl2sql/Dockerfile" "$CONTEXT_DIR"
   )
   ```

4. 预热完成后关闭临时转发，再按上文核对来源并完整重跑一次正式发布。在正式的 NL2SQL 构建日志里确认 `uv sync` 显示 `CACHED`。如果预热仍超时，先用新的线路证据决定是否再试。

2026-11-30 的 PR #10 发布中，普通构建代理和绕开显式代理都能下载少量 wheel，但完整安装仍卡住。用 WSL 临时转发预热后，原 Dockerfile 约 7 秒装完 107 个锁定依赖，正式发布命中缓存并通过验收。 [私有部署第 3 次运行](https://github.com/paulwxq/insightweave-deploy/actions/runs/46273783168/attempts/3)

### 手动发布/回退

自动发布停用或不可用时才手动操作，并且先暂停自动发布。工具用独立运维检出 `/home/iw-runner/insightweave-ops/source/`，不依赖 Runner 的 `_work`。每次操作前把它固定到**已核验、支持 Doc 17.1 的工具提交**（完整 SHA 记录在本机运维 README `/home/iw-runner/insightweave-ops/README.md`），核对 HEAD 和干净状态；脚本写绝对路径。doc 17 之前这里取 current 的来源提交；旧工具要求应用镜像标签等于快照的 `release_id`，会拒绝带复用标签的快照，所以回退工具不再跟随 current 的源码版本，即使回退后 `current` 的源码早于 doc 17 也使用已核验的工具版本。手动发布时检出仍使用要发布的源码。占位值替换为已核实的值：

```bash
set -euo pipefail
OPS_SOURCE=/home/iw-runner/insightweave-ops/source
D=/home/iw-runner/insightweave-runtime
EXPECTED_TOOL_SHA=<本机运维 README 记录的、已核验且支持 Doc 17.1 的工具提交，40 位>
TARGET_RELEASE_ID=<已核实的 current 或 previous 的 release_id>

sudo -u iw-runner git -C "$OPS_SOURCE" rev-parse HEAD        # 必须等于 EXPECTED_TOOL_SHA
sudo -u iw-runner git -C "$OPS_SOURCE" status --porcelain    # 必须为空
sudo -u iw-runner env DEPLOY_ROOT="$D" ENV_FILE="$D/deploy.env" \
  PROJECT=insightweave-local \
  PYTHON_BIN=/home/iw-runner/.venv-smoke/bin/python \
  bash "$OPS_SOURCE/deploy/scripts/deploy.sh" rollback "$TARGET_RELEASE_ID"   # 回退（仅 current/previous）
```

手动发布（[doc 16](../docs/16_后端环境配置随发布同步设计.md) 起、doc 18 §3/§5 更新入口参数）先暂停自动发布，把运维检出固定到**要发布的版本**（须是已实现 doc 18 生产配置入口的提交），再依次做三步。`OPS_SOURCE`、`D` 沿用上面的取值。生成候选配置和读取前端地址的解释器须已装 `python-dotenv==1.2.4`（准备方法见私有部署仓 README 的 Runner 一节）。先在调用方 shell 导出生产配置目录；① 用 `"$OPS_PYTHON"` 直接作为解释器运行 `prepare_app_env.py`，在 `sudo -u iw-runner env` 中显式传入 `INSIGHTWEAVE_PROD_CONFIG_ROOT`；② 运行 `ci.sh` 时，在 `sudo -u iw-runner env` 参数中同时显式传入 `INSIGHTWEAVE_PROD_CONFIG_ROOT` 和 `INSIGHTWEAVE_ENV_SYNC_PYTHON`（后者供 `ci.sh` 读取前端配置）：

```bash
set -euo pipefail
export INSIGHTWEAVE_PROD_CONFIG_ROOT=/opt/projects/insightweave/deploy/env/production
RELEASE_ID=<新的发布 ID；唯一，只含字母、数字、_ . ->
OPS_PYTHON=<装有 python-dotenv==1.2.4 的解释器绝对路径>   # 本机可用 /home/iw-runner/.venv-smoke/bin/python
CANDIDATE_DIR="$D/config/.pending/$RELEASE_ID"
CANDIDATE_MANIFEST="$OPS_SOURCE/deploy/candidate-$RELEASE_ID.json"

# ① 生成候选配置：生产基础 .env 叠加生产 overrides 同名覆盖文件，写入本次发布的候选目录
sudo -u iw-runner env DEPLOY_ROOT="$D" \
  INSIGHTWEAVE_PROD_CONFIG_ROOT="$INSIGHTWEAVE_PROD_CONFIG_ROOT" \
  "$OPS_PYTHON" "$OPS_SOURCE/deploy/scripts/prepare_app_env.py" \
  --production-root "$INSIGHTWEAVE_PROD_CONFIG_ROOT" --deploy-root "$D" \
  --release-id "$RELEASE_ID"
```

② 在同一检出运行 `ci.sh "$RELEASE_ID" --base-release <现场 current 的 release_id>`（基线核对、前端生产地址校验、离线检查、构建计划、按服务构建、候选预检），并把环境变量 `MANIFEST_OUT` 设为 `$CANDIDATE_MANIFEST`，写出本次发布的候选清单。`ci.sh` 用 `INSIGHTWEAVE_ENV_SYNC_PYTHON` 读取 `frontend.env`、用 `INSIGHTWEAVE_CI_PYTHON` 运行离线套件与构建输入工具；每次 `sudo -u iw-runner env` 都必须显式带上 `INSIGHTWEAVE_PROD_CONFIG_ROOT`、`INSIGHTWEAVE_ENV_SYNC_PYTHON` 和原有构建环境变量（PATH、代理、Node 22 等按运维 README 核对）：

```bash
set -euo pipefail
CI_PYTHON=<已核验的 Python 3.12 绝对路径>   # 对应 INSIGHTWEAVE_CI_PYTHON，须对 iw-runner 可读可执行
# 按现有运维约定取本机运维 README 登记的、已核实的 Runner PATH（对 iw-runner 可访问，含 Node 22、uv、git、docker）。
# 不要传 paul 的 PATH（PATH="$PATH"）：paul 的 node 在 /home/paul/.nvm/... 下，而 /home/paul 为 0700，iw-runner 无法执行。
RUNNER_PATH=<本机运维 README 记录的已核实 Runner PATH>
case ":$RUNNER_PATH:" in *:/home/paul:*|*:/home/paul/*) printf 'Runner PATH 不得引用 /home/paul\n' >&2; exit 1 ;; esac
# 逐个核对工具是否存在（sh 的 command -v 传多个参数时漏掉某一个也可能整体返回 0），缺任一工具或 node 不可执行即退出
sudo -u iw-runner env PATH="$RUNNER_PATH" sh -eu -c '
  for tool in node uv git docker; do
    command -v "$tool" >/dev/null || { printf "Runner PATH 缺少工具：%s\n" "$tool" >&2; exit 1; }
  done
  node --version >/dev/null || exit 1
'
sudo -u iw-runner env DEPLOY_ROOT="$D" ENV_FILE="$D/deploy.env" \
  INSIGHTWEAVE_PROD_CONFIG_ROOT="$INSIGHTWEAVE_PROD_CONFIG_ROOT" \
  INSIGHTWEAVE_ENV_SYNC_PYTHON="$OPS_PYTHON" \
  INSIGHTWEAVE_CI_PYTHON="$CI_PYTHON" \
  MANIFEST_OUT="$CANDIDATE_MANIFEST" \
  PATH="$RUNNER_PATH" \
  bash "$OPS_SOURCE/deploy/scripts/ci.sh" "$RELEASE_ID" --base-release <现场 current 的 release_id>
```

上面①和②中的 `OPS_PYTHON`（本机默认 `/home/iw-runner/.venv-smoke/bin/python`）与 `CI_PYTHON` 都是在 `sudo -u iw-runner` 之下以 `iw-runner` 身份运行的，所以 `/home/iw-runner` 下的解释器对它们可用；这与下文 `paul` 直接运行迁移脚本的身份不同，不能混用。

构建范围按各应用的构建输入摘要与 `current` 比较（doc 17），手动发布与自动发布共用同一套检查。

```bash
# ③ 发布：把候选清单和候选配置目录一并传给 deploy.sh
sudo -u iw-runner env DEPLOY_ROOT="$D" ENV_FILE="$D/deploy.env" \
  PROJECT=insightweave-local \
  PYTHON_BIN=/home/iw-runner/.venv-smoke/bin/python \
  CANDIDATE_MANIFEST="$CANDIDATE_MANIFEST" CANDIDATE_APP_CONFIG_DIR="$CANDIDATE_DIR" \
  bash "$OPS_SOURCE/deploy/scripts/deploy.sh" release "$RELEASE_ID"
```

`deploy.sh release` 不带 `CANDIDATE_APP_CONFIG_DIR` 会直接报错。完整命令和注意事项见 `/home/iw-runner/insightweave-ops/README.md` 与 doc 15 §8.4；首次启动开发栈（先生成两份正式 env，再 `bootstrap`）的步骤见 doc 16 §4.1。

### 首次迁移后端生产配置（阶段 5，一次性，须授权）

只在首次把旧 runtime 配置迁到 `deploy/env/production/` 时执行，日常发布不运行。本机目录与账号约束决定了各步身份：

- `/home/iw-runner` 是 `iw-runner` 的 `0700` 目录，`paul` 不能直接读取 `$D/config/` 下的正式 env、旧 overrides，也不能执行 `/home/iw-runner/.venv-smoke/bin/python`。
- 生产目录 `production/` 与 `overrides/` 属 `paul`、权限 `0755`，`iw-runner` 不能写入；用 `sudo -u iw-runner` 跑迁移会无法写入目标目录，用 root 跑工作区 Python 脚本又会把属主和字节码缓存写乱。因此迁移脚本本身由 **`paul` 身份**运行，`sudo` 只用于把四个源文件受限复制进 `paul` 的私有临时目录，以及最后按 §4 设置权限属组；不放宽生产目录权限。

解释器用 `paul` 可访问的 `/opt/projects/insightweave/nl2sql/.venv/bin/python`（本机已核实装有 `python-dotenv==1.2.4`；不要用当前是 `1.2.1` 的 `metaweave/.venv`）。下面整段在 `paul` 的 Bash 中执行，先干跑确认零差异、再 `--apply` 独占创建目标文件，退出（含出错中断）时清理临时目录：

```bash
set -euo pipefail
umask 077
export INSIGHTWEAVE_PROD_CONFIG_ROOT=/opt/projects/insightweave/deploy/env/production
D=/home/iw-runner/insightweave-runtime
MIG=/opt/projects/insightweave/deploy/scripts/migrate_backend_env.py
MIG_PYTHON=/opt/projects/insightweave/nl2sql/.venv/bin/python

# 0. 核对 paul 可用解释器的 python-dotenv 版本；断言失败立即退出，不继续
"$MIG_PYTHON" -B -c 'import importlib.metadata as m; assert m.version("python-dotenv") == "1.2.4"' \
  || { printf '解释器 python-dotenv 不是 1.2.4，停止迁移\n' >&2; exit 1; }

# 1. paul 在工作区外建 0700 临时目录，预先建好 0600 布局的 config/ 与 config/overrides/
MIG_TMP=$(mktemp -d "${TMPDIR:-/tmp}/iw-backend-migrate.XXXXXX")
chmod 0700 "$MIG_TMP"
trap 'rm -rf -- "$MIG_TMP"' EXIT
mkdir -p "$MIG_TMP/config/overrides"
chmod 0700 "$MIG_TMP/config" "$MIG_TMP/config/overrides"

# 2. 用 sudo install 把 runtime 四份输入复制成 paul:paul 0600 的副本（源文件只读不动，不把权限放宽）
for svc in metaweave nl2sql; do
  sudo install -m 0600 -o paul -g paul "$D/config/$svc.env" "$MIG_TMP/config/$svc.env"
  sudo install -m 0600 -o paul -g paul "$D/config/overrides/$svc.env" "$MIG_TMP/config/overrides/$svc.env"
done

# 3. 对副本干跑（默认不写目标生产目录），核对输出「验证通过」后 --apply 安装到生产目录
(cd "$MIG_TMP" && "$MIG_PYTHON" -B "$MIG" \
  --deploy-root "$MIG_TMP" --production-root "$INSIGHTWEAVE_PROD_CONFIG_ROOT")
# 此处人工核对上一步输出后再继续（自动命令流中也已验证零差异才写目标）：
(cd "$MIG_TMP" && "$MIG_PYTHON" -B "$MIG" \
  --deploy-root "$MIG_TMP" --production-root "$INSIGHTWEAVE_PROD_CONFIG_ROOT" --apply)

# 4. 清理临时副本（退出 trap 也会兜底清理，双保险）
rm -rf -- "$MIG_TMP"
trap - EXIT
```

脚本读取临时副本 `config/<服务>.env`（raw 规则，按第一个 `=` 拆分）与副本 `config/overrides/<服务>.env`（复制到生产 `overrides/`），把正式配置中不属于 overrides 的键按 `\`→`\\`、`"`→`\"` 再包双引号写入基础文件（`$` 不插值）。写目标前先在独立临时目录用发布脚本的 `merge_service` + `write_candidate` 重合并，与副本旧正式 raw 逐键比对，**零差异才安装**；`--apply` 对四个目标文件用独占创建（不覆盖任何已有文件或符号链接），安装后再次复核，失败回滚本次新建文件。原 runtime 源文件保持原样，日志只报服务、变量名和差异类型，不输出值。

四份安装文件初始为 `paul:paul` 0600。前端 `frontend.env` 由 `paul` 按 Doc 18 §5 步骤 2 把 `.env.docker.local` 的两个生产地址写入（该文件在工作区内，归并前已备份）。随后执行以下权限核对循环：在 `set -euo pipefail` 下三条命令逐行执行，任何一步失败都立即终止循环和脚本，不会继续处理后续文件或进入发布：

```bash
set -euo pipefail
for f in "$INSIGHTWEAVE_PROD_CONFIG_ROOT/frontend.env" \
         "$INSIGHTWEAVE_PROD_CONFIG_ROOT/metaweave.env" \
         "$INSIGHTWEAVE_PROD_CONFIG_ROOT/nl2sql.env" \
         "$INSIGHTWEAVE_PROD_CONFIG_ROOT/overrides/metaweave.env" \
         "$INSIGHTWEAVE_PROD_CONFIG_ROOT/overrides/nl2sql.env"; do
  sudo chown paul:iw-runner "$f"
  chmod 0640 "$f"
  sudo -u iw-runner test -r "$f"
done
```

全部通过后核对 `iw-runner` 可读且五份文件权限均为 `0640`。本机运维说明 `/home/iw-runner/insightweave-ops/README.md` 不在两个仓库内，首次切换前还须同步其中：① 候选配置生成命令改为 `--production-root "$INSIGHTWEAVE_PROD_CONFIG_ROOT"`；② `ci.sh`（含 `ci.sh --bootstrap` 初始化构建）的 `sudo -u iw-runner env` 调用显式带上 `INSIGHTWEAVE_PROD_CONFIG_ROOT` 和 `INSIGHTWEAVE_ENV_SYNC_PYTHON`，并使用已核实的 `RUNNER_PATH`（而非 `paul` 的 PATH）；③ 生产五份文件的可读性与权限核对命令。此处只列待同步项，未修改该现场文件。

### 七个容器被删除后恢复当前版本

适用于已有成功的 `current`，七个容器已被手工删除、原镜像和命名卷仍在的场景。恢复目标是已登记的当前版本。经维护者授权，按「追踪、重试与暂停」暂停自动发布、确认没有在途发布，再以 `iw-runner` 在同一个 Bash 终端持有部署锁执行。工具沿用上节已核验的运维检出。若容器仅停止且仍在，用已核验的原容器按「恢复本次维护前的服务」中的顺序启动。

1. **核对恢复输入。** 要求上次发布已经完成，`phase=ready` 且无待恢复记录。使用 `current` 的快照、原项目名和两份正式 env。快照、原镜像、原卷或必要配置缺失时停止，按实际缺失项恢复。启动 Neo4j 前按 [APOC 文件校验](#apoc-文件校验问题-7已修正) 所述的只读方式核对原插件卷。

   ```bash
   set -euo pipefail
   set +x
   D=/home/iw-runner/insightweave-runtime
   PROJECT=insightweave-local
   CODE_ROOT=/home/iw-runner/insightweave-ops/source
   PYTHON_BIN=/home/iw-runner/.venv-smoke/bin/python
   TOOL="$CODE_ROOT/deploy/scripts/release_manifest.py"
   export DOCKER_BIN='docker --context default'
   export METAWEAVE_ENV_FILE="$D/config/metaweave.env" NL2SQL_ENV_FILE="$D/config/nl2sql.env"
   export DEPLOY_CONTROL_DIR="$D/control"
   exec 9>"$D/state/.lock"
   flock -n 9
   RID=$("$PYTHON_BIN" -c 'import json,re,sys
   s=json.load(open(sys.argv[1]))
   rid=s.get("current") or ""
   if (s.get("phase") != "ready" or s.get("pending_config_release_id")
       or "started_services" in s or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", rid)):
       sys.exit("当前状态不适用整套容器重建")
   print(rid)' "$D/state/deployment.json")
   snapshot="$D/releases/$RID"
   existing=$(docker --context default ps -aq --filter "label=com.docker.compose.project=$PROJECT")
   test -z "$existing"
   test -s "$METAWEAVE_ENV_FILE"
   test -s "$NL2SQL_ENV_FILE"
   selected=$("$PYTHON_BIN" "$TOOL" load --snapshot "$snapshot" --env-file "$D/deploy.env")
   mapfile -t settings <<< "$selected"
   test "${#settings[@]}" -eq 4
   export METAWEAVE_IMAGE="${settings[0]}" NL2SQL_IMAGE="${settings[1]}" FRONTEND_IMAGE="${settings[2]}"
   DC=(docker --context default compose --project-directory "$snapshot"
       -f "${settings[3]}" --env-file "$D/deploy.env" --project-name "$PROJECT")
   images=$("${DC[@]}" config --images --no-env-resolution)
   while IFS= read -r image; do
     docker --context default image inspect "$image" >/dev/null
   done <<< "$images"
   volumes=$("${DC[@]}" config --format json --no-env-resolution | "$PYTHON_BIN" -c 'import json,sys
   config=json.load(sys.stdin)
   for definition in config["volumes"].values():
       print(definition["name"])')
   while IFS= read -r volume; do
     docker --context default volume inspect "$volume" >/dev/null
   done <<< "$volumes"
   "$PYTHON_BIN" "$TOOL" ports --project "$PROJECT"
   ```

2. **在维护状态重建。** 输入检查和 APOC 核验均通过后，先恢复数据库，再恢复后端、前端和 Attu。启动沿用本地镜像和原卷。

   ```bash
   : > "$D/control/maintenance"
   "${DC[@]}" up -d --no-deps --no-build --pull never --wait --wait-timeout 180 postgres neo4j milvus
   "${DC[@]}" up -d --no-deps --no-build --pull never --wait --wait-timeout 180 metaweave nl2sql
   "${DC[@]}" up -d --no-deps --no-build --pull never --wait --wait-timeout 180 frontend attu
   "$PYTHON_BIN" "$TOOL" verify-running --snapshot "$snapshot" --env-file "$D/deploy.env" --project "$PROJECT"
   "$PYTHON_BIN" "$TOOL" preflight --snapshot "$snapshot" --env-file "$D/deploy.env" --project "$PROJECT"
   ```

3. **验收后恢复入口。** 核对已有数据可读，包括 PostgreSQL 平台对象、Neo4j 图谱和 Milvus 目标库。复用「[固定操作对象并进入维护](#1-固定操作对象并进入维护)」中的 `control()` 定义，以及「[恢复本次维护前的服务](#4-恢复本次维护前的服务)」中从读取 `backup_token` 开始的两阶段冒烟和入口恢复命令。普通冒烟通过后才释放部署锁，保留 `current` 和 `previous`，再按正常发布流程继续。中途失败保留维护标记并核对失败的服务和已重建的容器。

### 修改配置（换 LLM key、改业务库连接等）

doc 16 起运行目录里的 `config/metaweave.env`、`config/nl2sql.env` 由发布程序生成，**不要手工编辑**（下一次发布会覆盖）。按变量归属改对应的位置：

以下路径均在 `INSIGHTWEAVE_PROD_CONFIG_ROOT`（本机为 `/opt/projects/insightweave/deploy/env/production`）下：

| 要改的变量 | 改哪里 |
|---|---|
| 应用变量：LLM 密钥与供应商配置、LangSmith、`NL2SQL_LOG_LEVEL`、默认的业务库连接 `DB_*` | `metaweave.env`、`nl2sql.env`（生产基础文件） |
| 前端构建用的 `VITE_API_BASE_URL`、`VITE_NL2SQL_API_BASE_URL` | `frontend.env` |
| Docker 专用变量：平台库与 LangGraph 持久化连接、容器内 Neo4j 与 Milvus 连接、CORS 与 Host、`SOURCE_CREDENTIAL_KEY`、`DEPLOY_CONTROL_ENABLED`、`DEPLOY_CONTROL_TOKEN` | `overrides/metaweave.env`、`overrides/nl2sql.env`（模板在对应目录的 `.env.example`） |

同一变量尽量只维护一处；若基础文件与 override 同名，以 `overrides/` 的值为准。五份实值文件须为 `paul:iw-runner`、`0640` 且对 `iw-runner` 可读（见上文「部署目录」的权限设置要求）。

前端打包时，`ci.sh` 在 `check.sh all` 之前从 `$INSIGHTWEAVE_PROD_CONFIG_ROOT/frontend.env` 读取以下两个地址（非空且经 `validateApiBaseUrl` 校验为规范 http/https origin），不读取 `frontend/.env.docker.local` 或 shell 环境变量。

```dotenv
VITE_API_BASE_URL=http://127.0.0.1:18080
VITE_NL2SQL_API_BASE_URL=http://127.0.0.1:18080
```

两个值使用浏览器可访问的 Nginx 入口，不能包含密码或令牌。发布脚本将地址作为构建参数传给 Docker，Vite 将值写入前端 JavaScript。生产 env 文件留在宿主机生产目录，被 Git 与 Docker 构建上下文排除。本地 `npm run dev` 和 `npm run build` 使用 `frontend/.env`（开发配置），与发布互不影响。以后改宿主机端口时，同时核对这两个地址、Compose 端口映射和后端 Origin 白名单，再构建并发布新镜像。

**生效方式**：后端容器必须真正重建才会读取新配置。经维护者授权，按上面"只改配置时的发布"对最新 main 完整发布一次：新发布生成新的 release_id，排空在途任务、重新创建配置有变化的后端容器（读取新配置），两阶段冒烟通过后标记就绪；构建输入没有变化时不构建镜像（doc 17）。它同时会发布最新 main 的代码；当前运行版本与 main 不同时，不会只为了改配置而升级代码。专门的配置重发入口（`reconfigure`）尚未实现。重新触发的方法见上面"追踪、重试与暂停"和 doc 15 §8.4、§8.5。

发布时会拒绝三类情况：候选配置里的控制令牌或数据源加密密钥与当前正式值不一致；两个服务的 `SOURCE_CREDENTIAL_KEY` 不一致或缺失。令牌轮换、密钥轮换属于单独的维护操作（doc 16 §4）。

**注意**：`docker compose restart` 不会加载新配置（沿用创建时的 env）；手动 `--force-recreate` 会使用 deploy.env 中的镜像 tag（可能指向旧版本）且跳过排空与冒烟。**不推荐绕过流水线手动操作**；确需手动时理解上述风险。

## 受维护离线测试与排除原因（doc 13 §7.2）

`ci.sh` 每次在构建镜像之前执行以下范围，任何一组失败即停止，不进入构建或发布：

| 环境 | 测试范围 |
|---|---|
| NL2SQL `.venv` | `src/tests/unit/api`、`src/tests/unit/services`、`src/tests/unit/utils`、`tests/unit/db_deepagent/test_independent_summarizer.py` |
| NL2SQL `.venv`，独立 pytest 进程 | **`src/tests/db_deepagent`**，Agent 核心离线回归 |
| NL2SQL `.venv` | 仓库根 `deploy/tests/`（`TestCiSh` 用真实 Node 22 导入 `apiBaseUrl.ts` 校验生产前端地址；云端 `deploy_tests` job 已配 `setup-node` Node 22） |
| MetaWeave `.venv` | `tests/unit`，排除项见下表 |
| 前端 Node 22 | `src/` 下全部 `.test.cjs`、`.test.ts`，以及类型检查 |

Agent 核心套件使用 `pytest src/tests/db_deepagent -q -ra`，不传 `--run-db`、`--run-llm`；已有收集钩子默认跳过 `requires_db`、`requires_llm` 标记的实库/真实模型用例，并显示跳过原因。CI 仅注入哑配置，不依赖开发机 `.env` 或真实密钥。跳过不等于通过，实际通过/跳过数量以当次 CI 输出为准，不固定测试数量。

CLI JSON 输出单测仍运行真实子进程，但对 doctor 的业务库/平台库诊断使用替身，并在子进程内禁止打开真实 PG 连接池；它验证 JSON 单文档和诊断信息重定向，不以数据库可达性作为通过条件。

| 被排除的测试 | 原因 |
|---|---|
| `metaweave/tests/unit/metaweave/relationships/test_repository.py` | 12 例硬依赖本机历史产物 `output/json/*.json`（干净 checkout 不存在，空目录亦失败） |
| `metaweave/tests/unit/*_live.py`、`test_read_tx_isolation.py` | 实库断言，需 `METAWEAVE_RUN_LIVE_TESTS=1` 显式开关 + 真实数据库（本地开发时按需启用） |

## NL2SQL 日志级别

容器与本地运行使用同一份日志配置。未设置 `NL2SQL_LOG_LEVEL` 时，`nl2sql` 业务 logger 和 `nl2sql_file` 文件处理器使用 `DEBUG`，控制台处理器和 `nl2sql.api` 使用 `INFO`。[logging.yaml](../nl2sql/src/configs/logging.yaml)

需要将业务日志调为 `INFO` 时，在生产基础文件 `deploy/env/production/nl2sql.env` 显式设置 `NL2SQL_LOG_LEVEL=INFO`（本地开发调试则在 `nl2sql/.env` 设置，互不影响）。删除这一项会恢复 YAML 中的 `DEBUG`。按本手册「修改配置」的流程完整发布，重建容器后配置生效。

## 已知边界（M-4 / M-7）

- **M-4**：`init_platform.py nl2sql --mode initialize` 将连接错误也包装为 `DeployInitConflict`（exit 4），与结构冲突共用退出码。错误消息中已含"连接问题"提示，人工排查可区分；如需脚本自动分支，可按异常类型拆分。
- **M-7**：MetaWeave 结构核验为"表名 + 列名 + 列类型 + 序列/视图/索引存在性"级别，不校验约束、默认值、列长度精度。首版可接受；如有需要可在 `verify_metaweave_objects` 中扩展。

### 五份生产配置文件的单独备份与恢复（Doc 18 §4，不停服）

清理或重建工作区、迁移或回退配置前，只需单独备份 `INSIGHTWEAVE_PROD_CONFIG_ROOT` 下的五份实值文件到工作区外的受限目录，保留 `overrides/` 相对路径。该操作只复制宿主机文本文件，**不停止任何服务、不进入维护、不动容器和数据卷，也不改 runtime 正式配置**。下文「手动备份与恢复（doc 13 §5.5）」的数据卷整套停服备份用于数据容灾，两者用途不同。

由 `paul` 执行备份（目标目录必须尚不存在，备份文件为 `0600`、备份目录为 `0700`）：

```bash
set -euo pipefail
umask 077
P=/opt/projects/insightweave/deploy/env/production
BACKUP_DIR=<工作区外的新备份目录绝对路径；须尚不存在>
if [[ "$BACKUP_DIR" != /* ]]; then
  printf 'BACKUP_DIR 必须是绝对路径\n' >&2
  exit 1
fi
resolved_backup=$(realpath -m -- "$BACKUP_DIR")
case "$resolved_backup" in
  /opt/projects/insightweave|/opt/projects/insightweave/*)
    printf 'BACKUP_DIR 不能位于项目工作区内：%s\n' "$resolved_backup" >&2
    exit 1 ;;
esac
if [ -e "$BACKUP_DIR" ] || [ -L "$BACKUP_DIR" ]; then
  printf 'BACKUP_DIR 已存在（含文件、目录或符号链接），拒绝写入：%s\n' "$BACKUP_DIR" >&2
  exit 1
fi
if [ ! -d "$P" ]; then
  printf '生产配置目录不存在：%s\n' "$P" >&2
  exit 1
fi
for rel in frontend.env metaweave.env nl2sql.env overrides/metaweave.env overrides/nl2sql.env; do
  if [ ! -f "$P/$rel" ] || [ ! -r "$P/$rel" ]; then
    printf '缺少可读的源文件，未创建备份目录：%s\n' "$rel" >&2
    exit 1
  fi
done
mkdir -p -- "$BACKUP_DIR/overrides"
chmod 0700 "$BACKUP_DIR" "$BACKUP_DIR/overrides"
for rel in frontend.env metaweave.env nl2sql.env overrides/metaweave.env overrides/nl2sql.env; do
  cp -- "$P/$rel" "$BACKUP_DIR/$rel"
  chmod 0600 "$BACKUP_DIR/$rel"
done
```

恢复由 `paul` 执行，默认恢复回生产目录（也可用 `RESTORE_TARGET_ROOT` 指向另一个已存在、可写的演练目录）。**恢复绝不覆盖已有实值**：先检查五个目标文件（含符号链接）全部不存在，再开始复制任何文件；复制后按 §4 恢复 `paul:iw-runner`、`0640` 并核对 `iw-runner` 可读，循环中任一步失败立即退出：

```bash
set -euo pipefail
umask 077
BACKUP_DIR=<刚才的备份目录绝对路径>
: "${BACKUP_DIR:?先设置备份目录}"
P="${RESTORE_TARGET_ROOT:-/opt/projects/insightweave/deploy/env/production}"
if [[ "$BACKUP_DIR" != /* ]]; then
  printf 'BACKUP_DIR 必须是绝对路径\n' >&2
  exit 1
fi
if [ ! -d "$BACKUP_DIR" ] || [ -L "$BACKUP_DIR" ]; then
  printf 'BACKUP_DIR 不是既有的普通目录：%s\n' "$BACKUP_DIR" >&2
  exit 1
fi
for rel in frontend.env metaweave.env nl2sql.env overrides/metaweave.env overrides/nl2sql.env; do
  if [ ! -f "$BACKUP_DIR/$rel" ] || [ ! -r "$BACKUP_DIR/$rel" ]; then
    printf '备份缺少五份文件之一，未写入目标：%s\n' "$rel" >&2
    exit 1
  fi
done
if [[ "$P" != /* ]] || [ ! -d "$P" ]; then
  printf '恢复目标必须是既有的绝对目录：%s\n' "$P" >&2
  exit 1
fi
for rel in frontend.env metaweave.env nl2sql.env overrides/metaweave.env overrides/nl2sql.env; do
  if [ -e "$P/$rel" ] || [ -L "$P/$rel" ]; then
    printf '目标已存在，拒绝覆盖：%s\n' "$P/$rel" >&2
    exit 1
  fi
done
mkdir -p -- "$P/overrides"
chmod 0755 "$P/overrides"
for rel in frontend.env metaweave.env nl2sql.env overrides/metaweave.env overrides/nl2sql.env; do
  cp -- "$BACKUP_DIR/$rel" "$P/$rel"
done
for f in "$P/frontend.env" "$P/metaweave.env" "$P/nl2sql.env" \
         "$P/overrides/metaweave.env" "$P/overrides/nl2sql.env"; do
  sudo chown paul:iw-runner "$f"
  chmod 0640 "$f"
  sudo -u iw-runner test -r "$f"
done
```

若恢复时备份五份文件不齐、`BACKUP_DIR` 或目标 `P` 不是绝对路径/既有目录，或目标内已有同名文件或符号链接，脚本都会在写入任何文件前退出：确认无需保留旧值后由维护者人工备份移走，或换一个空目录恢复，不用强制覆盖。若复制中途因磁盘或权限错误中断，`set -e` 立即停止，未通过的权限核对不允许发布。恢复这五份源文件本身不触发部署，也不会立即改写 runtime 的正式 env；下一次自动发布或经授权的完整重跑才读取它们。

## 手动备份与恢复（doc 13 §5.5）

**状态：M02 操作说明已补齐，真实备份及恢复演练未执行，恢复能力仍标记“未验证”。**本节是人工维护步骤，不新增备份服务或定时任务；只保留卷不能代替备份。备份保存到 Docker/WSL 数据盘之外的受限目录，并另存一份配置和原 `SOURCE_CREDENTIAL_KEY` 到独立安全保管位置，不放入 Git、Actions artifact 或普通日志。

本轮仅静态检查命令，并在固定 PostgreSQL 镜像中读取工具版本：GNU tar 1.35、pg_dump/pg_restore 18.1；该检查没有挂载数据卷或启动数据库，不能作为备份/恢复演练通过的证据。

### 备份内容和一致性窗口

| 内容 | 当前容器路径/来源 | 方式 |
|---|---|---|
| MetaWeave 平台库、NL2SQL 持久化库 | PostgreSQL 的 `metaweave`、`lg_persist`（使用容器内实际库名） | 同一停写窗口中的两个 custom-format dump |
| Neo4j 数据及 APOC | `neo4j` 的 `/data`、`/plugins` | 停止 Neo4j 后分别归档完整卷 |
| Milvus 完整数据 | `milvus` 的 `/var/lib/milvus` | 停止 Milvus 后归档完整卷，包含本方案内嵌 etcd、消息队列和本地存储 |
| MetaWeave 产物 | `/app/metaweave/output` | 应用停止后归档 `metaweave-output` 卷 |
| NL2SQL 本地工作目录及结果文件 | `/app/nl2sql/var/db_deepagent` | 应用停止后归档 `nl2sql-workspace` 卷，与同次 PG dump 配套 |
| 配置、原密钥及版本证据 | `deploy.env`、实际后端 env、`state/deployment.json`、成功版本快照、实际镜像引用/ID | 受限复制；当前三个应用镜像另行 `docker image save` |
| 日志（按排障需要） | `neo4j-logs`、`metaweave-logs`、`nl2sql-logs`、部署 `logs/` | 停止写入后可用相同方法额外备份，不作为业务恢复必需文件 |

PG 两个 dump 不天然是跨库一致快照。整个窗口禁止应用及 PG 客户端、Neo4j Browser、Attu 等管理入口写入，不提交采集/发布/问数；不备份或改写外部业务库。应用先维护排空，再停止，随后备份两库及文件。不要仅停止数据库而让应用继续写文件或接收任务。

备份前确认受限 env 与现有容器的启动配置一致；窗口中不修改配置或轮换密钥，避免把使用旧密钥写入的数据与新配置混为一套备份。

### 1. 固定操作对象并进入维护

以 `iw-runner` 在同一个 Bash 维护终端按顺序执行各段；先设置 `BACKUP` 为一个**不存在的绝对目录**，例如 Windows 独立盘下的 `/mnt/d/InsightWeave-backups/backup-20261118-120000`，按本机实际盘符调整。目录应仅维护者可访问，Windows 目录还须核对 NTFS 权限。失败后停在当前步骤，保留维护标记和诊断，不用 `down -v`、删卷或自动开放入口“收尾”。

```bash
set -euo pipefail
umask 077
D=/home/iw-runner/insightweave-runtime
PROJECT=insightweave-local
CODE_ROOT=/opt/projects/insightweave  # 改为本次经审核的源码位置
PYTHON_BIN=/home/iw-runner/.venv-smoke/bin/python
: "${BACKUP:?先设置 Docker/WSL 数据目录之外的新备份目录}"
test "${BACKUP:0:1}" = / && test ! -e "$BACKUP"
mkdir -p "$BACKUP/private"
exec 9>"$D/state/.lock"
flock -n 9  # 与发布共用锁；拿不到锁就停止，不能并发发布/备份
RID=$(python3 -c 'import json,sys; s=json.load(open(sys.argv[1])); assert s["phase"]=="ready" and s["current"]; print(s["current"])' "$D/state/deployment.json")
COMPOSE_FILE="$D/releases/$RID/compose.yaml"
test -f "$COMPOSE_FILE" && test ! -e "$D/control/maintenance"
DC=(docker --context default compose --project-directory "$(dirname "$COMPOSE_FILE")"
    -f "$COMPOSE_FILE" --env-file "$D/deploy.env" --project-name "$PROJECT")

control() {
  local svc="$1" op="$2" port prefix method=POST
  case "$svc" in
    metaweave) port=8001; prefix=/api/_deploy ;;
    nl2sql) port=8008; prefix=/api/v2/_deploy ;;
    *) return 1 ;;
  esac
  [ "$op" != state ] || method=GET
  "${DC[@]}" exec -T "$svc" sh -eu -c '
    : "${DEPLOY_CONTROL_TOKEN:?缺少控制令牌}"
    printf "X-InsightWeave-Deploy-Token: %s\n" "$DEPLOY_CONTROL_TOKEN" |
      curl --noproxy "*" --fail --silent --show-error --connect-timeout 3 --max-time 10 \
        --header @- -X "$1" "$2"' _ "$method" "http://127.0.0.1:$port$prefix/$op"
}
read_active() {
  control "$1" state | python3 -c 'import json,sys; s=json.load(sys.stdin); assert type(s["deployment_contract_version"]) is int and s["deployment_contract_version"]==1 and s["maintaining"] is True; n=s["active"]; assert type(n) is int and n>=0; print(n)'
}
mkdir -p "$D/control"
: > "$D/control/maintenance"
control metaweave enter >/dev/null
control nl2sql enter >/dev/null
backup_deadline=$((SECONDS+900))
while :; do
  active_mw=$(read_active metaweave)
  active_nl=$(read_active nl2sql)
  [ "$active_mw" -ne 0 ] || [ "$active_nl" -ne 0 ] || break
  [ "$SECONDS" -lt "$backup_deadline" ] || { printf '排空超时，停止备份并保留维护状态\n' >&2; exit 1; }
  sleep 2
done
"${DC[@]}" stop frontend metaweave nl2sql attu
```

控制不可达或状态未知时停止，不以停止宽限期替代排空。这里的 `stop/start/exec` 都固定同一 Compose、env 和项目，不执行 `up`，不因 `deploy.env` 中旧应用标签而重建容器。

### 2. 备份两库、配置和镜像

密码只从 PG 容器现有环境供命令使用，不在宿主读取/打印密码。两个后端及其他客户端已停止写入后执行：

```bash
"${DC[@]}" exec -T postgres sh -eu -c '
  export PGPASSWORD="$POSTGRES_PASSWORD"
  exec pg_dump -U "$POSTGRES_USER" -d "$PLATFORM_DB_NAME" -Fc --no-owner --no-acl' > "$BACKUP/metaweave.dump.partial"
test -s "$BACKUP/metaweave.dump.partial" && mv "$BACKUP/metaweave.dump.partial" "$BACKUP/metaweave.dump"
"${DC[@]}" exec -T postgres sh -eu -c '
  export PGPASSWORD="$POSTGRES_PASSWORD"
  exec pg_dump -U "$POSTGRES_USER" -d "$LANGGRAPH_DB_NAME" -Fc --no-owner --no-acl' > "$BACKUP/lg_persist.dump.partial"
test -s "$BACKUP/lg_persist.dump.partial" && mv "$BACKUP/lg_persist.dump.partial" "$BACKUP/lg_persist.dump"
"${DC[@]}" exec -T postgres pg_restore --list < "$BACKUP/metaweave.dump" >/dev/null
"${DC[@]}" exec -T postgres pg_restore --list < "$BACKUP/lg_persist.dump" >/dev/null
cp -a "$D/config" "$BACKUP/private/"
cp -a "$D/deploy.env" "$BACKUP/private/"
cp -a "$D/state/deployment.json" "$BACKUP/"
cp -a "$D/releases/$RID" "$BACKUP/release"

record_images() {
  local svc cid
  for svc in frontend metaweave nl2sql postgres neo4j milvus attu; do
    cid=$("${DC[@]}" ps --all -q "$svc"); test -n "$cid"
    printf '%s ' "$svc"
    docker --context default inspect --format '{{.Config.Image}} {{.Image}}' "$cid"
  done
}
record_images > "$BACKUP/images.txt"
PG_IMAGE=$(awk '$1=="postgres" {print $3}' "$BACKUP/images.txt")
app_images=()
while read -r svc ref image_id; do
  case "$svc" in
    frontend|metaweave|nl2sql)
      test "$(docker --context default image inspect --format '{{.Id}}' "$ref")" = "$image_id"
      app_images+=("$ref") ;;
  esac
done < "$BACKUP/images.txt"
test "${#app_images[@]}" = 3
docker --context default image save -o "$BACKUP/app-images.tar.partial" "${app_images[@]}"
mv "$BACKUP/app-images.tar.partial" "$BACKUP/app-images.tar"
"${DC[@]}" stop postgres neo4j milvus
```

若实际后端 env 在 `$D/config/` 之外，也须受限备份这些文件，并记录恢复时的新路径。两个后端的 `SOURCE_CREDENTIAL_KEY` 必须与备份数据库中的加密凭据匹配；不能为恢复重新生成密钥。本地构建的应用镜像没有 GHCR 副本，因此同时保存三个应用镜像；四项固定上游镜像按记录的 digest 获取，完全离线恢复时也需事先保存。额外自定义的 PG 角色/授权不包含在上述两库 dump 中，如有则另行记录。旧格式发布快照可以先随数据保留，但完整恢复前仍须按前文补齐核验信息，不能猜测源码或镜像身份。

### 3. 冷备完整数据卷及应用文件卷

复用已有 PostgreSQL 镜像中的 tar，不新增 Alpine 等镜像。卷名从本项目实际容器挂载读取，先确认卷存在，源卷只读挂载，不允许拼错卷名后自动创建空卷冒充备份。

```bash
archive_volume() {
  local svc="$1" destination="$2" archive="$3" cid volume
  cid=$("${DC[@]}" ps --all -q "$svc"); test -n "$cid"
  volume=$(docker --context default inspect --format "{{range .Mounts}}{{if and (eq .Destination \"$destination\") (eq .Type \"volume\")}}{{.Name}}{{end}}{{end}}" "$cid")
  test -n "$volume"
  docker --context default volume inspect "$volume" >/dev/null
  printf '%s %s %s\n' "$svc" "$destination" "$volume" >> "$BACKUP/volumes.txt"
  docker --context default run --rm --pull never --network none --user 0:0 --entrypoint tar \
    --mount "type=volume,source=$volume,target=/source,readonly,volume-nocopy" \
    --mount "type=bind,source=$BACKUP,target=/backup" \
    "$PG_IMAGE" -cpf "/backup/$archive.tar.partial" -C /source .
  mv "$BACKUP/$archive.tar.partial" "$BACKUP/$archive.tar"
}
archive_volume neo4j /data neo4j-data
archive_volume neo4j /plugins neo4j-plugins
archive_volume milvus /var/lib/milvus milvus-data
archive_volume metaweave /app/metaweave/output metaweave-output
archive_volume nl2sql /app/nl2sql/var/db_deepagent nl2sql-workspace
(cd "$BACKUP" && sha256sum *.dump *.tar images.txt volumes.txt > SHA256SUMS)
```

归档保留文件权限和 UID/GID。`pg-data` 不在冷拷贝清单内，PG 以两个逻辑 dump 恢复；日志卷如需保留，在服务停止期间用同一函数另存。任一步失败都只得到不完整备份，不能因已有几个 tar 文件就宣称整套备份成功；`pg_restore --list` 和校验和也不能替代实际恢复演练。

### 4. 恢复本次维护前的服务

先启动数据库并确认健康，再启动原应用容器；保持维护标记直到原镜像身份、基础设施及应用冒烟全部通过。以下轮询最多等待每组 300 秒，失败不会强制停止其他服务或开放入口。

```bash
backup_wait_healthy() {
  local svc cid health backup_health_deadline=$((SECONDS+300))
  for svc in "$@"; do
    while :; do
      cid=$("${DC[@]}" ps -q "$svc"); test -n "$cid"
      health=$(docker --context default inspect --format '{{.State.Health.Status}}' "$cid") || return 1
      [ "$health" != healthy ] || break
      [ "$SECONDS" -lt "$backup_health_deadline" ] || return 1
      sleep 3
    done
  done
}
"${DC[@]}" start postgres neo4j milvus
backup_wait_healthy postgres neo4j milvus
"${DC[@]}" start metaweave nl2sql
backup_wait_healthy metaweave nl2sql
"${DC[@]}" start frontend attu
backup_wait_healthy frontend attu
record_images > "$BACKUP/images-after.txt"
cmp "$BACKUP/images.txt" "$BACKUP/images-after.txt"
"${DC[@]}" exec -T metaweave python /app/deploy/scripts/smoke.py --scope infra
backup_token=$("${DC[@]}" exec -T metaweave sh -eu -c 'printf "%s" "$DEPLOY_CONTROL_TOKEN"')
env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u http_proxy -u https_proxy -u all_proxy \
  "DEPLOY_CONTROL_TOKEN=$backup_token" "$PYTHON_BIN" "$CODE_ROOT/deploy/scripts/smoke.py" --scope apps --mode maintenance
unset backup_token
if rm -f "$D/control/maintenance" && control metaweave leave >/dev/null && control nl2sql leave >/dev/null &&
   env -u DEPLOY_CONTROL_TOKEN -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u http_proxy -u https_proxy -u all_proxy \
     "$PYTHON_BIN" "$CODE_ROOT/deploy/scripts/smoke.py" --scope apps --mode public; then
  flock -u 9
  exec 9>&-
else
  : > "$D/control/maintenance"
  control metaweave enter >/dev/null 2>&1 || true
  control nl2sql enter >/dev/null 2>&1 || true
  printf '入口恢复未确认，请保留维护状态并人工核验\n' >&2
  exit 1
fi
```

本节不改写 current/previous 或复制旧状态回生产。失败时先核验现场，必要时按 `rollback <current>` 恢复受影响服务；Doc 17.1 的数据库配置恢复也不等于数据恢复或卷迁移，不能把 rollback 当作业务数据恢复命令。

### 5. 在独立环境恢复备份并验收（尚未演练）

1. **检查介质和版本。**在备份目录执行 `sha256sum -c SHA256SUMS`，确认两库 dump、五个数据/插件/文件卷归档、配置和原密钥齐全。用 `docker --context default image load -i "$BACKUP/app-images.tar"` 加载应用镜像，按 `images.txt` 核对实际 image ID；四项上游使用同一固定版本，不在恢复中升级。检查 tar 内容与 PG dump 清单只能作为预检。
2. **准备独立副本。**选择不存在的新演练目录，禁止使用生产 `$D` 或其子目录；复制成功版本的 Compose 及其相对配置、私有 env 到该目录，并修正 `METAWEAVE_ENV_FILE`、`NL2SQL_ENV_FILE`、`DEPLOY_CONTROL_DIR` 路径。镜像使用 `images.txt` 的实际引用，不照抄可能过期的应用标签。项目名另取如 `insightweave-restore-20261118`，所有数据卷使用下方命令对应的独立名称。尤其须把 Compose 中固定的 external `neo4j-plugins.name` 改为 `${RESTORE_PROJECT}_neo4j-plugins` 的实际值；只改 `--project-name` 不会隔离这个外部卷。端口改为确认空闲的临时端口或删除不需要的映射，不能沿用生产五个端口。
3. **保持演练入口关闭。**建立独立 `control/maintenance`，两个后端保留部署门闩，并在演练 MetaWeave env 中设置 `METAWEAVE_DELETION_STARTUP_SCAN=0`。先不启动应用和 Neo4j/Milvus，不执行 bootstrap 或初始化器补写已恢复数据。演练 Compose 与 env 必须经人工核对卷名、端口和全部文件路径，且 `config --quiet` 通过；不要把其修改后的 Compose 冒充生产发布快照，也不要交给固定生产端口/插件卷的 `deploy.sh` 执行。
4. **先恢复五个文件卷。**在任何 Compose `up` 之前，逐个创建不存在的独立目标卷，用下方 tar 命令恢复同次归档，避免 Compose 提前创建卷后与“新卷”检查冲突。保留数字 UID/GID；APOC 卷同样恢复并按固定镜像核验。未归档日志卷可以使用新的空卷。确认 PG、Neo4j、Milvus 和结果文件属于同一备份窗口，不能拼接不同日期的数据。
5. **再恢复 PG。**只启动演练 PG，在其新卷完成建库并健康后，通过容器内实际 `POSTGRES_USER`、`PLATFORM_DB_NAME`、`LANGGRAPH_DB_NAME` 向两个空库执行下方 `pg_restore`。不使用 `--clean`、不删除冲突对象；若目标已有业务对象，停止并换新的独立空库/卷，不能覆盖现有环境。
6. **启动并检查。**先检查数据库健康、PG 必要表/历史记录、Neo4j 节点关系及 APOC、Milvus 目标库/集合和已知样本，再启动门闩关闭的应用。检查历史与本地结果文件对应、已登记源的加密凭据能用原密钥解密；只报告成功/失败，不输出明文、不连接原业务库。空库没有样本时不能宣称解密验证通过。文件/SDK 检查不需要真实 LLM，不自动提交采集、发布或问数。

演练命令必须固定新的路径和项目；后续操作统一使用 `RDC`，不复用生产 `DC`：

```bash
set -euo pipefail
umask 077
D=/home/iw-runner/insightweave-runtime
PROJECT=insightweave-local
: "${BACKUP:?先指定本次备份目录}"
: "${RESTORE_ROOT:?先设置独立演练目录的绝对路径}"
: "${RESTORE_PROJECT:?先设置独立演练项目名}"
test "$RESTORE_PROJECT" != "$PROJECT" && test "$RESTORE_ROOT" != "$D"
case "$RESTORE_ROOT/" in "$D/"*) printf '拒绝使用生产目录或其子目录\n' >&2; exit 1 ;; esac
while read -r svc ref image_id; do
  test "$(docker --context default image inspect --format '{{.Id}}' "$ref")" = "$image_id"
  case "$svc" in frontend|metaweave|nl2sql|postgres|neo4j|milvus|attu) export "${svc^^}_IMAGE=$ref" ;; esac
done < "$BACKUP/images.txt"
PG_IMAGE=$(awk '$1=="postgres" {print $3}' "$BACKUP/images.txt")
RDC=(docker --context default compose --project-directory "$RESTORE_ROOT/release"
     -f "$RESTORE_ROOT/release/compose.yaml" --env-file "$RESTORE_ROOT/deploy.env"
     --project-name "$RESTORE_PROJECT")
"${RDC[@]}" config --quiet
restore_volume() {
  local archive="$1" target="$RESTORE_PROJECT"_"$1"
  test -f "$BACKUP/$archive.tar"
  if docker --context default volume inspect "$target" >/dev/null 2>&1; then
    printf '目标卷已存在，停止以避免覆盖：%s\n' "$target" >&2; return 1
  fi
  docker --context default volume create "$target" >/dev/null
  docker --context default run --rm --pull never --network none --user 0:0 --entrypoint tar \
    --mount "type=bind,source=$BACKUP,target=/backup,readonly" \
    --mount "type=volume,source=$target,target=/target,volume-nocopy" \
    "$PG_IMAGE" --numeric-owner -xpf "/backup/$archive.tar" -C /target
}
restore_volume neo4j-data
restore_volume neo4j-plugins
restore_volume milvus-data
restore_volume metaweave-output
restore_volume nl2sql-workspace
"${RDC[@]}" up -d --no-deps postgres
```

确认演练 PG 已 healthy、两库为空后，再单独执行下一段；随后才启动演练 Neo4j/Milvus 和应用并按步骤 6 验收：

```bash
"${RDC[@]}" exec -T postgres sh -eu -c '
  export PGPASSWORD="$POSTGRES_PASSWORD"
  exec pg_restore -U "$POSTGRES_USER" -d "$PLATFORM_DB_NAME" --exit-on-error --single-transaction --no-owner --no-acl' < "$BACKUP/metaweave.dump"
"${RDC[@]}" exec -T postgres sh -eu -c '
  export PGPASSWORD="$POSTGRES_PASSWORD"
  exec pg_restore -U "$POSTGRES_USER" -d "$LANGGRAPH_DB_NAME" --exit-on-error --single-transaction --no-owner --no-acl' < "$BACKUP/lg_persist.dump"
```

复用发布镜像时，演练前端的 JavaScript 仍包含该镜像构建时的 API origin，例如 `http://127.0.0.1:18080`。首轮以内部 SDK/后端检查和显式演练地址的 HTTP 验收为主。如需浏览器演练，先构建 API origin 与演练入口一致的前端镜像。演练结束只按独立项目及明确列出的新卷清理，不运行生产 `down -v` 或全局 prune。

恢复成功后记录备份标识、实际镜像 ID、独立项目/卷/端口、验收结果和失败项，再将“恢复未验证”改为相应的已验证范围。命令静态检查、归档存在、应用启动或健康检查通过，都不足以单独证明数据、历史、结果文件和解密能力已经恢复。

## 旧版本清理

```bash
D=/home/iw-runner/insightweave-runtime
CURRENT=$(python3 -c "import json; print(json.load(open('$D/state/deployment.json'))['current'])")
PREVIOUS=$(python3 -c "import json; print(json.load(open('$D/state/deployment.json'))['previous'])")

# 列出所有应用镜像 tag
docker images --format '{{.Repository}}:{{.Tag}}' | grep insightweave/ | sort

# 手动删除：始终保留 current 和 previous 两份清单引用的全部应用标签
# doc 17 起一次发布可以复用较早的镜像：被引用的标签可能属于更早的 release_id，
# 所以按 releases/<release_id>/manifest.json 里 applications 三项的 image 逐个核对后再删，不按 release_id 成批判断
# 不按模糊名称匹配、不删数据卷
```

Doc 17.1 首次发布验收完成前暂停清理旧快照。首发成功后，先确认重建的 PostgreSQL、Milvus 等容器的文件挂载来自本次登记的快照，再恢复清理。除 `current`、`previous` 外，仍被任一运行容器用作 bind 文件来源的快照也必须保留；Docker Desktop 显示内部映射路径时，结合容器的 Compose 文件路径与挂载定义核对，来源无法确认时保留可能被引用的旧快照。不得只按 release_id 新旧删除仍被挂载的目录。

BuildKit 缓存另行查看（`docker system df`），人工判断后处理，不让日常发布顺便执行全局 prune。

## 浏览器入口

| 入口 | 地址 |
|---|---|
| 前端（主入口） | http://localhost:18080 |
| Attu（Milvus 管理） | http://localhost:3000 |
| Neo4j Browser | http://localhost:7474 （连接地址 `bolt://localhost:7687`） |
| 本机 PG 客户端 | `127.0.0.1:6432`（库名 `metaweave` / `lg_persist`） |
