"""Tests for precompressed Webapp asset delivery and gzip content-type exclusions."""

from pathlib import Path

from fastapi import FastAPI, Response
from fastapi.responses import FileResponse
from starlette.datastructures import Headers
from starlette.testclient import TestClient

from hermes_cli.web_server import _NegotiatedGZipMiddleware
from hermes_cli.web_server_dashboard import (
    _accepted_precompressed_encodings,
    _precompressed_file_response,
    _precompressed_sidecar,
)


def test_precompressed_sidecar_prefers_brotli_and_honours_q(tmp_path: Path):
    asset = tmp_path / "main.js"
    asset.write_text("console.log('asset');")
    br = tmp_path / "main.js.br"
    br.write_bytes(b"br")
    gz = tmp_path / "main.js.gz"
    gz.write_bytes(b"gz")

    assert _accepted_precompressed_encodings(Headers({"accept-encoding": "gzip, br"})) == ["br", "gzip"]
    assert _accepted_precompressed_encodings(Headers({"accept-encoding": "br;q=0, gzip"})) == ["gzip"]
    assert _accepted_precompressed_encodings(Headers({"accept-encoding": "br;q=0, gzip;q=0"})) == []

    assert _precompressed_sidecar(asset, Headers({"accept-encoding": "gzip, br"})) == (br, "br")
    assert _precompressed_sidecar(asset, Headers({"accept-encoding": "br;q=0, gzip"})) == (gz, "gzip")
    assert _precompressed_sidecar(asset, Headers({"accept-encoding": "identity"})) == (None, None)


def test_precompressed_file_response_serves_sidecar_with_original_media_type(tmp_path: Path):
    asset = tmp_path / "main.js"
    asset.write_text("console.log('asset');")
    br = tmp_path / "main.js.br"
    br.write_bytes(b"compressed")

    response = _precompressed_file_response(asset, Headers({"accept-encoding": "br"}))
    assert isinstance(response, FileResponse)
    assert Path(response.path) == br
    assert response.media_type == "text/javascript"
    assert response.headers["content-encoding"] == "br"
    assert response.headers["vary"] == "Accept-Encoding"

    plain = _precompressed_file_response(asset, Headers({"accept-encoding": "identity"}))
    assert isinstance(plain, FileResponse)
    assert Path(plain.path) == asset
    assert "content-encoding" not in plain.headers
    assert plain.headers["vary"] == "Accept-Encoding"


def test_gzip_middleware_skips_already_compressed_content_types():
    app = FastAPI()
    app.add_middleware(_NegotiatedGZipMiddleware, minimum_size=1024, compresslevel=5)

    @app.get("/image")
    def image():
        return Response(content=b"\x89PNG" + b"x" * 4096, media_type="image/png")

    @app.get("/font")
    def font():
        return Response(content=b"wOF2" + b"x" * 4096, media_type="font/woff2")

    @app.get("/text")
    def text():
        return Response(content=b"x" * 4096, media_type="text/plain")

    client = TestClient(app)
    for path, content_type in (("/image", "image/png"), ("/font", "font/woff2")):
        response = client.get(path, headers={"Accept-Encoding": "gzip"})
        assert response.status_code == 200
        assert response.headers.get("content-encoding") is None
        assert response.headers.get("content-type", "").startswith(content_type)

    compressed = client.get("/text", headers={"Accept-Encoding": "gzip"})
    assert compressed.status_code == 200
    assert compressed.headers.get("content-encoding") == "gzip"


def test_serve_css_sets_vary_for_identity_and_sidecar(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from hermes_cli.web_server_dashboard import mount_spa

    dist = tmp_path / "web_dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (dist / "index.html").write_text("<html><head></head><body>SPA</body></html>")
    (assets / "index-abc.css").write_text("body{color:red}")
    (assets / "index-abc.css.br").write_bytes(b"br")

    monkeypatch.delenv("HERMES_SERVE_HEADLESS", raising=False)
    app = FastAPI()
    app.state.web_dist = dist
    mount_spa(app)
    client = TestClient(app)

    plain = client.get("/assets/index-abc.css", headers={"Accept-Encoding": "identity"})
    assert plain.status_code == 200
    assert plain.headers["vary"] == "Accept-Encoding"

    compressed = client.get("/assets/index-abc.css", headers={"Accept-Encoding": "br"})
    assert compressed.status_code == 200
    assert compressed.headers["content-encoding"] == "br"
    assert compressed.headers["vary"] == "Accept-Encoding"
