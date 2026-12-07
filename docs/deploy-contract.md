# 部署契约（P1，对应 manifest/cluster schema_version 1、run.json schema_version 2）

> 本文是 `schemas/` 三份 schema 的配套说明。字段级约束以 schema 为准，本文只描述
> 不变量、推导规则和证据位置；与 schema 一起随 `cvdeploy/` 维护。

## 1. 归属与路径

| 产物 | 写入方 | 位置 |
| --- | --- | --- |
| deploy manifest | 人 / CI | 任意路径，只读 |
| `cluster.json` | cvtest deploy | `<state_root>/<instance_id>/cluster.json` |
| `run.json` | cvtest run | `<runs_dir>/<run_id>/run.json` |
| 证据 | cvtest | `<runs_dir>/<run_id>/`，`artifacts[]` 均为相对路径 |

- 状态根默认 `/var/lib/curvine-cvtest`；manifest 的 `instance.work_dir` 必须位于其下（规范化后比较，`..` 已在 schema 层拒绝）。
- `release_url`/`file` 使用制品缓存 `<state_root>/artifacts/<version>/<sha256>/`；
  命中缓存时仍校验 sha256 后才解压。解压目录以 `<install>/.artifact.sha256` 标记身份，
  sha 变化（即使 `package_version` 相同）必须重新解压。`artifact.sha256` 是发布侧
  期望值，来源规则在 D2「V2 决议」；cvdeploy 只做下载后核对，不把“下载自算”当作
  可信来源。
- `build_dir` 直接原地使用 `artifact.path`（通常是 `build/dist`）：不下载、不打 tar、
  不算目录摘要、不写 `.artifact.sha256`、不复制安装；teardown/clean 不删除该目录。
  `conf` 指向 `<dist>/conf/curvine-cluster.toml`，`build-version` 必须可读且
  `package_version == artifact.version`、`commit` 是 `build.commit` 的前缀。
- 三种 source 在 `fuse.enabled=true` 时都要求安装目录包含 `lib/curvine-fuse`，否则按
  `artifact_extract_failed` 处理。
- `cluster.json.artifact` 记录 `version`/`build_version`；`release_url`/`file` 另记
  `sha256`，`build_dir` 另记 `build`（完整 commit、镜像 digest、toolchain）。
- 单实例：`<state_root>/deploy.lock` 上 `flock -n`；同 `instance.id` 已有活动状态时返回 `state_conflict`。
- 证据目录沿用共享 `runs/`；root 写入，`UMask=0022`，文件 0644、目录 0755。服务自身日志在退出前复制到 run 目录，保证 `artifacts[]` 可搬移；复制完成后截断源文件，使每次证据只含本次运行日志。

## 2. 状态机

```mermaid
stateDiagram-v2
    [*] --> starting
    starting --> ready: 四层 readiness 全部 ok
    starting --> failed: 任一阶段失败
    ready --> stopping: deploy down
    stopping --> stopped: teardown 校验通过
    stopping --> failed: 拆除不完整
    failed --> stopping: deploy down（尽力）
    failed --> starting: deploy up（reset_policy=restart|clean）
    stopped --> starting: deploy up
```

- `state` 只记录 cvtest 做过什么；`status` 命令输出独立的 `observed` 段（进程、端口、挂载实测），**不回写** `cluster.json`。
- P1 没有 `degraded`；`transitions[]` 上限 200 条，滚动丢弃最旧记录。

### reset_policy（P1 仅 run 级）

| 值 | 行为 | 数据 |
| --- | --- | --- |
| `reuse` | 校验 `cluster.json` 与 manifest 一致后复用；`release_url`/`file` 比较 version + sha256，`build_dir` 比较 version + `build.commit` + `build.image`；另比较 ports/dirs；缺失进程补齐 | 保留 |
| `restart` | 先 `down` 再 `up` | 保留 |
| `clean` | `down` 后删除 `work_dir`（meta/journal/data/logs）再 `up` | 清空 |

suite 级覆盖是 P2 范围；P1 的 `--reset` 只能出现在 run 级。

## 3. 阶段与失败原因

`failure.reason` 必须来自 schema 枚举，**没有兜底值**。无法归类的异常按阶段归入最接近的
reason，并作为 cvtest 缺陷修复。

