"""Tests for email tools."""

from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from tests.conftest import capture_tools
from zimbra_mcp.config import ZimbraConfig
from zimbra_mcp.errors import ZimbraOperationError
from zimbra_mcp.tools.emails import (
    _convert_iso_dates,
    _extract_address,
    _extract_addresses,
    _account_signature,
    _append_signature,
    _extract_parts,
    _flatten_folders,
    _format_date,
    _guess_extension,
    _clean_fragment,
    _html_to_text,
    _local_iso,
    _prepare_body_with_original,
    _reply_recipients,
    _reply_subject,
    _safe_filename,
    _tag_names,
    _folder_move_error,
    register_email_tools,
)


# --- Helper function tests ---


class TestLocalIso:
    def test_winter_offset(self):
        assert _local_iso(1797024879000, ZoneInfo("Europe/Paris")) == "2026-12-11T22:34:39+01:00"

    def test_summer_offset(self):
        assert _local_iso("1783893600000", ZoneInfo("Europe/Paris")).endswith("+02:00")

    def test_utc_without_zone(self):
        assert _local_iso(1797024879000, None) == "2026-12-11T21:34:39+00:00"

    def test_invalid(self):
        assert _local_iso(None, None) is None


ORIG_ADDRESSES = [
    {"t": "f", "a": "alice@x.test", "d": "Alice"},
    {"t": "t", "a": "test@example.com"},
    {"t": "t", "a": "bob@x.test"},
    {"t": "c", "a": "carol@x.test", "d": "Carol"},
    {"t": "c", "a": "TEST@example.com"},
]


class TestReplySubject:
    @pytest.mark.parametrize("subject, reply_type, expected", [
        ("Hello", "r", "Re: Hello"),
        ("RE: Hello", "r", "RE: Hello"),
        ("re : Hello", "a", "re : Hello"),
        ("Hello", "w", "Fwd: Hello"),
        ("TR: Hello", "w", "TR: Hello"),
        ("Re: Hello", "w", "Fwd: Re: Hello"),
    ])
    def test_prefix(self, subject, reply_type, expected):
        assert _reply_subject(subject, reply_type) == expected


class TestReplyRecipients:
    def test_reply_goes_to_sender(self):
        assert _reply_recipients(ORIG_ADDRESSES, "r", "test@example.com") == (["Alice <alice@x.test>"], [])

    def test_reply_to_wins(self):
        addresses = ORIG_ADDRESSES + [{"t": "r", "a": "list@x.test"}]
        assert _reply_recipients(addresses, "r", "test@example.com")[0] == ["list@x.test"]

    def test_reply_all_drops_own_address(self):
        to, cc = _reply_recipients(ORIG_ADDRESSES, "a", "test@example.com")
        assert to == ["Alice <alice@x.test>", "bob@x.test"]
        assert cc == ["Carol <carol@x.test>"]

    def test_reply_to_own_message_goes_to_its_recipients(self):
        addresses = [{"t": "f", "a": "test@example.com"}, {"t": "t", "a": "bob@x.test"}]
        assert _reply_recipients(addresses, "r", "test@example.com")[0] == ["bob@x.test"]

    def test_forward_has_no_recipients(self):
        assert _reply_recipients(ORIG_ADDRESSES, "w", "test@example.com") == ([], [])


class TestCreateDraftReply:
    ORIG = {"m": {
        "id": "42", "su": "Budget", "mid": "<abc@x.test>", "e": ORIG_ADDRESSES, "d": "1700000000000",
        "mp": [{"ct": "text/plain", "content": "Original"}],
    }}

    @pytest.fixture
    def tools(self, connected_client):
        connected_client.get_message = MagicMock(return_value=self.ORIG)
        connected_client.create_draft = MagicMock(return_value={"m": {"id": "900"}})
        return capture_tools(register_email_tools, connected_client), connected_client

    def test_reply_fills_to_subject_and_thread(self, tools):
        tools, client = tools

        result = tools["create_draft"](body="OK", orig_msg_id="42", reply_type="r")
        assert result["success"] is True
        args, kwargs = client.create_draft.call_args
        assert args[0] == ["Alice <alice@x.test>"]
        assert args[1] == "Re: Budget"
        assert kwargs["reply_type"] == "r"
        assert kwargs["in_reply_to"] == "<abc@x.test>"

    def test_reply_all_sends_r_with_cc(self, tools):
        tools, client = tools

        tools["create_draft"](body="OK", orig_msg_id="42", reply_type="a")
        args, kwargs = client.create_draft.call_args
        assert args[0] == ["Alice <alice@x.test>", "bob@x.test"]
        assert kwargs["cc"] == ["Carol <carol@x.test>"]
        assert kwargs["reply_type"] == "r"

    def test_explicit_values_kept(self, tools):
        tools, client = tools

        tools["create_draft"](to=["z@x.test"], subject="Mine", body="OK", orig_msg_id="42", reply_type="r")
        args, _ = client.create_draft.call_args
        assert args[0] == ["z@x.test"]
        assert args[1] == "Mine"

    def test_forward_needs_to(self, tools):
        tools, client = tools

        result = tools["create_draft"](body="FYI", orig_msg_id="42", reply_type="w")
        assert result["success"] is False
        client.create_draft.assert_not_called()

    def test_without_original_to_and_subject_required(self, tools):
        tools, client = tools

        assert tools["create_draft"](subject="S", body="x")["success"] is False
        assert tools["create_draft"](to=["a@x.test"], body="x")["success"] is False

    def test_invalid_reply_type(self, tools):
        tools, _ = tools

        assert tools["create_draft"](body="x", orig_msg_id="42", reply_type="z")["success"] is False

    def test_shared_original_is_reported(self, tools):
        tools, _ = tools

        result = tools["create_draft"](body="OK", orig_msg_id="f00-uuid:42", reply_type="r")
        assert "another mailbox" in result["note"]


FOLDER_TREE = {"folder": {"id": "1", "name": "USER_ROOT", "folder": [
    {"id": "2", "name": "Inbox", "u": 3, "n": 10},
    {"id": "300", "name": "Administratif", "folder": [
        {"id": "301", "name": "Plaine Dijonnaise", "u": 0, "n": 4},
        {"id": "302", "name": "Écoles", "u": 0, "n": 1},
    ]},
]}}


class TestFolderFilters:
    @pytest.fixture
    def tools(self, connected_client):
        connected_client.get_folder = MagicMock(return_value=FOLDER_TREE)
        return capture_tools(register_email_tools, connected_client)

    def test_search_ignores_case_and_accents(self, tools):
        assert [f["id"] for f in tools["search_folder"]("PLAINE")["folders"]] == ["301"]
        assert [f["id"] for f in tools["search_folder"]("ecoles")["folders"]] == ["302"]

    def test_search_compact(self, tools):
        assert tools["search_folder"]("plaine", compact=True)["folders"] == [
            {"id": "301", "path": "USER_ROOT/Administratif/Plaine Dijonnaise"},
        ]

    def test_list_compact_keeps_only_id_and_path(self, tools):
        folders = tools["list_folders"](depth=None, compact=True)["folders"]
        assert all(set(f) <= {"id", "path", "subfolder_count"} for f in folders)
        assert {"id": "302", "path": "USER_ROOT/Administratif/Écoles"} in folders


class TestCleanFragment:
    def test_padding_removed(self):
        assert _clean_fragment("Receipt ͏  ͏ ­ ‌  total") == "Receipt total"

    def test_split_words_joined(self):
        assert _clean_fragment("54‌​8 M‌​a‌​rket St") == "548 Market St"


