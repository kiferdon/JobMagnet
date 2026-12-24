import sys
from job_watcher.cli import main

if __name__ == "__main__":
    raise SystemExit(main(["matcher", *sys.argv[1:]]))
