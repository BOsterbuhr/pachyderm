"""Native, non-interactive pachctl commands. Check paths and flags with ops/check-pachctl-mcp.py."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Command:
    path: tuple[str, ...]
    description: str
    positional: tuple[str, ...]
    optional: tuple[str, ...]
    flags: dict[str, str]
    fixed: tuple[str, ...]
    access: str
    body: str


COMMANDS: dict[str, Command] = {}


def _command(path, description, positional="", *, optional="", flags="", fixed="", access="read", body=""):
    words = tuple(path.split())
    name = "pachctl_" + path.replace(" ", "_").replace("-", "_")
    types = {"": "string", "bool": "boolean", "int": "integer", "many": "array"}
    fields = {}
    for flag in flags.split():
        key, _, kind = flag.partition(":")
        fields[key] = types[kind]
    COMMANDS[name] = Command(words, description, tuple(positional.split()), tuple(optional.split()),
                             fields, tuple(fixed.split()), access, body)


# Flag names are the CLI's literal long names. Repeated flags accept arrays.
_FORMAT = "raw:bool output"
_TIME = _FORMAT + " full-timestamps:bool"
_PROJECT = "project " + _FORMAT
_DETAIL = "project " + _TIME

_command("config get active-context", "Get the active context and project without credentials.")
_command("config get context", "Read the selected context's public identifiers only.", "context")
_command("config list context", "List context names and active markers.")
_command("version", "Check client and server versions.", flags=_FORMAT + " client-only:bool compare:bool timeout")
_command("inspect cluster", "Inspect the active cluster.", flags=_FORMAT)
_command("auth whoami", "Identify the current Pachyderm principal.")
_command("auth get cluster", "Show cluster role bindings.")
_command("auth get project", "Show project role bindings.", "project")
_command("auth get repo", "Show repo role bindings.", "repo", flags="project")
_command("auth check project", "Check project permissions.", "project", optional="user")
_command("auth check repo", "Check repository permissions.", "repo", optional="user", flags="project")
_command("auth get-groups", "List group memberships.", optional="username")
_command("auth roles-for-permission", "Find roles granting a permission.", "permission")
_command("list project", "List projects.", flags=_FORMAT)
_command("inspect project", "Inspect a project.", "project", flags=_FORMAT)
_command("list repo", "List PFS repositories.", flags=_DETAIL + " all:bool all-projects:bool type")
_command("inspect repo", "Inspect a PFS repository.", "repo", flags=_DETAIL)
_command("list branch", "List branches of one repository.", "repo", flags=_PROJECT)
_command("inspect branch", "Inspect a branch and its provenance.", "branch", flags=_DETAIL)
_command("list commit", "List commit sets or the history of a repo or branch.", optional="commit",
         flags=_DETAIL + " all:bool expand:bool from number:int origin")
_command("inspect commit", "Inspect a commit and its provenance.", "commit", flags=_DETAIL)
_command("wait commit", "Wait for a commit to finish.", "commit", flags=_DETAIL)
_command("find commit", "Find additions, edits or deletions of a PFS path.", "path",
         flags="project json:bool limit:int timeout")
_command("list file", "List a PFS directory.", "path", flags=_DETAIL)
_command("inspect file", "Read metadata of a PFS file.", "path", flags=_PROJECT)
_command("get file", "Read a PFS file as UTF-8 or base64, up to 32 KiB.", "path",
         flags="project offset:int", fixed="--progress=false")
_command("glob file", "Match a glob in a PFS commit.", "pattern", flags=_DETAIL)
_command("diff file", "List changed PFS paths relative to another commit or the parent.", "new",
         optional="old", flags="project old-project full-timestamps:bool shallow:bool", fixed="--name-only --no-pager")
_command("check status", "Check pipeline status.", flags="project all-projects:bool raw:bool")
_command("list pipeline", "List pipelines or versions of one pipeline.", optional="pipeline",
         flags=_DETAIL + " all-projects:bool commit history spec:bool state:many")
_command("inspect pipeline", "Inspect one pipeline.", "pipeline", flags=_DETAIL)
_command("draw pipeline", "Draw the pipeline DAG.", flags="project commit box-width:int edge-height:int")
_command("validate pipeline", "Parse a pipeline spec locally. Does not check cluster resources.",
         fixed="--file=-", body="spec")
_command("inspect defaults", "Read project or cluster pipeline defaults.", flags="project cluster:bool raw:bool")
_command("list job", "List jobs or members of a job set.", optional="job",
         flags=_DETAIL + " all-projects:bool expand:bool history input:many pipeline state:many", fixed="--no-pager")
_command("inspect job", "Inspect one pipeline job.", "job", flags=_DETAIL)
_command("wait job", "Wait for a job or job set.", "job", flags=_DETAIL)
_command("list datum", "List datums for a job or preview those of a pipeline spec.", optional="job",
         flags=_PROJECT, body="job_or_spec")
_command("inspect datum", "Inspect a datum within a job.", "job datum", flags=_PROJECT)
_command("logs", "Read pipeline, job or datum logs without following.", flags=(
    "project pipeline job datum inputs master:bool worker:bool since raw:bool"))
_command("list transaction", "List open transactions.", flags=_TIME)
_command("inspect transaction", "Inspect a transaction. Defaults to the active transaction.",
         optional="transaction", flags=_TIME)
_command("list snapshot", "List cluster snapshots.", flags=_FORMAT)
_command("inspect snapshot", "Inspect one snapshot by ID.", "snapshot", flags=_FORMAT)

for verb in ("create", "update"):
    _command(verb + " project", verb.title() + " a project.", "project", flags="description", access="write")
    _command(verb + " repo", verb.title() + " a PFS repo.", "repo", flags="project description", access="write")
    _command(verb + " pipeline", verb.title() + " a native PPS pipeline from a JSON spec. Use dry-run to preview.",
             flags=_PROJECT + " dry-run:bool" + (" reprocess:bool" if verb == "update" else ""),
             fixed="--file=-", access="write", body="spec")
_command("create branch", "Create or repoint a branch.", "branch", flags=(
    "project head provenance:many trigger trigger-all:bool trigger-commits:int trigger-cron trigger-size"), access="write")
_command("start commit", "Open a commit on a branch. Downstream jobs may start now.", "branch",
         flags="project description message parent", access="write")
_command("finish commit", "Finish an open input commit so jobs can consume it.", "commit",
         flags="project description message", access="write")
_command("put file", "Upload exactly one inline file to PFS. Use stdin or stdin_base64.", "path",
         flags="project append:bool compress:bool", fixed="--file=- --progress=false", access="write", body="data")
_command("copy file", "Copy between PFS paths.", "src dst",
         flags="project src-project dest-project append:bool", access="write")
_command("start pipeline", "Start a stopped pipeline.", "pipeline", flags="project", access="write")
_command("stop pipeline", "Stop a pipeline.", "pipeline", flags="project", access="write")
_command("rerun pipeline", "Rerun an existing pipeline. This may affect running jobs.", "pipeline",
         flags="project reprocess:bool", access="write")
_command("run cron", "Trigger a pipeline's cron input.", "pipeline", flags="project", access="write")
_command("stop job", "Stop a running job.", "job", flags="project", access="write")
_command("restart datum", "Restart datums matching comma-separated input paths.", "job paths",
         flags="project", access="write")

# No bulk or forced deletion. The operator enables these commands at startup.
for resource, param, flags in (
        ("project", "project", ""), ("repo", "repo", "project"), ("branch", "branch", "project"),
        ("file", "path", "project recursive:bool"), ("pipeline", "pipeline", "project keep-repo:bool"),
        ("job", "job", "project"), ("transaction", "transaction", "")):
    _command("delete " + resource, "Delete one " + resource + ".", param, flags=flags, access="delete")
_command("delete commit", "Drop an entire commit set across repositories.", "commit_id", access="delete")
_command("squash commit", "Squash an entire commit set by ID.", "commit_id", access="delete")
