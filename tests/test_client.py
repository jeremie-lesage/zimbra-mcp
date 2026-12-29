"""Tests for ZimbraClient."""

from unittest.mock import MagicMock, patch

import pytest

from zimbra_mcp.client import ZimbraClient
from zimbra_mcp.config import ZimbraConfig
from zimbra_mcp.errors import (
    ZimbraAuthError,
    ZimbraConnectionError,
    ZimbraNotFoundError,
    ZimbraOperationError,
    ZimbraTwoFactorRequiredError,
)


@pytest.fixture
def client(config):
    return ZimbraClient(config)


def _make_ok_response(response_name, data):
    """Create a mock response that returns data under response_name."""
    mock_response = MagicMock()
    mock_response.is_fault.return_value = False
    mock_response.get_response.return_value = {response_name: data}
    return mock_response


def _setup_response(connected_client, response):
    """Wire a mock response into a connected client."""
    connected_client._comm.gen_request.return_value = MagicMock()
    connected_client._comm.send_request.return_value = response


def _get_request_params(connected_client):
    """Extract the params dict from the last add_request call."""
    call_args = connected_client._comm.gen_request.return_value.add_request.call_args
    return call_args[0][1]


# --- Connection tests ---


class TestConnection:
    @staticmethod
    def _auth_response(*, fault=False, auth_token="tok123", two_fa=False, fault_msg="bad creds"):
        """Build a mock AuthRequest response."""
        resp = MagicMock()
        resp.is_fault.return_value = fault
        if fault:
            resp.get_response.return_value = {"Fault": {"Reason": {"Text": fault_msg}}}
        else:
            ar = {}
            if two_fa:
                ar["twoFactorAuthRequired"] = "true"
            if auth_token is not None:
                ar["authToken"] = auth_token
            resp.get_response.return_value = {"AuthResponse": ar}
        return resp

    @patch("zimbra_mcp.client.Communication")
    def test_connect_success(self, mock_comm_cls, client):
        comm = mock_comm_cls.return_value
        comm.gen_request.return_value = MagicMock()
        comm.send_request.return_value = self._auth_response(auth_token="tok123")
        client.connect()
        assert client.is_connected
        assert client._token == "tok123"
        mock_comm_cls.assert_called_once_with(client.config.url, timeout=client.config.timeout)

    @patch("zimbra_mcp.client.Communication")
    def test_connect_two_factor_required(self, mock_comm_cls, client):
        comm = mock_comm_cls.return_value
        comm.gen_request.return_value = MagicMock()
        comm.send_request.return_value = self._auth_response(two_fa=True, auth_token="partial")
        with pytest.raises(ZimbraTwoFactorRequiredError):
            client.connect()
        assert not client.is_connected

    @patch("zimbra_mcp.client.Communication")
    def test_authenticate_with_code(self, mock_comm_cls, client):
        comm = mock_comm_cls.return_value
        req = MagicMock()
        comm.gen_request.return_value = req
        comm.send_request.return_value = self._auth_response(auth_token="full-token")
        client.authenticate(totp_code="123456")
        assert client._token == "full-token"
        params = req.add_request.call_args[0][1]
        assert params["twoFactorCode"] == {"_content": "123456"}
        assert params["account"] == {"by": "name", "_content": client.config.user}

    @patch("zimbra_mcp.client.Communication")
    def test_connect_auth_failure(self, mock_comm_cls, client):
        comm = mock_comm_cls.return_value
        comm.gen_request.return_value = MagicMock()
        comm.send_request.return_value = self._auth_response(fault=True, fault_msg="authentication failed")
        with pytest.raises(ZimbraAuthError):
            client.connect()

    @patch("zimbra_mcp.client.Communication")
    def test_connect_network_failure(self, mock_comm_cls, client):
        comm = mock_comm_cls.return_value
        comm.gen_request.return_value = MagicMock()
        comm.send_request.side_effect = Exception("network")
        with pytest.raises(ZimbraConnectionError, match="network"):
            client.connect()

    def test_disconnect(self, connected_client):
        connected_client.disconnect()
        assert not connected_client.is_connected
        assert connected_client._comm is None

    def test_is_connected_default_false(self, config):
        c = ZimbraClient(config)
        assert not c.is_connected