class TestDateLocalField:
    SEARCH = {"m": [{"id": "1", "d": 1797024879000, "e": [], "fr": "hi ͏ ͏"}]}

    def test_search_uses_account_zone_once(self, connected_client):
        connected_client.search_messages = MagicMock(return_value=self.SEARCH)
        connected_client.get_timezone = MagicMock(return_value="Europe/Paris")
        tools = capture_tools(register_email_tools, connected_client)

        tools["search_emails"]("in:inbox")
        result = tools["search_emails"]("in:inbox")
        email = result["emails"][0]
        assert email["date_local"] == "2026-12-11T22:34:39+01:00"
        assert email["fragment"] == "hi"
        connected_client.get_timezone.assert_called_once()

    def test_falls_back_to_utc_on_error(self, connected_client):
        connected_client.search_messages = MagicMock(return_value=self.SEARCH)
        connected_client.get_timezone = MagicMock(side_effect=ZimbraOperationError("boom"))
        tools = capture_tools(register_email_tools, connected_client)

        result = tools["search_emails"]("in:inbox")
        assert result["emails"][0]["date_local"] == "2026-12-11T21:34:39+00:00"


class TestTagNames:
    def test_names_preferred_over_ids(self):
        assert _tag_names({"t": "667920,22118", "tn": "Administratif,A faire"}) == ["Administratif", "A faire"]

    def test_falls_back_to_ids(self):
        assert _tag_names({"t": "667920"}) == ["667920"]

    def test_no_tags(self):
        assert _tag_names({}) == []


class TestConvertIsoDates:
    def test_after_date(self):
        assert _convert_iso_dates("after:2024-01-15") == "after:01/15/2024"

    def test_before_date(self):
        assert _convert_iso_dates("before:2024-12-31") == "before:12/31/2024"

    def test_both_dates(self):
        q = "after:2024-01-01 before:2024-06-30"
        assert _convert_iso_dates(q) == "after:01/01/2024 before:06/30/2024"

    def test_no_dates(self):
        assert _convert_iso_dates("in:inbox from:test") == "in:inbox from:test"

    @pytest.mark.parametrize(
        ("query", "expected"),
        [
            ("date:2026-12-02", "date:12/02/2026"),
            ("date:2026-11-28", "date:11/28/2026"),
            ("after:2026-12-01 before:2026-12-03", "after:12/01/2026 before:12/03/2026"),
            ("after:2026-11-28 before:2026-11-30", "after:11/28/2026 before:11/30/2026"),
            ("date:>=2026-12-01 date:<2026-12-03", "date:>=12/01/2026 date:<12/03/2026"),
            ("mdate:>2026-01-05", "mdate:>01/05/2026"),
            ("appt-start:>=2026-12-01", "appt-start:>=12/01/2026"),
            ("-after:2026-12-01", "-after:12/01/2026"),
            ("(date:2026-12-02 OR date:2026-12-04)", "(date:12/02/2026 OR date:12/04/2026)"),
        ],
    )
    def test_date_operators(self, query, expected):
        assert _convert_iso_dates(query) == expected

    @pytest.mark.parametrize(
        "query",
        ["subject:2026-12-02", "update:2026-12-02", "after:12/01/2026", "after:-7day", "date:2026-12-021"],
    )
    def test_left_unchanged(self, query):
        assert _convert_iso_dates(query) == query


class TestHtmlToText:
    def test_simple_html(self):
        result = _html_to_text("<p>Hello <b>world</b></p>")
        assert "Hello" in result
        assert "world" in result

    def test_script_removed(self):
        result = _html_to_text("<p>Text</p><script>alert(1)</script>")
        assert "alert" not in result

    def test_br_to_newline(self):
        result = _html_to_text("line1<br>line2")
        assert "line1" in result
        assert "line2" in result
        assert "\n" in result

    def test_preheader_padding_removed(self):
        padding = "͏  ͏  " * 20
        hyphens = "­ " * 20
        html = (
            f'<div style="display:none">{padding}</div>'
            f"<div>{hyphens}</div>"
            f"<div> </div>"
            "<p>Your receipt​ from﻿ Stripe⁠</p><p>Total: 10 EUR</p>"
        )
        assert _html_to_text(html) == "Your receipt from Stripe\nTotal: 10 EUR"

    def test_emoji_joiner_kept(self):
        assert _html_to_text("<p>\U0001f9d1‍\U0001f4bb Code</p>") == "\U0001f9d1‍\U0001f4bb Code"

    def test_links_dropped_by_default(self):
        result = _html_to_text('<p><a href="https://x.test/doc.pdf">Download the PDF</a></p>')
        assert result == "Download the PDF"

    def test_keep_links_with_text(self):
        result = _html_to_text(
            '<p><a href="https://x.test/doc.pdf">Download <b>the PDF</b></a></p>', keep_links=True,
        )
        assert result == "Download the PDF <https://x.test/doc.pdf>"

    def test_keep_links_without_text(self):
        result = _html_to_text(
            '<p>Before <a href="https://x.test/go"><img src="b.png"></a> after</p>', keep_links=True,
        )
        assert result == "Before <https://x.test/go> after"

    def test_keep_links_skips_mailto_and_anchors(self):
        result = _html_to_text(
            '<p><a href="mailto:a@x.test">Write</a> <a href="#top">Top</a></p>', keep_links=True,
        )
        assert result == "Write Top"


class TestGetEmailKeepLinks:
    HTML_MESSAGE = {"m": {"id": "1", "mp": [{
        "ct": "text/html", "body": True,
        "content": '<p><a href="https://x.test/doc.pdf">PDF</a></p>',
    }]}}

    def _body(self, connected_client, **kwargs):
        connected_client.get_message = MagicMock(return_value=self.HTML_MESSAGE)
        tools = capture_tools(register_email_tools, connected_client)
        result = tools["get_email"]("1", **kwargs)
        return result["body"][0]["content"]

    def test_default_drops_urls(self, connected_client):
        assert self._body(connected_client) == "PDF"

    def test_keep_links(self, connected_client):
        assert self._body(connected_client, keep_links=True) == "PDF <https://x.test/doc.pdf>"


class TestExtractAddress:
    def test_with_name(self):
        addrs = [{"t": "f", "d": "John", "a": "john@test.com"}]
        assert _extract_address(addrs, "f") == "John <john@test.com>"

    def test_without_name(self):
        addrs = [{"t": "f", "a": "john@test.com"}]
        assert _extract_address(addrs, "f") == "john@test.com"

    def test_not_found(self):
        addrs = [{"t": "t", "a": "bob@test.com"}]
        assert _extract_address(addrs, "f") is None

    def test_single_dict_normalized(self):
        addr = {"t": "f", "a": "john@test.com"}
        assert _extract_address(addr, "f") == "john@test.com"


class TestExtractAddresses:
    def test_multiple(self):
        addrs = [
            {"t": "t", "a": "a@test.com"},
            {"t": "t", "d": "Bob", "a": "b@test.com"},
            {"t": "f", "a": "sender@test.com"},
        ]
        result = _extract_addresses(addrs, "t")
        assert len(result) == 2
        assert result[0] == "a@test.com"
        assert result[1] == "Bob <b@test.com>"


class TestExtractParts:
    def test_text_body(self):
        parts = [{"ct": "text/plain", "content": "Hello"}]
        body, attachments = [], []
        _extract_parts(parts, body, attachments)
        assert len(body) == 1
        assert body[0]["content"] == "Hello"

    def test_attachment(self):
        parts = [{"ct": "application/pdf", "filename": "doc.pdf", "part": "2", "s": 1024}]
        body, attachments = [], []
        _extract_parts(parts, body, attachments)
        assert len(attachments) == 1
        assert attachments[0]["filename"] == "doc.pdf"

    def test_nested(self):
        parts = [{"ct": "multipart/mixed", "mp": [{"ct": "text/plain", "content": "Nested"}]}]
        body, attachments = [], []
        _extract_parts(parts, body, attachments)
        assert len(body) == 1


class TestFlattenFolders:
    def test_simple(self):
        folder = {"id": "1", "name": "INBOX", "u": 5, "n": 100}
        result = []
        _flatten_folders(folder, result)
        assert len(result) == 1
        assert result[0]["name"] == "INBOX"

    def test_nested(self):
        folder = {
            "id": "1",
            "name": "root",
            "folder": [
                {"id": "2", "name": "Inbox"},
                {"id": "3", "name": "Sent"},
            ],
        }
        result = []
        _flatten_folders(folder, result)
        assert len(result) == 3
        assert result[1]["path"] == "root/Inbox"

    def test_shared_mountpoint(self):
        folder = {
            "id": "1",
            "name": "root",
            "link": {
                "id": "300",
                "name": "Shared",
                "owner": "boss@example.com",
                "zid": "abc",
                "rid": "2",
                "folder": [{"id": "abc:400", "name": "Sub"}],
            },
        }
        result = []
        _flatten_folders(folder, result)
        assert [f["path"] for f in result] == ["root", "root/Shared", "root/Shared/Sub"]
        assert "shared" not in result[0]
        assert result[1]["shared"] is True
        assert result[2]["owner"] == "boss@example.com"
        assert result[2]["id"] == "abc:400"


