"""Streaming byte-limit and cleanup tests for generate_image_alt_text (#164)."""

import gzip
from pathlib import Path
import socket
import sys
import tempfile
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))


@pytest.fixture(scope="session", autouse=True)
def setup_test_database():
    yield


class _ChunkedResponseStream:
    """Simulated TCP stream that yields HTTP response in chunks and counts reads."""

    def __init__(self, chunks: list[bytes]):
        self._chunks = list(chunks)
        self.read_calls = 0
        self.closed = False

    async def read(self, max_bytes, timeout=None):
        self.read_calls += 1
        if not self._chunks:
            return b""
        return self._chunks.pop(0)

    async def write(self, buffer, timeout=None):
        pass

    async def aclose(self):
        self.closed = True

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        return self

    def get_extra_info(self, info):
        return None


def _public_dns(*_args, **_kwargs):
    return [
        (
            socket.AF_INET,
            socket.SOCK_STREAM,
            socket.IPPROTO_TCP,
            "",
            ("93.184.216.34", 80),
        )
    ]


def _patch_network(monkeypatch, stream):
    from src.utils import public_http

    network = AsyncMock()
    network.connect_tcp.return_value = stream
    monkeypatch.setattr(public_http, "AutoBackend", lambda: network)
    monkeypatch.setattr(public_http.socket, "getaddrinfo", _public_dns)
    return network


def _track_temp_files(monkeypatch, tmp_path):
    created: list[Path] = []
    real_ntf = tempfile.NamedTemporaryFile

    def _recording_ntf(*args, **kwargs):
        kwargs["dir"] = str(tmp_path)
        handle = real_ntf(*args, **kwargs)
        created.append(Path(handle.name))
        return handle

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", _recording_ntf)
    return created


@pytest.mark.asyncio
async def test_valid_streamed_image_passes_and_cleans_temp_file(monkeypatch, tmp_path):
    from src.api import main
    from src.education import image_alt_text

    body = b"\x89PNG\r\n\x1a\n" + b"a" * 128
    stream = _ChunkedResponseStream(
        [
            f"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\nContent-Length: {len(body)}\r\n\r\n".encode()
            + body[:32],
            body[32:],
        ]
    )
    _patch_network(monkeypatch, stream)
    created = _track_temp_files(monkeypatch, tmp_path)

    class _Generator:
        def __init__(self, lms_client=None):
            pass

        async def generate_alt_text(self, image_path, **kwargs):
            assert Path(image_path).read_bytes() == body
            return {"success": True, "alt_text": "Diagram of a cell"}

    monkeypatch.setattr(image_alt_text, "ImageAltTextGenerator", _Generator)
    result = await main.generate_image_alt_text(
        '<img src="http://images.example/cell.png">'
    )

    assert result == {"success": True, "alt_text": "Diagram of a cell"}
    assert len(created) == 1
    assert not created[0].exists()


@pytest.mark.asyncio
async def test_oversized_content_length_rejected_before_body_read(
    monkeypatch, tmp_path
):
    from src.api import main

    monkeypatch.setattr(main, "MAX_REMOTE_IMAGE_BYTES", 1024)
    stream = _ChunkedResponseStream(
        [
            b"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\nContent-Length: 999999\r\n\r\n",
            b"\x89PNG\r\n\x1a\n" + b"x" * 2048,
        ]
    )
    _patch_network(monkeypatch, stream)
    created = _track_temp_files(monkeypatch, tmp_path)

    result = await main.generate_image_alt_text(
        '<img src="http://images.example/huge.png">'
    )

    assert result is None
    assert created == []
    assert stream.read_calls == 1


@pytest.mark.asyncio
async def test_absent_content_length_oversized_chunked_body_aborts_and_cleans_up(
    monkeypatch, tmp_path
):
    from src.api import main

    monkeypatch.setattr(main, "MAX_REMOTE_IMAGE_BYTES", 256)
    monkeypatch.setattr(main, "_REMOTE_IMAGE_CHUNK_BYTES", 64)

    def _chunk(payload: bytes) -> bytes:
        return f"{len(payload):x}\r\n".encode() + payload + b"\r\n"

    chunks = [
        b"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\nTransfer-Encoding: chunked\r\n\r\n"
        + _chunk(b"\x89PNG\r\n\x1a\n" + b"a" * 120),
        _chunk(b"b" * 120),
        _chunk(b"c" * 120),
        _chunk(b"d" * 120),
        b"0\r\n\r\n",
    ]
    stream = _ChunkedResponseStream(chunks)
    _patch_network(monkeypatch, stream)
    created = _track_temp_files(monkeypatch, tmp_path)

    result = await main.generate_image_alt_text(
        '<img src="http://images.example/chunked.png">'
    )

    assert result is None
    assert stream.read_calls < len(chunks)
    assert all(not p.exists() for p in created)


@pytest.mark.asyncio
async def test_misleading_small_content_length_and_gzip_bomb_aborts_and_cleans_up(
    monkeypatch, tmp_path
):
    from src.api import main

    monkeypatch.setattr(main, "MAX_REMOTE_IMAGE_BYTES", 512)
    monkeypatch.setattr(main, "_REMOTE_IMAGE_CHUNK_BYTES", 128)

    raw_payload = b"\x89PNG\r\n\x1a\n" + (b"Z" * 16_384)
    compressed = gzip.compress(raw_payload)
    assert len(compressed) < 512  # Compressed wire size is under the byte limit!

    stream = _ChunkedResponseStream(
        [
            f"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\nContent-Encoding: gzip\r\nContent-Length: {len(compressed)}\r\n\r\n".encode()
            + compressed
        ]
    )
    _patch_network(monkeypatch, stream)
    created = _track_temp_files(monkeypatch, tmp_path)

    result = await main.generate_image_alt_text(
        '<img src="http://images.example/bomb.png">'
    )

    assert result is None
    assert all(not p.exists() for p in created)


@pytest.mark.asyncio
async def test_non_image_payload_refused_and_cleaned_up(monkeypatch, tmp_path):
    from src.api import main

    body = b"<html><body>Not an image at all</body></html>"
    stream = _ChunkedResponseStream(
        [
            f"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\nContent-Length: {len(body)}\r\n\r\n".encode()
            + body
        ]
    )
    _patch_network(monkeypatch, stream)
    created = _track_temp_files(monkeypatch, tmp_path)

    result = await main.generate_image_alt_text(
        '<img src="http://images.example/not-image.png">'
    )

    assert result is None
    assert all(not p.exists() for p in created)
