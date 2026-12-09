from pathlib import Path
import json
import logging
import signal
import sys

from app.access import cli_actor, from_environment
from app.cli_args import parser
from app.errors import BusinessError, PayloadTooLarge
from app.http_api import create_server
from app.jsoncodec import MAX_BODY, dump, load, object_value
from app.service import CatalogService


def input_file(path):
    if path == "-":
        raw = sys.stdin.buffer.read(MAX_BODY + 1)
    else:
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_BODY + 1)
    if len(raw) > MAX_BODY:
        raise PayloadTooLarge("JSON input exceeds 1 MiB")
    return object_value(load(raw))


def read_json_file(path):
    """读取可能很大的预演请求文件（不受通用 1 MiB 请求体限制）。"""
    if path == "-":
        raw = sys.stdin.buffer.read()
    else:
        with Path(path).open("rb") as handle:
            raw = handle.read()
    return object_value(load(raw))


def build_replay_payload(args):
    base_dir = None
    payload = {}
    if args.request:
        payload = read_json_file(args.request)
        if not isinstance(payload, dict):
            raise BusinessError("预演请求文件必须是 JSON 对象")
        if args.request != "-":
            base_dir = Path(args.request).resolve().parent
    flag_map = {
        "orders": "orders_file", "terms": "terms_file",
        "baseline_terms": "baseline_terms_file", "candidate_terms": "candidate_terms_file",
        "baseline_policy": "baseline_policy", "candidate_policy": "candidate_policy",
        "merge": "merge", "batch_id": "batch_id", "mode": "mode",
        "sample_size": "sample_size", "seed": "seed", "lanes": "lanes",
    }
    for attr, key in flag_map.items():
        value = getattr(args, attr, None)
        if value is not None:
            payload[key] = value
    if getattr(args, "baseline_revision", None) is not None:
        payload["baseline_policy"] = {"revision": args.baseline_revision}
    if getattr(args, "candidate_revision", None) is not None:
        payload["candidate_policy"] = {"revision": args.candidate_revision}
    if getattr(args, "no_persist", False):
        payload["persist"] = False
    return payload, base_dir


def stop_server(_signum, _frame):
    raise KeyboardInterrupt


def command_handler(args, service, actor):
    command = {"replay-batch": "replay", "batch-replay": "replay"}.get(args.command, args.command)
    if command == "serve":
        tokens = from_environment()
        if args.seed:
            service.seed()
        previous_handler = signal.signal(signal.SIGTERM, stop_server)
        with create_server((args.host, args.port), service, tokens) as server:
            print(dump({"status": "listening", "port": server.server_port}), flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                return None
            finally:
                signal.signal(signal.SIGTERM, previous_handler)
    if command in {"seed", "profile", "demo", "status"}:
        return getattr(service, command)()
    if command == "releases":
        return service.info(actor)
    if command == "deltas":
        return service.deltas(actor, args.after, args.ceiling, args.limit)
    if command == "audit":
        return {"events": service.events(actor, args.after)}
    if command == "measurements":
        return service.measurements(actor, args.generation)
    if command == "replay":
        payload, base_dir = build_replay_payload(args)
        result = service.replay_batch(actor, payload, key=args.key, base_dir=base_dir)
        if args.out:
            Path(args.out).write_text(
                json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                encoding="utf-8")
        return result
    if command == "replay-summaries":
        return service.replay_summaries(actor, args.batch_id, args.limit)
    if command == "replay-summary":
        return service.replay_summary(actor, args.batch_id, active=not args.latest)
    if command == "replay-sign":
        body = read_json_file(args.request)
        return service.sign_replay(actor, body)
    if command == "replay-restore":
        body = read_json_file(args.request)
        return service.restore_replay(actor, body)
    body = input_file(args.input)
    if command == "search":
        return service.search(actor, body, args.observe)
    if command == "preview":
        return service.preview(actor, body)
    if command == "feedback":
        return service.add_feedback(actor, body)
    return service.edit(actor, command, body, args.key)


def main(argv=None):
    args = parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    try:
        actor = cli_actor(args.actor, args.role)
        service = CatalogService(args.db)
        result = command_handler(args, service, actor)
        if result is not None:
            print(dump(result))
    except BusinessError as error:
        print(dump(error.body()), file=sys.stderr)
        return 2
    except (ValueError, OSError) as error:
        print(dump({"error": "configuration", "message": str(error)}), file=sys.stderr)
        return 2
    return 0
