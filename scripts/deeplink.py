#!/usr/bin/env python3
"""Print the goose://extension deeplink for a deployment.

    scripts/deeplink.py http://grouse-tools:8770/mcp
    scripts/deeplink.py https://grouse.example.net/mcp --name grouse-tools
    scripts/deeplink.py --stdio /opt/grouse-tools-mcp/run_stdio.py
    scripts/deeplink.py --uvx                      # published on PyPI
    scripts/deeplink.py --uvx git+https://github.com/ccgauvin94/grouse-tools

Three install shapes:

  http    the Streamable-HTTP server (run_http.py). Works from any goose, any client, and is
          ONE process for every session — the shape to use on a server.
  stdio   a child process from a checkout (run_stdio.py). One child PER SESSION, so it is for
          a laptop or a single-user install.
  uvx     the same stdio server, installed from PyPI or a git URL. This is the one-block
          install: nothing has to exist on the machine beforehand, and Desktop accepts `uvx`
          (it refuses `python3`).
"""
import argparse
import sys
import urllib.parse


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("url", nargs="?", help="the /mcp endpoint, reachable from the goose server")
    ap.add_argument("--stdio", metavar="PATH", help="emit a stdio deeplink for run_stdio.py")
    ap.add_argument("--uvx", metavar="SPEC", nargs="?", const="grouse-tools",
                    help="emit a uvx deeplink; SPEC defaults to the PyPI name, and may be a "
                         "git URL or a local path")
    ap.add_argument("--cmd", default="python3",
                    help="stdio command (Desktop allows cu/docker/jbang/npx/uvx/goose only)")
    ap.add_argument("--name", default="grouse-tools")
    ap.add_argument("--description", default="Grouse: attachments, notify, threads and My Day")
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--env", action="append", default=[], metavar="KEY",
                    help="add an env key the installer will prompt for (repeatable)")
    args = ap.parse_args()

    common = {"name": args.name, "id": args.name, "description": args.description,
              "timeout": str(args.timeout)}
    envs = [("env", key) for key in args.env]

    if args.uvx:
        spec = args.uvx
        argv = ["grouse-tools"] if spec == "grouse-tools" else ["--from", spec, "grouse-tools"]
        query = [("cmd", "uvx")] + [("arg", a) for a in argv] + list(common.items()) + envs
    elif args.stdio:
        query = [("cmd", args.cmd), ("arg", args.stdio)] + list(common.items()) + envs
        if args.cmd == "python3":
            sys.stderr.write(
                "note: goose Desktop only accepts cu/docker/jbang/npx/uvx/goose for a stdio\n"
                "      deeplink, so this link is for a config.yaml edit or a CLI install.\n")
    elif args.url:
        query = [("url", args.url)] + list(common.items()) + envs
    else:
        ap.error("give a URL, or --stdio PATH, or --uvx [SPEC]")

    print("goose://extension?" + urllib.parse.urlencode(query))


if __name__ == "__main__":
    main()
