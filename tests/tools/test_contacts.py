"""Tests for contact tools."""

from unittest.mock import MagicMock

import pytest

from tests.conftest import capture_tools
from zimbra_mcp.tools.contacts import (
    _ATTR_MAP,
    _build_contact_attrs,
    _decode_file_as,
    _encode_file_as,
    _parse_contact,
    register_contact_tools,
)


class TestBuildContactAttrs:
    def test_basic_attrs(self):
        attrs = _build_contact_attrs(first_name="John", last_name="Doe", email="john@test.com")
        assert len(attrs) == 3
        names = {a["n"] for a in attrs}
        assert "firstName" in names
        assert "lastName" in names
        assert "email" in names

    def test_none_values_excluded(self):
        attrs = _build_contact_attrs(first_name="John", last_name=None)
        assert len(attrs) == 1
        assert attrs[0]["n"] == "firstName"

    def test_unknown_keys_ignored(self):
        attrs = _build_contact_attrs(first_name="John", unknown_field="value")
        assert len(attrs) == 1

    def test_empty(self):
        attrs = _build_contact_attrs()
        assert attrs == []


class TestParseContact:
    def test_basic_parse(self):
        cn = {
            "id": "100",
            "l": "7",
            "_attrs": {
                "firstName": "Alice",
                "lastName": "Smith",
                "email": "alice@test.com",
                "company": "Acme",
            },
        }
        result = _parse_contact(cn)
        assert result["id"] == "100"
        assert result["first_name"] == "Alice"
        assert result["last_name"] == "Smith"
        assert result["email"] == "alice@test.com"
        assert result["company"] == "Acme"

    def test_with_folder_lookup(self):
        cn = {"id": "101", "l": "7", "_attrs": {}}
        lookup = {"7": "USER_ROOT/Contacts"}
        result = _parse_contact(cn, folder_lookup=lookup)
        assert result["folder_path"] == "USER_ROOT/Contacts"

    def test_unknown_attrs_preserved(self):
        cn = {"id": "102", "_attrs": {"customField": "value"}}
        result = _parse_contact(cn)
        assert result["customField"] == "value"


@pytest.fixture
def contact_tools(connected_client):
    # Mock get_folder for the folder lookup cache
    connected_client.get_folder = MagicMock(return_value={
        "folder": {"id": "1", "name": "ROOT", "folder": [
            {"id": "7", "name": "Contacts"},
        ]}
    })
    tools = capture_tools(register_contact_tools, connected_client)
    return tools, connected_client


class TestSearchContacts:
    def test_search(self, contact_tools):
        tools, client = contact_tools
        client.search_contacts = MagicMock(return_value={
            "cn": [
                {"id": "100", "l": "7", "_attrs": {"firstName": "Alice", "email": "a@test.com"}},
            ],
            "total": 1,
            "more": False,
        })

        result = tools["search_contacts"]("Alice")
        assert len(result["contacts"]) == 1
        assert result["contacts"][0]["first_name"] == "Alice"

    def test_search_empty_query(self, contact_tools):
        tools, client = contact_tools
        client.search_contacts = MagicMock(return_value={"cn": [], "total": 0})

        result = tools["search_contacts"]()
        client.search_contacts.assert_called_once_with("*", limit=50, offset=0)


class TestGetContact:
    def test_get_contact(self, contact_tools):
        tools, client = contact_tools
        client.get_contact = MagicMock(return_value={
            "cn": {"id": "100", "l": "7", "_attrs": {"firstName": "Bob"}}
        })

        result = tools["get_contact"]("100")
        assert result["first_name"] == "Bob"


class TestCreateContact:
    def test_create(self, contact_tools):
        tools, client = contact_tools
        client.create_contact = MagicMock(return_value={
            "cn": {"id": "200", "l": "7", "_attrs": {"firstName": "New", "email": "new@test.com"}}
        })

        result = tools["create_contact"](first_name="New", email="new@test.com")
        assert result["success"] is True
        assert result["contact"]["first_name"] == "New"

    def test_create_empty_fails(self, contact_tools):
        tools, client = contact_tools

        result = tools["create_contact"]()
        assert result["success"] is False
        assert "At least one field" in result["error"]


    def test_create_with_full_name(self, contact_tools):
        tools, client = contact_tools
        client.create_contact = MagicMock(return_value={"cn": {"id": "200", "l": "7", "_attrs": {}}})

        tools["create_contact"](first_name="Ann", full_name="Dr Ann Lee")
        attrs = client.create_contact.call_args.args[1]
        assert {"n": "fullName", "_content": "Dr Ann Lee"} in attrs


