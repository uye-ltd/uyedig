import json
import re
from datetime import UTC, datetime

import pytest
from rich.console import Console

from uyedig import (
    AdapterError,
    ArtistIdentity,
    ArtistQuery,
    ArtistType,
    Capability,
    Dossier,
    EntityKind,
    ErrorKind,
    LabelIdentity,
    LabelQuery,
    Pass,
    Provenance,
    RecordIdentity,
    Requirement,
    SourceAccess,
    Sourced,
    SourceGroup,
    SourceInfo,
    SourceState,
    SourceStatus,
    UnresolvedQuery,
)
from uyedig.cli.render import (
    OutputFormat,
    env_variable,
    print_dossier,
    print_sources,
)


def rendered(dossier: Dossier, output: OutputFormat = OutputFormat.PRETTY) -> str:
    console = Console(record=True, width=1000)
    print_dossier(dossier, output, console)
    return console.export_text()


def test_pretty_dossier_shows_every_section_with_sources(dossier: Dossier) -> None:
    text = rendered(dossier)

    assert text.startswith("Everything but the Girl — Missing")
    sections = (
        "Identity",
        "Tags",
        "Credits",
        "Texts",
        "Relations",
        "Metrics",
        "Links",
        "Artwork",
        "Errors",
    )
    for section in sections:
        assert f"\n{section}\n" in text
    assert "remix (Todd Terry remix)" in text
    assert "Blanco y Negro, NEG84CD" in text
    assert "124.5" in text
    assert "A Minor" in text
    assert "℗ 1995 Blanco y Negro" in text
    assert "sources disagree on date: 1995 (musicbrainz) ≠ 1994 (itunes)" in text
    assert "recording genres: house — musicbrainz" in text
    assert "review · Missing · Example Weekly · A. Critic · 1995-10-01 · rating 4/5" in text
    assert "rating B+" in text
    assert "x" * 600 + "…" in text
    assert "x" * 601 not in text
    assert "remix of\n  Missing (the song this recording performs) — musicbrainz" in text
    assert "Now 32 (Various, 1995)" in text
    assert "blocked" in text
    assert "listens    3,099,604  recording" in text
    assert "4.5/10" in text
    assert "front  1000x1000  release  https://img.example/cover-1000.jpg" in text


def test_each_source_is_named_once_per_fact(dossier: Dossier) -> None:
    assert "musicbrainz, itunes" in rendered(dossier)


def test_nothing_matched(dossier: Dossier) -> None:
    empty = Dossier(
        query=UnresolvedQuery(url="https://example.org/x"),
        identity={},  # type: ignore[arg-type]
        generated_at=dossier.generated_at,
    )

    assert rendered(empty).strip() == "Nothing matched the query"


def test_untitled_artist_is_omitted(dossier: Dossier) -> None:
    identity = dossier.identity.model_copy(update={"artist": None})

    assert rendered(dossier.model_copy(update={"identity": identity})).startswith("Missing\n")


def test_json_and_markdown(dossier: Dossier) -> None:
    assert Dossier.model_validate_json(rendered(dossier, OutputFormat.JSON)) == dossier
    assert rendered(dossier, OutputFormat.MARKDOWN).startswith(
        "# Everything but the Girl — Missing",
    )


@pytest.mark.parametrize("output", list(OutputFormat))
def test_blocked_error_shows_configured_access(dossier: Dossier, output: OutputFormat) -> None:
    blocked = AdapterError(
        source="deezer",
        kind=ErrorKind.BLOCKED,
        reason="Akamai block",
        access=SourceAccess(html_transports=["httpx", "patchright"], browser_headless=False),
    )
    mixed = AdapterError(
        source="discogs",
        kind=ErrorKind.BLOCKED,
        reason="reviews: Cloudflare challenge",
        access=SourceAccess(
            api=True,
            html_transports=["httpx", "patchright"],
            browser_headless=True,
            headed_fallback=True,
        ),
    )
    missing = AdapterError(source="kexp", kind=ErrorKind.NOT_FOUND, reason="no plays")
    dossier = dossier.model_copy(update={"errors": [blocked, mixed, missing]})

    output_text = rendered(dossier, output)

    if output is OutputFormat.JSON:
        errors = json.loads(output_text)["errors"]
        assert errors[0]["access"] == {
            "api": False,
            "html_transports": ["httpx", "patchright"],
            "browser_headless": False,
            "browser_hidden": False,
            "headed_fallback": False,
        }
        assert errors[1]["access"]["api"] is True
        assert errors[1]["access"]["headed_fallback"] is True
        assert errors[2]["access"] is None
    else:
        assert "HTML (httpx → patchright [headed])" in output_text
        assert "API (httpx); HTML (httpx → patchright [headless → headed])" in output_text
        assert "no plays" in output_text
        if output is OutputFormat.MARKDOWN:
            assert "| Source | Problem | Reason | Access |" in output_text


