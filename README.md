# KitaBridge

**简体中文** | [English](README.en.md)

KitaBridge 是一款云端作业命令行工具。你可以用它连接已启动的魔搭 DSW、AutoDL、Google Colab 会话或 Linux SSH 主机，也可以提交和管理 Kaggle 私有 Notebook。断线后，通过原请求 ID 查询进度、查看日志和下载结果。

| 平台 | 如何定位目标 | 如何执行 | 本机准备 |
| --- | --- | --- | --- |
| 魔搭 ModelScope DSW | 运行中的 Notebook 实例 ID | Jupyter API 和临时内核，每次调用使用一个内核 | Chrome、Playwright 和已登录的网关会话 |
| AutoDL | 实例列表和快照 | 通过当前代理地址和端口连接 OpenSSH | API 令牌、已验证的 SSH 密钥登录 |
| 通用 SSH | 本地配置的别名 | OpenSSH，严格检查主机密钥 | 已确认的主机指纹和非交互式密钥登录 |
| Kaggle | 分页列出自己的 Notebook | 提交私有 Notebook 或脚本，按版本查看日志和下载结果 | Kaggle SDK 和本机 Kaggle 登录态 |
| Google Colab | 官方 CLI 已命名的会话 | 远程命令、校验传输、后台作业和结果回收 | 单独安装 google-colab-cli |

客户端需要 Python 3.11 或更高版本。魔搭、AutoDL 和 SSH 的远端工作区需要 Linux、Python 3.9 或更高版本以及可写目录。Kaggle 走平台托管的 Notebook API。实例的创建、关机、释放和计费由各平台管理。

## 安装

已安装 Git 和 uv 时，可直接安装带魔搭和 Kaggle 支持的发布版。

```sh
uv tool install "kitabridge[modelscope,kaggle] @ git+https://github.com/sansenjian/KitaBridge.git@v0.4.0"
kitabridge --json doctor
```

在源码目录开发时，可按所需平台选择可选依赖。只用 SSH 和 AutoDL 可直接安装基础包。

```sh
uv tool install --editable ".[modelscope]"
# 在虚拟环境里只安装 SSH 和 AutoDL 所需的基础包
python -m pip install .
```

`kitabridge --json doctor` 只检查本地环境。指定 `--target` 后，`doctor` 会访问对应平台。运行 `kitabridge --help` 查看完整命令。

## Google Colab

