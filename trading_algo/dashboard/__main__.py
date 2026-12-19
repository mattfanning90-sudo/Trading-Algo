"""CLI entry: python -m trading_algo.dashboard --account full --synthetic"""
from __future__ import annotations

import argparse

from . import server


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Live trading dashboard")
    ap.add_argument("--account", default="main")
    ap.add_argument("--synthetic", action="store_true",
                    help="mark positions against synthetic prices (offline)")
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address (default 127.0.0.1, localhost-only). Any "
                         "other host is REFUSED unless you also pass --public.")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--public", action="store_true",
                    help="serve this read-only site to the internet on purpose "
                         "(required for any non-loopback --host)")
    ap.add_argument("--site", action="store_true",
                    help="the website: the home screen at /, the book screens, "
                         "the terminal at /classic")
    args = ap.parse_args(argv)
    options: dict = {}
    if args.site:
        from . import website
        options = website.server_options()
    server.serve(args.account, args.synthetic, args.host, args.port,
                 public=args.public, **options)


if __name__ == "__main__":
    main()