class TestRequest:
    def test_request_success(self, connected_client):
        resp = _make_ok_response("TestResponse", {"data": "ok"})
        _setup_response(connected_client, resp)

        result = connected_client.request("TestRequest", "urn:test", {"key": "val"})

        assert result == {"data": "ok"}
        mock_request = connected_client._comm.gen_request.return_value
        mock_request.add_request.assert_called_once_with("TestRequest", {"key": "val"}, "urn:test")

    def test_request_no_params(self, connected_client):
        resp = _make_ok_response("TestResponse", {})
        _setup_response(connected_client, resp)

        connected_client.request("TestRequest", "urn:test")
        params = _get_request_params(connected_client)
        assert params == {}

    def test_request_fault_not_found(self, connected_client):
        mock_response = MagicMock()
        mock_response.is_fault.return_value = True
        mock_response.get_response.return_value = {
            "Fault": {"Reason": {"Text": "no such message"}}
        }
        _setup_response(connected_client, mock_response)

        with pytest.raises(ZimbraNotFoundError, match="no such message"):
            connected_client.request("GetMsgRequest", "urn:zimbraMail")

    @staticmethod
    def _expired_fault():
        fault = MagicMock()
        fault.is_fault.return_value = True
        fault.get_response.return_value = {
            "Fault": {
                "Reason": {"Text": "auth credentials have expired"},
                "Detail": {"Error": {"Code": "service.AUTH_EXPIRED"}},
            }
        }
        return fault

    def test_request_session_expired_reconnects_once(self, connected_client):
        ok = _make_ok_response("SearchResponse", {"data": "ok"})
        connected_client._comm.send_request.side_effect = [self._expired_fault(), ok]

        def fake_connect():
            connected_client._token = "new-token"

        with patch.object(connected_client, "connect", side_effect=fake_connect) as mock_connect:
            result = connected_client.request("SearchRequest", "urn:zimbraMail")

        assert result == {"data": "ok"}
        mock_connect.assert_called_once()
        assert connected_client._token == "new-token"

    def test_request_session_expired_gives_up_after_one_retry(self, connected_client):
        connected_client._comm.send_request.return_value = self._expired_fault()

        def fake_connect():
            connected_client._token = "new-token"

        with patch.object(connected_client, "connect", side_effect=fake_connect):
            with pytest.raises(ZimbraAuthError, match="re-authenticate"):
                connected_client.request("SearchRequest", "urn:zimbraMail")
        assert connected_client._token is None

    def test_request_session_expired_two_factor_account(self, connected_client):
        connected_client._comm.send_request.return_value = self._expired_fault()

        with patch.object(connected_client, "connect", side_effect=ZimbraTwoFactorRequiredError("2FA")):
            with pytest.raises(ZimbraTwoFactorRequiredError):
                connected_client.request("SearchRequest", "urn:zimbraMail")

    def test_request_fault_operation_error(self, connected_client):
        mock_response = MagicMock()
        mock_response.is_fault.return_value = True
        mock_response.get_response.return_value = {
            "Fault": {"Reason": {"Text": "invalid request"}}
        }
        _setup_response(connected_client, mock_response)

        with pytest.raises(ZimbraOperationError, match="invalid request"):
            connected_client.request("BadRequest", "urn:zimbraMail")

    def test_request_not_connected_triggers_connect(self, config):
        client = ZimbraClient(config)
        with patch.object(client, "connect") as mock_connect:
            mock_connect.side_effect = ZimbraConnectionError("no server")
            with pytest.raises(ZimbraConnectionError):
                client.request("TestRequest", "urn:test")

    def test_request_exception_wrapped(self, connected_client):
        connected_client._comm.gen_request.side_effect = RuntimeError("boom")
        with pytest.raises(ZimbraOperationError, match="boom"):
            connected_client.request("TestRequest", "urn:test")


# --- Mail methods ---


class TestSearchMessages:
    def test_params(self, connected_client):
        resp = _make_ok_response("SearchResponse", {"m": []})
        _setup_response(connected_client, resp)

        connected_client.search_messages("in:inbox", limit=10, offset=5)
        params = _get_request_params(connected_client)
        assert params["query"] == "in:inbox"
        assert params["limit"] == 10
        assert params["offset"] == 5
        assert params["types"] == "message"
        assert "fetch" not in params
        assert params["recip"] == 2
        assert params["locale"] == {"_content": "en_US"}


class TestGetMessage:
    def test_params(self, connected_client):
        resp = _make_ok_response("GetMsgResponse", {"m": {}})
        _setup_response(connected_client, resp)

        connected_client.get_message("42", raw=True)
        params = _get_request_params(connected_client)
        assert params["m"]["id"] == "42"
        assert params["m"]["raw"] == 1
        assert "neuter" not in params["m"]

    def test_external_images(self, connected_client):
        _setup_response(connected_client, _make_ok_response("GetMsgResponse", {"m": {}}))

        connected_client.get_message("42", external_images=True)
        assert _get_request_params(connected_client)["m"]["neuter"] == 0


