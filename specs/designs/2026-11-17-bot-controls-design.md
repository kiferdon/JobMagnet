# Bot command discovery, status, and lifecycle messages

Scope confirmed by the owner on 2026-11-17: command menu, improved `/status`,
startup and graceful shutdown messages, and slash-command suggestions.

Use one command catalog for `/menu`, `/help`, and Telegram `setMyCommands`.
Register the catalog for the configured owner's private chat with an empty
language code (all client languages); explicitly select the commands Menu
button. Retry registration without preventing command polling. All existing
authorization and private binding checks remain in place.

Expand `/status` using the bot's own schema and runtime evidence: connection,
last successful polling/delivery, retry and blocked state, outbound and job
counts, quiet hours, notification settings, digest schedule, and live overview.
Do not infer that other services or sources are healthy from bot health.

Queue an online message after successful polling and owner binding. Queue a
stopping message when the sender observes the shared graceful stop event; try
to deliver it within the existing supervisor grace period. Use durable outbound
parts and existing sender fencing, identity verification, retry/cooldown, and
uncertain-delivery handling. Supersede stale unsent lifecycle messages on the
next run. Availability messages bypass vacancy pause/quiet-hour settings.

Approaches: process lifecycle hooks are sufficient for the selected scope. A
local watchdog would detect additional crashes, while an external host could
detect PC outages; both are outside this owner's selected scope. No new paid
service, API provider, or hosting. Unexpected power/network loss cannot send a
shutdown message. Do not deploy, commit, or push as part of implementation.
