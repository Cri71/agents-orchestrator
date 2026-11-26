"""Deterministic parsers for the supported first-party model documentation."""

from __future__ import annotations

import datetime as dt
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from dataclasses import field as default_field

from . import registry_sources as src

ID = re.compile(src.SLUG)
DATE_ID = re.compile(r"-(\d{4}-\d{2}-\d{2}|\d{8})$")
PARSER_VERSION = 2


@dataclass
class Claims:
    facts: dict = default_field(default_factory=dict)
    names: dict = default_field(default_factory=dict)  # published Claude display name -> exact API ID
    details: dict = default_field(default_factory=dict)  # approved model page slug -> expected name
    gaps: list = default_field(default_factory=list)
    conflicts: dict = default_field(default_factory=dict)

    def put(self, model, path, value):
        require(ID.fullmatch(model), "invalid model ID")
        key = (model, path)
        require(key not in self.facts or self.facts[key] == value, "conflicting rows in source")
        self.facts[key] = value

    def disputed(self, model, path, value):
        key = (model, path)
        if key in self.conflicts:
            if value not in self.conflicts[key]:
                self.conflicts[key].append(value)
        elif key in self.facts and self.facts[key] != value:
            self.conflicts[key] = [self.facts.pop(key), value]
        else:
            self.put(model, path, value)

    def identity(self, model: str, stability: str | None = None):
        self.put(model, "/model_id", model)
        if stability:
            self.put(model, "/published/identity", stability)


def require(condition, message):
    if not condition:
        raise src.ParseError(message)


def section(text, title):
    heading = re.search(rf"^(#+) {re.escape(title)}\s*$", text, re.MULTILINE)
    require(heading, f"missing {title} section")
    tail = text[heading.end():]
    end = re.search(rf"^#{{1,{len(heading[1])}}} ", tail, re.MULTILINE)
    return tail[:end.start()] if end else tail


def tables(text):
    for block in re.findall(r"(?:^\|[^\n]+\|[ \t]*\n?)+", text, re.MULTILINE):
        rows = [tuple(c.strip() for c in re.split(r"(?<!\\)\|", line.strip()[1:-1]))
                for line in block.splitlines()]
        if len(rows) < 2 or not all(re.fullmatch(r":?-+:?", c) for c in rows[1]):
            continue
        require(len(rows) >= 3 and all(len(row) == len(rows[0]) for row in rows),
                "empty or malformed documentation table")
        yield rows[0], rows[2:]


def table(text, *header):
    matches = [rows for columns, rows in tables(text) if columns == header]
    require(len(matches) == 1, "expected documentation table missing or repeated")
    return matches[0]


def unique(values, message="duplicate model IDs"):
    require(len(values) == len(set(values)), message)
    return values


def literal(value):
    match = re.fullmatch(rf"`({src.SLUG})`", value)
    require(match, "expected a literal model ID or effort")
    return match[1]


def linked_label(value):
    return re.sub(r"\[([^\[\]]+)\]\([^)]+\)", r"\1", value)


def tokens(value):
    match = re.fullmatch(r"([1-9][0-9]{0,11})([KM])? tokens", value)
    require(match, "unknown token-limit representation")
    return int(match[1]) * {None: 1, "K": 1000, "M": 1_000_000}[match[2]]


def dated(model):
    match = DATE_ID.search(model)
    if match:
        try:
            return dt.date.fromisoformat(match[1]).isoformat() if "-" in match[1] else (
                dt.datetime.strptime(match[1], "%Y%m%d").date().isoformat())
        except ValueError:
            pass
    return None


def day(value, formats):
    for fmt in formats:
        try:
            return dt.datetime.strptime(value.strip("*"), fmt).date().isoformat()
        except ValueError:
            continue
    return None


def openai_index(text):
    require(re.search(r"^# All models\s*$", text, re.MULTILINE), "missing OpenAI catalogue heading")
    slugs = re.findall(rf"^- \[[^\n]+?\]\(/api/docs/models/({src.SLUG})\.md\): ", text, re.MULTILINE)
    require(0 < len(slugs) <= 128, "empty or oversized OpenAI catalogue")
    return Claims(details=dict.fromkeys(unique(slugs)))


