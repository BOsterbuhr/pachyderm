"""Check the native MCP command paths and flag types against offline pachctl help."""
import argparse
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


# Cobra prints one space before the type, then at least two before the description.
_FLAG = re.compile(r"^  (?:-\w, |    )--([\w-]+)(?: (\S+))?(?:  +|$)")
_TYPES = {None: "boolean", "string": "string", "duration": "string",
          "strings": "array", "stringArray": "array", "[]string": "array"}


def flags(help_text):
    section = False
    for line in help_text.splitlines():
        if line and not line[0].isspace():
            section = line in {"Flags:", "Global Flags:"}
        if section and (match := _FLAG.match(line)):
            name, kind = match.groups()
            if re.fullmatch(r"u?int(?:8|16|32|64)?", kind or ""):
                yield name, "integer"
            else:
                yield name, _TYPES.get(kind, kind)


def differences(command, help_text):
    # Cobra can exit successfully with *parent* help for a missing subcommand.
    path = " ".join(command.path)
    usage = help_text.partition("Usage:\n")[2].strip().split("\n", 1)[0]
    if not re.search(r"(?:^|\s)" + re.escape(path) + r"(?:\s|$)", usage) or "[command]" in usage:
        yield "missing command or unexpected usage"
        return
    actual = dict(flags(help_text))
    for name, expected in command.flags.items():
        if name not in actual:
            yield f"missing --{name}"
        elif actual[name] != expected:
            yield f"--{name} expects {actual[name]} in pachctl and {expected} in MCP"
    # The alternate "list datum" form takes a pipeline spec instead of a job.
    conditional = ("--file=-",) if command.body == "job_or_spec" else ()
    for flag in ("--no-color", *command.fixed, *conditional):
        name, sep, value = flag.removeprefix("--").partition("=")
        kind = actual.get(name)
        if kind is None:
            yield f"missing fixed --{name}"
        elif ((not sep and kind != "boolean") or (sep and kind == "boolean" and value not in ("true", "false"))
              or (kind == "integer" and not re.fullmatch(r"-?\d+", value))):
            yield f"fixed {flag} incompatible with {kind}"


def check(binary, commands):
    failures = 0
    with TemporaryDirectory() as home:
        # Even --help initializes config. Do not pass the caller's context or credentials.
        env = {"HOME": home, "PACH_CONFIG": str(Path(home) / "config")}

        def offline(args):
            return subprocess.run([binary, *args], stdin=subprocess.DEVNULL, capture_output=True,
                                  text=True, check=True, timeout=10, cwd=home, env=env).stdout

        version = offline(["version", "--client-only"]).strip()
        for tool, command in sorted(commands.items()):
            try:
                help_text = offline([*command.path, "--help"])
                problems = list(differences(command, help_text))
            except subprocess.CalledProcessError:
                problems = ["command help unavailable"]
            if problems:
                failures += 1
                print(f"{tool} (pachctl {' '.join(command.path)}) — {', '.join(problems)}", file=sys.stderr)
    print(f"pachctl {version} — checked {len(commands)} MCP commands, {failures} mismatches")
    return int(bool(failures) or not commands)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pachctl", default="pachctl", help="pachctl binary to check (default from PATH)")
    binary = shutil.which(parser.parse_args().pachctl)
    if not binary:
        parser.error("pachctl unavailable. Specify an executable with --pachctl.")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "harness"))
    from pach_harness.pachctl_catalog import COMMANDS

    try:
        return check(str(Path(binary).absolute()), COMMANDS)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        print("Could not read the offline pachctl version or command help.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
