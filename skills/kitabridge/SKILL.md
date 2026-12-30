---
name: kitabridge
description: Connect to ModelScope DSW, AutoDL, Google Colab or SSH workspaces and manage private Kaggle notebook jobs with KitaBridge.
---

Check the installed command with `kitabridge --version`. Begin offline. Pin the instance ID for ModelScope and AutoDL jobs.

```sh
kitabridge --json doctor
kitabridge --json targets list --provider modelscope
kitabridge --json --target lab jobs submit job.json --request-id demo-001 --dry-run
kitabridge --json --target kaggle jobs submit ./notebook --request-id notebook-001 --dry-run
kitabridge --json --target kaggle jobs submit ./notebook --batch plan.json --request-id batch-001 --dry-run
kitabridge --json targets list --provider colab
kitabridge --json --target colab doctor --instance-id lab
```

Use local aliases in ~/.kitabridge/config.toml. ModelScope uses a private interactive browser login. AutoDL reads AUTODL_TOKEN and delegates execution to OpenSSH. Do not expose session files or token values.

Kaggle uses private notebook jobs through the optional Kaggle SDK. Use a receipt ID or pinned owner/slug/version for downloads. A lost acknowledgement requires checking the notebook version history before resubmission. Download hashes are computed locally.

Colab uses the official Google Colab CLI on PATH. Select an existing locally named session. Use the same session for submission, status, logs and fetch. Its default workspace is /content. Fetch results before releasing the runtime.

For a Python notebook, `--batch plan.json` embeds staged scripts for one submission. Inspect the original cells first. With `--no-run` the CLI only saves a private version. Run setup once and the stages in order inside the Kaggle editor. Report execution only from cell outputs or a fetched batch report. A completed notebook can contain failed tasks.

Use `jobs status` for inspection and `jobs fetch ID --dest DIR` after completion. On workspaces, use `ls` or `exec -- COMMAND ARG...` only for an explicitly scoped remote action. Do not infer permission to run a job from a request for a dry run. After a lost response, query the same ID on the same instance. Distinguish submitted, running, paused, unknown and verified results. No instance lifecycle commands are provided.