class TestGuessExtension:
    def test_known(self):
        assert _guess_extension("application/pdf") == ".pdf"
        assert _guess_extension("image/png") == ".png"

    def test_unknown(self):
        assert _guess_extension("application/octet-stream") == ""

    def test_with_params(self):
        assert _guess_extension("text/plain; charset=utf-8") == ".txt"


# --- Tool tests ---


@pytest.fixture
def email_tools(connected_client):
    tools = capture_tools(register_email_tools, connected_client)
    return tools, connected_client


class TestDeleteEmailsTool:
    def test_soft_delete(self, email_tools):
        tools, client = email_tools
        client.delete_messages = MagicMock()

        result = tools["delete_emails"](["1", "2"])

        client.delete_messages.assert_called_once_with(["1", "2"], hard_delete=False)
        assert result["success"] is True
        assert result["deleted_count"] == 2
        assert result["hard_delete"] is False

    def test_hard_delete(self, email_tools):
        tools, client = email_tools
        client.config.enable_hard_delete = True
        client.delete_messages = MagicMock()

        result = tools["delete_emails"](["5"], hard_delete=True)

        client.delete_messages.assert_called_once_with(["5"], hard_delete=True)
        assert result["hard_delete"] is True

    def test_hard_delete_refused_by_default(self, email_tools):
        tools, client = email_tools
        client.delete_messages = MagicMock()

        result = tools["delete_emails"](["5"], hard_delete=True)

        assert result["success"] is False
        client.delete_messages.assert_not_called()


class TestSearchFolderTool:
    def _mock_folder_tree(self):
        return {
            "folder": {
                "id": "1",
                "name": "USER_ROOT",
                "folder": [
                    {"id": "2", "name": "Inbox", "u": 3, "n": 50},
                    {"id": "3", "name": "Sent"},
                    {"id": "4", "name": "Drafts"},
                    {
                        "id": "5",
                        "name": "Work",
                        "folder": [
                            {"id": "6", "name": "Projects"},
                            {"id": "7", "name": "Inbox-Archive"},
                        ],
                    },
                ],
            }
        }

    def test_search_by_name(self, email_tools):
        tools, client = email_tools
        client.get_folder = MagicMock(return_value=self._mock_folder_tree())

        result = tools["search_folder"]("inbox")
        names = [f["name"] for f in result["folders"]]
        assert "Inbox" in names
        assert "Inbox-Archive" in names
        assert result["total"] == 2

    def test_search_case_insensitive(self, email_tools):
        tools, client = email_tools
        client.get_folder = MagicMock(return_value=self._mock_folder_tree())

        result = tools["search_folder"]("DRAFTS")
        assert result["total"] == 1
        assert result["folders"][0]["name"] == "Drafts"

    def test_search_by_path(self, email_tools):
        tools, client = email_tools
        client.get_folder = MagicMock(return_value=self._mock_folder_tree())

        result = tools["search_folder"]("Work/Projects")
        assert result["total"] >= 1
        paths = [f["path"] for f in result["folders"]]
        assert any("Work/Projects" in p for p in paths)

    def test_search_no_match(self, email_tools):
        tools, client = email_tools
        client.get_folder = MagicMock(return_value=self._mock_folder_tree())

        result = tools["search_folder"]("nonexistent")
        assert result["total"] == 0
        assert result["folders"] == []

    def test_query_preserved(self, email_tools):
        tools, client = email_tools
        client.get_folder = MagicMock(return_value=self._mock_folder_tree())

        result = tools["search_folder"]("test")
        assert result["query"] == "test"


class TestListFoldersTool:
    def _mock_folder_tree(self):
        return TestSearchFolderTool()._mock_folder_tree()

    def test_top_level_by_default(self, email_tools):
        tools, client = email_tools
        client.get_folder = MagicMock(return_value=self._mock_folder_tree())

        folders = tools["list_folders"]()["folders"]

        assert [f["name"] for f in folders] == ["Inbox", "Sent", "Drafts", "Work"]
        assert folders[3]["subfolder_count"] == 2
        assert "subfolder_count" not in folders[0]

    def test_subfolders_of_path(self, email_tools):
        tools, client = email_tools
        client.get_folder = MagicMock(return_value=self._mock_folder_tree())

        for path in ("Work", "/work/", "USER_ROOT/Work"):
            folders = tools["list_folders"](path=path)["folders"]
            assert [f["path"] for f in folders] == ["USER_ROOT/Work/Projects", "USER_ROOT/Work/Inbox-Archive"]

    def test_unlimited_depth(self, email_tools):
        tools, client = email_tools
        client.get_folder = MagicMock(return_value=self._mock_folder_tree())

        folders = tools["list_folders"](depth=None)["folders"]

        assert len(folders) == 6
        assert all("subfolder_count" not in f for f in folders)

    def test_unknown_path(self, email_tools):
        tools, client = email_tools
        client.get_folder = MagicMock(return_value=self._mock_folder_tree())

        assert tools["list_folders"](path="Nope")["folders"] == []


class TestCreateFolderTool:
    def _mock_tree(self):
        return {
            "folder": {
                "id": "1",
                "name": "USER_ROOT",
                "folder": [
                    {"id": "2", "name": "Inbox"},
                    {"id": "5", "name": "Prospects", "folder": {"id": "6", "name": "ACME"}},
                ],
                "link": {
                    "id": "300",
                    "name": "info_jeci",
                    "owner": "info@jeci.fr",
                    "zid": "abc",
                    "rid": 1,
                    "folder": {"id": "abc:400", "name": "Dossiers"},
                },
            }
        }

    def _tools(self, email_tools, created=None):
        tools, client = email_tools
        client.get_folder = MagicMock(return_value=self._mock_tree())
        client.create_folder = MagicMock(return_value={"folder": created or {}})
        return tools, client

    def test_at_root_by_default(self, email_tools):
        tools, client = self._tools(email_tools, {"id": "900", "name": "Clients", "view": "message"})

        result = tools["create_folder"]("Clients")

        client.get_folder.assert_called_once_with("/", traverse_mountpoints=True)
        client.create_folder.assert_called_once_with("Clients", "1", color=None)
        assert result["success"] is True
        assert result["created"] is True
        assert result["id"] == "900"
        assert result["path"] == "USER_ROOT/Clients"
        assert "shared" not in result

    def test_under_parent_path(self, email_tools):
        tools, client = self._tools(email_tools, {"id": "901", "name": "Globex"})

        for parent in ("Prospects", "/prospects/", "USER_ROOT/Prospects"):
            result = tools["create_folder"]("Globex", parent=parent)
            assert client.create_folder.call_args[0][:2] == ("Globex", "5")
            assert result["path"] == "USER_ROOT/Prospects/Globex"

    def test_under_parent_id(self, email_tools):
        tools, client = self._tools(email_tools, {"id": "901", "name": "Globex"})

        result = tools["create_folder"]("Globex", parent="5")

        assert client.create_folder.call_args[0][:2] == ("Globex", "5")
        assert result["path"] == "USER_ROOT/Prospects/Globex"

    def test_color(self, email_tools):
        tools, client = self._tools(email_tools, {"id": "900", "name": "Clients"})

        tools["create_folder"]("Clients", color="Green")

        assert client.create_folder.call_args.kwargs["color"] == 3

    def test_invalid_color(self, email_tools):
        tools, client = self._tools(email_tools)

        result = tools["create_folder"]("Clients", color="mauve")

        assert result["success"] is False
        client.create_folder.assert_not_called()

    def test_in_shared_mountpoint_uses_owner_mailbox(self, email_tools):
        tools, client = self._tools(email_tools, {"id": "abc:500", "name": "Archives"})

        for parent in ("info_jeci", "300", "abc:1"):
            result = tools["create_folder"]("Archives", parent=parent)
            assert client.create_folder.call_args[0][:2] == ("Archives", "abc:1")
            assert result["path"] == "USER_ROOT/info_jeci/Archives"
            assert result["shared"] is True
            assert result["owner"] == "info@jeci.fr"

    def test_in_shared_subfolder(self, email_tools):
        tools, client = self._tools(email_tools, {"id": "abc:501", "name": "2026"})

        result = tools["create_folder"]("2026", parent="info_jeci/Dossiers")

        assert client.create_folder.call_args[0][:2] == ("2026", "abc:400")
        assert result["id"] == "abc:501"
        assert result["path"] == "USER_ROOT/info_jeci/Dossiers/2026"
        assert result["owner"] == "info@jeci.fr"

    def test_existing_folder_returned(self, email_tools):
        tools, client = self._tools(email_tools)

        result = tools["create_folder"]("acme", parent="Prospects")

        client.create_folder.assert_not_called()
        assert result["success"] is True
        assert result["created"] is False
        assert result["id"] == "6"
        assert result["path"] == "USER_ROOT/Prospects/ACME"

    def test_existing_shared_folder_returned(self, email_tools):
        tools, client = self._tools(email_tools)

        result = tools["create_folder"]("Dossiers", parent="info_jeci")

        client.create_folder.assert_not_called()
        assert result["created"] is False
        assert result["id"] == "abc:400"
        assert result["owner"] == "info@jeci.fr"

    def test_invalid_name(self, email_tools):
        tools, client = self._tools(email_tools)

        for name in ("a/b", "  ", ""):
            result = tools["create_folder"](name)
            assert result["success"] is False
        client.get_folder.assert_not_called()
        client.create_folder.assert_not_called()

    def test_parent_not_found(self, email_tools):
        tools, client = self._tools(email_tools)

        result = tools["create_folder"]("X", parent="Nope/Nope")

        assert result["success"] is False
        assert "Nope/Nope" in result["error"]
        client.create_folder.assert_not_called()


