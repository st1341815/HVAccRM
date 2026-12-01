# NAS 部署与调试记录

系统：**HVAccRM — 暖通空调客户管理系统**（界面品牌名 `HVAccRM`；容器/项目/路径仍沿用短名 `crm`，见 §1.1）

设备：飞牛 OS（fnOS）· x86_64 · Docker 28.5.2 · 源码目录 `<data-directory>/Docker/Hvaccrm`

## 1. 当前部署状态（已验证）

| 项 | 值 |
| --- | --- |
| 当前版本 | **v1.12.4**（2026-11-08，核算页「结算日」可排序）；回滚 tag `hvaccrm:pre-1.12.4`（= v1.12.3 镜像），`pre-1.12.3`（v1.12.2）、`pre-1.12.2`（v1.12.1）、`pre-1.12.1`（v1.12.0）继续保留 |
| 访问地址 | 外网 `https://<your-domain>`（443 标准端口，云主机反代终止 TLS，再回源到 NAS） · 局域网 `http://<nas-ip>:8090` |
| 容器名 / 镜像 | `hvaccrm` / `hvaccrm:local`（约 908 MB：多阶段构建 + 容器内 chromium，非 root） |
| 挂载 | `<data-directory>/Docker/Hvaccrm/data → /data`、`<data-directory>/Docker/Hvaccrm/config → /config:ro` |
| 环境变量 | `TZ=Asia/Shanghai`、`APP_SECRET_KEY`、`ADMIN_USER/ADMIN_PASS`、`DB_PATH=/data/crm.db`、`DATA_DIR=/data`、`CONFIG_DIR=/config`、`LOG_LEVEL=INFO` |
| 资源限制 | `mem_limit 512m`，日志 `json-file 5m × 3` |
| 健康检查 | 容器内 `GET /health`（60s 间隔）→ `healthy` |
| 验证结果 | v1.12.4：容器内 `GET /health` = `{"status":"ok","db":true,"version":"1.12.4"}`、镜像 id `14717f45`（重建前 `a0fa25a4` = v1.12.3）、**pytest 311 passed**。`scripts/smoke_test.sh` 仍是 **171 个请求检查 / 302 处断言**（含 v1.12 新增的结算 7e 段）；本表原有的“92/92 通过”是 v1.7.x 时代的记录，**smoke 测试需在内网机器补跑一次** |
| 部署形态 | **fnOS Docker Compose 项目**，项目名 `hvaccrm`，工作目录 `<data-directory>/Docker/Hvaccrm`，compose 文件 `docker-compose.yml` |

部署变量保存在 NAS：`<data-directory>/Docker/Hvaccrm/config/deploy.env`，并已派生一份 `<data-directory>/Docker/Hvaccrm/.env`（compose 默认读取，权限均为 `600`，含 `APP_SECRET_KEY` 与 `ADMIN_PASS`，请自行改密后更新）。

### 1.1 在飞牛 Docker 界面里管理（推荐入口）

飞牛的 Docker 应用按「Compose 项目」组织，裸容器（`docker container create` 直接创建）只出现在
**容器**页签、不会出现在**项目**页签。因此部署已改为 compose 项目形态：

- 飞牛桌面 → **Docker → 项目**：可见项目 `hvaccrm`（running 1/1），可从这里启动/停止/查看容器；
- 飞牛桌面 → **Docker → 容器**：可见容器 `hvaccrm`，`所属项目` 列显示 `hvaccrm`；
- 项目工作目录必须是**宿主机真实路径**。若用 `docker:cli` 之类的容器代跑 compose，挂载必须
  写成 `<data-directory>:<data-directory>`（路径一致），否则 `com.docker.compose.project.working_dir`
  会记成容器内路径（如 `/work/Hvaccrm`），飞牛界面点进项目时找不到 compose 文件。

在 NAS 上手动管理（等价于界面操作）：