def openai_detail(text):
    match = re.search(rf"^Model ID: `({src.SLUG})`\s*$", text, re.MULTILINE)
    require(match, "missing OpenAI model ID")
    model = match[1]
    details = section(text, "Model details")
    result = Claims()
    result.identity(model, "exact" if dated(model) else None)
    for field, label in (("context_tokens", "context window"), ("output_tokens", "max output tokens")):
        if value := re.search(rf"^- ([0-9,]{{1,16}}) {label}$", details, re.MULTILINE):
            require(re.fullmatch(r"[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+", value[1]),
                    "malformed OpenAI token limit")
            result.put(model, f"/limits/{field}", int(value[1].replace(",", "")))
    for direction in ("input", "output"):
        if value := re.search(rf"^- {direction.title()} modalities: ([a-z, ]+)$", details, re.MULTILINE):
            modalities = set(re.split(r" *, *", value[1].strip()))
            known = {"text", "image", "audio", "video"}
            if modalities - known:
                result.gaps.append(f"Unrecognized OpenAI {direction} modality; omitted modalities stay unknown")
            for kind in sorted(known if modalities <= known else modalities & known):
                result.disputed(model, f"/capabilities/{kind}_{direction}", kind in modalities)
    for label, supported in (("Supported features", True), ("Unsupported features", False)):
        if re.search(rf"^## {label}$", text, re.MULTILINE):
            for name in re.findall(r"^- ([a-z][a-z0-9_]+)$", section(text, label), re.MULTILINE):
                result.disputed(model, "/capabilities/" + ("tool_calling" if name == "function_calling" else name),
                                supported)
    if effort := re.search(r"[Rr]easoning\.effort supports: ([^.\n]+)\.", text):
        levels = re.sub(r" \(default\)", "", effort[1]).replace(" and ", ", ")
        levels = [x.strip().strip("`") for x in levels.split(",") if x.strip()]
        require(levels and all(re.fullmatch(r"[a-z]+", x) for x in levels), "unknown effort list")
        result.put(model, "/reasoning_efforts", sorted(set(levels)))
    if status := re.search(r"^Status: (Deprecated|Shut down)\s*$", text, re.MULTILINE):
        result.put(model, "/lifecycle/status", "retired" if status[1] == "Shut down" else "deprecated")
    elif re.search(r"^Status:", text, re.MULTILINE):
        result.gaps.append("Unrecognized OpenAI model-page lifecycle status")
    snapshot = re.search(rf"^- Default snapshot: `({src.SLUG})`$", details, re.MULTILINE)
    if snapshot and snapshot[1] != model:
        result.put(model, "/published/identity", "moving_alias")
        result.put(model, "/published/api_alias_target", snapshot[1])
    elif re.search(r"underlying model snapshot will be regularly updated", text, re.IGNORECASE):
        result.put(model, "/published/identity", "moving_alias")
    if re.search(r"^## Snapshots$", text, re.MULTILINE):
        rows = section(text, "Snapshots")
        versions = re.findall(rf"^- `({src.SLUG})`(?: — ([^\n]+))?$", rows, re.MULTILINE)
        require(versions, "unrecognized OpenAI snapshots section")
        unique([version for version, _ in versions])
        for version, state in versions:
            if version != model:
                legacy_snapshot = re.fullmatch(rf"{re.escape(model)}-[0-9]{{4}}", version)
                exact = dated(version) or legacy_snapshot or (snapshot and snapshot[1] == version)
                result.identity(version, "exact" if exact else None)
                if state in ("Deprecated", "Shut down"):
                    result.put(version, "/lifecycle/status", "retired" if state == "Shut down" else "deprecated")
    if snapshot and snapshot[1] != model:
        result.identity(snapshot[1], "exact")
    return result