class TestMoveFolderTool:
    def _tools(self, email_tools):
        tools, client = email_tools
        client.get_folder = MagicMock(return_value={
            "folder": {
                "id": "1",
                "name": "USER_ROOT",
                "folder": [
                    {"id": "2", "name": "Inbox", "folder": {"id": "600", "name": "ACME"}},
                    {"id": "3", "name": "Trash", "folder": {"id": "601", "name": "Old", "absFolderPath": "/Trash/Old"}},
                    {"id": "4", "name": "Junk"},
                    {
                        "id": "500",
                        "name": "Archives",
                        "folder": [
                            {"id": "501", "name": "Clients"},
                            {"id": "502", "name": "Done", "folder": {"id": "503", "name": "acme"}},
                        ],
                    },
                ],
                "link": {
                    "id": "300",
                    "name": "info_jeci",
                    "owner": "info@jeci.fr",
                    "zid": "abc",
                    "rid": 1,
                    "folder": [{"id": "abc:400", "name": "Dossiers"}, {"id": "abc:401", "name": "2026"}],
                },
            }
        })
        client.move_folder = MagicMock(return_value={"action": {}})
        return tools, client

    def test_by_path_or_id(self, email_tools):
        tools, client = self._tools(email_tools)

        for folder, parent in (("Inbox/ACME", "Archives/Clients"), ("600", "501")):
            result = tools["move_folder"](folder, parent)
            client.move_folder.assert_called_with("600", "501")
            assert result == {
                "success": True,
                "id": "600",
                "previous_path": "USER_ROOT/Inbox/ACME",
                "path": "USER_ROOT/Archives/Clients/ACME",
            }

    def test_inside_shared_mailbox(self, email_tools):
        tools, client = self._tools(email_tools)

        assert tools["move_folder"]("abc:401", "info_jeci/Dossiers")["success"] is True
        client.move_folder.assert_called_with("abc:401", "abc:400")

    @pytest.mark.parametrize("folder,parent", [
        ("Inbox", "Archives"),
        ("USER_ROOT", "Archives"),
        ("info_jeci", "Archives"),
        ("Inbox/ACME", "info_jeci"),
        ("abc:401", "Archives"),
        ("Archives", "Archives"),
        ("Archives", "Archives/Clients"),
        ("Inbox/ACME", "Trash"),
        ("Inbox/ACME", "Trash/Old"),
        ("Inbox/ACME", "Junk"),
        ("Inbox/ACME", "Archives/Done"),
        ("Inbox/ACME", "Inbox"),
        ("Nope", "Archives"),
        ("Inbox/ACME", "Nope"),
        ("", "Archives"),
        ("Inbox/ACME", " "),
    ])
    def test_refused(self, email_tools, folder, parent):
        tools, client = self._tools(email_tools)

        result = tools["move_folder"](folder, parent)

        assert result["success"] is False
        assert result["error"]
        client.move_folder.assert_not_called()


class TestFolderMoveError:
    SOURCE = ({"id": "600", "name": "ACME"}, {"path": "USER_ROOT/ACME"})

    def test_allowed(self):
        target = ({"id": "501", "name": "Clients"}, {"path": "USER_ROOT/Clients"})

        assert _folder_move_error(self.SOURCE, target) is None

    def test_sibling_with_same_prefix_is_not_a_subfolder(self):
        target = ({"id": "501", "name": "ACME 2"}, {"path": "USER_ROOT/ACME 2"})

        assert _folder_move_error(self.SOURCE, target) is None

    def test_name_conflict(self):
        target = (
            {"id": "501", "name": "Clients", "folder": {"id": "502", "name": "acme"}},
            {"path": "USER_ROOT/Clients"},
        )

        assert "already contains" in _folder_move_error(self.SOURCE, target)


class TestSearchEmailsInFolder:
    def _mock_tree(self):
        return {
            "folder": {
                "id": "1",
                "name": "USER_ROOT",
                "folder": [{"id": "2", "name": "Inbox"}],
                "link": {
                    "id": "300",
                    "name": "Shared",
                    "owner": "boss@example.com",
                    "zid": "abc",
                    "rid": "2",
                    "folder": [
                        {"id": "abc:400", "name": "A", "folder": {"id": "abc:401", "name": "A1"}},
                        {"id": "abc:500", "name": "B"},
                    ],
                },
            }
        }

    def test_single_folder(self, email_tools):
        tools, client = email_tools
        client.search_messages = MagicMock(return_value={"m": []})
        client.get_folder = MagicMock()

        tools["search_emails"]("from:x", folder_id="abc:400")

        client.get_folder.assert_not_called()
        query = client.search_messages.call_args[0][0]
        assert query == '(inid:"abc:400") (from:x)'

    def test_shared_subtree(self, email_tools):
        tools, client = email_tools
        client.search_messages = MagicMock(return_value={"m": []})
        client.get_folder = MagicMock(return_value=self._mock_tree())

        tools["search_emails"](folder_id="300", include_subfolders=True)

        client.get_folder.assert_called_once_with("/", traverse_mountpoints=True)
        query = client.search_messages.call_args[0][0]
        assert query == '(inid:"300" OR inid:"abc:400" OR inid:"abc:401" OR inid:"abc:500")'

    def test_subtree_by_remote_id(self, email_tools):
        tools, client = email_tools
        client.search_messages = MagicMock(return_value={"m": []})
        client.get_folder = MagicMock(return_value=self._mock_tree())

        tools["search_emails"]("subject:x", folder_id="abc:400", include_subfolders=True)

        query = client.search_messages.call_args[0][0]
        assert query == '(inid:"abc:400" OR inid:"abc:401") (subject:x)'

    def test_subtree_folder_not_found(self, email_tools):
        tools, client = email_tools
        client.search_messages = MagicMock()
        client.get_folder = MagicMock(return_value=self._mock_tree())

        result = tools["search_emails"](folder_id="999", include_subfolders=True)

        assert result["success"] is False
        client.search_messages.assert_not_called()

    def test_empty_query_without_folder_rejected(self, email_tools):
        tools, client = email_tools
        client.search_messages = MagicMock()

        result = tools["search_emails"]("  ")

        assert result["success"] is False
        client.search_messages.assert_not_called()


