"""Packaged OpenShell guest. One broker-routed MCP call per fresh process."""
from collections import Counter
import json
import math
import re
import statistics
import sys


def _kind(value):
    return {str: "string", int: "number", float: "number", bool: "boolean",
            list: "array", dict: "object", type(None): "null"}[type(value)]


def _encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _distinct(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _parse(text):
    try:
        obj = json.loads(text, object_pairs_hook=_distinct)
        _encode(obj).encode()  # Reject non-finite values and lone surrogates.
    except (ValueError, RecursionError):
        return "invalid_json" if text.lstrip().startswith(("[", "{")) else "text", text.splitlines()
    return "json", obj if type(obj) is list else [obj]


def _missing(value):
    return value is None or type(value) is str and not value.strip()


def _numeric(values):
    numbers = [n for n in values if type(n) in (int, float)]
    result = dict(count=len(numbers))
    if numbers:
        result.update(min=min(numbers), max=max(numbers),
                      mean=statistics.mean(numbers), median=statistics.median(numbers))
    return result


def _analyze(agent, text):
    kind, rows = _parse(text)
    fields = sorted({key for row in rows if type(row) is dict for key in row})
    result = dict(format=kind, rows=len(rows))
    if agent == "profile":
        result.update(types=dict(Counter(map(_kind, rows))), columns=len(fields), fields=fields[:16])
        if kind == "text":
            result.update(words=len(text.split()), characters=len(text))
    elif agent == "quality":
        missing = sum(_missing(row) for row in rows)
        missing_fields = sum(_missing(row.get(key)) for row in rows if type(row) is dict for key in fields)
        mixed = sum(type(row) is not dict and not _missing(row) for row in rows) if fields else 0
        result.update(missing=missing, missing_fields=missing_fields, non_record_rows=mixed,
                      duplicates=len(rows) - len({_encode(row) for row in rows}), invalid_json=kind == "invalid_json")
    elif kind == "invalid_json":
        raise ValueError
    elif fields:
        values = {}
        for key in fields:
            summary = _numeric(row[key] for row in rows if type(row) is dict and key in row)
            if summary["count"]:
                values[key] = summary
        result["numeric_fields"] = values
    else:
        if kind == "text":
            tokens = re.findall(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?", text)
            rows = [float(n) for n in tokens]
            if not all(map(math.isfinite, rows)):
                raise ValueError
        result.update(_numeric(rows))
    return result


def _report(sources):
    # Bound each section separately. Never let a long finding hide an entire sibling.
    parts = ["# Findings"]
    for name, text in sources.items():
        raw = text.encode()
        limit = 2700 // len(sources)
        excerpt = raw[:limit].decode(errors="ignore") + ("…" if len(raw) > limit else "")
        parts.append("## " + name + "\n\n    " + " ".join(excerpt.splitlines()))
    return "\n\n".join(parts)


def handle(request):
    key = request["id"]
    try:
        params = request["params"]
        agent, args = params["name"], params["arguments"]
        if (request["jsonrpc"] != "2.0" or request["method"] != "tools/call"
                or agent not in ("profile", "statistics", "quality", "report", "record")
                or args.keys() != {"message", "inputs"}):
            raise ValueError
        sources = args["inputs"]
        if agent == "record":
            text = args["message"]
            if type(text) is not str or not text.strip() or len(text) > 4000:
                raise ValueError
        elif agent == "report":
            text = _report(sources or {"input": args["message"]})
        elif sources:
            text = _encode({name: _analyze(agent, data) for name, data in sources.items()})
        else:
            text = _encode(_analyze(agent, args["message"]))
        if agent != "record" and len(text.encode()) > 3072:
            raise ValueError
        result = dict(isError=False, content=[dict(type="text", text=text)])
    except (KeyError, TypeError, ValueError, ArithmeticError, RecursionError):
        result = dict(isError=True, content=[dict(type="text", text="Invalid or oversized data.")])
    return dict(jsonrpc="2.0", id=key, result=result)


if __name__ == "__main__":
    print(json.dumps(handle(json.load(sys.stdin)), allow_nan=False))
