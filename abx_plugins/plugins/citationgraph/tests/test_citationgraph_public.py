# ci-environment: provider-public
import json

from abx_plugins.plugins.citationgraph.tests.test_citationgraph import NIST, capture


def test_cache_uses_discovered_papers_only_for_article_keys(tmp_path):
    from abx_plugins.plugins.base.download_cache import cached_snapshot_dirs
    from abx_plugins.plugins.citationgraph import download_cache

    doi = "https://doi.org/10.1109/focs.2017.78"
    config = {
        "PLUGIN_CACHE_DIR": str(tmp_path / "cache"),
        "CITATIONGRAPH_ENABLED": True,
        "CITATIONGRAPH_CACHE_TTL": -1,
        "CITATIONGRAPH_INCLUDE_REFERENCES": False,
    }
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    env = {
        name: json.dumps(value) if not isinstance(value, str) else value
        for name, value in config.items()
    }
    env["DATA_DIR"] = str(tmp_path)
    assert capture(first, doi, **env)[-1]["status"] == "succeeded"
    providers = {"citationgraph": download_cache}
    assert list(cached_snapshot_dirs(config, doi, providers)) == ["first"]
    env["CACHE_CANDIDATES"] = json.dumps([{"snapdir": "first", "url": doi}])
    assert capture(second, doi, **env)[-1]["status"] == "succeeded"
    result = "citationgraph/ScholarlyArticle.jsonld"
    assert (second / result).read_bytes() == (first / result).read_bytes()
    # Reuse must not move the cache timestamp or chain to another copy.
    assert list(cached_snapshot_dirs(config, doi, providers)) == ["first"]
    for change in (
        {"CITATIONGRAPH_ENABLED": False},
        {"CITATIONGRAPH_CACHE_TTL": 0},
        {"CITATIONGRAPH_INCLUDE_REFERENCES": True},
    ):
        assert not list(cached_snapshot_dirs(config | change, doi, providers))
    assert not download_cache.cache_key(config, "https://www.nist.gov/jres")[0]


def test_crossref_references_and_opencitations_citing_papers(tmp_path):
    doi = "https://doi.org/10.1109/focs.2017.78"
    records = capture(tmp_path, doi)
    assert records[-1]["status"] == "succeeded"
    graph = json.loads(
        (tmp_path / "citationgraph/ScholarlyArticle.jsonld").read_text(),
    )
    assert not (tmp_path / "citationgraph/works.json").exists()
    assert graph["@context"] == "https://schema.org"
    paper = graph["@graph"][0]
    assert paper["@type"] == "ScholarlyArticle"
    assert paper["@id"] == paper["url"] == paper["identifier"] == doi
    assert paper["mainEntityOfPage"]["@id"] == doi
    assert paper["headline"] and paper["datePublished"].startswith("2017")
    assert "FOCS" in paper["isPartOf"]["name"]
    assert paper["description"] and paper["keywords"]
    assert any(row.get("startTime") for row in paper["interactionStatistic"])
    assert [a["name"] for a in paper["author"]] == ["Chandra Chekuri", "Kent Quanrud"]
    assert (
        "image" not in paper
        and "references" not in paper
        and "abstract_inverted_index" not in paper
    )
    assert any(loc.get("contentUrl") for loc in paper["encoding"])
    nodes = {n["@id"]: n for n in graph["@graph"]}
    assert len(nodes) == len(graph["@graph"])
    outgoing = [
        ref["@id"]
        for ref in paper["citation"]
        if ref["@id"].startswith("https://doi.org/")
    ]
    incoming = [
        node["@id"]
        for node in nodes.values()
        if {"@id": doi} in node.get("citation", [])
    ]
    related = [ref["@id"] for ref in paper["http://purl.org/dc/terms/relation"]]
    for links in (outgoing, incoming, related):
        assert links and any(nodes[url].get("headline") for url in links)
        assert any(
            a.get("@id") and a["name"]
            for url in links
            for a in nodes[url].get("author", [])
        )
        assert len(links) == len(set(links))
    for links in (outgoing, incoming):
        assert all(
            url.startswith("https://doi.org/10.") and url != doi for url in links
        )
    affiliations = [
        a["affiliation"]
        for n in list(nodes.values())[1:]
        for a in n.get("author", [])
        if a.get("affiliation")
    ]
    assert affiliations and all(len(orgs) <= 3 for orgs in affiliations)
    assert all(
        org["name"]
        and org["@type"] == "Organization"
        and set(org) <= {"name", "@id", "@type", "sameAs"}
        for orgs in affiliations
        for org in orgs
    )


