# JobMagnet name and repository layout

- Use the JobMagnet name in public documentation, the launcher and the dashboard.
  Keep the existing Compose project, image and dashboard identity strings for
  installation compatibility.
- Move Docker build files and overlays into `docker/` and dependency manifests
  into `requirements/`. Keep the base Compose file discoverable from the root
  and retain the approved project specification.
- Verify editable install, container builds, launcher help and unit discovery
  including the existing matching and retrieval evals. Run the isolated Compose
  integration harness against synthetic inputs.
- Repository model targets are GPT-6.1 Sol high for planning and GPT-6.1 Sol
  medium for implementation and validation. The active session performs the
  work directly without a model switch.