class TestSearchEmailsTool:
    def test_basic_search(self, email_tools):
        tools, client = email_tools
        client.search_messages = MagicMock(return_value={
            "m": [
                {
                    "id": "1",
                    "cid": "c1",
                    "su": "Test",
                    "e": [{"t": "f", "a": "from@test.com"}],
                    "d": "1700000000000",
                    "f": "u",
                }
            ],
            "total": 1,
            "more": False,
        })

        result = tools["search_emails"]("in:inbox")
        assert len(result["emails"]) == 1
        assert result["emails"][0]["subject"] == "Test"
        assert result["emails"][0]["is_unread"] is True


class TestMoveEmailsTool:
    def test_move(self, email_tools):
        tools, client = email_tools
        client.move_messages = MagicMock(return_value={"action": {"id": "1", "op": "move"}})

        result = tools["move_emails"](["1"], "5")
        assert result["success"] is True
        assert result["moved_count"] == 1


class TestMarkAsReadTool:
    def test_mark_read(self, email_tools):
        tools, client = email_tools
        client.mark_as_read = MagicMock()

        result = tools["mark_as_read"](["1", "2"])
        assert result["status"] == "read"

    def test_mark_unread(self, email_tools):
        tools, client = email_tools
        client.mark_as_read = MagicMock()

        result = tools["mark_as_read"](["1"], read=False)
        assert result["status"] == "unread"


class TestFlagEmailsTool:
    def test_flag(self, email_tools):
        tools, client = email_tools
        client.flag_messages = MagicMock()

        result = tools["flag_emails"](["1", "2"])
        client.flag_messages.assert_called_once_with(["1", "2"], flagged=True)
        assert result["status"] == "flagged"
        assert result["flagged_count"] == 2

    def test_unflag(self, email_tools):
        tools, client = email_tools
        client.flag_messages = MagicMock()

        result = tools["flag_emails"](["1"], flagged=False)
        client.flag_messages.assert_called_once_with(["1"], flagged=False)
        assert result["status"] == "unflagged"


class TestPrepareBodyWithOriginal:
    def test_no_include(self, connected_client):
        body, attach = _prepare_body_with_original(
            connected_client, "Hello", "123", "r", None,
        )
        assert body == "Hello"
        assert attach is None

    def test_attachment_mode(self, connected_client):
        body, attach = _prepare_body_with_original(
            connected_client, "See attached", "123", "w", "attachment",
        )
        assert body == "See attached"
        assert attach == "123"

    def test_inline_reply(self, connected_client):
        connected_client.get_message = MagicMock(return_value={
            "m": {
                "e": [{"t": "f", "a": "sender@test.com"}],
                "d": "1700000000000",
                "mp": [{"ct": "text/plain", "content": "Original text"}],
            }
        })

        body, attach = _prepare_body_with_original(
            connected_client, "My reply", "123", "r", "inline",
        )
        assert "My reply" in body
        assert "> Original text" in body
        assert attach is None

    def test_inline_forward(self, connected_client):
        connected_client.get_message = MagicMock(return_value={
            "m": {
                "e": [
                    {"t": "f", "a": "sender@test.com"},
                    {"t": "t", "a": "recipient@test.com"},
                ],
                "d": "1700000000000",
                "su": "Original Subject",
                "mp": [{"ct": "text/plain", "content": "Original text"}],
            }
        })

        body, attach = _prepare_body_with_original(
            connected_client, "FYI", "123", "w", "inline",
        )
        assert "FYI" in body
        assert "Forwarded message" in body
        assert "Original text" in body
        assert attach is None


class TestSendEmailToolRegistration:
    def test_send_email_not_registered_by_default(self, connected_client):
        tools = capture_tools(register_email_tools, connected_client)
        assert "send_email" not in tools

    def test_send_email_not_registered_when_disabled(self, connected_client):
        cfg = ZimbraConfig(url="https://z.test", user="u", password="p", enable_send=False)
        tools = capture_tools(register_email_tools, connected_client, cfg)
        assert "send_email" not in tools

    def test_send_email_registered_when_enabled(self, connected_client):
        cfg = ZimbraConfig(url="https://z.test", user="u", password="p", enable_send=True)
        tools = capture_tools(register_email_tools, connected_client, cfg)
        assert "send_email" in tools

    def test_send_email_calls_client(self, connected_client):
        cfg = ZimbraConfig(url="https://z.test", user="u", password="p", enable_send=True)
        tools = capture_tools(register_email_tools, connected_client, cfg)
        connected_client.send_message = MagicMock(return_value={"m": {"id": "200"}})

        result = tools["send_email"](
            to=["bob@test.com"], subject="Test", body="Hello",
        )

        connected_client.send_message.assert_called_once()
        assert result["success"] is True
        assert result["message_id"] == "200"

    def test_send_email_html_only(self, connected_client):
        cfg = ZimbraConfig(url="https://z.test", user="u", password="p", enable_send=True)
        tools = capture_tools(register_email_tools, connected_client, cfg)
        connected_client.send_message = MagicMock(return_value={"m": {"id": "201"}})

        tools["send_email"](to=["bob@test.com"], subject="Test", body_html="<p>Hello <b>Bob</b></p>")

        args, kwargs = connected_client.send_message.call_args
        assert "Hello" in args[2] and "<" not in args[2]
        assert kwargs["body_html"] == "<p>Hello <b>Bob</b></p>"


class TestFormatDate:
    def test_utc_suffix(self):
        assert _format_date("1700000000000") == "2023-11-14 22:13 UTC"

    def test_invalid_value(self):
        assert _format_date("") == ""


class TestDownloadAttachmentTool:
    def test_normal_filename_written_inside_dir(self, email_tools, tmp_path):
        tools, client = email_tools
        client.get_attachment_content = MagicMock(
            return_value=(b"data", "report.pdf", "application/pdf")
        )

        result = tools["download_attachment"]("1", "2", str(tmp_path))

        assert result["success"] is True
        assert result["filename"] == "report.pdf"
        assert (tmp_path / "report.pdf").read_bytes() == b"data"

    def test_traversal_in_server_filename_is_stripped_to_basename(self, email_tools, tmp_path):
        """A malicious Content-Disposition filename must not escape save_dir."""
        tools, client = email_tools
        client.get_attachment_content = MagicMock(
            return_value=(b"evil", "../../../../tmp/evil.txt", "text/plain")
        )

        result = tools["download_attachment"]("1", "2", str(tmp_path))

        assert result["success"] is True
        assert result["filename"] == "evil.txt"
        assert (tmp_path / "evil.txt").read_bytes() == b"evil"
        assert not (tmp_path.parent / "evil.txt").exists()

    def test_absolute_user_filename_is_stripped(self, email_tools, tmp_path):
        tools, client = email_tools
        client.get_attachment_content = MagicMock(
            return_value=(b"x", "orig.bin", "application/octet-stream")
        )

        result = tools["download_attachment"](
            "1", "2", str(tmp_path), filename="/etc/cron.d/pwn"
        )

        assert result["success"] is True
        assert result["filename"] == "pwn"
        assert (tmp_path / "pwn").read_bytes() == b"x"
        assert not Path("/etc/cron.d/pwn").exists()

    def test_dotdot_only_filename_falls_back(self, email_tools, tmp_path):
        tools, client = email_tools
        client.get_attachment_content = MagicMock(
            return_value=(b"y", "..", "application/pdf")
        )

        result = tools["download_attachment"]("99", "2.1", str(tmp_path))

        assert result["success"] is True
        assert result["filename"] == "attachment_99_2_1.pdf"
        assert (tmp_path / "attachment_99_2_1.pdf").read_bytes() == b"y"

    def test_existing_file_not_overwritten(self, email_tools, tmp_path):
        tools, client = email_tools
        (tmp_path / "report.pdf").write_bytes(b"old")
        client.get_attachment_content = MagicMock(
            return_value=(b"new", "report.pdf", "application/pdf")
        )

        result = tools["download_attachment"]("1", "2", str(tmp_path))

        assert result["filename"] == "report (1).pdf"
        assert (tmp_path / "report.pdf").read_bytes() == b"old"
        assert (tmp_path / "report (1).pdf").read_bytes() == b"new"

    def test_save_path_required_without_download_dir(self, email_tools):
        tools, client = email_tools
        client.get_attachment_content = MagicMock()

        result = tools["download_attachment"]("1", "2")

        assert result["success"] is False
        client.get_attachment_content.assert_not_called()

    def test_download_dir_is_default_target(self, email_tools, tmp_path):
        tools, client = email_tools
        client.config.download_dir = tmp_path
        client.get_attachment_content = MagicMock(
            return_value=(b"data", "report.pdf", "application/pdf")
        )

        result = tools["download_attachment"]("1", "2")

        assert result["success"] is True
        assert (tmp_path / "report.pdf").read_bytes() == b"data"

    def test_download_dir_accepts_subdirectory(self, email_tools, tmp_path):
        tools, client = email_tools
        client.config.download_dir = tmp_path
        (tmp_path / "sub").mkdir()
        client.get_attachment_content = MagicMock(
            return_value=(b"data", "report.pdf", "application/pdf")
        )

        result = tools["download_attachment"]("1", "2", "sub")

        assert result["success"] is True
        assert (tmp_path / "sub" / "report.pdf").read_bytes() == b"data"

    def test_download_dir_refuses_path_outside(self, email_tools, tmp_path):
        tools, client = email_tools
        root = tmp_path / "downloads"
        root.mkdir()
        client.config.download_dir = root
        client.get_attachment_content = MagicMock()

        for save_path in ("..", str(tmp_path), "/etc"):
            result = tools["download_attachment"]("1", "2", save_path)
            assert result["success"] is False, save_path
        client.get_attachment_content.assert_not_called()