def announced_ids(value):
    # Read only the leading literal model list. Do not turn feature names or
    # historical prices containing code spans into model identities.
    prefix = re.match(rf"(?:[A-Za-z0-9 .-]+ \()?(?P<ids>`{src.SLUG}`(?:, ?`{src.SLUG}`)*)", value)
    return re.findall(rf"`({src.SLUG})`", prefix["ids"]) if prefix else []


def openai_lifecycle(text):
    result = Claims()
    upcoming = table(section(text, "Upcoming deprecations"), "Shutdown date", "Affected model",
                     "Status", "Recommended replacement", "Notice date")
    past = table(section(text, "Past deprecations"), "Shutdown date", "Affected model or feature",
                 "Listed replacement", "Notice date")
    for row, retired in [(row, False) for row in upcoming] + [(row, True) for row in past]:
        shutdown, affected, *rest = row
        models = announced_ids(affected)
        if not models:
            continue
        if "Earliest estimate" in shutdown:
            result.gaps.append("Historical earliest-estimate rows do not confirm a final shutdown or notice date")
            continue
        if affected.endswith(" (Codex models)"):
            result.gaps.append("Historical Codex-model API notices are outside the general API lifecycle scope")
            continue
        suffix = affected.rsplit(f"`{models[-1]}`", 1)[1].strip()
        if len(models) == 1 and suffix.startswith("(including ") and suffix.endswith(
            ", which point to this snapshot)"
        ):
            aliases = suffix.removeprefix("(including ").removesuffix(", which point to this snapshot)")
            options = re.split(r",? and |, ", aliases)
            if all(re.fullmatch(rf"`{src.SLUG}`", option) for option in options):
                target = models[0]
                result.identity(target, "exact")
                for alias in map(literal, options):
                    result.identity(alias, "moving_alias")
                    result.disputed(alias, "/published/api_alias_target", target)
                    models.append(alias)
        shutdown = day(shutdown, ("%b %d, %Y",))
        if not shutdown:
            result.gaps.append("Some OpenAI shutdown rows lack an exact date")
        if retired:
            replacement, notice = rest
        else:
            status, replacement, notice = rest
            require(status in ("Deprecated", "Shutdown", "Shut down"), "unknown OpenAI lifecycle status")
            retired = status != "Deprecated"
        notice = day(notice, ("%b %d, %Y",))
        for model in models:
            result.identity(model, "exact" if dated(model) else None)
            result.disputed(model, "/lifecycle/status", "retired" if retired else "deprecated")
            if shutdown:
                result.disputed(model, "/lifecycle/retired_at", shutdown)
            if notice:
                result.disputed(model, "/lifecycle/deprecated_at", notice)
            # A qualified replacement is advisory and belongs in the source,
            # not a target ID divorced from its qualification.
            if re.fullmatch(rf"`{src.SLUG}`(?: or `{src.SLUG}`)*", replacement):
                result.disputed(model, "/published/api_replacements", re.findall(r"`([^`]+)`", replacement))
    return result


def price(value, anthropic=False):
    if anthropic:
        value = re.sub(r"<sup>[1-9][0-9]*</sup>$", "", value)
    if value in ("-", "—", "N/A"):
        return None
    match = re.fullmatch(r"\$((?:0|[1-9][0-9]*)(?:\.[0-9]+)?)" + (" / MTok" if anthropic else ""), value)
    require(match, "unknown or conditional price representation")
    # Canonical exact decimals keep presentation-only zero padding out of diffs.
    amount = match[1]
    return amount.rstrip("0").rstrip(".") if "." in amount else amount


def price_row(platform, scope, rates):
    return dict(zip(("input", "output", "cache_read", "cache_write"), rates),
                kind="api_list", platform=platform, currency="USD", unit_tokens=1_000_000,
                scope=scope, effective_from=None)