INFOS = [
    SourceInfo(
        source="musicbrainz",
        group=SourceGroup.CORE,
        default=True,
        pass_=Pass.IDENTITY,
        capabilities=[Capability.IDENTITY, Capability.LINKS],
        kinds=[EntityKind.ALBUM, EntityKind.TRACK],
        requires=[],
        status=SourceStatus(source="musicbrainz", state=SourceState.READY),
        access=SourceAccess(),
    ),
    SourceInfo(
        source="lastfm",
        group=SourceGroup.CORE,
        default=True,
        pass_=Pass.ENRICH,
        capabilities=[Capability.TAGS],
        kinds=[EntityKind.TRACK],
        requires=[Requirement(setting="sources.lastfm.api_key", purpose="every lookup")],
        status=SourceStatus(source="lastfm", state=SourceState.MISSING_CREDENTIAL, detail="x"),
        access=SourceAccess(api=True),
    ),
    SourceInfo(
        source="bandcamp",
        group=SourceGroup.CORE,
        default=True,
        pass_=Pass.ENRICH,
        capabilities=[],
        kinds=[],
        requires=[],
        status=SourceStatus(
            source="bandcamp",
            state=SourceState.MISSING_EXTRA,
            detail="uyedig[browser]",
        ),
        access=SourceAccess(
            api=True,
            html_transports=["httpx", "patchright", "nodriver"],
            browser_headless=False,
        ),
    ),
    SourceInfo(
        source="itunes",
        group=SourceGroup.CORE,
        default=False,
        pass_=Pass.ENRICH,
        capabilities=[],
        kinds=[],
        requires=[],
        status=SourceStatus(source="itunes", state=SourceState.DISABLED),
        access=SourceAccess(),
    ),
]


@pytest.mark.parametrize("output", list(OutputFormat))
def test_sources(output: OutputFormat) -> None:
    console = Console(record=True, width=200)

    print_sources(INFOS, output, console)
    text = console.export_text()

    if output is OutputFormat.JSON:
        assert [row["source"] for row in json.loads(text)] == [
            "musicbrainz",
            "lastfm",
            "bandcamp",
            "itunes",
        ]
        assert {(row["group"], row["default"]) for row in json.loads(text)} == {
            ("core", True),
            ("core", False),
        }
        access = json.loads(text)[2]["access"]
        assert access["html_transports"] == ["httpx", "patchright", "nodriver"]
        assert access["browser_headless"] is False
        assert json.loads(text)[0]["kinds"] == ["album", "track"]
    else:
        assert "missing UYEDIG_SOURCES__LASTFM__API_KEY" in text
        assert "missing extra: uyedig[browser]" in text
        assert "disabled" in text
        assert "identity, links" in text
        assert "album, track" in text
        assert "core" in text
        assert "yes" in text
        assert "API (httpx); HTML (httpx → patchright [headed] → nodriver [headed])" in text


def test_pretty_dossier_prints_markup_and_emoji_codes_literally(
    dossier: Dossier,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COLUMNS", "200")
    identity = dossier.identity
    assert isinstance(identity, RecordIdentity)
    assert identity.title is not None
    title = identity.title.model_copy(update={"value": "Song [live at wembley]"})
    identity = identity.model_copy(update={"title": title})
    credit = dossier.credits[0].model_copy(update={"name": "DJ :fire:"})
    error = AdapterError(source="kexp", kind=ErrorKind.NOT_FOUND, reason="bad [/scrape] tag")
    update = {"identity": identity, "credits": [credit], "errors": [error]}

    print_dossier(dossier.model_copy(update=update), OutputFormat.PRETTY)

    text = capsys.readouterr().out
    assert re.search(r"title +Song \[live at wembley\]", text)
    assert "DJ :fire:" in text
    assert "bad [/scrape] tag" in text


def test_env_variable() -> None:
    assert env_variable("sources.discogs.token") == "UYEDIG_SOURCES__DISCOGS__TOKEN"


def test_pretty_artist_and_label_dossiers() -> None:
    musicbrainz = [Provenance(source="musicbrainz")]
    artist = Dossier(
        query=ArtistQuery(name="Aphex Twin"),
        identity=ArtistIdentity(
            name=Sourced(value="Aphex Twin", sources=musicbrainz),
            type=Sourced(value=ArtistType.PERSON, sources=musicbrainz),
            end=Sourced(value="2100", sources=musicbrainz),
        ),
        generated_at=datetime(2026, 11, 12, tzinfo=UTC),
    )
    label = Dossier(
        query=LabelQuery(name="Warp"),
        identity=LabelIdentity(),
        errors=[
            AdapterError(
                source="uyedig",
                kind=ErrorKind.UNSUPPORTED,
                reason="no selected source looks up a record of kind label",
            ),
        ],
        generated_at=datetime(2026, 11, 12, tzinfo=UTC),
    )

    artist_text = rendered(artist)
    label_text = rendered(label)

    assert artist_text.startswith("Aphex Twin\n")
    for row in ("kind  artist", "name  Aphex Twin  musicbrainz", "type  person", "end   2100"):
        assert row in artist_text
    assert label_text.startswith("Nothing matched the query")
    assert "uyedig  unsupported  no selected source looks up a record of kind label" in label_text
