"""Bot reader credential never mounts writer files or accesses its database."""

import json
from job_watcher.application_writer.artifact_client import ArtifactClient, ArtifactError


def create_artifact_client(config):
    path = config.writer_artifact_credentials_file
    try:
        if (
            path is None
            or path.is_symlink()
            or path.stat().st_mode & 0o077
            or path.stat().st_size > 4096
        ):
            raise ValueError("private credential required")
        value = json.loads(path.read_bytes())
        return ArtifactClient(
            value["base_url"],
            value["token"],
            timeout=config.delivery_limits.request_timeout_seconds,
        )
    except (OSError, ValueError, KeyError, TypeError):
        raise ArtifactError("artifact_credentials_unavailable") from None