def _sent_attrs(client) -> dict[str, str]:
    return {a["n"]: a["_content"] for a in client.modify_contact.call_args.args[1]}


class TestUpdateContact:
    @pytest.fixture
    def stored(self, contact_tools):
        tools, client = contact_tools
        client.get_contact = MagicMock(return_value={"cn": {"id": "100", "l": "13", "_attrs": {
            "firstName": "matthieu", "lastName": "fabre", "fullName": "matthieu fabre",
        }}})
        client.modify_contact = MagicMock(return_value={})
        client.move_contact = MagicMock(return_value={})
        return tools, client

    def test_update(self, stored):
        tools, client = stored

        result = tools["update_contact"]("100", company="ACME")
        assert result["success"] is True
        assert _sent_attrs(client) == {"company": "ACME"}

    def test_names_recompute_full_name(self, stored):
        tools, client = stored

        tools["update_contact"]("100", first_name="Matthieu", last_name="FABRE")
        assert _sent_attrs(client)["fullName"] == "Matthieu FABRE"

    def test_one_name_keeps_the_stored_other(self, stored):
        tools, client = stored

        tools["update_contact"]("100", last_name="FABRE")
        assert _sent_attrs(client)["fullName"] == "matthieu FABRE"

    def test_explicit_full_name_wins(self, stored):
        tools, client = stored

        tools["update_contact"]("100", first_name="Matthieu", full_name="M. Fabre")
        assert _sent_attrs(client)["fullName"] == "M. Fabre"

    def test_move_only(self, stored):
        tools, client = stored

        result = tools["update_contact"]("100", folder_id="7")
        assert result["success"] is True
        client.modify_contact.assert_not_called()
        client.move_contact.assert_called_once_with("100", "7")

    def test_update_empty_fails(self, contact_tools):
        tools, client = contact_tools

        result = tools["update_contact"]("100")
        assert result["success"] is False


class TestExtendedFields:
    def test_update_sends_address_and_web_fields(self, contact_tools):
        tools, client = contact_tools
        client.modify_contact = MagicMock(return_value={})
        client.get_contact = MagicMock(return_value={"cn": {"id": "100", "_attrs": {}}})

        tools["update_contact"](
            "100", email2="b@x.test", work_street="1 rue X", work_postal_code="21000",
            work_city="Dijon", work_url="https://x.test",
        )
        assert _sent_attrs(client) == {
            "email2": "b@x.test", "workStreet": "1 rue X", "workPostalCode": "21000",
            "workCity": "Dijon", "workURL": "https://x.test",
        }

    def test_create_sends_home_address(self, contact_tools):
        tools, client = contact_tools
        client.create_contact = MagicMock(return_value={"cn": {"id": "200", "_attrs": {}}})

        tools["create_contact"](first_name="Ann", home_city="Lyon", home_country="France")
        names = {a["n"]: a["_content"] for a in client.create_contact.call_args.args[1]}
        assert names == {"firstName": "Ann", "homeCity": "Lyon", "homeCountry": "France"}

    def test_parse_maps_extended_fields(self):
        contact = _parse_contact({"id": "1", "_attrs": {"workCity": "Dijon", "email3": "c@x.test"}})
        assert contact["work_city"] == "Dijon"
        assert contact["email3"] == "c@x.test"