def openai_prices(text):
    result = Claims(gaps=["Only Standard text-token pricing is collected (other modes and fees omitted)"])
    require("Prices per 1M tokens." in text, "OpenAI price unit missing")
    block = section(text, "Standard pricing data")
    tiers = tuple(f"{tier} {kind}" for tier in ("Short context", "Long context")
                  for kind in ("input", "output", "cached input", "30m write", "12h write"))
    seen = set()
    for header, rows in tables(block):
        require(header in (("Model", "Input", "Output", "Cached input"), ("Model", *tiers)),
                "unrecognized OpenAI Standard pricing columns")
        for label, *rates in rows:
            model = label.split(" ", 1)[0]
            require(ID.fullmatch(model) and model not in seen, "duplicate or invalid price model ID")
            require(label == model or re.fullmatch(rf"{re.escape(model)} \(<[0-9]+K context length\)", label),
                    "unknown OpenAI price tier qualifier")
            seen.add(model)
            rates = [price(r) for r in rates]
            if len(rates) == 3:
                require(label == model, "missing OpenAI context tier columns")
                scope = "Standard text tokens (untiered table)"
                result.put(model, ("pricing", scope), price_row("openai-api", scope, (*rates, None)))
            else:
                for tier, (inp, out, read, short, long) in zip(("short context", "long context"),
                                                              (rates[:5], rates[5:])):
                    for duration, write in (("30m", short), ("12h", long)):
                        qualifier = label[len(model):] if tier == "short context" else ""
                        scope = f"Standard text tokens; {tier}{qualifier}; {duration} cache writes"
                        result.put(model, ("pricing", scope), price_row("openai-api", scope, (inp, out, read, write)))
    require(seen, "missing OpenAI Standard pricing rows")
    return result


def codex_models(data):
    require(isinstance(data, dict) and isinstance(data.get("models"), list) and data["models"],
            "missing Codex model list")
    result = Claims()
    seen = set()
    for row in data["models"]:
        require(isinstance(row, dict), "invalid Codex model entry")
        model = row.get("slug")
        visibility = row.get("visibility")
        require(isinstance(model, str) and ID.fullmatch(model) and model not in seen,
                "duplicate or invalid Codex model ID")
        require(visibility in ("list", "hide"), "unknown Codex visibility")
        seen.add(model)
        if visibility == "hide":
            continue
        levels = row.get("supported_reasoning_levels")
        require(isinstance(levels, list), "missing Codex effort levels")
        efforts = []
        for entry in levels:
            effort = entry.get("effort") if isinstance(entry, dict) else None
            require(isinstance(effort, str) and re.fullmatch(r"[a-z]+", effort), "invalid Codex effort")
            efforts.append(effort)
        result.identity(model)
        result.put(model, "/published/codex_cli_listed", True)
        result.put(model, "/published/codex_cli_efforts", sorted(unique(efforts, "duplicate Codex effort")))
    return result


def claude_overview(text):
    result = Claims()
    latest = section(text, "Latest models")
    rows = [(header, rows) for header, rows in tables(latest) if header[0] == "Feature"]
    require(len(rows) == 1, "missing or repeated Claude latest-model table")
    header, rows = rows[0]
    features = {linked_label(name): values for name, *values in rows}
    require(len(features) == len(rows) and "Claude API ID" in features, "missing or duplicate Claude feature")
    models = unique([literal(value) for value in features["Claude API ID"]])
    require(all(model.startswith("claude-") for model in models), "invalid Claude API ID")
    unique(list(header[1:]), "duplicate Claude display names")
    current_capabilities = ("text_input", "image_input", "text_output", "tool_calling")
    documented = (
        "All current models support text and image input, text output, multilingual capabilities, vision, and tool use."
    ) in latest
    for index, (name, model) in enumerate(zip(header[1:], models)):
        result.names[name] = model
        result.identity(model, "exact")
        if documented:
            for capability in current_capabilities:
                result.put(model, f"/capabilities/{capability}", True)
        for feature, path in (("Context window", "context_tokens"), ("Max output", "output_tokens")):
            require(feature in features, "missing Claude limit row")
            result.put(model, f"/limits/{path}", tokens(features[feature][index]))
    all_models = section(text, "All models")
    rows = table(all_models, "Model", "Capabilities: Context window", "Capabilities: Max output",
                 "Base tokens: Input", "Base tokens: Output")
    for name, *_ in rows:
        match = re.match(rf"\[([^\]]+)\]\({re.escape(src.ANTHROPIC)}/models/({src.SLUG})/overview\)", name)
        if match:
            require(match[2] not in result.details, "duplicate Claude model page")
            result.details[match[2]] = match[1]
    require(0 < len(result.details) <= 64, "empty or oversized Claude model list")
    return result


