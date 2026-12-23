from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from uyedig import (
    ArtworkKind,
    Rating,
    Scope,
)
from uyedig.core import (
    AlbumQuery,
    EntityKind,
    LookupContext,
    RecordCandidate,
    SourceError,
)
from uyedig.sources import LookupConfig
from uyedig.sources._http import HttpResources, Request, Response, ResponseCache, cache_key
from uyedig.sources.adapters.allmusic import AllMusicAdapter

ALLMUSIC_PAGES = Path(__file__).resolve().parents[3] / "fixtures" / "allmusic" / "pages"


def test_allmusic_real_page_structure() -> None:
    adapter = object.__new__(AllMusicAdapter)
    hits = adapter.search_hits(
        (ALLMUSIC_PAGES / "search_ok_computer.html").read_bytes(),
        "https://www.allmusic.com/search/albums/OK%20Computer",
    )
    result = adapter.read_page(
        (ALLMUSIC_PAGES / "ok_computer.html").read_bytes(),
        "https://www.allmusic.com/album/ok-computer-mw0000024289",
        None,
    )

    assert (hits[0].key.artist, hits[0].key.title) == ("Radiohead", "OK Computer")
    assert isinstance(result.candidate, RecordCandidate)
    assert (result.candidate.artist, result.candidate.title) == ("Radiohead", "OK Computer")
    assert result.texts[0].author == "Stephen Thomas Erlewine"
    assert result.texts[0].rating == Rating(value=4.5, scale=5)
    assert {tag.kind for tag in result.tags} == {"style", "mood", "theme"}
    assert result.credits


def test_allmusic_compilation_without_an_artist_link() -> None:
    html = b"""
    <h1 id="albumTitle" data-albumid="MW0003212163">
        <span class="albumTitleText">Brainfeeder X</span>
        <span id="albumArtists">Various Artists</span>
    </h1>
    <div class="artist-name">Recommended Artist</div>
    """
    adapter = object.__new__(AllMusicAdapter)
    url = "https://www.allmusic.com/album/brainfeeder-x-mw0003212163"
    adapter.record_page_check(html, url)
    result = adapter.read_page(html, url, None)

    assert isinstance(result.candidate, RecordCandidate)
    assert (result.candidate.artist, result.candidate.title) == ("Various Artists", "Brainfeeder X")


def test_allmusic_page_extracts_review_and_facets() -> None:
    html = b"""
    <h1 class="album-title">OK Computer</h1><div class="album-artist">Radiohead</div>
    <div class="allmusic-rating" data-rating="4.5"></div>
    <div class="review"><span class="author">Stephen Thomas Erlewine</span>
    <p>A textured guitar record.</p></div>
    <div class="styles"><a>Alternative Rock</a></div>
    <div class="moods"><a>Brooding</a></div>
    <div class="themes"><a>Alienation</a></div>
    <div class="credits"><div class="credit"><span class="name">Nigel Godrich</span>
    <span class="role">Producer</span></div></div>
    <div class="similar-albums"><a class="title" href="/album/kid-a">Kid A</a></div>
    """
    adapter = object.__new__(AllMusicAdapter)
    result = adapter.read_page(html, "https://www.allmusic.com/album/ok-computer", None)
    assert result.texts[0].body == "A textured guitar record."
    assert result.texts[0].rating == Rating(value=4.5, scale=5)
    assert {tag.kind for tag in result.tags} == {"style", "mood", "theme"}
    assert result.credits[0].name == "Nigel Godrich"
    assert result.relations[0].target.name == "Kid A"


