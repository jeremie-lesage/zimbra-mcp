"""MCP tools for Zimbra contact management."""

from typing import Any

from mcp.server.fastmcp import FastMCP

from zimbra_mcp.client import ZimbraClient
from zimbra_mcp.tools.emails import _flatten_folders, _root_folders

# Mapping from Python snake_case to Zimbra camelCase attribute names
_ATTR_MAP = {
    "first_name": "firstName",
    "last_name": "lastName",
    "email": "email",
    "mobile_phone": "mobilePhone",
    "work_phone": "workPhone",
    "home_phone": "homePhone",
    "company": "company",
    "job_title": "jobTitle",
    "notes": "notes",
    "email2": "email2",
    "email3": "email3",
    "work_street": "workStreet",
    "work_city": "workCity",
    "work_postal_code": "workPostalCode",
    "work_state": "workState",
    "work_country": "workCountry",
    "work_url": "workURL",
    "home_street": "homeStreet",
    "home_city": "homeCity",
    "home_postal_code": "homePostalCode",
    "home_state": "homeState",
    "home_country": "homeCountry",
    "home_url": "homeURL",
}

# Reverse mapping for parsing responses
_ATTR_MAP_REVERSE = {v: k for k, v in _ATTR_MAP.items()}


def _build_contact_attrs(**kwargs: str | None) -> list[dict[str, str]]:
    """Convert keyword arguments to Zimbra contact attribute list.

    Only includes non-None values.
    """
    attrs = []
    for python_name, value in kwargs.items():
        if value is not None and python_name in _ATTR_MAP:
            attrs.append({"n": _ATTR_MAP[python_name], "_content": value})
    return attrs


_FILE_AS_CODES = {
    "last_first": "1",
    "first_last": "2",
    "company": "3",
    "last_first_company": "4",
    "first_last_company": "5",
    "company_last_first": "6",
    "company_first_last": "7",
}
_FILE_AS_NAMES = {code: name for name, code in _FILE_AS_CODES.items()}
_FILE_AS_CUSTOM = "custom:"


def _encode_file_as(value: str) -> str | None:
    """Translate a readable file_as value to Zimbra's fileAs code ("" resets it, None if invalid)."""
    if value == "default":
        return ""
    if value.startswith(_FILE_AS_CUSTOM) and value[len(_FILE_AS_CUSTOM):].strip():
        return f"8:{value[len(_FILE_AS_CUSTOM):]}"
    return _FILE_AS_CODES.get(value)


def _decode_file_as(code: str) -> str:
    """Translate Zimbra's fileAs code to its readable file_as value."""
    if code.startswith("8:"):
        return f"{_FILE_AS_CUSTOM}{code[2:]}"
    return _FILE_AS_NAMES.get(code, code)


_FILE_AS_ERROR = (
    "file_as must be one of " + ", ".join(_FILE_AS_CODES) + ', "custom:<text>" or "default"'
)


def _full_name(first_name: str | None, last_name: str | None) -> str:
    """Join first and last name the way Zimbra displays them."""
    return " ".join(part.strip() for part in (first_name, last_name) if part and part.strip())


def _first_contact(result: dict[str, Any]) -> dict:
    cn = result.get("cn", {})
    if isinstance(cn, list):
        return cn[0] if cn else {}
    return cn


def _parse_contact(cn: dict, folder_lookup: dict[str, str] | None = None) -> dict[str, Any]:
    """Parse a Zimbra contact response into a readable dict."""
    folder_id = cn.get("l")
    contact: dict[str, Any] = {
        "id": cn.get("id"),
        "folder": folder_id,
    }

    if folder_lookup and folder_id:
        contact["folder_path"] = folder_lookup.get(folder_id, folder_id)

    # pythonzimbra returns attributes as a flat dict in "_attrs"
    attrs = cn.get("_attrs", {})
    for zimbra_name, value in attrs.items():
        if zimbra_name == "fileAs":
            contact["file_as"] = _decode_file_as(str(value))
        elif zimbra_name in _ATTR_MAP_REVERSE:
            contact[_ATTR_MAP_REVERSE[zimbra_name]] = value
        else:
            contact[zimbra_name] = value

    return contact


def _build_folder_lookup(client: ZimbraClient) -> dict[str, str]:
    """Build a folder ID to path lookup from the folder tree."""
    result = client.get_folder("/")
    lookup: dict[str, str] = {}

    def _walk(folder: dict, path: str = "") -> None:
        name = folder.get("name", "")
        folder_path = f"{path}/{name}" if path else name
        fid = folder.get("id")
        if fid:
            lookup[str(fid)] = folder_path
        for sub in (folder.get("folder", []) if isinstance(folder.get("folder", []), list) else [folder["folder"]]):
            _walk(sub, folder_path)

    folder_data = result.get("folder", {})
    if isinstance(folder_data, list):
        for f in folder_data:
            _walk(f)
    else:
        _walk(folder_data)

    return lookup


