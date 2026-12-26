"""Generate the independent Manager v1 OpenAPI contract and Python bindings."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "harness"))
from pach_harness.catalog import catalog
from pach_harness.grants import Scale
from pach_harness.tree import MAX_AGENTS, MAX_DEPTH, MAX_TURNS
sys.path.pop(0)

VERSION = "pach_harness.manager.v1"
ERRORS = {400: "invalid_request", 403: "permission_denied", 409: "conflict",
          422: "tool_rejected", 503: "outcome_unknown"}


def ref(name):
    return {"$ref": "#/components/schemas/" + name}


def obj(**fields):
    return dict(type="object", additionalProperties=False, required=list(fields), properties=fields)


def fixed(value):
    return dict(type="integer" if type(value) is int else "string", const=value)


def text(size, pattern=r"^[\s\S]*\S[\s\S]*$"):
    return dict(type="string", minLength=1, maxLength=size, pattern=pattern)


def number(low, high):
    return dict(type="integer", minimum=low, maximum=high)


def array(name, count):
    return dict(type="array", items=ref(name), maxItems=count)


def schema():
    schemas, paths = {}, {}
    key = text(128, "^[A-Za-z0-9][A-Za-z0-9._-]*$")
    aid = text(3, "^a[1-9][0-9]*$")
    commit = text(16, "^c[1-9][0-9]*$")
    job = text(16, "^j[1-9][0-9]*$")
    digest = text(64, "^[0-9a-f]{64}$")
    checkpoint = number(0, MAX_TURNS)
    envelope = dict(version=fixed(VERSION), call_id=key)
    delivery = dict(delivery_id=text(32, "^[0-9a-f]{32}$"))
    schemas["Agent"] = obj(id=aid, name=text(48), task=text(2048), parent_id=aid, depth=number(1, MAX_DEPTH),
                           status=dict(type="string", enum=["queued", "running", "completed", "cancelled",
                                                            "failed", "incomplete"]),
                           result=dict(type="string", maxLength=4096))
    schemas["AgentList"] = obj(agents=array("Agent", MAX_AGENTS))
    schemas["Spawned"] = obj(id=aid)
    schemas["Published"] = obj(commit=commit)
    schemas["JobStarted"] = obj(job=job, output_commit=commit, status=fixed("success"))
    schemas["Job"] = obj(id=job, agent_id=aid, input_commit=commit, output_commit=commit,
                         pipeline=fixed("review-notes"), status=fixed("success"))
    schemas["Completed"] = obj(status=dict(type="string", enum=["completed", "incomplete"]))
    path = text(201, "^/[A-Za-z0-9][A-Za-z0-9._-]{0,79}(/[A-Za-z0-9][A-Za-z0-9._-]{0,79})*$")
    artifact = dict(id=commit, agent_id=aid, path=path, digest=digest)
    schemas["Artifact"] = obj(**artifact, content=text(8192))
    schemas["ArtifactRef"] = obj(**artifact)
    schemas["ScaleProposal"] = obj(**{k: fixed(v) for k, v in asdict(Scale()).items()})
    schemas["PublicEvent"] = obj(seq=number(1, 210), agent_id=aid, at=text(64), kind=text(48),
                                 summary=text(4096), detail=text(4096), tool=text(48))
    schemas["PublicEvent"]["required"].remove("tool")  # Manager stop events may omit it.
    schemas["Event"] = obj(version=fixed(VERSION), run_id=key, event=ref("PublicEvent"))

    # Preserve HostAdapter's request and result shapes within typed, discriminated alternatives.
    results = dict(spawn_agent="Spawned", list_agents="AgentList", inspect_agent="Agent",
                   wait_agent="Agent", cancel_agent="Agent", pfs_put="Published", pfs_get="Artifact",
                   pps_run="JobStarted", pps_inspect="Job", complete="Completed")
    calls, outcomes = [], []
    catalog_v1 = catalog()
    for tool in catalog_v1["tools"]:
        name, arguments = tool["name"], tool["inputSchema"]
        prefix = name.title().replace("_", "")
        args = arguments["properties"]["args"]
        if name == "pfs_put":
            args["properties"]["path"]["pattern"] = args["properties"]["path"]["pattern"].replace("^/?", "^")
        schemas[prefix + "Args"] = args
        schemas[prefix + "Arguments"] = obj(args=ref(prefix + "Args"), reason=arguments["properties"]["reason"])
        schemas[prefix + "Call"] = obj(name=fixed(name), arguments=ref(prefix + "Arguments"))
        schemas[prefix + "Outcome"] = obj(name=fixed(name), result=ref(results[name]))
        calls.append(ref(prefix + "Call"))
        outcomes.append(ref(prefix + "Outcome"))
    schemas["Call"] = dict(oneOf=calls)
    schemas["Outcome"] = dict(oneOf=outcomes)
    schemas["Gap"] = text(4096)
    operations = {
        "run": ("Admit or retrieve one simulation using the stable call ID",
                obj(goal=text(4096), budget=number(1, MAX_TURNS)),
                obj(run_id=key, checkpoint=checkpoint)),
        "step": ("Apply one explicitly scoped HostAdapter tool",
                 obj(run_id=key, checkpoint=checkpoint, version=fixed(catalog_v1["version"]), call=ref("Call")),
                 obj(run_id=key, checkpoint=number(1, MAX_TURNS), outcome=ref("Outcome"))),
        "action": ("Propose the fixed synthetic change for separate review",
                   obj(run_id=key, proposal=ref("ScaleProposal")),
                   obj(run_id=key, digest=digest, state=fixed("pending"), target_effect=fixed("unknown"))),
        "artifact": ("Read authorized metadata for one immutable simulation handle",
                     obj(run_id=key, commit=commit), obj(run_id=key, artifact=ref("ArtifactRef"))),
        "export": ("Return a signed archive report without exposing local paths or keys",
                   obj(run_id=key), obj(run_id=key, integrity=fixed("signed"),
                                        completeness=dict(type="string", enum=["complete", "incomplete"]),
                                        gaps=array("Gap", 1024), target_effect=fixed("unknown"))),
    }

    def body(name):
        return {"application/json": {"schema": ref(name)}}

    errors = {}
    for status, code in ERRORS.items():
        name = code.title().replace("_", "") + "Error"
        schemas[name] = obj(**envelope, **delivery, operation=dict(type="string", enum=list(operations)),
                            code=fixed(code))
        errors[str(status)] = dict(description=code, content=body(name))
    for operation, (summary, request, response) in operations.items():
        title = operation.title()
        common = dict(**envelope, operation=fixed(operation))
        schemas[title + "Input"] = request
        schemas[title + "Output"] = response
        schemas[title + "Request"] = obj(**common, data=ref(title + "Input"))
        schemas[title + "Response"] = obj(**common, **delivery, data=ref(title + "Output"))
        paths["/manager/v1/" + operation] = dict(post=dict(
            operationId=operation, summary=summary,
            requestBody=dict(required=True, content=body(title + "Request")),
            responses={"200": dict(description="Accepted", content=body(title + "Response")), **errors}))
    return dict(openapi="3.1.0", info=dict(title="Pachyderm Agent Manager simulation", version="1.0.0"),
                paths=paths, components=dict(schemas=schemas))


def hint(node):
    if "$ref" in node:
        return node["$ref"].split("/")[-1]
    if "oneOf" in node:
        return " | ".join(map(hint, node["oneOf"]))
    if "const" in node or "enum" in node:
        values = node["enum"] if "enum" in node else [node["const"]]
        return "Literal[" + ", ".join(map(repr, values)) + "]"
    if node["type"] == "array":
        return "list[" + hint(node["items"]) + "]"
    return {"string": "str", "integer": "int"}[node["type"]]


def client(spec):
    lines = ['"""Generated by api/generate.py. Edit the generator and regenerate."""',
             "from typing import Literal, NotRequired, TypedDict", "",
             "from pach_harness.envelopes import BaseClient"]
    for name, node in spec["components"]["schemas"].items():
        if node.get("type") != "object":
            lines.extend(["", name + " = " + hint(node)])
            continue
        lines.extend(["", "", f"class {name}(TypedDict):"])
        if not node["properties"]:
            lines.append("    pass")
        for key, prop in node["properties"].items():
            field = hint(prop)
            if key not in node["required"]:
                field = "NotRequired[" + field + "]"
            lines.append(f"    {key}: {field}")
    lines.extend(["", "", "class Client(BaseClient):"])
    for path, operation in spec["paths"].items():
        name = operation["post"]["operationId"]
        lines.extend([f"    def {name}(self, *, call_id: str, data: {name.title()}Input) -> {name.title()}Response:",
                      f'        return self._send("{path}", call_id, data)', ""])
    return "\n".join(lines)


def document(spec):
    # JSON is a YAML 1.2 subset. Keep each named schema on its own line.
    def rows(items):
        return ",\n".join("    " + json.dumps(k) + ": " + json.dumps(v) for k, v in items.items())

    return ('{\n  "openapi": ' + json.dumps(spec["openapi"]) + ',\n  "info": ' + json.dumps(spec["info"])
            + ',\n  "paths": {\n' + rows(spec["paths"]) + '\n  },\n  "components": {"schemas": {\n'
            + rows(spec["components"]["schemas"]) + '\n  }}\n}\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    spec = schema()
    for filename, content in (("openapi.yaml", document(spec)), ("client.py", client(spec))):
        path = HERE / filename
        if args.check:
            if path.read_bytes() != content.encode():
                raise SystemExit(f"Regenerate {filename} with api/generate.py")
        else:
            path.write_bytes(content.encode())


if __name__ == "__main__":
    main()
