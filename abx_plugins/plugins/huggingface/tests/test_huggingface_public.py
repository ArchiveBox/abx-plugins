# ci-environment: provider-public
from pathlib import Path

from abx_plugins.plugins.base.social_testing import capture_public


def test_huggingface_capture(tmp_path):
    result = capture_public(Path(__file__).resolve().parents[1], tmp_path)
    assert result["name"] == "openai/whisper-large-v3"
    assert result["license"] and len(result["version"]) >= 40
    assert any(f["name"] == "config.json" for f in result["hasPart"])
    assert "Whisper" in (tmp_path / "huggingface/README.md").read_text()
    assert not list((tmp_path / "huggingface").glob("*.safetensors"))


def test_dataset_card(tmp_path):
    result = capture_public(
        Path(__file__).resolve().parents[1],
        tmp_path,
        "https://huggingface.co/datasets/stanfordnlp/imdb",
        filename="Dataset.jsonld",
    )
    assert result["@type"] == "Dataset"
    assert result["name"] == "stanfordnlp/imdb"
    assert "sentiment" in result["text"].lower()
    assert not list((tmp_path / "huggingface").rglob("*.parquet"))