class TestGetFolder:
    def test_params(self, connected_client):
        resp = _make_ok_response("GetFolderResponse", {"folder": {}})
        _setup_response(connected_client, resp)

        connected_client.get_folder("/Inbox")
        params = _get_request_params(connected_client)
        assert params["folder"]["path"] == "/Inbox"
        assert "tr" not in params

    def test_traverse_mountpoints(self, connected_client):
        resp = _make_ok_response("GetFolderResponse", {"folder": {}})
        _setup_response(connected_client, resp)

        connected_client.get_folder("/", traverse_mountpoints=True)
        params = _get_request_params(connected_client)
        assert params["tr"] == 1


class TestCreateFolder:
    def test_params(self, connected_client):
        resp = _make_ok_response("CreateFolderResponse", {"folder": {"id": "9"}})
        _setup_response(connected_client, resp)

        result = connected_client.create_folder("Prospects", "abc:2", color=3)
        params = _get_request_params(connected_client)
        assert params["folder"] == {"name": "Prospects", "l": "abc:2", "view": "message", "color": 3}
        assert result["folder"]["id"] == "9"

    def test_no_color(self, connected_client):
        resp = _make_ok_response("CreateFolderResponse", {"folder": {}})
        _setup_response(connected_client, resp)

        connected_client.create_folder("Prospects", "1")
        params = _get_request_params(connected_client)
        assert "color" not in params["folder"]


class TestMoveFolder:
    def test_params(self, connected_client):
        resp = _make_ok_response("FolderActionResponse", {"action": {}})
        _setup_response(connected_client, resp)

        connected_client.move_folder("6", "5")
        params = _get_request_params(connected_client)
        assert params["action"] == {"id": "6", "op": "move", "l": "5"}


class TestMoveMessages:
    def test_params(self, connected_client):
        resp = _make_ok_response("MsgActionResponse", {"action": {}})
        _setup_response(connected_client, resp)

        connected_client.move_messages(["1", "2"], "5")
        params = _get_request_params(connected_client)
        assert params["action"]["id"] == "1,2"
        assert params["action"]["op"] == "move"
        assert params["action"]["l"] == "5"


class TestMarkAsRead:
    def test_read(self, connected_client):
        resp = _make_ok_response("MsgActionResponse", {"action": {}})
        _setup_response(connected_client, resp)

        connected_client.mark_as_read(["1"], read=True)
        params = _get_request_params(connected_client)
        assert params["action"]["op"] == "read"

    def test_unread(self, connected_client):
        resp = _make_ok_response("MsgActionResponse", {"action": {}})
        _setup_response(connected_client, resp)

        connected_client.mark_as_read(["1"], read=False)
        params = _get_request_params(connected_client)
        assert params["action"]["op"] == "!read"


class TestFlagMessages:
    def test_flag(self, connected_client):
        resp = _make_ok_response("MsgActionResponse", {"action": {}})
        _setup_response(connected_client, resp)

        connected_client.flag_messages(["1", "2"])
        params = _get_request_params(connected_client)
        assert params["action"] == {"id": "1,2", "op": "flag"}

    def test_unflag(self, connected_client):
        resp = _make_ok_response("MsgActionResponse", {"action": {}})
        _setup_response(connected_client, resp)

        connected_client.flag_messages(["1"], flagged=False)
        params = _get_request_params(connected_client)
        assert params["action"]["op"] == "!flag"


class TestDeleteMessages:
    def test_soft_delete(self, connected_client):
        resp = _make_ok_response("MsgActionResponse", {"action": {}})
        _setup_response(connected_client, resp)

        connected_client.delete_messages(["1", "2"])
        params = _get_request_params(connected_client)
        assert params["action"]["op"] == "trash"
        assert params["action"]["id"] == "1,2"

    def test_hard_delete(self, connected_client):
        resp = _make_ok_response("MsgActionResponse", {"action": {}})
        _setup_response(connected_client, resp)

        connected_client.delete_messages(["5"], hard_delete=True)
        params = _get_request_params(connected_client)
        assert params["action"]["op"] == "delete"


