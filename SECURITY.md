# Security

Use private disclosure to the repository maintainer. Include only sanitized reproduction steps and synthetic inputs. Remove cookies, hostnames, signed URLs, session files and command output containing private data.

The client trusts the configured remote account and its workspace. Use a dedicated workspace, verify SSH host keys separately and keep local authentication files private. The CLI sends explicit commands to that account. Never put credentials in command arguments or job files. Output filtering cannot reliably identify arbitrary secrets in user-generated logs.

KitaBridge does not provision, stop or release instances. Disconnecting the client does not stop a detached job. Inspect job status and the platform independently.

Kaggle submissions use the official SDK. Review the complete source file and metadata, including notebook outputs and data references, before submitting. Keep SDK credentials and local receipts outside version control. Local receipt IDs apply to one client profile. Verify the account and version before downloading outputs or retrying an uncertain submission.
