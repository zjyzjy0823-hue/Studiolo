"""Project local GitHub Actions run snapshots onto one independently pinned PR head."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from pydantic import ValidationError

from app.dev_workspaces.github_checks import PullRequestBinding, WorkflowRunProjection


_MAX_INPUT = 4 * 1024 * 1024


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Input contains a duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError("Input contains an invalid JSON value")


def read_snapshots(path: Path) -> list:
    if not path.is_file():
        raise ValueError("Input must be a regular JSON file")
    with path.open("rb") as file:
        raw = file.read(_MAX_INPUT + 1)
    if len(raw) > _MAX_INPUT:
        raise ValueError("Input exceeds 4 MiB")
    document = json.loads(raw, object_pairs_hook=_unique_keys, parse_constant=_invalid_constant)
    if isinstance(document, dict):
        # GitHub's List Workflow Runs response, or one Get Workflow Run response.
        document = document["workflow_runs"] if "workflow_runs" in document else [document]
    if not isinstance(document, list) or len(document) > 5000 or not all(isinstance(row, dict) for row in document):
        raise ValueError("Expected up to 5000 workflow-run objects")
    return document


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository-id", type=int, required=True, help="GitHub.com base repository id")
    parser.add_argument("--pr", type=int, required=True, help="pull request number within that repository")
    parser.add_argument("--head", required=True, help="independently obtained full PR head SHA")
    parser.add_argument("snapshots", type=Path, help="local JSON file containing Actions REST snapshots")
    args = parser.parse_args()
    try:
        target = PullRequestBinding(repository_id=args.repository_id, pull_request=args.pr, head_sha=args.head)
        snapshots = read_snapshots(args.snapshots)
    except (OSError, ValidationError, ValueError, RecursionError):
        parser.error("Invalid PR binding or local snapshot file")

    projection = WorkflowRunProjection(target)
    results = [projection.observe(snapshot) for snapshot in snapshots]
    ambiguous = any(result in ("invalid", "conflict") for result in results)
    receipts = []
    for item in projection.receipts:
        data = asdict(item)
        del data["target"]
        data["updated_at"] = item.updated_at.isoformat()
        receipts.append(data)
    print(json.dumps({
        "review_only": True,
        "ambiguous": ambiguous,
        "binding": target.model_dump(),
        "dispositions": results,
        "receipts": receipts,
    }))
    return int(ambiguous)


if __name__ == "__main__":
    sys.exit(main())
