# Allowlisted team access with a shared fetch identity

The bot serves a small trusted team, so parsing access is governed by a separate allowlist (merging `.env` `ALLOWED_USER_IDS` with panel-managed `data/config/access.yaml` for instant updates without restart) that falls back to administrators only when no team list is declared and denies parsing when neither exists. The allowlist is checked on the Telegram update's `from_user.id`; updates with no user (channel posts, automatic forwards, anonymous group admins) are denied, and the same gate covers ordinary commands, personal-settings commands and callbacks, inline queries, chosen inline results and guest calls. Every inline answer is personal to its requester (`is_personal=True`). Administrative privilege covers bot commands, platform configuration, and allowlist management in `/admin` without granting parse access, while every allowed team member fetches with the same owner-managed credentials and proxy policy. Per-user credentials, quotas, and public multi-tenant roles are deliberately excluded.

## Considered Options

- **Per-user credentials and quotas**: rejected for this milestone because the team shares one owner-managed fetch identity and the operational model stays single-owner.
