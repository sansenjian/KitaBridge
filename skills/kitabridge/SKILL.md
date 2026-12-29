---
name: kitabridge
description: Connect to an existing ModelScope DSW, AutoDL or SSH workspace with KitaBridge and recover verified job outputs.
---

Check the installed command with `kitabridge --version`. Begin offline, then resolve the authorized target and pin its instance ID for cloud jobs.

```sh
kitabridge --json doctor
kitabridge --json targets list --provider modelscope
kitabridge --json --target lab jobs submit job.json --request-id demo-001 --dry-run
```

Use local aliases in ~/.kitabridge/config.toml. ModelScope uses a private interactive browser login. AutoDL reads AUTODL_TOKEN and delegates execution to OpenSSH. Do not expose session files or token values.

Use `ls` and `jobs status` for inspection. Use `exec -- COMMAND ARG...` only for an explicitly scoped remote action. Do not infer permission to run a job from a request for a dry run. After a lost response, query the same ID on the same instance. Distinguish submitted, running, paused, unknown and verified results. Use `jobs fetch ID --dest DIR` after completion. No instance lifecycle commands are provided.
