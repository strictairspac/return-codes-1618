import argparse
import os

from app.domain.contracts import PROFILE


def parser():
    root = argparse.ArgumentParser(prog="python3 -m app", description=PROFILE["summary"])
    root.add_argument("--db", default=os.environ.get("CATALOG_DB", "data/catalog.sqlite3"),
                      help="SQLite state file")
    root.add_argument("--actor", default="local-operator")
    root.add_argument("--role", choices=("editor", "publisher", "viewer"), default="publisher")
    commands = root.add_subparsers(dest="command", required=True)
    for name, help_text in {
        "seed": "Load the local sample data", "profile": "Print fields and operation names",
        "demo": "Run the sample catalog and query cases", "status": "Check database and active generation",
        "releases": "Inspect release and policy history",
    }.items():
        commands.add_parser(name, help=help_text)
    search = commands.add_parser("search", help="Run a query from JSON")
    search.add_argument("input")
    search.add_argument("--observe", action="store_true")
    preview = commands.add_parser("preview", help="Preview a staged policy on a draft snapshot")
    preview.add_argument("input")
    for name in ("ingest", "stage", "publish", "rollback", "operate"):
        edit = commands.add_parser(name, help="Apply a versioned JSON change")
        edit.add_argument("input")
        edit.add_argument("--key", required=True, help="Retry key, unique per actor")
    responses = commands.add_parser("feedback", help="Record feedback on a visible result")
    responses.add_argument("input")
    metrics = commands.add_parser("measurements", help="Read indicators for a released version")
    metrics.add_argument("generation", type=int)
    changes = commands.add_parser("deltas", help="Page through staged change metadata")
    changes.add_argument("--after", type=int, default=0)
    changes.add_argument("--ceiling", type=int)
    changes.add_argument("--limit", type=int, default=25)
    events = commands.add_parser("audit", help="Read the mutation trail")
    events.add_argument("--after", type=int, default=0)
    replay = commands.add_parser("replay", aliases=("replay-batch", "batch-replay"),
                                  help="Replay all pending returns against baseline vs candidate dictionary")
    replay.add_argument("request", nargs="?", help="JSON request file; '-' reads stdin; flags can replace it")
    replay.add_argument("--key", help="Idempotency key, unique per actor and batch content")
    replay.add_argument("--out", help="Write the full summary JSON to this file as well as stdout")
    replay.add_argument("--orders", help="Path to the day's pending returns (JSON/JSONL)")
    replay.add_argument("--terms", help="Path to the 20k reason entries used by both worlds")
    replay.add_argument("--baseline-terms", help="Path to baseline catalog records")
    replay.add_argument("--candidate-terms", help="Path to candidate catalog records")
    replay.add_argument("--baseline-policy", help="Baseline policy JSON path or revision:n")
    replay.add_argument("--candidate-policy", help="Candidate policy JSON path or revision:n")
    replay.add_argument("--baseline-revision", type=int, help="Baseline staged/published policy revision")
    replay.add_argument("--candidate-revision", type=int, help="Candidate staged policy revision")
    replay.add_argument("--merge", help="Merge spec 'from:to[:channel]', e.g. 裂角:破裂:web")
    replay.add_argument("--batch-id", help="Stable batch identity; defaults to content fingerprint")
    replay.add_argument("--mode", choices=("full", "estimate"), default=None,
                         help="full 全量精确回放（默认）；estimate 分层抽样估计")
    replay.add_argument("--sample-size", type=int, help="Fixed stratified sample size (estimate mode)")
    replay.add_argument("--seed", default=None, help="Deterministic sampling seed")
    replay.add_argument("--lanes", type=int, default=None, help="Concurrent replay lanes (1–64, default 24)")
    replay.add_argument("--no-persist", action="store_true", help="Compute only, do not store summary")
    replay_list = commands.add_parser("replay-summaries", help="List stored replay summaries")
    replay_list.add_argument("--batch-id")
    replay_list.add_argument("--limit", type=int, default=100)
    replay_get = commands.add_parser("replay-summary", help="Show the active/latest summary of a batch")
    replay_get.add_argument("batch_id")
    replay_get.add_argument("--latest", action="store_true", help="Show newest draft instead of signed pointer")
    replay_sign = commands.add_parser("replay-sign", help="Sign (activate) a replay summary version")
    replay_sign.add_argument("request", help="JSON file with batch_id and optional summary_id/expected_generation")
    replay_sign.add_argument("--key", help="Idempotency key")
    replay_restore = commands.add_parser("replay-restore", help="Restore a previous summary version")
    replay_restore.add_argument("request", help="JSON file with batch_id and summary_id")
    serve = commands.add_parser("serve", help="Start the standard-library HTTP service")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", default=8000, type=int)
    serve.add_argument("--seed", action="store_true")
    return root
