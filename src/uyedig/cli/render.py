import json
from collections.abc import Iterable, Sequence
from enum import StrEnum

from rich.console import Console, Group
from rich.table import Table
from rich.text import Text

from uyedig import (
    Dossier,
    ErrorKind,
    Provenance,
    RecordIdentity,
    Relation,
    RelationKind,
    Sourced,
    SourceInfo,
    SourceState,
    Tag,
)
from uyedig.cli.markdown import to_markdown
from uyedig.cli.text import (
    access_label,
    identity_title,
    image_size,
    name_fields,
    number,
    rating,
    relation_details,
    version_text,
)

# Longest text body shown in the terminal; JSON and Markdown keep the whole text.
_TEXT_LIMIT = 600


class OutputFormat(StrEnum):
    """How the command prints its result."""

    PRETTY = "pretty"
    JSON = "json"
    MARKDOWN = "markdown"


def env_variable(setting: str) -> str:
    """Name the environment variable of a setting path such as 'lastfm.api_key'."""
    return "UYEDIG_" + setting.upper().replace(".", "__")


def _sources(provenances: Iterable[Provenance]) -> Text:
    """Name each source once, linked to the first page it was found on."""
    first_urls: dict[str, str | None] = {}
    for provenance in provenances:
        if first_urls.get(provenance.source) is None:
            first_urls[provenance.source] = provenance.url
    text = Text(style="dim")
    for index, (source, url) in enumerate(first_urls.items()):
        if index:
            text.append(", ")
        text.append(source, style=f"link {url}" if url else "")
    return text


def new_console() -> Console:
    """Build a console that prints facts literally: they are data, not markup or emoji codes."""
    return Console(markup=False, emoji=False)


def new_table(*columns: str) -> Table:
    """Build the borderless table that the renderers share."""
    table = Table(show_edge=False, box=None, pad_edge=False, expand=False)
    for column in columns:
        table.add_column(column, overflow="fold")
    return table


def _heading(title: str) -> Text:
    return Text(f"\n{title}", style="bold underline")


def _sourced(value: Sourced[str]) -> tuple[str, Text]:
    return value.value, _sources(value.sources)


def _identity_rows(dossier: Dossier) -> list[tuple[str, str, Text]]:
    identity = dossier.identity
    rows: list[tuple[str, str, Text]] = []
    if identity.kind is not None:
        rows.append(("kind", identity.kind.value, Text()))
    if isinstance(identity, RecordIdentity):
        rows += _record_rows(identity)
    else:
        rows += [(name, *_sourced(value)) for name, value in name_fields(identity)]
    rows += [(e.kind.value, e.value, _sources(e.sources)) for e in identity.external_ids]
    return rows


def _record_rows(identity: RecordIdentity) -> list[tuple[str, str, Text]]:
    named = (("artist", identity.artist), ("title", identity.title))
    rows = [(name, *_sourced(value)) for name, value in named if value is not None]

    rows.append(("version", version_text(identity.version), Text()))
    if identity.date is not None:
        rows.append(("date", *_sourced(identity.date)))
    if identity.bpm is not None:
        rows.append(("BPM", f"{identity.bpm.value:g}", _sources(identity.bpm.sources)))
    if identity.key is not None:
        rows.append(("key", *_sourced(identity.key)))

    for ref in identity.labels:
        name = f"{ref.name}, {ref.catalog_number}" if ref.catalog_number else ref.name
        rows.append(("label", name, _sources(ref.sources)))
    rows += [("ISRC", *_sourced(isrc)) for isrc in identity.isrcs]
    rows += [("UPC", *_sourced(upc)) for upc in identity.upcs]
    rows += [("copyright", *_sourced(line)) for line in identity.copyrights]
    return rows


def _discrepancy(field: str, values: Sequence[Sourced[str]]) -> Text:
    line = Text(f"sources disagree on {field}: ", style="bold yellow")
    for index, value in enumerate(values):
        if index:
            line.append(" ≠ ", style="yellow")
        line.append(value.value, style="yellow")
        line.append(" (")
        line.append_text(_sources(value.sources))
        line.append(")")
    return line