class TestFileAs:
    @pytest.mark.parametrize("value, code", [
        ("last_first", "1"),
        ("first_last", "2"),
        ("company_first_last", "7"),
        ("custom:Dr Lee", "8:Dr Lee"),
        ("default", ""),
    ])
    def test_round_trip(self, value, code):
        assert _encode_file_as(value) == code
        if code:
            assert _decode_file_as(code) == value

    @pytest.mark.parametrize("value", ["Last, First", "1", "custom:", "custom:  "])
    def test_invalid(self, value):
        assert _encode_file_as(value) is None

    def test_unknown_code_kept(self):
        assert _decode_file_as("9") == "9"

    def test_parse_translates(self):
        assert _parse_contact({"id": "1", "_attrs": {"fileAs": "1"}})["file_as"] == "last_first"

    def test_update_sends_code(self, contact_tools):
        tools, client = contact_tools
        client.modify_contact = MagicMock(return_value={})
        client.get_contact = MagicMock(return_value={"cn": {"id": "100", "_attrs": {}}})

        tools["update_contact"]("100", file_as="first_last")
        assert _sent_attrs(client) == {"fileAs": "2"}

    def test_update_default_clears(self, contact_tools):
        tools, client = contact_tools
        client.modify_contact = MagicMock(return_value={})
        client.get_contact = MagicMock(return_value={"cn": {"id": "100", "_attrs": {}}})

        tools["update_contact"]("100", file_as="default")
        assert _sent_attrs(client) == {"fileAs": ""}

    def test_update_invalid_refused(self, contact_tools):
        tools, client = contact_tools
        client.modify_contact = MagicMock(return_value={})

        result = tools["update_contact"]("100", file_as="Nom, Prenom")
        assert result["success"] is False
        client.modify_contact.assert_not_called()

    def test_create_default_sends_nothing(self, contact_tools):
        tools, client = contact_tools
        client.create_contact = MagicMock(return_value={"cn": {"id": "200", "_attrs": {}}})

        tools["create_contact"](first_name="Ann", file_as="default")
        names = [a["n"] for a in client.create_contact.call_args.args[1]]
        assert names == ["firstName"]


class TestListAddressBooks:
    def test_only_contact_folders(self, contact_tools):
        tools, client = contact_tools
        client.get_folder = MagicMock(return_value={"folder": {"id": "1", "name": "USER_ROOT", "folder": [
            {"id": "2", "name": "Inbox", "view": "message", "n": 5},
            {"id": "7", "name": "Contacts", "view": "contact", "n": 180},
            {"id": "13", "name": "Emailed Contacts", "view": "contact", "n": 905},
        ], "link": [
            {"id": "50", "name": "Contacts de cindy", "view": "contact", "n": 712, "owner": "cindy@x.test"},
        ]}})

        result = tools["list_address_books"]()
        assert result["address_books"] == [
            {"id": "7", "path": "USER_ROOT/Contacts", "total_count": 180},
            {"id": "13", "path": "USER_ROOT/Emailed Contacts", "total_count": 905},
            {"id": "50", "path": "USER_ROOT/Contacts de cindy", "total_count": 712,
             "shared": True, "owner": "cindy@x.test"},
        ]


class TestContactToolSchemas:
    def test_tools_register_on_fastmcp(self, connected_client):
        import asyncio

        from mcp.server.fastmcp import FastMCP

        server = FastMCP("test")
        register_contact_tools(server, connected_client)
        tools = {t.name: t for t in asyncio.run(server.list_tools())}
        assert "work_postal_code" in tools["update_contact"].inputSchema["properties"]
        assert "list_address_books" in tools


class TestMoveContactClient:
    def test_request(self, connected_client):
        connected_client.request = MagicMock(return_value={})

        connected_client.move_contact("100", "7")
        connected_client.request.assert_called_once_with(
            "ContactActionRequest", "urn:zimbraMail",
            {"action": {"id": "100", "op": "move", "l": "7"}},
        )


class TestDeleteContact:
    def test_delete(self, contact_tools):
        tools, client = contact_tools
        client.delete_contacts = MagicMock()

        result = tools["delete_contact"](["100", "101"])
        assert result["success"] is True
        assert result["deleted_count"] == 2
        client.delete_contacts.assert_called_once_with(["100", "101"], hard_delete=False)

    def test_hard_delete_refused_by_default(self, contact_tools):
        tools, client = contact_tools
        client.delete_contacts = MagicMock()

        result = tools["delete_contact"](["100"], hard_delete=True)
        assert result["success"] is False
        client.delete_contacts.assert_not_called()

    def test_hard_delete_enabled(self, contact_tools):
        tools, client = contact_tools
        client.config.enable_hard_delete = True
        client.delete_contacts = MagicMock()

        result = tools["delete_contact"](["100"], hard_delete=True)
        assert result["success"] is True
        client.delete_contacts.assert_called_once_with(["100"], hard_delete=True)
