# 兼容矩阵

> 与 `schemas/` 的 `schema_version` 联动。任何一行变化都必须走评审；矩阵由本项目执行者维护。

## 矩阵

| curvine 版本 | release 资产名 | manifest schema | cluster schema / run schema | 最低 cvtest 版本 | 状态 / 已知问题 |
| --- | --- | --- | --- | --- | --- |
| 0.6.1-alpha | `curvine-0.6.1-alpha-linux-x86_64.tar.gz` | 1 | 1 / 2 | 待 P1 首个 tag 回填 | release/file 基线；见下方注意事项 |
| main 每晚构建（`build_dir`） | —（原地使用 `build/dist`） | 1 | 1 / 2 | 待 nightly lane 验证 | 版本为 `<branch>-<short commit>`，溯源见 `build` 块 |

- 资产名由 `build/version.sh` 的 `get_package_version` 决定：release CI 用
  `BUILD_VERSION`（tag 去掉 `v`），git 源码树用 git 身份（分支/标签 + 短 commit），
  非 git 源码树才回退到 Cargo 版本。**release/file 只接受已发布资产**；`build_dir`
  接受带 git 溯源的本地/容器内构建。
- `build-version`（包内文件）中 `version=` 是 release 版本（`--version` 与兼容检查使用），
  `package_version=` 是制品身份。三种 source 都要求 `artifact.version == package_version`；
  deploy 记录 `build_version == version`。
- `build_dir` 还要求 `build-version` 的 `commit` 是 `build.commit` 的前缀，且目录内
  `lib/curvine-fuse`（`fuse.enabled=true` 时）与 `conf/curvine-cluster.toml` 齐备。
  容器内构建必须能访问 git 身份（如 `safe.directory`），否则 `commit=unknown`，deploy
  会以 `phase=build` / `build_version_unreadable` 拒绝。
- SHA256 只用于 `release_url`/`file`，必须与发布方提供的 digest 一致；`build_dir`
  不计算目录摘要，溯源靠完整 commit + 固定镜像 digest，见下文「制品来源」与「V2 决议」。
- `source=file` 只允许本地/开发验收；CI/定时运行按 lane 选择：release lane 用
  `source=release_url`，main 每晚 lane 用 `source=build_dir`。

## 制品来源（2026-12-07）

| source | 用途 | artifact 必填 | 溯源 |
| --- | --- | --- | --- |
| `release_url` | release lane、定时验收 | `url`、`sha256`、`arch` | 版本 + sha256 |
| `file` | 本地/开发验收 | `path`、`sha256`、`arch` | 版本 + sha256 |
| `build_dir` | main 每晚构建 | `path`（绝对路径）、`arch`；禁止 `sha256` | 版本 + `build.commit` + `build.image` |

`build_dir` 直接使用已存在的构建目录，不下载、不打 tar、不算目录摘要、不复制安装；
teardown/clean 不得删除该目录。manifest 顶层 `build` 块（`commit` 40 hex、镜像
`ref@sha256:<64>`、`toolchain`、`dirty=false`）只允许出现在 `build_dir`。

## V2 决议：制品 digest 来源（2026-12-04）

本节只适用于 `release_url`/`file`；`build_dir` 不使用 `sha256`。

`manifest.artifact.sha256` 是**期望值**，不是观测值；deploy 运行期只负责下载后核对，
不推断也不提升来源可信度。期望值按以下优先级取得，前一级不可用才降级：

1. **GitHub Release asset digest（首选）**：Releases API 的 `assets[].digest`，格式
   `sha256:<64 hex>`；`assets[].name` 必须与矩阵「release 资产名」精确一致。
2. **发布方校验和资产（次选）**：同一 Release 内的 `SHA256SUMS` 或 `<asset>.sha256`，
   经 HTTPS 获取；只接受 `<64 hex>  <asset name>` 形式且资产名精确匹配的行。
3. **两者都不存在 → 拒绝自动化部署（fail closed）**：不得把“下载后自算”的哈希回填
   manifest，也不得跳过校验。