class TestSafeFilename:
    def test_strips_path(self):
        assert _safe_filename("..\\..\\evil.exe") == "evil.exe"
        assert _safe_filename("../../.bashrc") == "bashrc"

    def test_replaces_control_and_reserved_chars(self):
        assert _safe_filename('a\x00b<c>:"d|e?f*.txt') == "a_b_c___d_e_f_.txt"

    def test_windows_reserved_names(self):
        assert _safe_filename("CON.txt") == "_CON.txt"

    def test_empty_when_nothing_left(self):
        assert _safe_filename("..") == ""
        assert _safe_filename("") == ""


# --- HTML bodies ---

from zimbra_mcp.tools.emails import _sanitize_html  # noqa: E402

HTML_ORIGINAL = {
    "m": {
        "e": [
            {"t": "f", "d": "Jonathan", "a": "jonathan@customer.test"},
            {"t": "t", "a": "test@example.com"},
        ],
        "d": "1700000000000",
        "su": "Supplier pricing",
        "mp": [{"ct": "multipart/alternative", "mp": [
            {"ct": "text/plain", "content": "Original plain"},
            {"ct": "text/html", "content": (
                "<html><head><style>p{color:red}</style></head><body>"
                "<p style=\"color:#333\">Original <b>bold</b></p>"
                "<img src=\"cid:logo123\" alt=\"Logo\">"
                "<img src=\"https://cdn.customer.test/banner.png\">"
                "<script>alert(1)</script></body></html>"
            )},
        ]}],
    }
}


class TestSanitizeHtml:
    def test_strips_script_and_handlers(self):
        out = _sanitize_html('<p onclick="x()">Hi</p><script>alert(1)</script>')
        assert "script" not in out and "alert" not in out and "onclick" not in out
        assert "<p>Hi</p>" in out

    def test_strips_javascript_links(self):
        out = _sanitize_html('<a href="javascript:alert(1)">x</a><a href="https://synaq.com">y</a>')
        assert "javascript" not in out
        assert 'href="https://synaq.com"' in out

    def test_keeps_safe_inline_style_drops_url(self):
        out = _sanitize_html('<p style="color: red; background-image: url(https://t.test/p.gif)">x</p>')
        assert "color" in out and "url(" not in out

    def test_strict_mode_drops_images(self):
        assert "<img" not in _sanitize_html('<p>a</p><img src="https://x.test/a.png">')

    def test_quoted_mode_drops_cid_keeps_https_images(self):
        out = _sanitize_html(
            '<img src="cid:logo"><img src="https://x.test/a.png">', allow_images=True,
        )
        assert "cid:" not in out
        assert 'src="https://x.test/a.png"' in out


class TestCreateDraftHtml:
    def test_html_only_derives_plain_text(self, email_tools):
        tools, client = email_tools
        client.create_draft = MagicMock(return_value={"m": {"id": "70"}})
        tools["create_draft"](to=["bob@test.com"], subject="Hi", body_html="<p>Hello <b>Bob</b></p>")
        args, kwargs = client.create_draft.call_args
        assert "Hello" in args[2] and "Bob" in args[2] and "<" not in args[2]
        assert kwargs["body_html"] == "<p>Hello <b>Bob</b></p>"

    def test_model_html_is_sanitised(self, email_tools):
        tools, client = email_tools
        client.create_draft = MagicMock(return_value={"m": {"id": "71"}})
        tools["create_draft"](to=["b@test.com"], subject="Hi", body="x",
                              body_html="<p>Hi</p><script>bad()</script>")
        assert "script" not in client.create_draft.call_args.kwargs["body_html"]

    def test_draft_id_passed_through(self, email_tools):
        tools, client = email_tools
        client.create_draft = MagicMock(return_value={"m": {"id": "72"}})
        result = tools["create_draft"](to=["b@test.com"], subject="Hi", body="v2", draft_id="72")
        assert client.create_draft.call_args.kwargs["draft_id"] == "72"
        assert result["draft_id"] == "72"

    def test_html_reply_quotes_original_html(self, email_tools):
        tools, client = email_tools
        client.get_message = MagicMock(return_value=HTML_ORIGINAL)
        client.create_draft = MagicMock(return_value={"m": {"id": "73"}})
        tools["create_draft"](to=["jonathan@customer.test"], subject="RE: Supplier pricing",
                              body_html="<p>Thanks Jonathan</p>", orig_msg_id="9", reply_type="r")
        kwargs = client.create_draft.call_args.kwargs
        html = kwargs["body_html"]
        assert html.index("Thanks Jonathan") < html.index("<blockquote")
        assert "<b>bold</b>" in html
        assert "Jonathan &lt;jonathan@customer.test&gt;" in html
        assert "Supplier pricing" in html
        assert "cid:" not in html and "alert" not in html and "<style" not in html
        assert "https://cdn.customer.test/banner.png" in html
        plain = client.create_draft.call_args.args[2]
        assert "> Original plain" in plain

    @pytest.mark.parametrize("reply_type", ["r", "w"])
    def test_quoted_original_keeps_external_images(self, email_tools, reply_type):
        tools, client = email_tools

        def get_message(msg_id, raw=False, external_images=False):
            attr = "src" if external_images else "dfsrc"
            return {"m": {"mp": {"ct": "text/html", "content": f'<p>Hi</p><img {attr}="https://x.test/a.png">'}}}

        client.get_message = MagicMock(side_effect=get_message)
        client.create_draft = MagicMock(return_value={"m": {"id": "78"}})
        tools["create_draft"](to=["b@test.com"], subject="Hi", body_html="<p>Thanks</p>",
                              orig_msg_id="9", reply_type=reply_type)
        assert 'src="https://x.test/a.png"' in client.create_draft.call_args.kwargs["body_html"]

    def test_html_forward_has_no_blockquote(self, email_tools):
        tools, client = email_tools
        client.get_message = MagicMock(return_value=HTML_ORIGINAL)
        client.create_draft = MagicMock(return_value={"m": {"id": "74"}})
        tools["create_draft"](to=["x@test.com"], subject="FW: Supplier pricing",
                              body_html="<p>FYI</p>", orig_msg_id="9", reply_type="w")
        html = client.create_draft.call_args.kwargs["body_html"]
        assert "Forwarded Message" in html and "<blockquote" not in html
        assert "<b>bold</b>" in html

    def test_html_reply_to_plain_original_escapes_text(self, email_tools):
        tools, client = email_tools
        client.get_message = MagicMock(return_value={"m": {
            "e": [{"t": "f", "a": "a@test.com"}], "d": "1700000000000", "su": "s",
            "mp": [{"ct": "text/plain", "content": "line1 <tag>\nline2"}],
        }})
        client.create_draft = MagicMock(return_value={"m": {"id": "75"}})
        tools["create_draft"](to=["a@test.com"], subject="RE: s",
                              body_html="<p>ok</p>", orig_msg_id="9", reply_type="r")
        html = client.create_draft.call_args.kwargs["body_html"]
        assert "line1 &lt;tag&gt;<br>" in html and "line2" in html

    def test_plain_reply_unchanged_when_no_html(self, email_tools):
        tools, client = email_tools
        client.get_message = MagicMock(return_value=HTML_ORIGINAL)
        client.create_draft = MagicMock(return_value={"m": {"id": "76"}})
        tools["create_draft"](to=["j@test.com"], subject="RE", body="Thanks",
                              orig_msg_id="9", reply_type="r")
        assert client.create_draft.call_args.kwargs["body_html"] is None


