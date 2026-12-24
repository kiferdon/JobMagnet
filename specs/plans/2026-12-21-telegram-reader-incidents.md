# Telegram reader cooldown and incident reporting

The model routing for scheduling, durable delivery, and migration review is
`gpt-6.1-sol` with high effort. Implementation and focused integration checks use
`gpt-6.1-sol` with medium effort per the repository routing policy.

- Persist Telegram's wait duration and deadline for both flood wait variants.
  Keep the live connection during an RPC cooldown, and give the next due source
  the first scan opportunity when the cooldown expires. Preserve source cursors.
- Check completed scan freshness once daily, independently of the Telegram
  connection. Open one incident per episode and silently close it when all
  sources are current. Deliver owner alerts through the versioned outbox and
  the bot's durable sender. The daily check also alerts on failed scheduled
  digests and failed weekly health reports. Healthy checks are silent.
- Verify the exact wait, the persisted deadline, fair scanning, incident
  transitions, duplicate suppression, and the digest failure path in isolated
  tests. Apply the reader and bot migrations and roll out the bot before the
  reader so the consumer binds the incident route before production starts.