class TestCreateDraft:
    def test_basic_draft(self, connected_client):
        resp = _make_ok_response("SaveDraftResponse", {"m": {"id": "50"}})
        _setup_response(connected_client, resp)

        connected_client.create_draft(
            to=["bob@test.com"], subject="Hello", body="Hi Bob",
        )
        params = _get_request_params(connected_client)
        assert params["m"]["su"] == "Hello"
        assert params["m"]["mp"]["content"] == "Hi Bob"
        # Check sender address
        sender = [e for e in params["m"]["e"] if e["t"] == "f"]
        assert len(sender) == 1
        assert sender[0]["a"] == "test@example.com"

    def test_draft_with_cc_bcc(self, connected_client):
        resp = _make_ok_response("SaveDraftResponse", {"m": {"id": "51"}})
        _setup_response(connected_client, resp)

        connected_client.create_draft(
            to=["bob@test.com"], subject="Hi", body="Hey",
            cc=["cc@test.com"], bcc=["bcc@test.com"],
        )
        params = _get_request_params(connected_client)
        types = {e["t"] for e in params["m"]["e"]}
        assert "c" in types
        assert "b" in types

    def test_draft_reply(self, connected_client):
        resp = _make_ok_response("SaveDraftResponse", {"m": {"id": "52"}})
        _setup_response(connected_client, resp)

        connected_client.create_draft(
            to=["bob@test.com"], subject="Re: Hi", body="Thanks",
            orig_msg_id="10", reply_type="r",
        )
        params = _get_request_params(connected_client)
        assert params["m"]["origid"] == "10"
        assert params["m"]["rt"] == "r"

    def test_draft_with_attachment(self, connected_client):
        resp = _make_ok_response("SaveDraftResponse", {"m": {"id": "53"}})
        _setup_response(connected_client, resp)

        connected_client.create_draft(
            to=["bob@test.com"], subject="Fwd", body="See attached",
            attach_msg_id="20",
        )
        params = _get_request_params(connected_client)
        assert params["m"]["attach"]["m"]["id"] == "20"


class TestSendMessage:
    def test_send_basic(self, connected_client):
        resp = _make_ok_response("SendMsgResponse", {"m": {"id": "100"}})
        _setup_response(connected_client, resp)

        connected_client.send_message(to=["bob@test.com"], subject="Hi", body="Hello")

        call_args = connected_client._comm.gen_request.return_value.add_request.call_args
        assert call_args[0][0] == "SendMsgRequest"
        assert call_args[0][2] == "urn:zimbraMail"
        params = call_args[0][1]
        assert params["m"]["su"] == "Hi"

    def test_send_with_draft_id(self, connected_client):
        resp = _make_ok_response("SendMsgResponse", {"m": {"id": "101"}})
        _setup_response(connected_client, resp)

        connected_client.send_message(
            to=["bob@test.com"], subject="Hi", body="Hello", draft_id="50",
        )
        params = _get_request_params(connected_client)
        assert params["m"]["did"] == "50"

    def test_send_reply(self, connected_client):
        resp = _make_ok_response("SendMsgResponse", {"m": {"id": "102"}})
        _setup_response(connected_client, resp)

        connected_client.send_message(
            to=["bob@test.com"], subject="Re: Hi", body="Thanks",
            orig_msg_id="10", reply_type="r",
        )
        params = _get_request_params(connected_client)
        assert params["m"]["origid"] == "10"
        assert params["m"]["rt"] == "r"


# --- Attachment download ---


def _mock_urlopen_response(content=b"data", headers=None):
    """Build a context-manager mock mimicking urllib's response object."""
    default_headers = {
        "Content-Type": "application/pdf",
        "Content-Disposition": 'attachment; filename="report.pdf"',
    }
    default_headers.update(headers or {})

    resp = MagicMock()
    resp.read.return_value = content
    resp.headers.get.side_effect = lambda key, default=None: default_headers.get(key, default)
    cm = MagicMock()
    cm.__enter__.return_value = resp
    cm.__exit__.return_value = False
    return cm, resp


