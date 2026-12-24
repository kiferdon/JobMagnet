"""Host entry point for protected writer backup and isolated restore validation."""

from job_watcher.application_writer.backup import backup_writer, restore_writer, main

__all__ = ["backup_writer", "restore_writer", "main"]

if __name__ == "__main__":
    raise SystemExit(main())