```bash
cd <data-directory>/Docker/Hvaccrm
docker compose up -d            # 启动/更新（自动读取同目录 .env）
docker compose ps
docker compose down             # 停止并删除容器（不动 data/、config/）
docker compose up -d --build    # 改代码后重建镜像
```

> 注意：飞牛的「项目」页对项目信息有缓存。若界面显示的路径仍是改造前的 `work/crm`，
> 刷新页面或重进 Docker 应用即可；`docker compose ls` / 容器标签里的路径是准确的
> （`<data-directory>/Docker/Hvaccrm`）。

## 2. 常用运维命令（NAS 上执行）

```bash
cd <data-directory>/Docker/Hvaccrm
set -a; . config/deploy.env; set +a

docker compose -f docker-compose.nas.yml up -d --build   # 构建并启动
docker compose -f docker-compose.nas.yml logs -f         # 看日志
docker compose -f docker-compose.nas.yml restart         # 重启
docker compose -f docker-compose.nas.yml down            # 停止（数据保留在 ./data）

tail -f data/logs/crm.log                                # 应用文件日志
ls -lt data/backups | head                               # 备份列表
```

容器内时间线：`entrypoint.sh` → `python -m app.bootstrap`（Alembic 迁移 + FTS5 + 9 工序 + admin）→ `uvicorn 0.0.0.0:8000`。

## 3. 镜像从哪来：两条路线，优先 A

| 路线 | 做法 | 何时用 | 代价 |
|---|---|---|---|
| **A. 拉 CI 预构建镜像**（首选） | `git tag vX.Y.Z && git push --tags` → GitHub Actions 构建推 `13uncle/hvaccrm:X.Y.Z` → NAS `docker pull` + tag + `compose up -d --no-build` | 常态发布；NAS 历史镜像被清空 | 依赖 CI 成功 + 拉 900 MB；NAS 零编译 |
| **B. NAS 本地 build** | 上传源码 → `compose_build.sh` | CI 挂了 / 代码还没进 tag / 需要本地热修 | 吃 NAS CPU 内存；需要 `docker:cli` 执行器（现已拉不下来，见 §3.1） |

> 为什么 A 更稳：`docker:cli`、`python:3.12-slim` 这些构建依赖都可能被 NAS 的镜像清理带走
> （2026-11-15 就发生过，`docker:cli` 之后再也拉不回来），而**产物镜像本身**在 Docker Hub 上是
> 现成的，只需要 `pull`。CI 与本地 build 用的是同一个 `Dockerfile`，产物等价。

### 3.0 路线 A 的具体命令

```bash
# 1) 提交代码并打 tag（确保工作区干净，app/__init__.py 里 __version__ 已是 X.Y.Z）
git commit -am "feat: ...（vX.Y.Z）"
git push origin main
git tag vX.Y.Z && git push origin vX.Y.Z      # 这一步触发 .github/workflows/dockerhub.yml

# 2) 等 Actions 跑完（CI 门禁：ruff + pytest 全过才推镜像）
#    绿色后 Docker Hub 上出现 13uncle/hvaccrm:X.Y.Z 与 :latest

# 3) NAS 侧拉取并切换（脚本已固化：scripts/nas_pull_deploy.sh）
trim-cli --profile home --allow-insecure-http file upload /volume1/docker/hvaccrm \
  ./scripts/nas_pull_deploy.sh --overwrite replace --yes
trim-cli --profile home --allow-insecure-http docker container create \
  --image alpine:3.20 --name crm-pull \
  --mount /var/run/docker.sock:/var/run/docker.sock:rw \
  --mount /volume1/docker:/volume1/docker:rw \
  --cmd sh --cmd /volume1/docker/hvaccrm/nas_pull_deploy.sh --cmd X.Y.Z --start --yes

# 4) 读回结果（文件名即数据，沙箱连不上映射端口也能看）
trim-cli --profile home --allow-insecure-http file ls /volume1/docker/hvaccrm | grep -E 'pullmark_|health_'
# 期望：health_statusokdbtrueversionX.Y.Z.txt（pullmark_* 出现即失败，文件名里带原因）
```