@pytest.mark.parametrize(
    ("image", "expected"),
    [
        ("https://fastly-s3.allmusic.com/release/mr0000532687/front/400/pink-flag.jpg", True),
        ("https://fastly-s3.allmusic.com/release-covers/400/0004/675/0004675746.jpg", True),
        ("https://fastly-gce.allmusic.com/images/allmusic_facebook_share.png", False),
        ("https://fastly-gce.allmusic.com/images/no_image/album_300x300.png", False),
        ("https://fastly-s3.allmusic.com/release/mr0000532687/back/400/pink-flag.jpg", False),
        ("", False),
    ],
)
def test_allmusic_uses_only_the_albums_front_cover(image: str, expected: bool) -> None:
    html = (
        f'<meta property="og:image" content="{image}">'
        '<h1 class="album-title">Pink Flag</h1><div class="album-artist">Wire</div>'
        '<img src="https://fastly-s3.allmusic.com/release/mr0000530898/front/120/chairs.jpg">'
    ).encode()
    url = "https://www.allmusic.com/album/pink-flag-mw0000192366"
    adapter = object.__new__(AllMusicAdapter)

    result = adapter.read_page(html, url, None)

    assert bool(result.artwork) is expected
    if expected:
        [cover] = result.artwork
        assert (cover.url, cover.kind, cover.scope) == (
            image,
            ArtworkKind.FRONT,
            Scope.RELEASE_GROUP,
        )
        assert [ref.url for ref in cover.sources] == [url]


def test_unrecognized_allmusic_page_is_traced(
    traced: Callable[[str], list[dict[str, object]]],
) -> None:
    html = b"<html><title>Access check</title><body><p>Please wait</p></body></html>"
    adapter = object.__new__(AllMusicAdapter)

    with pytest.raises(SourceError, match="names no record"):
        adapter.read_page(html, "https://www.allmusic.com/album/x", None)

    [event] = traced("parse.unrecognized")
    assert event["title"] == "Access check"
    assert event["snippet"] == "Please wait"


@pytest.mark.asyncio
async def test_incomplete_allmusic_record_is_not_reused_or_cached(tmp_path: Path) -> None:
    url = "https://www.allmusic.com/album/ok-computer-mw0000024289"
    head = (
        f'<html><head><title>OK Computer</title><link rel="canonical" href="{url}"></head></html>'
    )
    complete = (ALLMUSIC_PAGES / "ok_computer.html").read_bytes()
    search = (ALLMUSIC_PAGES / "search_ok_computer.html").read_bytes()
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if str(request.url) == url:
            return httpx.Response(200, content=head.encode() if calls.count(url) < 3 else complete)
        return httpx.Response(200, content=search)

    config = LookupConfig.model_validate(
        {"http": {"escalation": []}, "sources": {"allmusic": {"rate": 10000}}}
    )
    cache = ResponseCache(tmp_path / "cache.sqlite")
    adapter = AllMusicAdapter(
        config, HttpResources(cache=cache, transport=httpx.MockTransport(handle))
    )
    key = cache_key("allmusic", Request("GET", url), ())
    await cache.put(key, Response(url, None, head.encode()), 3600)
    query = AlbumQuery(artist="Radiohead", title="OK Computer")
    context = LookupContext(query=query)
    try:
        for _ in range(2):
            with pytest.raises(SourceError, match="names no record"):
                await adapter.lookup(query, context)
        for _ in range(2):
            result = await adapter.lookup(query, context)
            assert result.candidate is not None
        cached = await cache.get(key)
        assert cached is not None
        assert cached.content == complete
    finally:
        await adapter.aclose()
        cache.close()

    assert calls == ["https://www.allmusic.com/search/albums/OK%20Computer", url, url, url]


def test_allmusic_song_url_names_a_track() -> None:
    html = b"""
    <h1 class="song-title">Airbag</h1><div class="song-artist">Radiohead</div>
    <div class="styles"><a>Alternative Rock</a></div>
    """
    adapter = object.__new__(AllMusicAdapter)

    result = adapter.read_page(html, "https://www.allmusic.com/song/airbag-mt0000000001", None)

    assert isinstance(result.candidate, RecordCandidate)
    assert result.candidate.kind is EntityKind.TRACK
    assert [tag.scope for tag in result.tags] == [Scope.RECORDING]