| phase | reason | 触发条件 | 证据 |
| --- | --- | --- | --- |
| preflight | `host_unsupported` | OS/arch/glibc 不满足门槛 | `logs/deploy.log` |
| preflight | `fuse_unavailable` | 缺 fuse3、无 `/dev/fuse`、无 `fusermount3` | `logs/deploy.log` |
| preflight | `permission_denied` | 需要 root 的行为以非 root 执行 | `logs/deploy.log` |
| preflight | `port_conflict` | 派生后的端口重复、越界或被占用 | `logs/deploy.log`（含 ss 输出） |
| preflight | `mount_busy` | `mount_path` 已有挂载 | `mountinfo` 片段 |
| preflight | `state_conflict` | 同 id 活动实例 / 锁被占 / work_dir 不匹配 | `cluster.json`、锁信息 |
| build | `build_failed` | 构建命令非零退出；由 `cvdeploy record-build-failure` 写入 | `logs/build.log`、`build-version` |
| build | `build_dir_missing` | `build_dir` 的 `artifact.path` 不存在或不是目录 | manifest、`logs/deploy.log` |
| build | `build_version_unreadable` | `build-version` 缺失/不可解析，或 `package_version`/`commit` 与 manifest 不符 | `<dist>/build-version` |
| artifact | `artifact_download_failed` | 网络/HTTP 失败（仅 `release_url`） | `logs/deploy.log` + URL |
| artifact | `artifact_checksum_mismatch` | sha256 不符（仅 `release_url`/`file`） | 实际与期望 digest |
| artifact | `artifact_arch_mismatch` | `uname -m` 不符 | `uname -m` |
| artifact | `artifact_extract_failed` | 解压失败/目录结构不符，或 `build_dir` 缺 FUSE 二进制 | `tar -tzf` 输出 / 目录清单 |
| artifact | `artifact_version_mismatch` | `build-version` 的 `package_version`/`version` 与 manifest 不符（仅 `release_url`/`file`） | 包内 `build-version` |
| deploy | `config_patch_failed` | 写配置或回读校验失败 | 补丁后的 toml、`patched_keys` |
| deploy | `process_start_failed` | pid 文件/进程名校验失败 | `<work_dir>/logs/*.out` |
| readiness | `startup_timeout` | 端口在 `timeouts.startup` 内未就绪 | `readiness.*.last_error` |
| readiness | `readiness_timeout` | 挂载/数据面在 `timeouts.readiness` 内未就绪 | 同上 |
| readiness | `mount_not_ready` | mountinfo 无目标挂载 | `mountinfo` 片段、`fuse.out` |
| readiness | `data_path_unavailable` | 64 KiB 写/fsync/读回/删除探测失败 | 探测 errno |
| suite | `suite_failed` | 套件返回失败 | suite JSON/log |
| suite | `suite_aborted` | 套件被中断 | suite JSON/log |
| teardown | `stop_timeout` | 进程组未在 `timeouts.teardown` 内退出 | `pgrep` 快照 |
| teardown | `umount_failed` | 卸载失败或归属校验不通过 | `mountinfo`、`umount` stderr |
| teardown | `cleanup_incomplete` | 仍有残留进程/挂载，或 clean 未删净 | `run.json.cleanup` |

## 4. 端口派生与冲突

manifest 只给出三个端口，其余按固定规则派生：

| 配置键 | 取值 |
| --- | --- |
| `master.rpc_port` | `ports.master_rpc` |
| `journal.journal_addrs[0].port` | `ports.master_rpc + 1` |
| `worker.rpc_port` | `ports.worker_rpc` |
| `master.web_port` | `ports.web` |
| `worker.web_port` | `ports.web + 1` |

doctor 阶段展开全部端口后校验：落在 1024–65535、两两不同、当前未被监听。`master_rpc=65535`
之类溢出直接 `port_conflict`。P1 不允许 0=自动分配。

## 5. 配置补丁白名单

补丁只允许写下列键；`patched_keys` 原样写入 `cluster.json` 供审计，写后回读断言。

| 键 | 来源 | 备注 |
| --- | --- | --- |
| `master.meta_dir` | `dirs.meta` | 绝对路径 |
| `master.rpc_port` | `ports.master_rpc` | |
| `master.web_port` | `ports.web` | |
| `master.log.log_dir` | `dirs.logs` | |
| `journal.journal_dir` | `dirs.journal` | |
| `journal.rpc_port` | `ports.master_rpc + 1` | 必须与 `journal_addrs[0].port` 一致（服务按 hostname+rpc_port 识别自身） |
| `journal.journal_addrs` | 派生 | 整表重写为 `[{id=1, hostname="localhost", port=master_rpc+1}]`（模板 master 默认 hostname 即 `localhost`，两者必须一致） |
| `worker.rpc_port` | `ports.worker_rpc` | |
| `worker.web_port` | `ports.web + 1` | |
| `worker.data_dir` | `dirs.worker_data[0]` | 写回时必须保留 `[DISK]` 前缀：`["[DISK]<path>"]` |
| `worker.log.log_dir` | `dirs.logs` | |
| `fuse.log.log_dir` | `dirs.logs` | |
| `log.log_dir` | `dirs.logs` | |
| `client.master_addrs` | 派生 | `[{hostname = "127.0.0.1", port = <master_rpc>}]`（`InetAddr` 结构体数组），FUSE/CLI 走这里 |

- 其余键一律不写；`format_master`/`format_worker` 保持模板默认 `false`，重置靠删除目录而不是格式化开关。
- 不设置 `CURVINE_*_HOSTNAME` 等环境覆盖；hostname 使用模板默认值，客户端地址显式写成 `127.0.0.1`，避免解析差异。
- 以上键已对照 `etc/curvine-cluster.toml`、`MasterConf`/`WorkerConf` 字段与模板中的 `[DISK]` 前缀确认（V1）。