class TestGetAttachmentContent:
    def test_token_sent_as_cookie_not_in_url(self, connected_client):
        connected_client._token = "secret-token"
        cm, _ = _mock_urlopen_response()

        with patch("zimbra_mcp.client._attachment_opener.open", return_value=cm) as mock_open, \
             patch("urllib.request.Request") as mock_req:
            content, filename, content_type = connected_client.get_attachment_content("5", "2")

        url = mock_req.call_args[0][0]
        assert "secret-token" not in url
        assert "zauthtoken" not in url
        assert "auth=co" in url
        assert "id=5" in url
        assert "part=2" in url
        headers = mock_req.call_args.kwargs["headers"]
        assert headers["Cookie"] == "ZM_AUTH_TOKEN=secret-token"
        assert content == b"data"
        assert filename == "report.pdf"
        assert content_type == "application/pdf"

    def test_rest_url_has_no_double_slash(self, connected_client):
        connected_client._token = "tok"
        cm, _ = _mock_urlopen_response()

        for url in (
            "https://zimbra.test/service/soap",
            "https://zimbra.test/",
            "https://zimbra.test",
        ):
            connected_client.config.url = url
            with patch("zimbra_mcp.client._attachment_opener.open", return_value=cm), \
                 patch("urllib.request.Request") as mock_req:
                connected_client.get_attachment_content("5", "2")
            request_url = mock_req.call_args[0][0]
            assert request_url.startswith("https://zimbra.test/service/home/~/?"), request_url
            assert "//service/home" not in request_url, request_url

    def test_rejects_oversized_via_content_length(self, connected_client):
        connected_client.config.max_attachment_bytes = 10
        cm, _ = _mock_urlopen_response(headers={"Content-Length": "11"})
        with patch("zimbra_mcp.client._attachment_opener.open", return_value=cm), \
             patch("urllib.request.Request"):
            with pytest.raises(ZimbraOperationError, match="too large"):
                connected_client.get_attachment_content("5", "2")

    def test_rejects_oversized_when_body_exceeds_cap(self, connected_client):
        connected_client.config.max_attachment_bytes = 10
        cm, resp = _mock_urlopen_response(content=b"x" * 11)
        with patch("zimbra_mcp.client._attachment_opener.open", return_value=cm), \
             patch("urllib.request.Request"):
            with pytest.raises(ZimbraOperationError, match="too large"):
                connected_client.get_attachment_content("5", "2")
        resp.read.assert_called_once_with(11)

    def test_redirects_are_refused(self):
        import urllib.error
        import urllib.request

        from zimbra_mcp.client import _NoRedirectHandler

        req = urllib.request.Request("https://zimbra.test/x", headers={"Cookie": "ZM_AUTH_TOKEN=t"})
        with pytest.raises(urllib.error.HTTPError, match="Redirect refused"):
            _NoRedirectHandler().redirect_request(req, None, 302, "Found", {}, "https://evil.test/")


# --- Tag methods ---


class TestGetSignatures:
    def test_single_html_signature(self, connected_client):
        resp = _make_ok_response("GetSignaturesResponse", {"signature": {
            "id": "s1", "name": "Work",
            "content": {"type": "text/html", "_content": "<p>Bob</p>"},
        }})
        _setup_response(connected_client, resp)

        result = connected_client.get_signatures()

        call_args = connected_client._comm.gen_request.return_value.add_request.call_args
        assert call_args[0][0] == "GetSignaturesRequest"
        assert call_args[0][2] == "urn:zimbraAccount"
        assert result == [{"id": "s1", "name": "Work", "html": "<p>Bob</p>", "text": None}]

    def test_both_parts_and_empty_signatures(self, connected_client):
        resp = _make_ok_response("GetSignaturesResponse", {"signature": [
            {"id": "s1", "name": "Both", "content": [
                {"type": "text/plain", "_content": "Bob"},
                {"type": "text/html", "_content": "<b>Bob</b>"},
            ]},
            {"id": "s2", "name": "Empty", "content": [{"type": "text/plain", "_content": ""}]},
        ]})
        _setup_response(connected_client, resp)

        result = connected_client.get_signatures()

        assert result == [{"id": "s1", "name": "Both", "html": "<b>Bob</b>", "text": "Bob"}]

    def test_no_signature(self, connected_client):
        _setup_response(connected_client, _make_ok_response("GetSignaturesResponse", {}))
        assert connected_client.get_signatures() == []


class TestGetDefaultIdentity:
    def test_picks_default_identity(self, connected_client):
        resp = _make_ok_response("GetIdentitiesResponse", {"identity": [
            {"name": "Alias", "id": "i2", "_attrs": {"zimbraPrefDefaultSignatureId": "s2"}},
            {"name": "DEFAULT", "id": "i1", "_attrs": {"zimbraPrefDefaultSignatureId": "s1"}},
        ]})
        _setup_response(connected_client, resp)

        result = connected_client.get_default_identity()

        call_args = connected_client._comm.gen_request.return_value.add_request.call_args
        assert call_args[0][0] == "GetIdentitiesRequest"
        assert call_args[0][2] == "urn:zimbraAccount"
        assert result == {"zimbraPrefDefaultSignatureId": "s1"}

    def test_no_identity(self, connected_client):
        _setup_response(connected_client, _make_ok_response("GetIdentitiesResponse", {}))
        assert connected_client.get_default_identity() == {}


class TestGetAllTags:
    def test_call(self, connected_client):
        resp = _make_ok_response("GetTagResponse", {"tag": []})
        _setup_response(connected_client, resp)

        result = connected_client.get_all_tags()
        call_args = connected_client._comm.gen_request.return_value.add_request.call_args
        assert call_args[0][0] == "GetTagRequest"