def _identity(dossier: Dossier) -> list[Text | Table]:
    table = new_table("", "", "")
    for row in _identity_rows(dossier):
        table.add_row(*row)
    parts: list[Text | Table] = [_heading("Identity"), table]
    parts += [_discrepancy(d.field, d.values) for d in dossier.identity.discrepancies]
    return parts


def _tags(dossier: Dossier) -> list[Text | Table]:
    """One wrapped line per scope and kind, strongest first, with the sources of the line."""
    groups: dict[tuple[str, str, str], list[Tag]] = {}
    for tag in dossier.tags:
        groups.setdefault((tag.scope.value, tag.kind.value, tag.context_url or ""), []).append(tag)

    parts: list[Text | Table] = [_heading("Tags")]
    for (scope, kind, context_url), tags in groups.items():
        context = f" (episode: {context_url})" if context_url else ""
        line = Text(f"{scope.replace('_', ' ')} {kind}s{context}: ", style="bold")
        ordered = sorted(tags, key=lambda tag: -(tag.weight or 0.0))
        line.append(", ".join(tag.name for tag in ordered), style="not bold")
        line.append(" — ")
        line.append_text(_sources(source for tag in ordered for source in tag.sources))
        parts.append(line)
    return parts


def _credits(dossier: Dossier) -> list[Text | Table]:
    table = new_table("role", "name", "detail", "sources")
    for credit in dossier.credits:
        table.add_row(credit.role, credit.name, credit.detail or "", _sources(credit.sources))
    return [_heading("Credits"), table]


def _texts(dossier: Dossier) -> list[Text | Table]:
    parts: list[Text | Table] = [_heading("Texts")]
    for text in dossier.texts:
        header = Text(text.kind.value, style="bold")
        details = [text.title, text.publication, text.author, text.date]
        if score := rating(text.rating):
            details.append(f"rating {score}")
        header.append(" · " + " · ".join(d for d in details if d) if any(details) else "")
        header.append(" — ")
        header.append_text(_sources(text.sources))
        parts.append(header)
        if text.body.strip():
            body = (
                text.body
                if text.kind.value == "lyrics" or len(text.body) <= _TEXT_LIMIT
                else text.body[:_TEXT_LIMIT] + "…"
            )
            parts.append(Text(body))
    return parts


def _relation_line(relation: Relation) -> Text:
    target = relation.target
    line = Text("  ")
    line.append(target.name, style=f"link {target.url}" if target.url else "")
    details = [d for d in (target.artist, target.date) if d] + relation_details(relation)
    if details:
        line.append(f" ({', '.join(details)})")
    line.append(" — ")
    line.append_text(_sources(relation.sources))
    return line


def _relations(dossier: Dossier) -> list[Text | Table]:
    parts: list[Text | Table] = [_heading("Relations")]
    for kind in RelationKind:
        group = [relation for relation in dossier.relations if relation.kind is kind]
        if group:
            parts.append(Text(kind.value.replace("_", " "), style="bold"))
            parts += [_relation_line(relation) for relation in group]
    return parts


def _metrics(dossier: Dossier) -> list[Text | Table]:
    table = new_table("metric", "value", "scope", "sources")
    for metric in dossier.metrics:
        scale = f"/{number(metric.scale, grouped=True)}" if metric.scale is not None else ""
        table.add_row(
            metric.kind.value,
            f"{number(metric.value, grouped=True)}{scale}",
            metric.scope.value.replace("_", " "),
            _sources(metric.sources),
        )
    return [_heading("Metrics"), table]


def _links(dossier: Dossier) -> list[Text | Table]:
    table = new_table("service", "target", "url", "sources")
    for link in dossier.links:
        table.add_row(
            link.service,
            link.target.value,
            Text(link.url, style=f"link {link.url}"),
            _sources(link.sources),
        )
    return [_heading("Links"), table]


def _artwork(dossier: Dossier) -> list[Text | Table]:
    table = new_table("kind", "size", "scope", "url", "sources")
    for image in dossier.artwork:
        table.add_row(
            image.kind.value,
            image_size(image.width, image.height),
            image.scope.value.replace("_", " "),
            Text(image.url, style=f"link {image.url}"),
            _sources(image.sources),
        )
    return [_heading("Artwork"), table]


