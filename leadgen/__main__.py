"""Command line.

  python -m leadgen run                          pipeline + Telegram bot + CRM (the 24/7 service)
  python -m leadgen crm                          CRM only
  python -m leadgen campaign NAME INDUSTRY REGION COUNTRY [--count 20] [--brief ...]
  python -m leadgen chat "message"               talk to the orchestrator from the terminal
  python -m leadgen status                       pipeline counts
"""

from __future__ import annotations

import argparse
import logging
import sys

from .config import Settings
from .db import DB


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="leadgen")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("crm")
    sub.add_parser("status")
    c = sub.add_parser("campaign")
    for name in ("name", "industry", "region", "country"):
        c.add_argument(name)
    c.add_argument("--count", type=int, default=20)
    c.add_argument("--brief", default="")
    ch = sub.add_parser("chat")
    ch.add_argument("message")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = Settings()

    if args.cmd == "run":
        from .app import App
        App(settings).run()
    elif args.cmd == "crm":
        from .crm.server import make_server
        srv = make_server(DB(settings.db_path), settings)
        print(f"CRM on http://{settings.crm_host}:{settings.crm_port}")
        srv.serve_forever()
    elif args.cmd == "status":
        for k, v in sorted(DB(settings.db_path).pipeline_counts().items()):
            print(f"{k:22} {v}")
    elif args.cmd == "campaign":
        cid = DB(settings.db_path).create_campaign(args.name, args.industry, args.country, args.region,
                                                   args.count, args.brief)
        print(f"campaign #{cid} created")
    elif args.cmd == "chat":
        from .agents.orchestrator import Orchestrator
        from .llm import make_client
        db = DB(settings.db_path)
        print(Orchestrator(make_client(), db, settings, db.add_usage).chat(args.message))
    return 0


if __name__ == "__main__":
    sys.exit(main())