def claude_detail(text, name):
    result = Claims()
    model_rows = table(section(text, "Model IDs"), "Platform", "Model ID")
    api_ids = [literal(value) for platform, value in model_rows if platform == "Claude API"]
    require(len(api_ids) == 1 and api_ids[0].startswith("claude-"), "expected one Claude API ID")
    model = api_ids[0]
    result.names[name] = model
    result.identity(model, "exact")
    for platform, value in model_rows:
        if platform == "Claude API alias":
            alias = literal(value)
            if alias != model:
                result.identity(alias, "moving_alias")
                result.put(alias, "/published/api_alias_target", model)
    spec = {linked_label(key): value for key, value in
            table(section(text, "Capabilities"), "Feature", "Value")}
    for field, key in (("context_tokens", "Context window"), ("output_tokens", "Max output")):
        require(key in spec, "missing Claude specification limit")
        result.put(model, f"/limits/{field}", tokens(spec[key]))
    modalities = spec.get("Input → output", "").lower().split(" → ")
    if len(modalities) == 2:
        for direction, value in zip(("input", "output"), modalities):
            if re.fullmatch(r"(?:text|images?|audio|video)(?: (?:and )?(?:text|images?|audio|video))*", value):
                for kind in ("text", "image", "audio", "video"):
                    result.put(model, f"/capabilities/{kind}_{direction}", kind in value)
    mode = {"Adaptive": "adaptive", "Adaptive (always on)": "adaptive_always_on",
            "Extended": "extended"}.get(spec.get("Thinking"))
    if mode:
        result.put(model, "/published/api_thinking", mode)
    if re.fullmatch(rf"`{src.SLUG}`", spec.get("Default effort", "")):
        result.put(model, "/published/api_default_effort", literal(spec["Default effort"]))
    return result


def claude_lifecycle(text):
    result = Claims()
    rows = table(section(text, "Model status"), "API model name", "Current state", "Deprecated",
                 "Tentative retirement date")
    unique([row[0] for row in rows])
    for model, status, notice, retirement in rows:
        require(model.startswith("claude-") and status in ("Active", "Legacy", "Deprecated", "Retired"),
                "unknown Claude lifecycle row")
        result.identity(model, "exact")
        result.put(model, "/lifecycle/status", status.lower())
        for field, value in (("/lifecycle/deprecated_at", notice), ("/lifecycle/retired_at", retirement)):
            if value in ("N/A", "To be announced", "TBA", "—"):
                continue
            if value.startswith("Not sooner than ") and field.endswith("/retired_at"):
                value = value.removeprefix("Not sooner than ")
                field = "/published/api_retirement_not_before"
            date = day(value, ("%B %d, %Y",))
            require(date, "unknown Claude lifecycle date")
            result.put(model, field, date)
    history = section(text, "Deprecation history")
    histories = [rows for header, rows in tables(history)
                 if header == ("Retirement date", "Deprecated model", "Recommended replacement")]
    require(histories, "missing Claude deprecation history tables")
    for history_rows in histories:
        for _, affected, replacement in history_rows:
            if not re.fullmatch(rf"`claude-{src.SLUG}`", replacement):
                continue
            for model in announced_ids(affected):
                if (model, "/model_id") in result.facts:
                    result.put(model, "/published/api_replacements", [literal(replacement)])
    # Pre-4.6 display names can be joined to the dated IDs from this table
    # only when exactly one published snapshot matches the name.
    candidates = {}
    for model, *_ in rows:
        match = re.fullmatch(r"claude-(?:(\d)-(\d)-([a-z]+)|([a-z]+)-(\d)(?:-(\d))?)(?:-\d{8})?", model)
        if match:
            major, minor, family = match.groups()[:3] if match[1] else (match[5], match[6], match[4])
            name = f"Claude {family.title()} {major}" + (f".{minor}" if minor else "")
            candidates.setdefault(name, []).append(model)
    result.names = {name: models[0] for name, models in candidates.items() if len(models) == 1}
    return result