class TestCreateTag:
    def test_with_color(self, connected_client):
        resp = _make_ok_response("CreateTagResponse", {"tag": {"id": "1"}})
        _setup_response(connected_client, resp)

        connected_client.create_tag("urgent", color=5)
        params = _get_request_params(connected_client)
        assert params["tag"]["name"] == "urgent"
        assert params["tag"]["color"] == 5


class TestDeleteTag:
    def test_call(self, connected_client):
        resp = _make_ok_response("TagActionResponse", {"action": {}})
        _setup_response(connected_client, resp)

        connected_client.delete_tag("3")
        params = _get_request_params(connected_client)
        assert params["action"]["op"] == "delete"
        assert params["action"]["id"] == "3"


class TestTagMessages:
    def test_tag(self, connected_client):
        resp = _make_ok_response("MsgActionResponse", {"action": {}})
        _setup_response(connected_client, resp)

        connected_client.tag_messages(["1", "2"], "work")
        params = _get_request_params(connected_client)
        assert params["action"]["op"] == "tag"
        assert params["action"]["tn"] == "work"

    def test_untag(self, connected_client):
        resp = _make_ok_response("MsgActionResponse", {"action": {}})
        _setup_response(connected_client, resp)

        connected_client.tag_messages(["1"], "old", untag=True)
        params = _get_request_params(connected_client)
        assert params["action"]["op"] == "!tag"


# --- Calendar methods ---


class TestSearchCalendar:
    def test_params(self, connected_client):
        resp = _make_ok_response("SearchResponse", {"appt": []})
        _setup_response(connected_client, resp)

        connected_client.search_calendar(1000, 2000, folder_id="10")
        params = _get_request_params(connected_client)
        assert params["query"] == 'inid:"10"'
        assert params["types"] == "appointment"
        assert params["calExpandInstStart"] == 1000
        assert params["calExpandInstEnd"] == 2000
        assert params["offset"] == 0

    def test_follows_pages(self, connected_client):
        pages = [
            _make_ok_response("SearchResponse", {"appt": [{"id": "1"}, {"id": "2"}], "more": True}),
            _make_ok_response("SearchResponse", {"appt": {"id": "3"}, "more": False}),
        ]
        connected_client._comm.gen_request.return_value = MagicMock()
        connected_client._comm.send_request.side_effect = pages

        result = connected_client.search_calendar(1000, 2000, page_size=2)

        assert [a["id"] for a in result["appt"]] == ["1", "2", "3"]
        add_request = connected_client._comm.gen_request.return_value.add_request
        assert [c[0][1]["offset"] for c in add_request.call_args_list] == [0, 2]
        assert all(c[0][1]["limit"] == 2 for c in add_request.call_args_list)


class TestGetAppointment:
    def test_params(self, connected_client):
        resp = _make_ok_response("GetAppointmentResponse", {"appt": {}})
        _setup_response(connected_client, resp)

        connected_client.get_appointment("500")
        params = _get_request_params(connected_client)
        assert params["id"] == "500"


