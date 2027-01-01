"""Reviewer-managed chat connections and version-pinned specialist templates.

Only the active profile is shared with the chat runner. Credentials live in
provider instances, outside the JSON journal and the template library.
"""
from copy import deepcopy
from threading import Lock
from uuid import uuid4

from . import platform_autonomy as auto, platform_model as model
from .platform_provider import ProviderError, _NAME, _RESERVED


def _builtin(name, tool, instructions):
    return dict(name=name, instructions=instructions, tool=tool, builtin=True,
                revision=model._digest([name, tool, instructions])[:32])


_BUILTINS = {t["name"]: t for t in (
    _builtin("analyst", "run_python",
             "Use Python to calculate the requested result. Print it and save it in report.txt."),
    _builtin("reviewer", "read_file",
             "Read the requested output file (default report.txt). Check the result and report any discrepancy."),
    _builtin("author", "write_file",
             "Write a concise draft for the request. Save it in the requested file or draft.txt by default."),
    _builtin("editor", "text",
             "Review the draft for clarity and consistency. Return a polished version and flag unsupported claims."),
    _builtin("researcher", "text",
             "Analyze the supplied material. Separate direct evidence from assumptions and list open questions."),
    _builtin("shell", "run_shell",
             "Use offline POSIX shell commands on the supplied workspace. Print the result and name any files saved."),
)}
_TOOLS = ("text", "read_file", "write_file", "run_python", "run_shell")
_PRICES = ("input_price", "output_price")
_STALE = "The saved connection has changed. Refresh and try again."
_AGENT_STALE = "The agent has changed. Refresh and review the current instructions."


def _agent_name(name):
    model._check(type(name) is str and _NAME.fullmatch(name) and not name.endswith("-") and name not in _RESERVED,
                 "Use an available lowercase agent name of up to 16 letters, digits or hyphens.")
    return name


def _edit_agent(state, action, args):
    remove = action == "chat_delete_agent"
    if remove:
        model._fields(args, "name revision")
    else:
        model._fields(args, "name instructions tool", "revision")
    name = _agent_name(args["name"])
    model._check(name not in _BUILTINS, "Built-in agents are read-only. Save a copy under a new name.")
    agents = state.setdefault("_chat_agents", {})
    previous = agents.get(name)
    if previous:
        model._check(args.get("revision") == previous["revision"], _AGENT_STALE)
    else:
        model._check(not remove and "revision" not in args, _AGENT_STALE)
        model._check(len(agents) < 64, "Remove a custom agent before creating another.")
    if remove:
        model.event(state, model.HUMAN, action, name)
        del agents[name]
        return {}
    model._check(args["tool"] in _TOOLS, "Choose an available first tool.")
    instructions = model._text(args["instructions"], 1000).strip()
    agent = dict(name=name, instructions=instructions, tool=args["tool"], builtin=False, revision=uuid4().hex)
    agents[name] = agent
    model.event(state, model.HUMAN, action, name)
    return dict(agent=agent.copy())