def claude_prices(text, names):
    result = Claims(gaps=[("Only the Claude API base model table and prompt-cache durations are collected "
                           "(other modes, geography, tool fees and other platforms omitted)")])
    require("All prices are in USD" in text, "Claude price currency missing")
    block = section(text, "Model pricing")
    rows = table(block, "Model", "Base input tokens", "5m cache writes",
                 "1h cache writes", "Cache hits and refreshes", "Output tokens")
    unique([row[0] for row in rows], "duplicate Claude price rows")
    annotations = dict(re.findall(r"^\*?<sup>([1-9][0-9]*) ([^\n<]+)</sup>\*? *$",
                                  block, re.MULTILINE))

    def rate(value, field):
        note = re.search(r"<sup>([1-9][0-9]*)</sup>$", value)
        if note:
            explanation = annotations.get(note[1], "")
            known = (field == "cache_read" and re.fullmatch(
                r"Cache hits and refreshes on .+ are priced at [0-9.]+x the base input price\.", explanation
            )) or (field in ("input", "output") and " is now the standard price." in explanation)
            if not known:
                result.gaps.append("Unrecognized Claude pricing annotation; affected rate left unknown")
                return None
        return price(value, anthropic=True)
    for label, inp, short, long, read, out in rows:
        name, _, qualifier = label.partition(" (")
        if name not in names:
            result.gaps.append("Claude pricing rows without an unambiguous published model ID were skipped")
            continue
        context = ""
        if qualifier.startswith("for prompts "):
            require(re.fullmatch(r"for prompts (?:up to|over) [\d,]+ tokens\)", qualifier),
                    "unknown Claude pricing tier")
            context = "; " + qualifier[:-1]
        elif qualifier and not qualifier.startswith(("[limited availability]", "[retired,")):
            result.gaps.append("A Claude pricing row with an unsupported qualifier was skipped")
            continue
        for duration, write in (("5m", short), ("1h", long)):
            scope = f"Claude API global base model table; {duration} prompt cache writes{context}"
            result.put(names[name], ("pricing", scope), price_row("anthropic-api", scope, [
                rate(value, field) for value, field in zip(
                    (inp, out, read, write), ("input", "output", "cache_read", "cache_write"))
            ]))
    require(result.facts, "no Claude prices matched published model IDs")
    return result


def claude_effort(text, names):
    result = Claims()
    rows = table(section(text, "Effort levels"), "Level", "Description", "Typical use case")
    descriptions = {literal(level): description for level, description, _ in rows}
    require(len(descriptions) == len(rows) and set(descriptions) == {"low", "medium", "high", "xhigh", "max"},
            "unexpected Claude effort levels")
    api = section(text, "API support")
    messages = re.split(r"^#### ", api, flags=re.MULTILINE)
    require(len(messages) > 1 and linked_label(messages[1].splitlines()[0]) == "Messages API",
            "missing Claude Messages API section")
    supported = table(messages[1], "Status", "Cloud platforms", "Models")
    require(len(supported) == 1 and supported[0][:2] == ("Available", "All supported platforms"),
            "unexpected Claude Messages API effort availability")
    available = {name.strip().rstrip(".") for name in linked_label(supported[0][2]).split(",")}
    higher = {}
    for level in ("max", "xhigh"):
        description = descriptions[level].partition("Available on ")[2]
        require(description, "missing Claude high-effort model list")
        higher[level] = {name.strip().removeprefix("and ").rstrip(".")
                         for name in description.split(",")}
        require(higher[level] <= available, "inconsistent Claude effort availability")
    for name in available & names.keys():
        result.put(names[name], "/reasoning_efforts", sorted(
            ["low", "medium", "high"] + [level for level, models in higher.items() if name in models]))
    require(result.facts, "no Claude effort rows matched published model IDs")
    return result