class TestCreateAppointment:
    def test_basic(self, connected_client):
        resp = _make_ok_response("CreateAppointmentResponse", {"calItemId": "700"})
        _setup_response(connected_client, resp)

        connected_client.create_appointment(
            subject="Meeting", start_time=1705312200000, end_time=1705315800000,
        )
        params = _get_request_params(connected_client)
        assert params["m"]["inv"]["comp"]["name"] == "Meeting"
        assert params["m"]["su"] == "Meeting"
        assert "class" not in params["m"]["inv"]["comp"]
        assert "recur" not in params["m"]["inv"]["comp"]
        assert "l" not in params["m"]

    def test_in_another_calendar(self, connected_client):
        resp = _make_ok_response("CreateAppointmentResponse", {"calItemId": "707"})
        _setup_response(connected_client, resp)

        connected_client.create_appointment(
            subject="Lunch", start_time=1705312200000, end_time=1705315800000, folder_id="abc:10",
        )
        assert _get_request_params(connected_client)["m"]["l"] == "abc:10"

    def test_recurring(self, connected_client):
        resp = _make_ok_response("CreateAppointmentResponse", {"calItemId": "706"})
        _setup_response(connected_client, resp)

        recur = {"add": {"rule": {"freq": "MON", "byday": {"wkday": [{"day": "WE", "ordwk": 1}]}}}}
        connected_client.create_appointment(
            subject="Lunch", start_time=1705312200000, end_time=1705315800000, recur=recur,
        )
        params = _get_request_params(connected_client)
        assert params["m"]["inv"]["comp"]["recur"] == recur

    def test_private(self, connected_client):
        resp = _make_ok_response("CreateAppointmentResponse", {"calItemId": "702"})
        _setup_response(connected_client, resp)

        connected_client.create_appointment(
            subject="Doctor", start_time=1705312200000, end_time=1705315800000, private=True,
        )
        params = _get_request_params(connected_client)
        assert params["m"]["inv"]["comp"]["class"] == "PRI"

    def test_description_in_body(self, connected_client):
        resp = _make_ok_response("CreateAppointmentResponse", {"calItemId": "703"})
        _setup_response(connected_client, resp)

        connected_client.create_appointment(
            subject="Meeting", start_time=1705312200000, end_time=1705315800000, description="Agenda",
        )
        params = _get_request_params(connected_client)
        assert params["m"]["mp"] == {"ct": "text/plain", "content": "Agenda"}
        assert "desc" not in params["m"]["inv"]["comp"]

    def test_with_attendees(self, connected_client):
        resp = _make_ok_response("CreateAppointmentResponse", {"calItemId": "701"})
        _setup_response(connected_client, resp)

        connected_client.create_appointment(
            subject="Meeting", start_time=1705312200000, end_time=1705315800000,
            attendees=["alice@test.com"],
        )
        params = _get_request_params(connected_client)
        comp = params["m"]["inv"]["comp"]
        assert comp["at"] == [{"a": "alice@test.com", "role": "REQ", "ptst": "NE", "rsvp": "1"}]
        assert comp["or"] == {"a": "test@example.com"}
        assert "e" not in params["m"]

    def test_send_invitations(self, connected_client):
        resp = _make_ok_response("CreateAppointmentResponse", {"calItemId": "704"})
        _setup_response(connected_client, resp)

        connected_client.create_appointment(
            subject="Meeting", start_time=1705312200000, end_time=1705315800000,
            attendees=["alice@test.com", "bob@test.com"], send_invitations=True,
        )
        params = _get_request_params(connected_client)
        assert params["m"]["e"] == [{"a": "alice@test.com", "t": "t"}, {"a": "bob@test.com", "t": "t"}]

    def test_no_organizer_without_attendees(self, connected_client):
        resp = _make_ok_response("CreateAppointmentResponse", {"calItemId": "705"})
        _setup_response(connected_client, resp)

        connected_client.create_appointment(
            subject="Alone", start_time=1705312200000, end_time=1705315800000, send_invitations=True,
        )
        params = _get_request_params(connected_client)
        assert "or" not in params["m"]["inv"]["comp"]
        assert "e" not in params["m"]


class TestModifyAppointment:
    def test_params(self, connected_client):
        resp = _make_ok_response("ModifyAppointmentResponse", {"calItemId": "700"})
        _setup_response(connected_client, resp)

        inv = {"comp": {"name": "Meeting", "class": "PRI"}}
        connected_client.modify_appointment("700-699", inv, "Agenda", "<p>Agenda</p>")
        params = _get_request_params(connected_client)
        assert params["id"] == "700-699"
        assert params["comp"] == "0"
        assert params["m"]["su"] == "Meeting"
        assert params["m"]["inv"] == inv
        assert [p["ct"] for p in params["m"]["mp"]["mp"]] == ["text/plain", "text/html"]

    def test_without_description(self, connected_client):
        resp = _make_ok_response("ModifyAppointmentResponse", {"calItemId": "700"})
        _setup_response(connected_client, resp)

        connected_client.modify_appointment("700-699", {"comp": {"name": "Meeting"}}, "")
        params = _get_request_params(connected_client)
        assert "mp" not in params["m"]


class TestTrashAppointment:
    def test_params(self, connected_client):
        resp = _make_ok_response("ItemActionResponse", {"action": {"op": "trash", "id": "700"}})
        _setup_response(connected_client, resp)

        connected_client.trash_appointment("700")
        params = _get_request_params(connected_client)
        assert params == {"action": {"op": "trash", "id": "700"}}
        add_request = connected_client._comm.gen_request.return_value.add_request
        assert add_request.call_args[0][0] == "ItemActionRequest"


class TestGetTimezone:
    def test_reads_pref(self, connected_client):
        resp = _make_ok_response("GetPrefsResponse", {"_attrs": {"zimbraPrefTimeZoneId": "Europe/Brussels"}})
        _setup_response(connected_client, resp)

        assert connected_client.get_timezone() == "Europe/Brussels"
        assert _get_request_params(connected_client) == {"pref": {"name": "zimbraPrefTimeZoneId"}}

    def test_missing_pref(self, connected_client):
        _setup_response(connected_client, _make_ok_response("GetPrefsResponse", {}))

        assert connected_client.get_timezone() is None


