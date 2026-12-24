import argparse
import os
from pathlib import Path
from urllib.parse import urlsplit

from .store import migrate


def main():
    parser = argparse.ArgumentParser(prog="news_hub")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("migrate").add_argument("path", type=Path)
    actions.add_parser("serve")
    worker = actions.add_parser("worker")
    worker.add_argument("--once", action="store_true")
    worker.add_argument("--interval", type=int, default=21600)
    args = parser.parse_args()
    if args.action == "migrate":
        migrate(args.path)
    elif args.action == "serve":
        import uvicorn

        from .api import create_app

        port = urlsplit(os.environ.get("PULL_CD_HEALTH_URL", "http://127.0.0.1:18879/healthz")).port
        path = Path(os.environ["PULL_CD_DATA"]) / "news.sqlite3"
        app = create_app(path, os.getenv("PULL_CD_REVISION", "local"))
        uvicorn.run(app, host="127.0.0.1", port=port, access_log=False, proxy_headers=False)
    else:
        from .worker import run

        run(args.interval, args.once)


if __name__ == "__main__":
    main()