先安装 [Google 官方 CLI](https://github.com/googlecolab/google-colab-cli)，通过 `colab sessions` 完成登录。KitaBridge 将使用当前 PATH 中的 `colab`，无需配置密钥。下例假设已有名为 `lab` 的会话。需要新建 CPU 会话时可单独执行 `colab new -s lab`，使用完通过 `colab stop -s lab` 释放。

```sh
uv tool install --python 3.12 google-colab-cli==0.8.1
colab sessions
kitabridge --json targets list --provider colab
kitabridge --json --target colab doctor --instance-id lab
kitabridge --target colab exec --instance-id lab -- python3 --version
kitabridge --target colab jobs submit examples/demo.json --instance-id lab --request-id hello-01
kitabridge --target colab jobs status hello-01 --instance-id lab
kitabridge --target colab jobs fetch hello-01 --instance-id lab --dest ./results
```

默认工作目录是 `/content`。作业必须指定会话名称，可用 `--instance-id` 或在目标配置中设置 `instance`。只列出本机官方 CLI 已命名的会话，不接管网页中的未命名会话。运行时释放后临时文件可能丢失，请提前下载。

指定会话名后直接调用 `colab exec -s`，省去单独的会话查询。多个短命令可写进 `steps.json`，用一次 CLI 启动和一次内核请求执行。

```json
[["python3", "--version"], ["pwd"], ["nvidia-smi", "-L"]]
```

```sh
kitabridge --json --target colab exec --instance-id lab --batch steps.json --timeout 90
```

`--batch` 接收 1 到 64 个参数数组，逐项启动子进程，共用运行时和工作目录。`--timeout` 限制整批的远程执行时间。任一命令失败即停止，查看 `results` 内的退出码、输出和耗时，以及 `skipped` 和 `kernel_pid`。Python 对象、环境变量变更和显存分配不跨子进程保留。运行前可加 `--dry-run` 检查格式。

分块传输大文件仍需多次调用 CLI。官方 CLI 可能将命令和输出记入本地历史，请避免将凭据写进命令。已用 Windows 和 CLI 0.8.1 测过 Colab CPU 的上传、执行、重复请求和结果校验。Google 当前列出的支持平台为 Linux 和 macOS。Colab GPU 尚未实测。

## Kaggle 私有作业

在源码目录可用 `python -m pip install ".[kaggle]"` 安装 Kaggle 依赖。使用官方 CLI 执行 `kaggle auth login` 完成登录。凭据由 SDK 保存在项目目录之外。

```sh
kitabridge --json --target kaggle doctor
kitabridge --json targets list --provider kaggle --page 1
kitabridge --json --target kaggle jobs submit ./notebook --request-id example-01 --dry-run
```

提交目录需要包含 [Kaggle 元数据](https://github.com/Kaggle/kaggle-cli/blob/main/docs/kernels.md) `kernel-metadata.json` 和其中 `code_file` 指定的单个 `.ipynb` 或 `.py` 文件。设置 `id` 为 `owner/slug`，`is_private` 为布尔值 `true`。预览时可核对代码文件、加速器与数据集引用。

**去掉 `--dry-run` 会提交新版本并请求运行，可能消耗额度。** 提交前检查代码、Notebook 单元格输出和元数据。KitaBridge 只向 SDK 提供这两个文件。

```sh
kitabridge --target kaggle jobs status example-01
kitabridge --target kaggle jobs logs example-01
kitabridge --target kaggle jobs fetch example-01 --dest ./results-v1
```

提交前，客户端将请求 ID 和输入摘要记入 `~/.kitabridge/kaggle/`，收到回执后补充 Kaggle 版本号。同一台机器上，重复提交相同 ID 和相同输入会复用回执，输入变化会报冲突。若回执丢失，状态为 `outcome_unknown`，先到 Kaggle 核对版本历史。多个账号共用一台机器时应使用不同的请求 ID。

换机后可用 `owner/slug/版本号` 替代请求 ID。状态和日志查询也支持 `owner/slug`，此时读取最新版本。下载需要固定到已完成的版本，至少有一个日志以外的输出文件，并提供一个尚不存在的目标目录。清单里的 SHA-256 和文件大小由本机计算，Kaggle 不提供远端摘要供比对。该平台不支持 `exec`、`put` 和 `get`。

### 一次提交多个任务

在私有 Python Notebook 目录放入 `plan.json` 和清单引用的脚本。下面的两个阶段依次执行，第二个任务可以从 `KITABRIDGE_BATCH_DIR/prep/items.json` 读取第一个任务的输出。

```json
{
  "stages": [
    [{"id":"prep","script":"prepare.py","outputs":["items.json"],"timeout":90}],
    [{"id":"check","script":"check.py","needs":["prep"],"args":["--small"]}]
  ]
}
```

```sh
kitabridge --json --target kaggle jobs submit ./notebook --batch plan.json --request-id batch-01 --dry-run
kitabridge --json --target kaggle jobs submit ./notebook --batch plan.json --request-id draft-01 --no-run
```

- 后台运行时，去掉首条命令的 `--dry-run`。所有阶段共用一次 Notebook 提交。原单元格先执行，检查模板里有没有会自动启动的任务。只嵌入清单引用的脚本，其他依赖需要提前安装或挂载。
- Interactive 调试用第二条命令。`--no-run` 只保存私有版本，回执状态为 `saved`。在 Kaggle 点 Edit，运行所需的模板单元格和新增的初始化单元格，再依次点各阶段的运行按钮。会话存活期间可复用内核和临时文件。重新运行初始化会新建批次。需要保留的输出请在停止会话前导出。
- 每阶段一个任务时可见全部设备。双 GPU 工作台支持将两个独立任务放入同一个阶段，分别绑定可见设备 0 和 1。每个任务在单独的进程和目录执行，不能直接共享 Python 对象。`needs` 只能引用先前阶段的 ID，依赖失败会跳过该任务。`timeout` 以秒计，`outputs` 是相对任务目录的必需文件。
- 每阶段写入 `kitabridge-*/batch.json`，各任务的日志位于 `<id>/task.log`。后台作业的 `jobs status` 只表示平台状态。下载后检查 `jobs fetch` 返回的 `batch.state` 和 `batch.tasks`。`partial` 表示有任务未通过，`unverified` 表示报告缺失或无法验证。

## 连接远端工作区

配置文件默认为 `~/.kitabridge/config.toml`，也可以用 `KITABRIDGE_CONFIG` 指定其他路径。以下示例中的别名可以直接传给 `--target`。

```toml
[targets.lab]
provider = "ssh"
host = "lab-alias"
root = "/srv/workspace"

[targets.notebook]
provider = "modelscope"
instance = "REPLACE_WITH_NOTEBOOK_ID"
root = "/mnt/workspace"

[targets.gpu]
provider = "autodl"
instance = "REPLACE_WITH_INSTANCE_ID"
root = "/root/autodl-tmp"
```

**魔搭**　在本机交互终端运行 `kitabridge login`，在 Chrome 中登录并完成验证，打开已启动实例的 JupyterLab 后回到终端确认。默认保存到 `~/.kitabridge/cookie.txt` 和 `~/.kitabridge/gateway.json`。前者保存 Cookie 请求头，后者保存 Playwright 会话。已有会话可通过 `MS_COOKIE_FILE` 和 `MS_GATEWAY_STORAGE` 指定路径。重新登录会覆盖选定文件，请放在个人专用目录。

**AutoDL**　通过进程环境或密钥管理器提供 `AUTODL_TOKEN`，设置 `AUTODL_INSTANCE_ID` 指定实例。令牌只用于平台 API，客户端从快照查询 SSH 端点。默认用户为 `root`。使用 `AUTODL_KEY` 指定私钥路径，或配置 SSH agent。

**SSH**　可使用本机 SSH 配置，也可在目标别名下设置 `user`、`port` 和 `key`。`key` 只填文件路径。请先核对主机指纹，并确保工作区绝对路径已存在。客户端禁用 agent 转发和端口转发。

`targets list` 默认列出本机别名。指定平台后，每页最多查询 20 个目标。魔搭和 AutoDL 的作业需要通过别名、`--instance-id`、`MS_INSTANCE_ID` 或 `AUTODL_INSTANCE_ID` 固定实例，命令行参数优先。魔搭有多台运行实例时，客户端会要求明确选择。

```sh
kitabridge --json targets list --provider modelscope
kitabridge --json targets list --provider autodl --page 1
kitabridge --json --target notebook targets resolve
kitabridge --json --target gpu doctor
kitabridge --json --target lab ls
kitabridge --json --target lab exec -- python3 --version
```

## 传输文件和运行作业

远程文件路径相对目标工作区。传输按 512 KiB 分块，断线后可从已校验的部分继续。内容相同的文件会被复用，覆盖不同内容需要 `--replace`。如果上传返回 `wrong_partial`，请先检查残留分片，也可以换用新路径。下载时可加 `--sha256` 指定已知摘要。

```sh
kitabridge --target lab put examples/demo.json demo.json --dry-run
kitabridge --target lab put examples/demo.json demo.json
kitabridge --target lab get demo.json ./received.json
kitabridge --target lab jobs submit examples/demo.json --request-id demo-001 --dry-run
kitabridge --target lab jobs submit examples/demo.json --request-id demo-001
kitabridge --target lab jobs status demo-001
kitabridge --target lab jobs logs demo-001
kitabridge --target lab jobs fetch demo-001 --dest ./results
```

[示例作业](examples/demo.json) 使用参数数组 `argv` 和非空输出列表 `outputs`。可选字段包括相对工作目录 `cwd` 和以秒为单位的 `timeout`。作业通过环境变量 `KITABRIDGE_OUTPUT_DIR` 获取输出目录。短命令可使用 `exec -- 命令 参数`，客户端会返回退出码和最多 64 KiB 的标准输出与错误输出。请勿把凭据写入参数或作业文件。

作业记录保存在远端 `.kitabridge/jobs/<id>`，包括目标指纹、请求摘要、状态、日志和输出。相同目标和请求 ID 下，重复提交相同内容会返回已有状态，改变输入则会报冲突。断线后先用原 ID 在同一工作区查询。缺少记录时状态为 `unknown`，请核实远端进程再决定是否重新提交。

常见状态有 `submitted`、`running`、`completed`、`paused`（退出码 75）、`failed`、`timeout` 和 `unknown`。日志命令返回末尾 64 KiB。工作区的 `jobs fetch` 会按文件核对大小和 SHA-256。作业超时不会关闭云实例，也无法终止主动脱离原会话的进程。

## 自动化和验证

将 `--json` 放在命令前可获取结构化结果。成功示例为 `{"ok":true,"data":{"items":[],"page":1}}`。认证失效时返回 `{"ok":false,"error":"auth_required"}` 并以状态码 2 退出。`exec` 的远端命令失败时，`ok` 为 `false`，退出码保存在 `data.rc`。请先检查输出再分享。

魔搭 CPU 实测覆盖了远程执行、双向断点续传、作业回执丢失和结果校验。Windows 客户端在第 524,288 字节处中断传输，重连后完成 1,048,613 字节测试文件的双向传输，摘要和内容一致。相同作业重提后只执行一次。测试期间实例持续运行。

Kaggle 实测覆盖了只读查询、日志、指定版本下载、私有快速保存和双 T4 Interactive 同内核分阶段执行。后台批量提交、双任务并行和部分失败下载使用模拟 SDK 与合成数据测试。魔搭首次登录、实例重启、魔搭 GPU、AutoDL 和独立 SSH 主机仍需更多真实环境验证。

[MIT 许可证](LICENSE) · [安全说明](SECURITY.md) · [参与开发](CONTRIBUTING.md) · [可选 Agent 技能](skills/kitabridge/SKILL.md)