配套约束：

- 人工复核同样用 `sha256sum` 对照；不一致即 `artifact_checksum_mismatch`。修复资产或
  清单，**不得修改期望值去迁就下载到的文件**。
- 重新上传资产等于产生新制品：更新 manifest 的 `sha256` 并按 P1 验收流程重跑；缓存
  路径已按 `<version>/<sha256>/` 隔离，不原地覆盖。
- 当前阻塞：`v0.6.1-alpha`、`v0.6.2-alpha` 尚无 Release 资产。P1 本机验收使用的
  `f8222f2e…` 是本地构建 tarball，属非发布证据；V2 在首个带资产或校验和资产的
  Release 发布后关闭，届时替换本机 manifest 并补一条验收记录。

## 拒绝不固定版本（X8 双保险）

1. **cvtest deploy 内校验**：
   - `release_url`/`file`：`artifact.version` 必须是 semver（含预发布后缀），
     `latest`/`main`/分支名直接拒绝；必须提供 `sha256`；解压后 `package_version`
     或 `version` 与 manifest 不一致拒绝（`artifact_version_mismatch`）。
   - `build_dir`：`artifact.version` 必须是 semver 或 `<branch>-<7..40 hex commit>`；
     分支形态的 commit 后缀必须与 `build.commit` 前缀一致；`build.commit` 必须是
     40 hex，`build.image` 必须 digest 固定，`build.dirty` 必须为 false；禁止 `sha256`。
     `build-version` 缺失/不可解析，或 `package_version`、`commit` 与 manifest 不符，
     以 `build_version_unreadable` 拒绝；目录不完整或缺少 FUSE 二进制以
     `artifact_extract_failed` 拒绝。
   - deploy manifest 与 cluster 的 `schema_version` 固定为 1，其他值拒绝；
     `run.json` 读取端接受 1 和 2，写端一律写 2。
2. **编排层兜底**：`cvdeploy` 在调用套件前执行同一组检查，失败则不启动部署，把检查结果写入 run 目录。两道 lint 结果任一失败都不得进入套件执行。

## 环境门槛（P1）

- Ubuntu 22.04+ 或 Rocky 9+（含 `curvine-tests:rocky9` 测试容器）/ x86_64 / glibc ≥ 2.34。
- fuse3、`/dev/fuse`、`fusermount3` 可用；以 root 运行。
- 主机端口需满足派生规则：journal = `master_rpc + 1`、worker web = `web + 1`，全部端口两两不同且空闲。

## 已知问题与注意

- `worker.data_dir` 在模板中带 `[DISK]` 前缀，补丁必须保留该前缀，不能写成裸路径。
- 默认端口：master rpc 8995、journal 8996、worker rpc 8997、master web 9001、worker web 9002；manifest 显式给出前三个中的 `master_rpc`/`worker_rpc`/`web`，其余按上表派生。
- `client.master_addrs` 由 deploy 改写为 `[{hostname = "127.0.0.1", port = <master_rpc>}]`（`InetAddr` 结构体数组，字符串形式会反序列化失败）；FUSE 与 CLI 依赖该键，未改写会连到默认端口。
- P1 只支持单 worker；`worker_count > 1` 需要先补充端口与 `worker_data` 的派生方案（P2）。
- P1 不使用 `format_master`/`format_worker`，重置通过删除 `work_dir` 实现。

## 变更流程

- curvine 发版后由执行者生成“矩阵 bump” PR（清单行 + 若有变化则 schema 版本），并附 checklist（T4）。
- `run.json` 当前写 v2：新增 `build` 溯源块与 `build_failed` 状态；读取端仍兼容 v1。
  v1 行保持冻结，不再扩展；后续语义变化必须提升 `schema_version` 并新增矩阵行。
- deploy manifest 与 cluster 保持 v1：cluster 的 `artifact` 只新增可选 `build` 字段，
  不改既有字段语义。
