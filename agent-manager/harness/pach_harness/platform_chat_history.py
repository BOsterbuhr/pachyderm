"""Private checkpoints, bounded conversation context and public turn metrics."""
from copy import deepcopy

from . import platform_model as model


def checkpoint(chat):
    return deepcopy({"memory": chat.get("memory", {}), "_workspaces": chat.get("_workspaces", {})})


def upgrade(chat):
    # M09 only saved the last successful workspace. Do not project it backwards.
    for turn in reversed(chat["turns"]):
        if turn["status"] == "completed":
            if "_checkpoint" not in turn:
                turn["_checkpoint"] = checkpoint(chat)
            break


def history(chat, turns):
    messages = chat.get("_context", []).copy()
    completed = [t for t in turns if t["status"] == "completed"]
    for old in completed[-12:]:
        messages.extend([dict(role="user", content=old["message"]),
                         dict(role="assistant", content=old["answer"])])
    return messages[-24:]


def available(chat):
    """Return capabilities for each turn without materializing any workspaces."""
    known = True  # Initial state is either empty or the immutable branch seed.
    result = {}
    for turn in chat["turns"]:
        done = turn["status"] == "completed"
        result[turn["id"]] = dict(can_branch=done and "_checkpoint" in turn,
                                  can_replay=done and known)
        if done:
            known = "_checkpoint" in turn
    return result


def fork(chat, source):
    index = next((i for i, t in enumerate(chat["turns"]) if t["id"] == source["id"]), None)
    model._check(index is not None, "Unknown source turn.")
    capabilities = available(chat)[source["id"]]
    model._check(capabilities["can_" + source["mode"]],
                 "No saved checkpoint for this turn. Choose a newer completed turn.")
    end = index + int(source["mode"] == "branch")
    turns = chat["turns"][:end]
    seed = next((t["_checkpoint"] for t in reversed(turns) if t["status"] == "completed"),
                chat.get("_seed", {}))
    return dict(deepcopy(seed), _seed=deepcopy(seed), _context=history(chat, turns), source=source)


def usage():
    return dict(calls=0, reported=0, input_tokens=0, output_tokens=0, cost_usd=None)


def account(total, config, counts=None):
    """Only compute cost if the provider reported every charged request."""
    if counts is None:
        total["calls"] += 1
        total["cost_usd"] = None
        return
    incoming, outgoing = counts
    total["reported"] += 1
    total["input_tokens"] += incoming
    total["output_tokens"] += outgoing
    if (total["reported"] == total["calls"] and config.get("input_price") is not None
            and config.get("output_price") is not None):
        total["cost_usd"] = ((total["input_tokens"] * config["input_price"] +
                             total["output_tokens"] * config["output_price"]) / 1_000_000)
