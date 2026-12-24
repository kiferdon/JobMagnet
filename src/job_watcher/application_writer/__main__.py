import sys

from job_watcher.cli import main

raise SystemExit(main(["application-writer", *sys.argv[1:]]))