class TestHtmlToTextStructure:
    def test_list_items_on_own_lines_with_bullets(self):
        out = _html_to_text("<p>Points:</p><ul><li>first</li><li>second</li></ul>")
        assert "- first\n" in out and "- second" in out

    def test_table_rows_on_own_lines(self):
        out = _html_to_text("<table><tr><td>Plan</td><td>Seats</td></tr><tr><td>SM</td><td>250</td></tr></table>")
        lines = [l.strip() for l in out.splitlines() if l.strip()]
        assert lines == ["Plan Seats", "SM 250"]


HTML_SIGNATURE = {"id": "s1", "name": "Work", "html": "<p><b>Bob</b> - ACME</p>", "text": None}
TEXT_SIGNATURE = {"id": "s2", "name": "Short", "html": None, "text": "Bob\nACME"}


def _signature_client(client, identity, signatures):
    client.get_default_identity = MagicMock(return_value=identity)
    client.get_signatures = MagicMock(return_value=signatures)
    return client


class TestAccountSignature:
    def test_default_signature(self, connected_client):
        client = _signature_client(connected_client, {"zimbraPrefDefaultSignatureId": "s2"},
                                   [HTML_SIGNATURE, TEXT_SIGNATURE])
        signature = _account_signature(client, reply=False)
        assert signature["name"] == "Short"
        assert signature["below_quote"] is False

    def test_reply_signature_preferred_when_replying(self, connected_client):
        identity = {"zimbraPrefDefaultSignatureId": "s1", "zimbraPrefForwardReplySignatureId": "s2"}
        client = _signature_client(connected_client, identity, [HTML_SIGNATURE, TEXT_SIGNATURE])
        assert _account_signature(client, reply=True)["name"] == "Short"
        assert _account_signature(client, reply=False)["name"] == "Work"

    def test_reply_falls_back_to_default(self, connected_client):
        client = _signature_client(connected_client, {"zimbraPrefDefaultSignatureId": "s1"},
                                   [HTML_SIGNATURE, TEXT_SIGNATURE])
        assert _account_signature(client, reply=True)["name"] == "Work"

    def test_reply_without_signature(self, connected_client):
        identity = {
            "zimbraPrefDefaultSignatureId": "s1",
            "zimbraPrefForwardReplySignatureId": "11111111-1111-1111-1111-111111111111",
        }
        client = _signature_client(connected_client, identity, [HTML_SIGNATURE])
        assert _account_signature(client, reply=True) is None

    def test_single_signature_without_default(self, connected_client):
        client = _signature_client(connected_client, {}, [HTML_SIGNATURE])
        assert _account_signature(client, reply=False)["name"] == "Work"

    def test_several_signatures_without_default(self, connected_client):
        client = _signature_client(connected_client, {}, [HTML_SIGNATURE, TEXT_SIGNATURE])
        assert _account_signature(client, reply=False) is None

    def test_unknown_default_id(self, connected_client):
        client = _signature_client(connected_client, {"zimbraPrefDefaultSignatureId": "gone"},
                                   [HTML_SIGNATURE])
        assert _account_signature(client, reply=False) is None

    def test_internet_style_goes_below_quote(self, connected_client):
        identity = {"zimbraPrefDefaultSignatureId": "s1", "zimbraPrefMailSignatureStyle": "internet"}
        client = _signature_client(connected_client, identity, [HTML_SIGNATURE])
        assert _account_signature(client, reply=False)["below_quote"] is True


class TestAppendSignature:
    def test_plain_body_plain_signature(self):
        body, html = _append_signature("Hello", None, TEXT_SIGNATURE)
        assert body == "Hello\n\n-- \nBob\nACME"
        assert html is None

    def test_plain_body_html_signature_becomes_html(self):
        body, html = _append_signature("Hi <you>\nthere", None, HTML_SIGNATURE)
        assert body.endswith("-- \nBob - ACME")
        assert html.startswith("Hi &lt;you&gt;<br>there")
        assert "<b>Bob</b>" in html

    def test_html_body_plain_signature(self):
        body, html = _append_signature("Hello", "<p>Hello</p>", TEXT_SIGNATURE)
        assert html.startswith("<p>Hello</p>")
        assert "Bob<br>ACME" in html

    def test_signature_html_is_sanitised(self):
        signature = {**HTML_SIGNATURE, "html": (
            '<p>Bob</p><script>bad()</script><img src="https://x.test/logo.png"><img src="cid:a">'
        )}
        _, html = _append_signature("Hi", None, signature)
        assert "script" not in html and "cid:" not in html
        assert 'src="https://x.test/logo.png"' in html

    def test_empty_body(self):
        body, _ = _append_signature("", None, TEXT_SIGNATURE)
        assert body == "-- \nBob\nACME"


