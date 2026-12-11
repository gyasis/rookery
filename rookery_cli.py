#!/usr/bin/env python3
"""Rookery CLI — unified entrypoint for the Rookery agent-mesh sidecar.

rookery_cli.py serve   [--host] [--port] [--public-url] [--card-key] [--token]
                         [--allow-public] [--allow-no-auth]
rookery_cli.py join    [url]    [--node-id] [--insecure-tls]
rookery_cli.py approve [--url]  [--token]

Optional plugins (see plugins.py) may add further subcommands; each attaches
only when its backing tool is installed, so `--help` shows whatever is
available on this machine.
"""

import argparse
import os
import sys

import plugins
from cli_approve import cmd_approve
from cli_known_hosts import cmd_known_hosts_forget, cmd_known_hosts_list
from cli_serve import cmd_serve
from cli_join import cmd_up
import cli_rookery_session
import cli_hook
import cli_init
import cli_workspace
import cli_screen
import postmaster
import rookery_remote
import rookery_wake

# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def build_parser():
    ap = argparse.ArgumentParser(
        prog="rookery_cli",
        description="Rookery agent-mesh CLI.",
    )
    sub = ap.add_subparsers(dest="command", metavar="<command>")
    sub.required = True

    # --- serve ---
    p_serve = sub.add_parser("serve", help="Run the mailroom HTTP sidecar.")
    p_serve.add_argument(
        "--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)"
    )
    p_serve.add_argument(
        "--port", type=int, default=8765, help="Bind port (default 8765)"
    )
    p_serve.add_argument(
        "--public-url",
        default=None,
        help="How peers reach this sidecar (used in the A2A Agent Card)",
    )
    p_serve.add_argument(
        "--card-key",
        default=None,
        help="Ed25519 private-key PEM — signs the agent card",
    )
    p_serve.add_argument(
        "--token",
        default=os.environ.get("ROOKERY_TOKEN"),
        help="Bearer token for non-public endpoints (default $ROOKERY_TOKEN)",
    )
    p_serve.add_argument(
        "--allow-public",
        action="store_true",
        help="allow a --host other than 127.0.0.1, ::1 or localhost",
    )
    p_serve.add_argument(
        "--allow-no-auth",
        action="store_true",
        help="no effect: a local mailroom needs no token, and any other host needs one",
    )
    p_serve.set_defaults(func=cmd_serve)

    # --- join ---
    p_join = sub.add_parser("join", help="Bring a peer node online via a remote mailroom.")
    p_join.add_argument(
        "url",
        nargs="?",
        default=None,
        help="Mailroom URL (e.g. http://host:8765); defaults to $ROOKERY_URL",
    )
    p_join.add_argument("--node-id", default=None, help="Node identifier to register")
    p_join.add_argument(
        "--insecure-tls",
        action="store_true",
        help="Skip TLS certificate verification (trusted LAN only)",
    )
    p_join.set_defaults(func=cmd_up)

    # --- approve ---
    p_approve = sub.add_parser("approve", help="Approve a pending credential request.")
    p_approve.add_argument(
        "--url",
        default="http://localhost:8765",
        help="Mailroom URL (default http://localhost:8765)",
    )
    p_approve.add_argument(
        "--token",
        default=os.environ.get("ROOKERY_TOKEN"),
        help="Bearer token (default $ROOKERY_TOKEN)",
    )
    p_approve.set_defaults(func=cmd_approve)

    # --- session / identity ---
    cli_rookery_session.add_parser(sub)

    # --- hooks ---
    cli_hook.add_parser(sub)

    # --- init ---
    cli_init.add_parser(sub)

    # --- up ---
    cli_workspace.add_parser(sub)

    # --- screen ---
    cli_screen.add_parser(sub)
    cli_screen.add_thread_parser(sub)

    # --- wake ---
    rookery_wake.add_parser(sub)
    import address_book
    address_book.add_parser(sub)
    import node_watch
    node_watch.add_parser(sub)
    postmaster.add_sweep_parser(sub)
    rookery_remote.add_parser(sub)

    # --- known-hosts ---
    p_kh = sub.add_parser(
        "known-hosts", help="Manage trusted peers (~/.rookery/known_hosts)."
    )
    kh_sub = p_kh.add_subparsers(dest="kh_command", metavar="<kh_command>")
    kh_sub.required = True

    p_kh_list = kh_sub.add_parser("list", help="List known hosts.")
    p_kh_list.set_defaults(func=cmd_known_hosts_list)

    p_kh_forget = kh_sub.add_parser("forget", help="Remove a known host.")
    p_kh_forget.add_argument("host", help="Host (URL or hostname) to remove.")
    p_kh_forget.add_argument(
        "--yes", "-y", action="store_true", help="Skip the confirmation prompt."
    )
    p_kh_forget.set_defaults(func=cmd_known_hosts_forget)

    # Optional integrations contribute their own subcommands here; core does
    # not know their names. Nothing attached -> nothing added.
    plugins.add_commands(sub)

    return ap


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def main():
    ap = build_parser()
    if sys.argv[1:2] == ["hook"]:           # hooks never exit non-zero or print usage
        ap.error = cli_hook._raise_arg_error
        try:
            args = ap.parse_args()
        except cli_hook.HookArgError:
            return
    else:
        args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