`nas_pull_deploy.sh` 会先把当前 `hvaccrm:local` 打成 `hvaccrm:pre-X.Y.Z` 回滚点，再 pull、
retag、`compose up -d --no-build`，最后做 health 检查并删掉 Docker Hub 名的那层引用
（`hvaccrm:local` 仍指向同一 image ID，不多占磁盘）。

### 3.1 路线 B：无需 SSH 时的远程构建

NAS 上未开 SSH 时，用 `trim-cli`（fnOS CLI）完成上传、解压与镜像构建：

```bash
# 1) 上传源码压缩包并解压到 <data-directory>（file extract 为异步任务，耐心等待）
trim-cli --profile home --allow-insecure-http file upload <data-directory> ./crm-src.tar.gz --overwrite replace --yes
trim-cli --profile home --allow-insecure-http file extract <data-directory>/Docker/Hvaccrm-src.tar.gz <data-directory> --overwrite replace --yes

# 2) 拉取基础镜像
trim-cli --profile home --allow-insecure-http docker image pull python:3.12-slim --yes
trim-cli --profile home --allow-insecure-http docker image pull docker:cli --yes

# 3) 用 docker:cli 容器（挂载宿主 docker.sock）构建镜像
trim-cli --profile home --allow-insecure-http docker container create \
  --image docker:cli --name crm-build \
  --mount <data-directory>:/work:rw --mount /var/run/docker.sock:/var/run/docker.sock:rw \
  --cmd sh --cmd /work/nas_build.sh --start --yes

# 4) 启动应用容器
set -a; . <data-directory>/Docker/Hvaccrm/config/deploy.env; set +a
trim-cli --profile home --allow-insecure-http docker container create \
  --image hvaccrm:local --name hvaccrm \
  --mount <data-directory>/Docker/Hvaccrm/data:/data:rw --mount <data-directory>/Docker/Hvaccrm/config:/config:ro \
  --port 8090:8000 --memory 512 --restart --start --yes \
  --env TZ=Asia/Shanghai --env "APP_SECRET_KEY=$APP_SECRET_KEY" \
  --env ADMIN_USER=admin --env "ADMIN_PASS=$ADMIN_PASS" \
  --env DB_PATH=/data/crm.db --env DATA_DIR=/data --env CONFIG_DIR=/config
```

> `trim-cli docker container create --cmd` 会按空格拆分成数组，**不能直接传带空格的命令**；
> 因此把逻辑写成脚本（`scripts/nas_build.sh`、`scripts/nas_debug.sh`）再 `--cmd sh --cmd /path/script.sh`。

### 3.2 执行器兜底：`docker:cli` 拉不下来时用 alpine 顶替

**路线 A 和 B 都受这条影响** —— NAS 上没有 SSH、也没有 docker CLI，任何 `pull` / `tag` /
`compose up` 都得靠一个挂宿主 `docker.sock` 的容器代跑。

2026-11-15 实测：NAS 上历史镜像被清空后，`docker image pull docker:cli` 与 `docker:27-cli`
**始终不成功**（`image ls` 里永远不出现），而同一时间 `alpine:3.20`、`python:3.12-slim` 都能拉成功
—— 不是网络问题，是 fnOS 对这几个 tag 的拉取有问题。

兜底方案（已落地为 `scripts/alpine_build.sh`，上传到 `/volume1/docker/hvaccrm/` 后执行）：

```bash
trim-cli --profile home --allow-insecure-http docker container create \
  --image alpine:3.20 --name crm-build-alpine \
  --mount /var/run/docker.sock:/var/run/docker.sock:rw \
  --mount /volume1/docker:/volume1/docker:rw \
  --cmd sh --cmd /volume1/docker/hvaccrm/alpine_build.sh --start --yes
```

