# 参与开发

需要 Python 3.11+。在隔离环境从仓库根目录运行以下命令。

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
python scripts/audit.py
```

测试使用临时工作区、模拟平台响应和本机 Python 子进程。无需密钥、Chrome、云账号或 GPU。真实账号验证由维护者单独进行，PR 请注明验证范围。新增平台要覆盖多实例选择、登录失效、超时、损坏文件和重复提交。增加发布文件时同步修改白名单，审查其必要性。

## 发布

1. 在独立仓库中检查 `git status --short` 和 `git diff --cached`。只暂存经过审阅的文件。提交后检查作者、提交信息和 `python scripts/audit.py --history`。
2. 执行 `uv build`，再执行 `python scripts/audit.py --history --dist`。在干净环境验证 wheel。检查目标 GitHub 仓库的所有者、可见性和许可证。
3. 仅发布子项目已审核的提交和标签。使用者通过单独的升级提交固定经过验证的版本。

白名单和内容规则可以发现常见失误，仍需人工审阅。禁止提交任何账号、原始网关响应、真实数据、模型、私钥或浏览器状态。
