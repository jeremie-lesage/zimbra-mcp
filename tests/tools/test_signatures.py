"""Tests for zimbra_mcp.tools.signatures."""

import copy
from unittest.mock import MagicMock

import pytest

from tests.conftest import capture_tools
from zimbra_mcp.config import ZimbraConfig
from zimbra_mcp.tools.signatures import register_signature_tools

WORK = {"id": "s1", "name": "Work", "html": "<p><b>Bob</b></p>", "text": None}
SHORT = {"id": "s2", "name": "Short", "html": None, "text": "Bob\nACME"}
OTHER = {"id": "s3", "name": "Other", "html": None, "text": "Bob"}
IDENTITY = {"zimbraPrefDefaultSignatureId": "s1", "zimbraPrefForwardReplySignatureId": "s2"}


@pytest.fixture
def client(connected_client):
    connected_client.get_signatures = MagicMock(return_value=copy.deepcopy([WORK, SHORT, OTHER]))
    connected_client.get_default_identity = MagicMock(return_value=dict(IDENTITY))
    connected_client.request = MagicMock(return_value={})
    return connected_client


@pytest.fixture
def tools(client):
    cfg = ZimbraConfig(url="https://z.test", user="u", password="p", enable_signatures=True)
    return capture_tools(register_signature_tools, client, cfg)


def _sent(client):
    client.request.assert_called_once()
    name, namespace, params = client.request.call_args.args
    assert namespace == "urn:zimbraAccount"
    return name, params["signature"]


class TestRegistration:
    @pytest.mark.parametrize("args", [(), (ZimbraConfig(url="https://z.test", user="u", password="p"),)])
    def test_read_only_by_default(self, client, args):
        tools = capture_tools(register_signature_tools, client, *args)
        assert set(tools) == {"list_signatures"}
        assert tools["list_signatures"]()["write_enabled"] is False

    def test_opt_in(self, tools):
        assert set(tools) == {"list_signatures", "create_signature", "update_signature", "delete_signature"}
        assert tools["list_signatures"]()["write_enabled"] is True

    @pytest.mark.parametrize(("value", "enabled"), [(None, False), ("false", False), ("true", True)])
    def test_env_flag(self, monkeypatch, value, enabled):
        monkeypatch.setattr("zimbra_mcp.config.load_dotenv", lambda *a, **k: None)
        monkeypatch.setenv("ZIMBRA_URL", "https://z.test/service/soap")
        monkeypatch.setenv("ZIMBRA_USER", "u@test.com")
        monkeypatch.setenv("ZIMBRA_PASSWORD", "pw")
        monkeypatch.delenv("ZIMBRA_ENABLE_SIGNATURES", raising=False)
        if value is not None:
            monkeypatch.setenv("ZIMBRA_ENABLE_SIGNATURES", value)
        assert ZimbraConfig.from_env().enable_signatures is enabled


class TestList:
    def test_names_format_and_defaults(self, tools):
        assert tools["list_signatures"]()["signatures"] == [
            {"name": "Work", "format": "html", "default": True, "reply_default": False},
            {"name": "Short", "format": "text", "default": False, "reply_default": True},
            {"name": "Other", "format": "text", "default": False, "reply_default": False},
        ]

    def test_reply_default_falls_back_to_default(self, tools, client):
        client.get_default_identity.return_value = {"zimbraPrefDefaultSignatureId": "s1"}
        assert [s["reply_default"] for s in tools["list_signatures"]()["signatures"]] == [True, False, False]

    def test_content_on_request(self, tools):
        first = tools["list_signatures"](include_content=True)["signatures"][0]
        assert (first["html"], first["text"]) == (WORK["html"], None)

    def test_no_signature(self, tools, client):
        client.get_signatures.return_value = []
        client.get_default_identity.return_value = {}
        assert tools["list_signatures"]() == {"signatures": [], "total": 0, "write_enabled": True}


class TestCreate:
    def test_text(self, tools, client):
        result = tools["create_signature"](" New ", text="Bob")
        assert _sent(client) == ("CreateSignatureRequest", {
            "name": "New", "content": [{"type": "text/plain", "_content": "Bob"}],
        })
        assert result == {"success": True, "signature": {"name": "New", "html": None, "text": "Bob"}}

    def test_html_is_sanitised_and_keeps_https_images(self, tools, client):
        tools["create_signature"]("New", html='<p onclick="x()">Bob</p><script>bad()</script><img src="https://x.test/a.png">')
        content = _sent(client)[1]["content"]
        assert [part["type"] for part in content] == ["text/html"]
        assert "script" not in content[0]["_content"] and "onclick" not in content[0]["_content"]
        assert 'src="https://x.test/a.png"' in content[0]["_content"]

    @pytest.mark.parametrize("kwargs", [
        {"name": " ", "text": "Bob"},
        {"name": "Work", "text": "Bob"},
        {"name": "New"},
        {"name": "New", "text": "Bob", "html": "<p>Bob</p>"},
        {"name": "New", "text": "  "},
        {"name": "New", "html": "<script>bad()</script>"},
    ])
    def test_refused(self, tools, client, kwargs):
        assert tools["create_signature"](**kwargs)["success"] is False
        client.request.assert_not_called()


class TestUpdate:
    def test_rename_keeps_content(self, tools, client):
        result = tools["update_signature"]("Work", new_name="Job")
        assert _sent(client) == ("ModifySignatureRequest", {"id": "s1", "name": "Job"})
        assert result["before"] == {"name": "Work", "html": WORK["html"], "text": None}
        assert result["after"] == {"name": "Job", "html": WORK["html"], "text": None}

    def test_new_content_removes_the_other_format(self, tools, client):
        result = tools["update_signature"]("Work", text="Bob")
        assert _sent(client) == ("ModifySignatureRequest", {"id": "s1", "content": [
            {"type": "text/html", "_content": ""}, {"type": "text/plain", "_content": "Bob"},
        ]})
        assert result["before"]["html"] == WORK["html"]
        assert result["after"] == {"name": "Work", "html": None, "text": "Bob"}

    @pytest.mark.parametrize("kwargs", [
        {"name": "Work"},
        {"name": "Nope", "text": "Bob"},
        {"name": "Work", "new_name": " "},
        {"name": "Work", "new_name": "Short"},
        {"name": "Work", "text": ""},
        {"name": "Work", "text": "Bob", "html": "<p>Bob</p>"},
    ])
    def test_refused(self, tools, client, kwargs):
        assert tools["update_signature"](**kwargs)["success"] is False
        client.request.assert_not_called()


class TestDelete:
    def test_returns_the_deleted_signature(self, tools, client):
        result = tools["delete_signature"]("Other")
        assert _sent(client) == ("DeleteSignatureRequest", {"id": "s3"})
        assert result == {"success": True, "deleted": {"name": "Other", "html": None, "text": "Bob"}, "remaining": 2}

    @pytest.mark.parametrize("name", ["Work", "Short", "Nope"])
    def test_default_or_unknown_is_refused(self, tools, client, name):
        assert tools["delete_signature"](name)["success"] is False
        client.request.assert_not_called()