class TestGetFreeBusy:
    def test_params(self, connected_client):
        resp = _make_ok_response("GetFreeBusyResponse", {"usr": []})
        _setup_response(connected_client, resp)

        connected_client.get_free_busy("alice@test.com", 1000, 2000)
        params = _get_request_params(connected_client)
        assert params["uid"] == "alice@test.com"
        assert params["s"] == 1000
        assert params["e"] == 2000


# --- Contact methods ---


class TestSearchContacts:
    def test_params(self, connected_client):
        resp = _make_ok_response("SearchResponse", {"cn": []})
        _setup_response(connected_client, resp)

        connected_client.search_contacts("John", limit=10, offset=0)
        params = _get_request_params(connected_client)
        assert params["query"] == "John"
        assert params["types"] == "contact"


class TestGetContact:
    def test_params(self, connected_client):
        resp = _make_ok_response("GetContactsResponse", {"cn": {}})
        _setup_response(connected_client, resp)

        connected_client.get_contact("100")
        params = _get_request_params(connected_client)
        assert params["cn"]["id"] == "100"


class TestCreateContact:
    def test_params(self, connected_client):
        resp = _make_ok_response("CreateContactResponse", {"cn": {"id": "200"}})
        _setup_response(connected_client, resp)

        attrs = [{"n": "firstName", "_content": "Alice"}]
        connected_client.create_contact("7", attrs)
        params = _get_request_params(connected_client)
        assert params["cn"]["l"] == "7"
        assert params["cn"]["a"] == attrs


class TestModifyContact:
    def test_params(self, connected_client):
        resp = _make_ok_response("ModifyContactResponse", {"cn": {"id": "100"}})
        _setup_response(connected_client, resp)

        attrs = [{"n": "email", "_content": "new@test.com"}]
        connected_client.modify_contact("100", attrs)
        params = _get_request_params(connected_client)
        assert params["cn"]["id"] == "100"
        assert params["cn"]["a"] == attrs


class TestDeleteContacts:
    def test_params(self, connected_client):
        resp = _make_ok_response("ContactActionResponse", {"action": {}})
        _setup_response(connected_client, resp)

        connected_client.delete_contacts(["100", "101"])
        params = _get_request_params(connected_client)
        assert params["action"]["id"] == "100,101"
        assert params["action"]["op"] == "trash"

    def test_hard_delete(self, connected_client):
        resp = _make_ok_response("ContactActionResponse", {"action": {}})
        _setup_response(connected_client, resp)

        connected_client.delete_contacts(["100"], hard_delete=True)
        params = _get_request_params(connected_client)
        assert params["action"]["op"] == "delete"


# --- HTML bodies and draft updates ---


class TestHtmlBodies:
    def test_draft_html_is_multipart_alternative(self, connected_client):
        _setup_response(connected_client, _make_ok_response("SaveDraftResponse", {"m": {"id": "60"}}))
        connected_client.create_draft(
            to=["bob@test.com"], subject="Hi", body="Hi Bob", body_html="<p>Hi <b>Bob</b></p>",
        )
        mp = _get_request_params(connected_client)["m"]["mp"]
        assert mp["ct"] == "multipart/alternative"
        assert [p["ct"] for p in mp["mp"]] == ["text/plain", "text/html"]
        assert mp["mp"][0]["content"] == "Hi Bob"
        assert mp["mp"][1]["content"] == "<p>Hi <b>Bob</b></p>"

    def test_draft_without_html_stays_plain(self, connected_client):
        _setup_response(connected_client, _make_ok_response("SaveDraftResponse", {"m": {"id": "61"}}))
        connected_client.create_draft(to=["bob@test.com"], subject="Hi", body="Plain")
        mp = _get_request_params(connected_client)["m"]["mp"]
        assert mp == {"ct": "text/plain", "content": "Plain"}

    def test_draft_update_sets_existing_id(self, connected_client):
        _setup_response(connected_client, _make_ok_response("SaveDraftResponse", {"m": {"id": "62"}}))
        connected_client.create_draft(to=["bob@test.com"], subject="Hi", body="v2", draft_id="62")
        assert _get_request_params(connected_client)["m"]["id"] == "62"

    def test_send_html_is_multipart_alternative(self, connected_client):
        _setup_response(connected_client, _make_ok_response("SendMsgResponse", {"m": {"id": "63"}}))
        connected_client.send_message(
            to=["bob@test.com"], subject="Hi", body="Hi", body_html="<p>Hi</p>",
        )
        mp = _get_request_params(connected_client)["m"]["mp"]
        assert mp["ct"] == "multipart/alternative"
