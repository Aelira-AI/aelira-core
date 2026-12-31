"""Unit tests for OData SharePoint search encoding and Graph endpoint guards (#340)."""

import pytest

from src.api.microsoft_routes import _validate_graph_endpoint
from src.integrations.microsoft_365.onedrive import (
    GraphPathRejected,
    OneDriveIntegration,
    graph_search_term,
)


def test_graph_search_term_doubles_quotes_and_encodes_delimiters():
    encoded = graph_search_term("it's ?$top=1#x/y")
    assert encoded == "it''s%20%3F%24top%3D1%23x%2Fy"


@pytest.mark.parametrize(
    "payload",
    [
        "')/children?$top=1#",
        "foo' or 1 eq 1 --",
        "%27)/../users",
        "a\\b(c)d&e=f",
    ],
)
def test_graph_search_term_keeps_hostile_odata_payloads_inside_literal(payload):
    encoded = graph_search_term(payload)
    # Every raw quote must appear only as an OData doubled pair ('')
    assert "'" not in encoded.replace("''", "")
    # No unencoded URL/OData structural characters may survive
    for forbidden in ("?", "#", "/", "\\", "(", ")", "&", "="):
        assert forbidden not in encoded
    endpoint = f"/me/drive/search(q='{encoded}')"
    full = _validate_graph_endpoint(OneDriveIntegration.GRAPH_API_BASE, endpoint)
    assert full == f"https://graph.microsoft.com/v1.0{endpoint}"


@pytest.mark.parametrize(
    "bad_query",
    [
        "",
        "   ",
        "\t\n",
        "lesson\x00pdf",
        "lesson\r\nHost: evil.example",
        "lesson\x7f",
        "a" * 256,
    ],
)
def test_graph_search_term_rejects_blank_oversized_and_control_inputs(bad_query):
    with pytest.raises(GraphPathRejected):
        graph_search_term(bad_query)


@pytest.mark.parametrize(
    "bad_endpoint",
    [
        "",
        "me/drive/root",
        "//evil.example/v1.0/me",
        "@evil.example/me",
        "/me/drive/root\r\nX-Injected: 1",
        "/me/drive/root\x00",
        "/../beta/users",
    ],
)
def test_validate_graph_endpoint_rejects_host_escape_and_control_chars(bad_endpoint):
    with pytest.raises(GraphPathRejected):
        _validate_graph_endpoint(OneDriveIntegration.GRAPH_API_BASE, bad_endpoint)