脚本做的事：把 `/etc/apk/repositories` 换成清华源 → `apk add docker-cli docker-cli-compose docker-cli-buildx`
→ `docker version` 验通 → `sh compose_build.sh`（build + up + health 文件名通道原样复用）。
apk 用默认 `dl-cdn.alpinelinux.org` 会卡死，**换源是必须的**。

## 4. 调试经验（踩过的坑）

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 容器不停重启，`PermissionError: /app/app/__init__.py` | 源码 tar 继承本机 umask 700，镜像内文件非 root 不可读 | `chmod 644/755` 后重新打包；Dockerfile 增加 `RUN chmod -R a+rX /app` |
| `containerCreate failed with errno 52428803` | bind mount 源目录不存在（重建脚本 `rm -rf /work/crm` 误删了 `data/`、`config/`） | 构建脚本改为「只覆盖代码」，`mkdir -p` 保证挂载目录存在 |
| 容器 exit 2，健康检查 unhealthy | `LOG_LEVEL=INFO` 传给 uvicorn 的大写值被 click Choice 拒绝（大小写敏感） | 新增 `scripts/entrypoint.sh`，把级别转小写后再启动 |
| 应用文件日志只有一行 | Alembic `fileConfig()` 默认 `disable_existing_loggers=True`，关掉了应用 logger | `migrations/env.py` 改为 `disable_existing_loggers=False`，并在迁移后恢复 root 级别 |
| `file extract` 长时间无结果 | 该接口是异步任务（先解出 `.tar` 再解包） | 等待并轮询 `file ls`；或用 `docker:cli` 容器内 `tar` |
| 改密/改权限后仍是旧状态 | 路由里改的是中间件加载的 detached ORM 对象 | `app/auth.py::fresh_user()` 重新加载后再写入 |
| 更新 NAS 上已存在的文件没生效 | `file mv` 到「已有同名文件」的目录会被静默改名成 `xxx_1`，原文件不变 | 直接用 `file upload <目标目录> <本地文件> --overwrite replace --yes` 覆盖；上传后核对 `file ls` 的 size/mtime |
| 构建上下文被塞进整个项目目录 | 无 `.dockerignore` 时 `docker compose build` 会把 `data/`（含 DB/照片）、`config/`、`.env`、`.git` 一起传给 daemon | 仓库已加 `.dockerignore`；`Dockerfile` 只 `COPY` 代码目录，不会把数据打进镜像 |

NAS 侧无法读取容器 stdout 时，本次的做法是临时起一个 `python:3.12-slim` 静态文件服务容器
（`python3 -m http.server 8099 -d /work`，挂载 `<data-directory>`）来读取 `data/logs/crm.log`、
`build.log` 等文件；**调试结束务必删除该容器**（它会把家目录暴露成无认证的 HTTP 目录）。

## 5. 数据安全

- `data/` 是唯一数据源：`crm.db`(+WAL) + `media/` + `backups/` + `logs/`。
- 重建镜像、重命名容器都不影响数据；只有删除 `data/` 才会丢数据，操作前先 `data/backups/` 里手动备份一次。

## 6. v1.0.0 正式版（2026-10-13）

- 首个正式版，功能与 v0.14.77 一致，主要变化是质量收口（测试套件、权限 bug 修复、版本号同步、安全默认值），详见 `docs/版本更新记录.md` 的 v1.0.0 段。
- 回滚点：镜像 `hvaccrm:pre-1.0.0`（= v0.14.77 镜像）。回退一条命令：
  `docker image tag hvaccrm:pre-1.0.0 hvaccrm:local && docker compose -f docker-compose.yml -p hvaccrm up -d`
- 部署前建议跑一次回归：`PYTHONPATH= .venv/bin/python -m pytest tests/` 与 `python scripts/bump_version.py`（版本一致性检查）。
