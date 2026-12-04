"""Model weights come from a pinned local file, never from the network."""

import hashlib

import pytest

pytestmark = pytest.mark.unit


@pytest.fixture()
def nn(monkeypatch, tmp_path):
    nn = pytest.importorskip("nn_engine")
    monkeypatch.delenv("MODEL_WEIGHTS", raising=False)
    monkeypatch.setattr(nn, "WEIGHTS_DIR", str(tmp_path / "models"))
    monkeypatch.setattr(nn.torch.hub, "get_dir", lambda: str(tmp_path / "hub"))
    return nn


def _write(nn, monkeypatch, path, data=b"weights"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    monkeypatch.setattr(nn, "WEIGHTS_SHA256", hashlib.sha256(b"weights").hexdigest())
    return str(path)


def test_missing_file_says_where_it_looked(nn, tmp_path):
    with pytest.raises(nn.WeightsError) as e:
        nn.find_weights()
    assert str(tmp_path / "models") in str(e.value)
    assert "MODEL_WEIGHTS" in str(e.value)


def test_missing_file_never_downloads(nn, monkeypatch):
    def no_network(*a, **k):
        raise AssertionError("tried to download the weights")
    monkeypatch.setattr(nn.torch.hub, "load_state_dict_from_url", no_network)
    monkeypatch.setattr(nn.torch.hub, "download_url_to_file", no_network)
    with pytest.raises(nn.WeightsError):
        nn._MultiScaleExtractor()


def test_models_dir_wins_over_download_cache(nn, monkeypatch, tmp_path):
    cached = _write(nn, monkeypatch, tmp_path / "hub" / "checkpoints" / nn.WEIGHTS_FILE)
    assert nn.find_weights() == cached
    local = _write(nn, monkeypatch, tmp_path / "models" / nn.WEIGHTS_FILE)
    assert nn.find_weights() == local


def test_explicit_path_is_the_only_place_looked_at(nn, monkeypatch, tmp_path):
    _write(nn, monkeypatch, tmp_path / "models" / nn.WEIGHTS_FILE)
    monkeypatch.setenv("MODEL_WEIGHTS", str(tmp_path / "elsewhere.pth"))
    with pytest.raises(nn.WeightsError):
        nn.find_weights()
    explicit = _write(nn, monkeypatch, tmp_path / "elsewhere.pth")
    assert nn.find_weights() == explicit


def test_wrong_file_is_rejected(nn, monkeypatch, tmp_path):
    _write(nn, monkeypatch, tmp_path / "models" / nn.WEIGHTS_FILE, b"something else")
    with pytest.raises(nn.WeightsError, match="SHA-256"):
        nn.find_weights()


def test_healthz_reports_bad_weights(client, monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module, "NN_WEIGHTS_ERROR", "missing")
    resp = client.get("/healthz")
    assert resp.status_code == 503
    assert resp.get_json()["nn_weights"] == "missing or invalid"