def claude_code(text, names):
    aliases = section(text, "Model aliases")
    rows = table(aliases, "Provider", "`opus`", "`sonnet`", "`haiku`")
    api = [row[1:] for row in rows if row[0] == "Anthropic API"]
    require(len(api) == 1, "expected one Claude Code Anthropic API alias row")
    result = Claims()
    for alias, target in zip(("opus", "sonnet", "haiku"), api[0]):
        model = names.get("Claude " + target)
        if model:
            result.identity(alias, "moving_alias")
            result.put(alias, "/published/claude_code_alias_target", model)
        else:
            result.gaps.append("Claude Code alias target has no unambiguous published API ID")
    require(result.facts, "no Claude Code aliases matched published model IDs")
    return result


def _prose(text):
    """Exclude displayed examples from the document's asserted facts."""
    lines = []
    fence = None
    for line in text.splitlines():
        match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence:
            if match and match[1].startswith(fence) and not match[2].strip():
                fence = None
        elif match:
            fence = match[1]
        else:
            lines.append(line)
    return "\n".join(lines)


@dataclass
class Collection:
    documents: list = default_field(default_factory=list)
    failures: list = default_field(default_factory=list)

    def read(self, provider, url, parser, fetch, *args):
        try:
            document = fetch(url)
        except src.SourceError as exc:
            self.failures.append({
                "provider": provider, "source": url, "outcome": "source_unavailable", "message": str(exc),
            })
            return Claims()
        try:
            data = document.json() if url == src.CODEX else _prose(document.markdown())
            claims = parser(data, *args)
        except src.ParseError as exc:
            self.failures.append({
                "provider": provider, "source": url, "outcome": "parse_failed", "message": str(exc),
                "retrieved_at": document.retrieved_at, "sha256": document.digest,
            })
            return Claims()
        self.documents.append((provider, document, claims))
        return claims


def _detail_jobs(collection, provider, index, template, parser, fetch):
    # Gather in index order so network completion order never affects the merge.
    def read(item):
        slug, name = item
        one = Collection()
        claims = one.read(provider, template.format(slug), parser, fetch, *([name] if name else []))
        return one, claims
    with ThreadPoolExecutor(max_workers=6) as pool:
        for one, claims in pool.map(read, index.details.items()):
            collection.documents.extend(one.documents)
            collection.failures.extend(one.failures)
            yield claims


def collect(providers, fetch=src.fetch):
    result = Collection()
    if "openai" in providers:
        index = result.read("openai", src.OPENAI_MODELS, openai_index, fetch)
        for _ in _detail_jobs(result, "openai", index, src.OPENAI + "/models/{}.md", openai_detail, fetch):
            pass
        result.read("openai", src.OPENAI_PRICES, openai_prices, fetch)
        result.read("openai", src.OPENAI_LIFECYCLE, openai_lifecycle, fetch)
        result.read("openai", src.CODEX, codex_models, fetch)
    if "anthropic" in providers:
        overview = result.read("anthropic", src.CLAUDE_MODELS, claude_overview, fetch)
        life = result.read("anthropic", src.CLAUDE_LIFECYCLE, claude_lifecycle, fetch)
        details = list(_detail_jobs(result, "anthropic", overview, src.ANTHROPIC + "/models/{}/overview.md",
                                    claude_detail, fetch))
        names = {}
        for claims in (overview, life, *details):
            for name, model in claims.names.items():
                names.setdefault(name, set()).add(model)
        for name, ids in names.items():
            if len(ids) > 1:
                result.failures.append({
                    "provider": "anthropic", "source": src.CLAUDE_MODELS, "outcome": "conflict_detected",
                    "message": "conflicting Claude ID mapping", "model_name": name, "values": sorted(ids),
                })
        names = {name: next(iter(ids)) for name, ids in names.items() if len(ids) == 1}
        result.read("anthropic", src.CLAUDE_PRICES, claude_prices, fetch, names)
        result.read("anthropic", src.CLAUDE_EFFORT, claude_effort, fetch, names)
        result.read("anthropic", src.CLAUDE_CODE, claude_code, fetch, names)
    return result
