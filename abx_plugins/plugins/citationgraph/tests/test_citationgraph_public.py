# ci-environment: provider-public
import json

from abx_plugins.plugins.citationgraph.tests.test_citationgraph import NIST, capture


def test_crossref_references_and_opencitations_citing_papers(tmp_path):
    doi = "https://doi.org/10.1109/focs.2017.78"
    records = capture(tmp_path, doi)
    assert records[-1]["status"] == "succeeded"
    (paper,) = json.loads((tmp_path / "citationgraph/works.json").read_text())
    post = json.loads((tmp_path / "citationgraph/citationgraph.json").read_text())
    assert post["@context"] == "https://schema.org"
    assert post["@type"] == "ScholarlyArticle"
    assert post["url"] == paper["doi"]
    assert post["headline"] == paper["title"]
    assert post["description"] == paper["abstract"]
    assert post["datePublished"] == paper["publication_date"]
    assert [a["name"] for a in post["author"]] == ["Chandra Chekuri", "Kent Quanrud"]
    assert "image" not in post and "references" not in post
    assert paper["doi"].lower() == doi
    assert paper["publication_year"] == 2017
    assert "FOCS" in paper["container-title"][0]
    assert paper["abstract"] and paper["topics"] and paper["counts_by_year"]
    assert any(loc["pdf_url"] for loc in paper["locations"])
    assert "abstract_inverted_index" not in paper
    assert paper["references"] and paper["citations"]
    for field in ("references", "citations", "related_works"):
        assert any(paper["reference_titles"].get(url) for url in paper[field])
        assert any(
            author.get("id") and author["display_name"]
            for url in paper[field]
            for author in paper["reference_authors"].get(url, [])
        )
    affiliations = [
        places
        for byline in paper["reference_authors"].values()
        for author in byline
        if (places := author.get("institutions"))
    ]
    assert affiliations and all(len(places) <= 3 for places in affiliations)
    assert all(
        org["display_name"] and set(org) <= {"id", "display_name"}
        for places in affiliations
        for org in places
    )
    for links in (paper["references"], paper["citations"]):
        assert len(links) == len(set(links))
        assert all(
            url.startswith("https://doi.org/10.") and url != doi for url in links
        )


def test_doi_profiles_and_citation_edges(tmp_path):
    records = capture(tmp_path, NIST, CITATIONGRAPH_INCLUDE_REFERENCES="true")
    assert records[-1]["status"] == "succeeded"
    output = tmp_path / "citationgraph"
    works = json.loads((output / "works.json").read_text())
    paper = works[0]
    assert paper["doi"] == NIST
    assert paper["title"].startswith("Ultraviolet Radiation Technologies")
    assert len(works) > 1
    assert {w["id"] for w in works[1:]} <= set(paper["referenced_works"])
    assert any(
        a["author"]["display_name"] == "Dianne L. Poster" for a in paper["authorships"]
    )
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
    assert len(json.loads((tmp_path / "citationgraph/works.json").read_text())) == 2
    assert not (tmp_path / "citationgraph/citationgraph.json").exists()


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
