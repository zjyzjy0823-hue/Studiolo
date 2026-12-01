"""Upload historical completed turns to Core with a resumable batch limit."""

import argparse
import asyncio
from dataclasses import dataclass
import sqlite3
import sys

import httpx

from .config import load_node_config
from .core_ingest import CoreIngestUploader, _build_batches
from .session_events import EventStore


@dataclass
class _EpochTotals:
    uploaded: int = 0
    skipped: int = 0
    remaining: int = 0


class _BatchLimitReached(Exception):
    pass


def _print_summary(totals: dict[str, _EpochTotals], batches: int, failed: list[tuple[str, str]]) -> None:
    for epoch, counts in totals.items():
        print(f"Epoch {epoch!r}: uploaded={counts.uploaded} skipped={counts.skipped} remaining={counts.remaining}")
    print(f"Batches: {batches}  Failed groups: {len(failed)}")
    for session_id, epoch in failed:
        print(f"Failed: epoch={epoch!r} session={session_id[:8]!r}")


def _print_status(store: EventStore, pairs: list[tuple[str, str]]) -> None:
    for session_id, epoch in sorted(pairs, key=lambda pair: pair[1]):
        finished_seq, partial_rows, acked_seq = store.core_upload_position(session_id, epoch)
        finished, remaining = store.core_upload_turn_counts(session_id, epoch, finished_seq)
        ack = "-" if acked_seq is None else acked_seq
        print(
            f"Epoch {epoch!r} session={session_id[:8]!r}: finished_seq={finished_seq} "
            f"partial_rows={partial_rows} acked_seq={ack} finished={finished} remaining={remaining}"
        )


async def _upload(
    store: EventStore, args: argparse.Namespace, pairs: list[tuple[str, str]],
    totals: dict[str, _EpochTotals], transport: httpx.AsyncBaseTransport | None,
) -> int:
    try:
        config = load_node_config(args.config)
    except (OSError, ValueError, TypeError, AttributeError):
        print("Invalid node configuration", file=sys.stderr)
        return 2

    attempted = 0
    uploaded_batches = 0
    failed = []

    async def before_batch() -> None:
        nonlocal attempted
        if attempted == args.max_batches:
            raise _BatchLimitReached
        if attempted and args.pause_ms:
            await asyncio.sleep(args.pause_ms / 1000)
        attempted += 1

    def on_batch_uploaded(epoch: str, turns: int) -> None:
        nonlocal uploaded_batches
        uploaded_batches += 1
        totals[epoch].uploaded += turns
        totals[epoch].remaining -= turns

    uploader = CoreIngestUploader(
        store, config.core_url, config.node_token, transport=transport,
        before_batch=before_batch, on_batch_uploaded=on_batch_uploaded,
    )
    for session_id, epoch in pairs:
        try:
            await uploader.upload_session(session_id, epoch)
        except _BatchLimitReached:
            break
        except Exception:
            failed.append((session_id, epoch))
        if attempted == args.max_batches:
            break
    _print_summary(totals, uploaded_batches, failed)
    return int(bool(failed))


def _run(args: argparse.Namespace, transport: httpx.AsyncBaseTransport | None) -> int:
    totals: dict[str, _EpochTotals] = {}
    pending = []
    estimated_batches = 0
    with EventStore(read_only=args.dry_run or args.status) as store:
        if not store.path.exists():
            print("No session events database")
            return 0
        only_sessions = set(args.only_session)
        pairs = [
            (session_id, epoch) for session_id, epoch, _ in store.core_upload_pairs()
            if not only_sessions or session_id in only_sessions
        ]
        if args.status:
            _print_status(store, pairs)
            return 0

        current = store.current_epoch()
        for session_id, epoch in pairs:
            finished_seq, partial_rows, _ = store.core_upload_position(session_id, epoch)
            finished, remaining = store.core_upload_turn_counts(session_id, epoch, finished_seq)
            counts = totals.setdefault(epoch, _EpochTotals())
            excluded = (
                (epoch == current and not args.include_current)
                or store.core_upload_deletion(session_id) is not None
            )
            skipped = finished + (remaining if excluded else 0)
            counts.skipped += skipped
            if not excluded and remaining:
                counts.remaining += remaining
                pending.append((session_id, epoch))
            if args.dry_run:
                batches = 0
                if not excluded and remaining:
                    batches = len(_build_batches(store, session_id, epoch, cursor=(finished_seq, partial_rows)))
                estimated_batches += batches
                print(
                    f"Epoch {epoch!r} session={session_id[:8]!r}: completed={finished + remaining} "
                    f"skipped={skipped} batches={batches}"
                )

        if args.dry_run or not pending:
            _print_summary(totals, estimated_batches, [])
            return 0
        return asyncio.run(_upload(store, args, pending, totals, transport))


def main(argv: list[str] | None = None, *, transport: httpx.AsyncBaseTransport | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Estimate batches without sending requests")
    mode.add_argument("--status", action="store_true", help="Show saved positions for all epochs")
    parser.add_argument("--max-batches", type=int, help="Stop after this many batch attempts")
    parser.add_argument("--pause-ms", type=int, default=200, help="Pause between batches (default: 200)")
    parser.add_argument("--only-session", action="append", default=[], help="Limit to this session (repeatable)")
    parser.add_argument("--include-current", action="store_true", help="Include the current epoch with the daemon stopped")
    parser.add_argument("--config", help="Node config file, using the same settings as the daemon")
    args = parser.parse_args(argv)
    if args.max_batches is not None and args.max_batches <= 0:
        parser.error("--max-batches must be positive")
    if args.pause_ms < 0:
        parser.error("--pause-ms must be nonnegative")
    try:
        return _run(args, transport)
    except KeyboardInterrupt:
        print("Backfill interrupted", file=sys.stderr)
        return 130
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        print("Could not read or process session events", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