class TestSignatureTools:
    def test_not_fetched_by_default(self, email_tools):
        tools, client = email_tools
        client.get_signatures = MagicMock()
        client.create_draft = MagicMock(return_value={"m": {"id": "80"}})
        result = tools["create_draft"](to=["b@test.com"], subject="Hi", body="Hello")
        client.get_signatures.assert_not_called()
        assert "signature" not in result

    def test_draft_with_signature(self, email_tools):
        tools, client = email_tools
        _signature_client(client, {"zimbraPrefDefaultSignatureId": "s1"}, [HTML_SIGNATURE])
        client.create_draft = MagicMock(return_value={"m": {"id": "81"}})

        result = tools["create_draft"](to=["b@test.com"], subject="Hi",
                                       body_html="<p>Hello</p>", append_signature=True)

        args, kwargs = client.create_draft.call_args
        assert kwargs["body_html"].startswith("<p>Hello</p>")
        assert "<b>Bob</b>" in kwargs["body_html"]
        assert args[2].endswith("-- \nBob - ACME")
        assert result["signature"] == "Work"
        assert result["format"] == "html"

    def test_no_signature_available(self, email_tools):
        tools, client = email_tools
        _signature_client(client, {}, [])
        client.create_draft = MagicMock(return_value={"m": {"id": "82"}})
        result = tools["create_draft"](to=["b@test.com"], subject="Hi", body="Hello",
                                       append_signature=True)
        assert client.create_draft.call_args.args[2] == "Hello"
        assert result["signature"] is None

    def test_reply_signature_above_quote(self, email_tools):
        tools, client = email_tools
        _signature_client(client, {"zimbraPrefDefaultSignatureId": "s1"}, [HTML_SIGNATURE])
        client.get_message = MagicMock(return_value=HTML_ORIGINAL)
        client.create_draft = MagicMock(return_value={"m": {"id": "83"}})

        tools["create_draft"](to=["jonathan@customer.test"], subject="RE: Supplier pricing",
                              body_html="<p>Thanks</p>", orig_msg_id="9", reply_type="r",
                              append_signature=True)

        args, kwargs = client.create_draft.call_args
        html = kwargs["body_html"]
        assert html.index("Thanks") < html.index("<b>Bob</b>") < html.index("<blockquote")
        assert args[2].index("-- \nBob") < args[2].index("> Original plain")

    def test_reply_signature_below_quote(self, email_tools):
        tools, client = email_tools
        identity = {"zimbraPrefDefaultSignatureId": "s1", "zimbraPrefMailSignatureStyle": "internet"}
        _signature_client(client, identity, [HTML_SIGNATURE])
        client.get_message = MagicMock(return_value=HTML_ORIGINAL)
        client.create_draft = MagicMock(return_value={"m": {"id": "84"}})

        tools["create_draft"](to=["jonathan@customer.test"], subject="RE: Supplier pricing",
                              body_html="<p>Thanks</p>", orig_msg_id="9", reply_type="r",
                              append_signature=True)

        args, kwargs = client.create_draft.call_args
        html = kwargs["body_html"]
        assert html.index("</blockquote>") < html.index("<b>Bob</b>")
        assert args[2].index("> Original plain") < args[2].index("-- \nBob")

    def test_server_default_applies_when_omitted(self, email_tools):
        tools, client = email_tools
        client.config.append_signature = True
        _signature_client(client, {"zimbraPrefDefaultSignatureId": "s2"}, [TEXT_SIGNATURE])
        client.create_draft = MagicMock(return_value={"m": {"id": "85"}})

        result = tools["create_draft"](to=["b@test.com"], subject="Hi", body="Hello")

        assert client.create_draft.call_args.args[2] == "Hello\n\n-- \nBob\nACME"
        assert result["signature"] == "Short"

    def test_explicit_false_overrides_server_default(self, email_tools):
        tools, client = email_tools
        client.config.append_signature = True
        client.get_signatures = MagicMock()
        client.create_draft = MagicMock(return_value={"m": {"id": "86"}})

        result = tools["create_draft"](to=["b@test.com"], subject="Hi", body="Hello",
                                       append_signature=False)

        client.get_signatures.assert_not_called()
        assert client.create_draft.call_args.args[2] == "Hello"
        assert "signature" not in result

    @pytest.mark.parametrize(("append_signature", "signed"), [(None, False), (True, True)])
    def test_server_default_skips_existing_draft(self, email_tools, append_signature, signed):
        tools, client = email_tools
        client.config.append_signature = True
        _signature_client(client, {"zimbraPrefDefaultSignatureId": "s2"}, [TEXT_SIGNATURE])
        client.create_draft = MagicMock(return_value={"m": {"id": "87"}})

        result = tools["create_draft"](to=["b@test.com"], subject="Hi", body="Hello", draft_id="87",
                                       append_signature=append_signature)

        assert client.get_signatures.called is signed
        assert ("Bob" in client.create_draft.call_args.args[2]) is signed
        assert ("signature" in result) is signed

    def test_send_existing_draft_skips_server_default(self, connected_client):
        cfg = ZimbraConfig(url="https://z.test", user="u", password="p", enable_send=True)
        tools = capture_tools(register_email_tools, connected_client, cfg)
        connected_client.config.append_signature = True
        connected_client.get_signatures = MagicMock()
        connected_client.send_message = MagicMock(return_value={"m": {"id": "203"}})

        result = tools["send_email"](to=["bob@test.com"], subject="Test", body="Hello", draft_id="87")

        connected_client.get_signatures.assert_not_called()
        assert connected_client.send_message.call_args.args[2] == "Hello"
        assert "signature" not in result

    def test_rejected_draft_does_not_fetch_signature(self, email_tools):
        tools, client = email_tools
        _signature_client(client, {}, [])
        assert tools["create_draft"](body="Hello", append_signature=True)["success"] is False
        client.get_default_identity.assert_not_called()

    def test_send_email_with_signature(self, connected_client):
        cfg = ZimbraConfig(url="https://z.test", user="u", password="p", enable_send=True)
        tools = capture_tools(register_email_tools, connected_client, cfg)
        _signature_client(connected_client, {"zimbraPrefDefaultSignatureId": "s2"}, [TEXT_SIGNATURE])
        connected_client.send_message = MagicMock(return_value={"m": {"id": "202"}})

        result = tools["send_email"](to=["bob@test.com"], subject="Test", body="Hello",
                                     append_signature=True)

        args, kwargs = connected_client.send_message.call_args
        assert args[2] == "Hello\n\n-- \nBob\nACME"
        assert kwargs["body_html"] is None
        assert result["signature"] == "Short"


class TestSignatureByName:
    @pytest.fixture
    def named(self, connected_client):
        cfg = ZimbraConfig(url="https://z.test", user="u", password="p", enable_send=True)
        tools = capture_tools(register_email_tools, connected_client, cfg)
        _signature_client(connected_client, {"zimbraPrefDefaultSignatureId": "s1"}, [HTML_SIGNATURE, TEXT_SIGNATURE])
        connected_client.create_draft = MagicMock(return_value={"m": {"id": "90"}})
        connected_client.send_message = MagicMock(return_value={"m": {"id": "91"}})
        return tools, connected_client

    @pytest.mark.parametrize(("tool", "method"), [("create_draft", "create_draft"), ("send_email", "send_message")])
    @pytest.mark.parametrize("extra", [{}, {"draft_id": "90"}, {"append_signature": True}])
    def test_name_is_enough(self, named, tool, method, extra):
        tools, client = named
        result = tools[tool](to=["b@test.com"], subject="Hi", body="Hello", signature_name="Short", **extra)
        assert getattr(client, method).call_args.args[2] == "Hello\n\n-- \nBob\nACME"
        assert result["signature"] == "Short"

    @pytest.mark.parametrize("reply_type", ["r", "w"])
    @pytest.mark.parametrize(("style", "below"), [("outlook", False), ("internet", True)])
    def test_reply_uses_name_and_account_placement(self, named, reply_type, style, below):
        tools, client = named
        identity = {"zimbraPrefForwardReplySignatureId": "s1", "zimbraPrefMailSignatureStyle": style}
        _signature_client(client, identity, [HTML_SIGNATURE, TEXT_SIGNATURE])
        client.get_message = MagicMock(return_value=HTML_ORIGINAL)
        result = tools["create_draft"](to=["b@test.com"], subject="Hi", body_html="<p>Thanks</p>",
                                       orig_msg_id="9", reply_type=reply_type, signature_name="Short")
        html = client.create_draft.call_args.kwargs["body_html"]
        assert (html.index("Bob<br>ACME") > html.index("<b>bold</b>")) is below
        assert result["signature"] == "Short"

    def test_name_overrides_no_signature_preference(self, named):
        tools, client = named
        client.get_default_identity.return_value = {
            "zimbraPrefDefaultSignatureId": "11111111-1111-1111-1111-111111111111",
        }
        result = tools["create_draft"](to=["b@test.com"], subject="Hi", body="Hello", signature_name="Short")
        assert result["signature"] == "Short"

    @pytest.mark.parametrize("tool", ["create_draft", "send_email"])
    @pytest.mark.parametrize("name", ["Nope", "short", ""])
    def test_unknown_name_lists_names_and_writes_nothing(self, named, tool, name):
        tools, client = named
        result = tools[tool](to=["b@test.com"], subject="Hi", body="Hello", signature_name=name)
        assert result["success"] is False
        assert '"Work", "Short"' in result["error"]
        client.create_draft.assert_not_called()
        client.send_message.assert_not_called()

    def test_account_without_signature(self, named):
        tools, client = named
        client.get_signatures.return_value = []
        result = tools["create_draft"](to=["b@test.com"], subject="Hi", body="Hello", signature_name="Work")
        assert result["success"] is False
        assert "none" in result["error"]

    @pytest.mark.parametrize("tool", ["create_draft", "send_email"])
    def test_name_with_append_signature_false_is_refused(self, named, tool):
        tools, client = named
        result = tools[tool](to=["b@test.com"], subject="Hi", body="Hello",
                             signature_name="Short", append_signature=False)
        assert result["success"] is False
        client.create_draft.assert_not_called()
        client.send_message.assert_not_called()