## 6. 四层 readiness

按顺序检查，全部记录到 `cluster.json.readiness`：

1. **process**：pid 存活且 `ps -o comm` 前缀匹配（Linux 进程名截断 15 字符）。
2. **endpoint**：TCP 连接 `127.0.0.1:<master_rpc>` 与 `127.0.0.1:<worker_rpc>` 成功。
3. **mount**：`mountpoint -q <mount_path>`，且 mountinfo 条目来源是本实例的 fuse 进程。
4. **data_path**：写入 64 KiB、`fsync`、读回比对、`unlink`；失败保留 errno。

前两层受 `timeouts.startup` 限制，后两层受 `timeouts.readiness` 限制。`fuse.enabled=false` 时
mount/data_path 记为 ok=true 且注明未验证；声明 `requires_mount` 的套件会被拒绝。

## 7. 拆除与清理保证

- 顺序：fuse 停止 → `umount <mount_path>` → worker → master。
- 每个服务以独立进程组启动（`setsid`），记录 `pgid`；停止前先核对 `/proc/<pgid>/comm`
  与记录的服务名（`curvine-server`/`curvine-fuse`），重启后 pgid 被复用则**不发信号**并按
  `cleanup_incomplete` 处理；匹配时先 `kill -TERM -<pgid>`，超时后 `kill -KILL -<pgid>`，
  再校验 `/proc/<pid>` 消失。
- **禁止** `pkill -f curvine`、`pkill -9 -f curvine` 等按名字全局杀进程（`local-cluster.sh force` 的做法不得复用）。
- umount 前校验归属：mountinfo 中目标路径的 fstype 必须是 fuse，来源必须是本实例记录的 fuse 进程；不匹配则 `umount_failed`，不动他人挂载。`/`、`/proc`、`/sys`、`/dev`、状态根本身列为拒绝路径。
- `down` 结束必须满足：无残留 pid、无残留挂载；`clean` 额外满足 `work_dir` 已删除且位于状态根内。
- `run.json.cleanup` 直接写实测值：`processes_left`、`mounts_left`、`state_removed`、`verified_at`。

## 8. 权限模型

- P1 以 root 运行；FUSE 挂载与 umount 需要 root，服务不降权。
- 状态根、work_dir 0755；配置文件 0644；日志 0644。
- 非 root 且 `fuse.enabled=true` 时 doctor 直接 `permission_denied`，不尝试 sudo。

## 9. 原子写

`cluster.json`、`run.json` 均写同目录临时文件、fsync 后 `rename` 覆盖；`transitions[]` 追加时
`updated_at` 单调递增，超过 200 条丢最旧。

## 10. 退出码（R9）

| code | 含义 | 对应 `run.json` |
| ---: | --- | --- |
| 0 | 全部套件通过 | `status=passed` |
| 1 | 套件失败、构建失败或部署后阶段失败 | `failed` / `deploy_failed` / `build_failed` / `aborted` |
| 2 | 用法错误、manifest 校验失败、preflight 环境不满足 | `deploy_failed`（能写时）+ `phase=preflight` |

不新增退出码 3；细分靠 `run.json.status` 与 `failure_attribution`。构建阶段（`phase=build`）
的失败一律映射为 1，包括 `build_failed`、`build_dir_missing`、`build_version_unreadable`。
没有 `run.json` 视为 harness/wrapper 自身故障，而不是部署或套件失败。

## 11. 证据目录

```text
<runs_dir>/<run_id>/
├── run.json                 # 聚合结果（schema_version 2）
├── logs/deploy.log          # doctor/up/down 全过程
├── logs/services/           # 退出前从 work_dir 复制的 *.out 与 service log
├── logs/build.log           # 仅 build_failed：构建输出
├── build-version            # 仅 build_failed：失败时的版本戳（若存在）
├── suites/<tool>-<suite>.json
└── suites/<tool>-<suite>.log
```

`run.json.artifacts[]` 全部相对 run 目录，目录整体可搬移/归档。`logs/services/` 归档后
源文件立即截断（copy-then-truncate）；teardown 未完成（仍有残留进程）或 `--keep-cluster`
时跳过截断，避免从仍在写入的服务手中丢日志。

构建失败由 `cvdeploy record-build-failure` 独立落盘：`status=build_failed`，`deploy=[]`、
`suites=[]`、`cleanup` 全 0，`failure_attribution.phase=build`，并尽力归档 `build.log`
与 `build-version`；不能写入 run.json 时按 harness 故障处理。

## 12. P1 非目标

多 worker、`degraded`、suite 级 reset、由 cvdeploy 管理容器（容器由外部 lane 提供）、
自动端口分配、CSI/perf、FUSE/FIO 套件（P2），以及报告站点发布（curvine 侧消费
`run.json`）。