class Library:
    """The caller authorizes the reviewer. All mutations use Manager.change."""

    def __init__(self, manager, provider_class, mounted_key_callback):
        self.manager, self._provider, self._mounted_key = manager, provider_class, mounted_key_callback
        self._probe = Lock()
        self._clients = {}
        # Manager saves the complete document once after startup, under its
        # single-writer lease. Adopt the pre-library selection without probing.
        profiles = manager.state.setdefault("_chat_connections", {})
        active = manager.state.get("_chat_connection")
        if active:
            profiles[active["name"]] = active
        manager.state.setdefault("_chat_agents", {})
        for saved in profiles.values():
            saved.setdefault("mounted", False)
            saved.setdefault("stream", False)
            for field in _PRICES:
                saved.setdefault(field, None)
            if saved["mounted"] or not saved["authenticated"]:
                try:
                    self._clients[saved["revision"]] = self._restore(saved)
                except (ProviderError, model.Rejected):
                    # Never downgrade a missing or stale credential to anonymous.
                    pass

    def _restore(self, saved):
        key = self._mounted_key(saved) if saved.get("mounted") else ""
        model._check(not saved["authenticated"] or key, "Edit this connection and re-enter the API key.")
        return self._provider(saved["endpoint"], saved["model"], key)

    @property
    def provider(self):
        revision = self.manager.state.get("_chat_connection", {}).get("revision")
        return self._clients.get(revision)

    def view(self):
        """The caller holds the Manager lock while reading the full chat state."""
        state = self.manager.state
        active = state.get("_chat_connection")

        def profile(row):
            return dict(row, ready=row["revision"] in self._clients)

        return deepcopy(dict(connection=profile(active) if active else None,
                             connections=[profile(p) for p in state["_chat_connections"].values()],
                             agents=[*_BUILTINS.values(), *state["_chat_agents"].values()]))

    def select(self, refs, config):
        """Resolve once at admission. Changes to the library cannot alter a running turn."""
        model._check(type(refs) is list and len(refs) <= config["max_agents"],
                     "Select a team within the configured agent limit.")
        model._check(not refs or config["autonomous"], "Enable autonomous agents to use a saved team.")
        agents = self.manager.state["_chat_agents"]
        selected = {}
        for ref in refs:
            model._fields(ref, "name revision")
            name = _agent_name(ref["name"])
            row = _BUILTINS.get(name) or agents.get(name)
            model._check(row and row["revision"] == ref["revision"], _AGENT_STALE)
            model._check(name not in selected, "Select each agent only once.")
            model._check(row["tool"] == "text" or config["steps"] >= 2, "Tool agents require at least two steps.")
            model._check(not row["tool"].startswith("run_") or config["code"],
                         "Enable sandbox execution before selecting a code agent.")
            selected[name] = row.copy()
        return list(selected.values())

    def connect(self, args):
        model._fields(args, "name model endpoint max_agents",
                      "api_key mounted revision stream input_price output_price " + auto.OPTIONS)
        name = model._text(args["name"], 64).strip()
        endpoint = model._text(args["endpoint"], 512).strip()
        key = args.get("api_key", "")
        mounted = args.get("mounted", False)
        model._check(type(key) is str and type(mounted) is bool and not (mounted and key),
                     "Choose one authentication method.")
        if mounted:
            key = self._mounted_key(args)
        limit = args["max_agents"]
        model._check(type(limit) is int and 1 <= limit <= 8, "Choose 1 to 8 agents.")
        stream = args.get("stream", False)
        model._check(type(stream) is bool, "Check the streaming option.")
        prices = {k: args.get(k) for k in _PRICES}
        model._check(("input_price" in args) == ("output_price" in args)
                     and (all(v is None for v in prices.values())
                          or all(type(v) in (int, float) and 0 <= v <= 1e9 for v in prices.values())),
                     "Enter both prices from 0 to 1 billion USD per million tokens, or leave both blank.")

        # Serialize competing connection changes without holding the Manager lock
        # during a network probe. A failure leaves both active and saved state intact.
        model._check(self._probe.acquire(blocking=False), "A connection test is already running.")
        try:
            with self.manager.lock:
                profiles = self.manager.state["_chat_connections"]
                previous = profiles.get(name)
                # Old clients omit revision. Console sends null for a new name
                # or the revision displayed when the edit form opened.
                if "revision" in args:
                    expected = previous["revision"] if previous else None
                    model._check(args["revision"] == expected, _STALE)
                model._check(previous or len(profiles) < 16, "Remove a saved connection before adding another.")
            client = self._provider(endpoint, args["model"], key)
            model._check(not key or all(key not in value for value in (name, endpoint, args["model"])),
                         "Keep the API key out of connection details.")
            settings = dict(auto.options(args, key), name=name, model=args["model"], endpoint=endpoint,
                            max_agents=limit, authenticated=bool(key), mounted=mounted, revision=uuid4().hex,
                            stream=stream, **prices)
            client.test()

            def save(state):
                state["_chat_connections"][name] = state["_chat_connection"] = settings
                model.event(state, model.HUMAN, "chat_connected", "Tested model connection")

            with self.manager.lock:
                self.manager.change(save)
                if previous:
                    self._clients.pop(previous["revision"], None)
                self._clients[settings["revision"]] = client
            return dict(connection=deepcopy(dict(settings, ready=True)))
        except ProviderError as exc:
            raise model.Rejected(str(exc)) from None
        finally:
            self._probe.release()

    def manage(self, action, args):
        if action in ("chat_save_agent", "chat_delete_agent"):
            return self.manager.change(lambda state: _edit_agent(state, action, args))
        model._check(action in ("chat_disconnect", "chat_use_connection", "chat_delete_connection"))
        model._fields(args, "revision")
        revision = args["revision"]
        model._check(self._probe.acquire(blocking=False), "A connection test is already running.")
        try:
            with self.manager.lock:
                profiles = self.manager.state["_chat_connections"]
                row = next((p for p in profiles.values() if p["revision"] == revision), None)
                model._check(row, _STALE)
                active = self.manager.state.get("_chat_connection", {}).get("revision") == revision
                model._check(action != "chat_disconnect" or active, _STALE)
                activate = action == "chat_use_connection"
                if activate:
                    client = self._clients.get(revision)
                    if client is None or row["mounted"]:
                        client = self._restore(row)

                def update(state):
                    if activate:
                        state["_chat_connection"] = state["_chat_connections"][row["name"]]
                    elif active:
                        del state["_chat_connection"]
                    if action == "chat_delete_connection":
                        del state["_chat_connections"][row["name"]]
                    model.event(state, model.HUMAN, action, "Managed a saved model connection")

                self.manager.change(update)
                if activate:
                    self._clients[revision] = client
                    return dict(connection=deepcopy(dict(row, ready=True)))
                self._clients.pop(revision, None)
                return {}
        except ProviderError as exc:
            raise model.Rejected(str(exc)) from None
        finally:
            self._probe.release()