def _review_links(dossier: Dossier) -> list[Text | Table]:
    table = new_table("publication", "url", "sources")
    for link in dossier.review_links:
        table.add_row(
            link.publication or "Review",
            Text(link.url, style=f"link {link.url}"),
            _sources(link.sources),
        )
    return [_heading("Review links"), table]


def _errors(dossier: Dossier) -> list[Text | Table]:
    table = new_table("source", "problem", "reason", "access")
    for error in dossier.errors:
        table.add_row(
            error.source,
            Text(error.kind.value, style="red"),
            error.reason,
            Text(access_label(error.access))
            if error.kind is ErrorKind.BLOCKED and error.access
            else "",
        )
    return [_heading("Errors"), table]


def pretty_dossier(dossier: Dossier) -> Group:
    """Lay the dossier out as terminal sections; every fact shows its sources."""
    heading = identity_title(dossier.identity)
    if heading is not None:
        title = Text(heading, style="bold")
    else:
        title = Text("Nothing matched the query", style="bold red")

    parts: list[Text | Table] = [title]
    if dossier.found:
        parts += _identity(dossier)

    sections = (
        (dossier.tags, _tags),
        (dossier.credits, _credits),
        (dossier.texts, _texts),
        (dossier.relations, _relations),
        (dossier.metrics, _metrics),
        (dossier.links, _links),
        (dossier.artwork, _artwork),
        (dossier.review_links, _review_links),
        (dossier.errors, _errors),
    )
    for items, section in sections:
        if items:
            parts += section(dossier)
    return Group(*parts)


def print_dossier(dossier: Dossier, output: OutputFormat, console: Console | None = None) -> None:
    """Print a dossier as rich text, JSON, or Markdown."""
    console = console or new_console()
    if output is OutputFormat.JSON:
        console.out(dossier.model_dump_json(indent=2), highlight=False)
    elif output is OutputFormat.MARKDOWN:
        console.out(to_markdown(dossier), highlight=False)
    else:
        console.print(pretty_dossier(dossier))


def _status(info: SourceInfo) -> Text:
    status = info.status
    if status.state is SourceState.READY:
        if status.detail and info.requires:
            wanted = ", ".join(f"{env_variable(r.setting)} for {r.purpose}" for r in info.requires)
            return Text(f"ready; set {wanted}", style="green")
        return Text("ready", style="green")
    if status.state is SourceState.MISSING_CREDENTIAL and info.requires:
        names = ", ".join(env_variable(r.setting) for r in info.requires)
        return Text(f"missing {names}", style="yellow")
    detail = f": {status.detail}" if status.detail else ""
    return Text(f"{status.state.value.replace('_', ' ')}{detail}", style="yellow")


def _default(info: SourceInfo) -> str:
    return "yes" if info.default else ""


def _capabilities(info: SourceInfo) -> str:
    return ", ".join(capability.value for capability in info.capabilities)


def _kinds(info: SourceInfo) -> str:
    return ", ".join(kind.value for kind in info.kinds)


def print_sources(
    infos: Sequence[SourceInfo],
    output: OutputFormat,
    console: Console | None = None,
) -> None:
    """Print sources with their access methods, record kinds, capabilities, and status."""
    console = console or new_console()
    if output is OutputFormat.JSON:
        payload = [info.model_dump(mode="json") for info in infos]
        console.out(json.dumps(payload, indent=2), highlight=False)
        return

    if output is OutputFormat.MARKDOWN:
        lines = [
            "| Source | Group | Default | Pass | Access | Kinds | Contributes | Status |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for info in infos:
            cells = (
                info.source,
                info.group.value,
                _default(info),
                info.pass_.value,
                access_label(info.access),
                _kinds(info),
                _capabilities(info),
                _status(info).plain,
            )
            lines.append(f"| {' | '.join(cells)} |")
        console.out("\n".join(lines), highlight=False)
        return

    table = new_table(
        "source",
        "group",
        "default",
        "pass",
        "access",
        "kinds",
        "contributes",
        "status",
    )
    for info in infos:
        table.add_row(
            info.source,
            info.group.value,
            _default(info),
            info.pass_.value,
            Text(access_label(info.access)),
            _kinds(info),
            _capabilities(info),
            _status(info),
        )
    console.print(table)
