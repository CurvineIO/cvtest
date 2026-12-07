# 兼容矩阵

> 与 `schemas/` 的 `schema_version` 联动。任何一行变化都必须走评审；矩阵由本项目执行者维护。

## 矩阵

| curvine 版本 | release 资产名 | manifest schema | cluster/run schema | 最低 cvtest 版本 | 状态 / 已知问题 |
| --- | --- | --- | --- | --- | --- |
| 0.6.1-alpha | `curvine-0.6.1-alpha-linux-x86_64.tar.gz` | 1 | 1 | 待 P1 首个 tag 回填 | P1 基线；见下方注意事项 |

- 资产名由 `build/version.sh` 的 `get_package_version` 决定：release CI 用 `BUILD_VERSION`（tag 去掉 `v`），本地构建用 git 身份（分支/标签 + 短 commit），因此本地产物名可能与矩阵行不一致。**只接受 release 资产**。
- `build-version`（包内文件）中 `version=` 是 release 版本（`--version` 与兼容检查使用），`package_version=` 是资产身份。deploy 要求 `artifact.version == package_version`，并记录 `build_version == version`。
- 资产 SHA256 必须与发布方提供的一致；来源（release digest 还是下载后自算）属于 V2，待确认后固化到清单。

## 拒绝不固定版本（X8 双保险）

1. **cvtest deploy 内校验**：`artifact.version` 必须匹配 semver（含预发布后缀），`latest`/`main`/分支名直接拒绝；`schema_version != 1` 拒绝；解压后 `package_version` 与 manifest 不一致拒绝（`artifact_version_mismatch`）。
2. **编排层兜底**：`cvdeploy` 在调用套件前执行同一组检查，失败则不启动部署，把检查结果写入 run 目录。两道 lint 结果任一失败都不得进入套件执行。

## 环境门槛（P1）

- Ubuntu 22.04+ / x86_64 / glibc ≥ 2.34。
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
- `run.json` v1 已冻结：后续只允许新增字段，不改语义；语义变化必须提升 `schema_version` 并新增矩阵行。
