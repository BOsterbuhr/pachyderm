"""Attach per-agent outputs to a verified historical chat turn on the same pilot."""
from argparse import ArgumentParser
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "harness"))
from pach_harness.chat import _connect
from pach_harness.chat_graph import agent_names
from pach_harness.chat_pps import PipelineError
from pach_harness.models import parse_json


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--conversation", required=True)
    parser.add_argument("--turn", required=True)
    parser.add_argument("--commit", required=True, help="Original run- pipeline output commit")
    parser.add_argument("--apply", action="store_true", help="Create agent pipelines and attach verified links")
    args = parser.parse_args()
    with ExitStack() as stack:
        driver, sender, _, _ = _connect(args.runtime.resolve(strict=True), stack)
        cid, tid = args.conversation, args.turn
        payload = driver.legacy_turn(cid, tid, args.commit)
        packet = parse_json(payload.decode())
        if packet["turn_id"] != tid or packet["conversation_id"] != cid:
            raise PipelineError("The original artifact did not match this conversation and turn.")
        names = agent_names(cid, packet["nodes"])
        print("Pipelines", *names.values())
        if not args.apply:
            print("Verified the original receipt. Use --apply to publish agent outputs.")
            return
        result = driver.publish(cid, tid, payload, lambda message, _: print(message, flush=True))
        sender.backfill(dict(id=cid, turn_id=tid, legacy=args.commit,
                             digest=sha256(payload).hexdigest(), agents=result["agents"]))
        print("Linked verified agent output commits to the original turn.")


if __name__ == "__main__":
    try:
        main()
    except PipelineError as exc:
        sys.exit(str(exc))
    except (OSError, ValueError, KeyError, TypeError):
        sys.exit("Check the conversation, original native receipt, operator profile and Console connection.")
