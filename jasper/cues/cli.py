# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""`jasper-cues` — operator CLI for the audio-cue subsystem.

Subcommands:
  list                       — show every registered cue, its rendered
                                text, expected filename, whether the
                                cached file exists.
  regenerate [--cue X]
             [--force]       — synthesise missing (or all, with
                                --force) cues. Uses the same shared
                                factory the daemon uses to pick a
                                TTS backend matching the active
                                JASPER_VOICE_PROVIDER, so install-
                                time regen and runtime synthesis
                                agree on which file is canonical.
  play <slug>                — play a cached cue for testing by routing
                                through the running jasper-voice daemon's
                                control socket (jasper-control's
                                /cue/play HTTP endpoint), so it plays
                                through the same audio chain and ducking
                                as a real failure-triggered cue. Useful
                                when you change a template and want to
                                hear the new phrasing before deploying.
  park <slug>                — play a cached cue straight into fan-in's TTS
                                socket, for a park while jasper-voice is
                                down (deploy/bin/jasper-recover). Exits 0
                                only when the cue played.

Designed to be run interactively or from `install.sh` post-install.
"""
from __future__ import annotations

import argparse
import logging
import sys

from .factory import build_env_cue_manager
from .park import play_park_cue
from .registry import find as find_cue
from jasper.platform.logging_setup import configure_logging


def _warn(message: str, *, err: str = "") -> None:
    """The CLI's own `warn` sink for the cue factory: operator prose on
    stderr, where `jasper-cues` output has always gone. The factory's default
    emits a structured event instead, for the daemon that has no console.
    `err` (the caught exception's type name) is accepted for interface
    parity with that structured sink but not printed — prose here already
    reads naturally without it."""
    del err
    print(f"warning: {message}", file=sys.stderr)


# --- subcommands ---


def _cmd_list(_args) -> int:
    mgr = build_env_cue_manager(tts_playout=None, warn=_warn)
    rows = mgr.status()
    if not rows:
        print("no cues registered")
        return 0
    width_slug = max(len(r["slug"]) for r in rows)
    for r in rows:
        flag = "✓ cached" if r["cached"] else "✗ MISSING"
        print(f"{r['slug']:<{width_slug}}  {flag}")
        print(f"  text:     {r['rendered_text']}")
        print(f"  file:     {r['expected_filename']}")
        print(f"  desc:     {r['description']}")
        print()
    missing = [r["slug"] for r in rows if not r["cached"]]
    if missing:
        print(
            f"{len(missing)} cue(s) missing — run "
            "`jasper-cues regenerate` to bake them.",
            file=sys.stderr,
        )
        return 1
    return 0


def _cmd_regenerate(args) -> int:
    mgr = build_env_cue_manager(tts_playout=None, warn=_warn)
    try:
        written = mgr.regenerate(slug=args.cue, force=args.force)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except RuntimeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 3
    except Exception as e:  # noqa: BLE001
        print(f"regen failed: {e}", file=sys.stderr)
        return 4
    if not written:
        print("all cues already cached, nothing to do")
    else:
        for slug in written:
            print(f"wrote {slug}")
    return 0


def _cmd_play(args) -> int:
    """Play a cached cue by routing the request through the running
    jasper-voice daemon's control socket (via jasper-control's
    /cue/play HTTP endpoint).

    Why we don't play locally: the daemon owns the live TTS/outputd
    routing and marks cues separately from assistant speech. A
    standalone CLI process can't replicate that chain safely and would
    either play at the wrong level or fight the daemon's dmix path.
    Routing through the daemon means the cue plays through the same
    audio chain and ducking that real failure-triggered cues use."""
    cue = find_cue(args.slug)
    if cue is None:
        print(f"error: unknown cue slug: {args.slug!r}", file=sys.stderr)
        return 2

    from ..platform import control_client as control

    url = f"{control.DEFAULT_BASE_URL}/cue/play"
    try:
        resp = control.post("/cue/play", {"slug": args.slug}, timeout=35)
    except control.ControlError as e:
        print(
            f"could not reach jasper-control at {url}: {e}\n"
            f"is jasper-control running? "
            f"(`sudo systemctl status jasper-control`)",
            file=sys.stderr,
        )
        return 1
    if not resp.ok:
        try:
            data = resp.json()
        except ValueError:
            data = {"error": f"HTTP {resp.status}"}
        print(
            f"play request returned HTTP {resp.status}: {data}",
            file=sys.stderr,
        )
        return 1
    data = resp.json()
    if not isinstance(data, dict) or data.get("result") != "ok":
        print(f"play failed: {data}", file=sys.stderr)
        return 1
    print(f"played {args.slug}")
    return 0


def _cmd_park(args) -> int:
    result = play_park_cue(args.slug, logger=logging.getLogger(__name__))
    print(f"park cue {args.slug}: {result}", file=sys.stderr)
    return 0 if result == "ok" else 1


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    parser = argparse.ArgumentParser(
        prog="jasper-cues",
        description="Manage the speaker's pre-rendered audio cues.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="show all registered cues + cache status")

    p_regen = sub.add_parser(
        "regenerate",
        help="synthesise missing cue files (or --force to re-render all)",
    )
    p_regen.add_argument(
        "--cue", default=None,
        help="regenerate only this cue (default: all)",
    )
    p_regen.add_argument(
        "--force", action="store_true",
        help="re-render even if the cached file already exists",
    )

    p_play = sub.add_parser(
        "play",
        help=(
            "play a cached cue through the running daemon's audio "
            "chain (so gain matches normal Jarvis voice level)"
        ),
    )
    p_play.add_argument("slug", help="cue slug (see `jasper-cues list`)")

    p_park = sub.add_parser(
        "park", help="play a cached cue while jasper-voice is down",
    )
    p_park.add_argument("slug", help="cue slug (see `jasper-cues list`)")

    args = parser.parse_args(argv)

    if args.cmd == "list":
        return _cmd_list(args)
    if args.cmd == "regenerate":
        return _cmd_regenerate(args)
    if args.cmd == "play":
        return _cmd_play(args)
    if args.cmd == "park":
        return _cmd_park(args)
    parser.error(f"unknown subcommand: {args.cmd}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