def test_doi_profiles_and_citation_edges(tmp_path):
    records = capture(tmp_path, NIST, CITATIONGRAPH_INCLUDE_REFERENCES="true")
    assert records[-1]["status"] == "succeeded"
    output = tmp_path / "citationgraph"
    graph = json.loads((output / "ScholarlyArticle.jsonld").read_text())
    works = [node for node in graph["@graph"] if node.get("url")]
    paper = works[0]
    assert paper["identifier"] == NIST
    assert paper["headline"].startswith("Ultraviolet Radiation Technologies")
    assert len(works) > 1
    assert {w["@id"] for w in works[1:]} <= {r["@id"] for r in paper["citation"]}
    assert any(a["name"] == "Dianne L. Poster" for a in paper["author"])
    saved = [
        json.loads(line) for line in (output / "urls.jsonl").read_text().splitlines()
    ]
    assert len(saved) == len({r["url"] for r in saved}) > 8
    assert all(r["depth"] == 3 and r["plugin"] == "citationgraph" for r in saved)
    assert {r["url"] for r in saved} == {
        r["url"] for r in records if r["type"] == "Snapshot"
    }
    assert any(
        r["source_url"] == NIST and r["title"] == "Dianne L. Poster" for r in saved
    )
    assert any(r["url"].startswith("https://orcid.org/") for r in saved)


def test_saved_paper_does_not_expand_its_bibliography_by_default(tmp_path):
    dom = tmp_path / "dom"
    dom.mkdir()
    (dom / "output.html").write_text(
        '<meta name="citation_doi" content="10.1038/s43587-021-00138-z">'
        f'<a href="{NIST}">NIST</a>',
    )
    records = capture(tmp_path, "https://www.nature.com/articles/s43587-021-00138-z")
    assert records[-1]["status"] == "succeeded"
    assert {r["source_url"] for r in records[:-1]} == {
        "https://doi.org/10.1038/s43587-021-00138-z",
    }
    assert any(
        r["url"] == "https://orcid.org/0000-0002-1736-2847" for r in records[:-1]
    )


def test_article_citations_keep_their_own_profiles(tmp_path):
    dom = tmp_path / "dom"
    dom.mkdir()
    (dom / "output.html").write_text(
        f'<a href="{NIST}">10.6028/jres.126.014</a><svg><title>(link is external)</title></svg>'
        "<p>doi:10.1038/s43587-021-00138-z<sup>1</sup></p>"
        '<script>const example = "10.1145/3727123"</script>',
    )
    records = capture(
        tmp_path,
        "https://www.nist.gov/jres",
        CITATIONGRAPH_INCLUDE_REFERENCES="true",
    )
    assert records[-1]["status"] == "succeeded"
    assert {r["source_url"] for r in records[:-1]} == {
        NIST,
        "https://doi.org/10.1038/s43587-021-00138-z",
    }
    graph = json.loads(
        (tmp_path / "citationgraph/ScholarlyArticle.jsonld").read_text(),
    )
    assert all("mainEntityOfPage" not in node for node in graph["@graph"])
    saved = [p["@id"] for p in graph["@graph"] if p.get("url")]
    assert len(saved) == 2 and set(saved) == {
        NIST,
        "https://doi.org/10.1038/s43587-021-00138-z",
    }


def test_versioned_arxiv_url_discovers_the_paper_authors(tmp_path):
    records = capture(tmp_path, "https://arxiv.org/abs/1706.03762v7")
    assert records[-1]["status"] == "succeeded"
    assert {r["source_url"] for r in records[:-1]} == {
        "https://doi.org/10.48550/arxiv.1706.03762",
    }
    assert any(
        r["url"].startswith("https://openalex.org/authors/A")
        and r["title"] == "Ashish Vaswani"
        for r in records[:-1]
    )