def register_contact_tools(mcp: FastMCP, client: ZimbraClient) -> None:
    """Register contact management tools.

    Args:
        mcp: FastMCP instance
        client: Zimbra client
    """
    _folder_cache: dict[str, str] = {}

    def _get_folder_lookup() -> dict[str, str]:
        if not _folder_cache:
            _folder_cache.update(_build_folder_lookup(client))
        return _folder_cache

    @mcp.tool()
    def search_contacts(
        query: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Search contacts in the address book.

        Args:
            query: Search query (searches across all fields). Use "*" or empty string for all contacts.
            limit: Maximum number of results (default: 50)
            offset: Offset for pagination

        Returns:
            List of matching contacts
        """
        search_query = query if query else "*"
        result = client.search_contacts(search_query, limit=limit, offset=offset)

        contacts_raw = result.get("cn", [])
        if not isinstance(contacts_raw, list):
            contacts_raw = [contacts_raw] if contacts_raw else []

        folder_lookup = _get_folder_lookup()
        contacts = [_parse_contact(cn, folder_lookup) for cn in contacts_raw]

        return {
            "contacts": contacts,
            "total": result.get("total", len(contacts)),
            "more": result.get("more", False),
            "offset": offset,
        }

    @mcp.tool()
    def list_address_books() -> dict[str, Any]:
        """List the contact address books, shared ones included.

        Returns:
            Address books with their ID (usable as folder_id in create_contact and
            update_contact), path and contact count; shared ones carry "owner"
        """
        folders: list[dict] = []
        for root in _root_folders(client.get_folder("/", traverse_mountpoints=True)):
            _flatten_folders(root, folders)

        keys = ("id", "path", "total_count", "shared", "owner")
        books = [
            {key: folder[key] for key in keys if key in folder}
            for folder in folders
            if folder.get("view") == "contact"
        ]
        return {"address_books": books, "total": len(books)}

    @mcp.tool()
    def get_contact(contact_id: str) -> dict[str, Any]:
        """Retrieve a contact by its ID.

        Args:
            contact_id: Contact ID (obtained via search_contacts)

        Returns:
            Full contact details
        """
        result = client.get_contact(contact_id)

        cn = result.get("cn", {})
        if isinstance(cn, list):
            cn = cn[0] if cn else {}

        return _parse_contact(cn, _get_folder_lookup())

    @mcp.tool()
    def create_contact(
        first_name: str | None = None,
        last_name: str | None = None,
        email: str | None = None,
        mobile_phone: str | None = None,
        work_phone: str | None = None,
        home_phone: str | None = None,
        company: str | None = None,
        job_title: str | None = None,
        notes: str | None = None,
        folder_id: str | None = None,
        full_name: str | None = None,
        email2: str | None = None,
        email3: str | None = None,
        work_street: str | None = None,
        work_city: str | None = None,
        work_postal_code: str | None = None,
        work_state: str | None = None,
        work_country: str | None = None,
        work_url: str | None = None,
        home_street: str | None = None,
        home_city: str | None = None,
        home_postal_code: str | None = None,
        home_state: str | None = None,
        home_country: str | None = None,
        home_url: str | None = None,
        file_as: str | None = None,
    ) -> dict[str, Any]:
        """Create a new contact.

        Args:
            first_name: First name
            last_name: Last name
            email: Email address
            mobile_phone: Mobile phone number
            work_phone: Work phone number
            home_phone: Home phone number
            company: Company name
            job_title: Job title
            notes: Notes
            folder_id: Address book ID (default: Contacts; see list_address_books)
            full_name: Full name, stored as its own field by Zimbra
            email2: Second email address
            email3: Third email address
            work_street: Work street address
            work_city: Work city
            work_postal_code: Work postal code
            work_state: Work state or region
            work_country: Work country
            work_url: Work website
            home_street: Home street address
            home_city: Home city
            home_postal_code: Home postal code
            home_state: Home state or region
            home_country: Home country
            home_url: Personal website
            file_as: How the address book lists the contact: "first_last",
                "last_first", "company", "first_last_company", "last_first_company",
                "company_first_last", "company_last_first" or "custom:<text>"

        Returns:
            Information about the created contact
        """
        attrs = _build_contact_attrs(**locals())
        if full_name is not None:
            attrs.append({"n": "fullName", "_content": full_name})
        if file_as is not None:
            code = _encode_file_as(file_as)
            if code is None:
                return {"success": False, "error": _FILE_AS_ERROR}
            if code:
                attrs.append({"n": "fileAs", "_content": code})

        if not attrs:
            return {
                "success": False,
                "error": "At least one field must be provided",
            }

        result = client.create_contact(folder_id, attrs)

        contact = _parse_contact(_first_contact(result), _get_folder_lookup())
        return {
            "success": True,
            "contact": contact,
        }

    @mcp.tool()
    def update_contact(
        contact_id: str,
        first_name: str | None = None,
        last_name: str | None = None,
        email: str | None = None,
        mobile_phone: str | None = None,
        work_phone: str | None = None,
        home_phone: str | None = None,
        company: str | None = None,
        job_title: str | None = None,
        notes: str | None = None,
        full_name: str | None = None,
        folder_id: str | None = None,
        email2: str | None = None,
        email3: str | None = None,
        work_street: str | None = None,
        work_city: str | None = None,
        work_postal_code: str | None = None,
        work_state: str | None = None,
        work_country: str | None = None,
        work_url: str | None = None,
        home_street: str | None = None,
        home_city: str | None = None,
        home_postal_code: str | None = None,
        home_state: str | None = None,
        home_country: str | None = None,
        home_url: str | None = None,
        file_as: str | None = None,
    ) -> dict[str, Any]:
        """Update an existing contact.

        Only provided fields will be updated; others remain unchanged. Changing
        first_name or last_name also sets the full name to "first last", unless
        full_name is given.

        Args:
            contact_id: Contact ID (obtained via search_contacts)
            first_name: First name
            last_name: Last name
            email: Email address
            mobile_phone: Mobile phone number
            work_phone: Work phone number
            home_phone: Home phone number
            company: Company name
            job_title: Job title
            notes: Notes
            full_name: Full name, stored as its own field by Zimbra
            folder_id: Move the contact to this address book (e.g. from Emailed Contacts
                to Contacts; see list_address_books)
            email2: Second email address
            email3: Third email address
            work_street: Work street address
            work_city: Work city
            work_postal_code: Work postal code
            work_state: Work state or region
            work_country: Work country
            work_url: Work website
            home_street: Home street address
            home_city: Home city
            home_postal_code: Home postal code
            home_state: Home state or region
            home_country: Home country
            home_url: Personal website
            file_as: How the address book lists the contact: "first_last",
                "last_first", "company", "first_last_company", "last_first_company",
                "company_first_last", "company_last_first", "custom:<text>", or
                "default" to remove the setting

        Returns:
            Updated contact information
        """
        attrs = _build_contact_attrs(**locals())
        if file_as is not None:
            code = _encode_file_as(file_as)
            if code is None:
                return {"success": False, "error": _FILE_AS_ERROR}
            attrs.append({"n": "fileAs", "_content": code})
        if full_name is None and (first_name is not None or last_name is not None):
            current = _first_contact(client.get_contact(contact_id)).get("_attrs", {})
            full_name = _full_name(
                first_name if first_name is not None else current.get("firstName"),
                last_name if last_name is not None else current.get("lastName"),
            )
        if full_name is not None:
            attrs.append({"n": "fullName", "_content": full_name})

        if not attrs and not folder_id:
            return {
                "success": False,
                "error": "At least one field or folder_id must be provided",
            }

        if attrs:
            client.modify_contact(contact_id, attrs)
        if folder_id:
            client.move_contact(contact_id, folder_id)

        contact = _parse_contact(_first_contact(client.get_contact(contact_id)), _get_folder_lookup())
        return {
            "success": True,
            "contact": contact,
        }

    @mcp.tool()
    def delete_contact(contact_ids: list[str], hard_delete: bool = False) -> dict[str, Any]:
        """Delete one or more contacts.

        By default, contacts are moved to Trash (soft delete).
        Permanent deletion is refused unless the server was started with
        ZIMBRA_ENABLE_HARD_DELETE=true. Even then, only set hard_delete=True
        if the user explicitly asks for permanent deletion.

        Args:
            contact_ids: List of contact IDs to delete
            hard_delete: If True, permanently delete (ONLY when explicitly requested by user); otherwise move to Trash (default: False)

        Returns:
            Deletion confirmation
        """
        if hard_delete and not client.config.enable_hard_delete:
            return {
                "success": False,
                "error": "Permanent deletion is disabled (ZIMBRA_ENABLE_HARD_DELETE). "
                "Use hard_delete=False to move the contacts to Trash.",
            }
        client.delete_contacts(contact_ids, hard_delete=hard_delete)

        return {
            "success": True,
            "deleted_count": len(contact_ids),
            "deleted_ids": contact_ids,
            "hard_delete": hard_delete,
        }
