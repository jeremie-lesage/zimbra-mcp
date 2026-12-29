"""Zimbra SOAP Client."""

import urllib.error
import urllib.request
from typing import Any

from pythonzimbra.communication import Communication

from zimbra_mcp.config import ZimbraConfig
from zimbra_mcp.errors import (
    ZimbraAuthError,
    ZimbraConnectionError,
    ZimbraNotFoundError,
    ZimbraOperationError,
    ZimbraTwoFactorRequiredError,
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so the auth cookie is never forwarded to another URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect refused ({msg})", headers, fp)


_attachment_opener = urllib.request.build_opener(_NoRedirectHandler)


def _signature_content(html: str | None, text: str | None) -> list[dict[str, str]]:
    """Build the content of a signature, a missing part being empty."""
    return [
        {"type": "text/html", "_content": html or ""},
        {"type": "text/plain", "_content": text or ""},
    ]


def _body_part(body: str, body_html: str | None) -> dict[str, Any]:
    """Build the message body: plain text alone, or plain text plus HTML as alternatives."""
    if not body_html:
        return {"ct": "text/plain", "content": body}
    return {
        "ct": "multipart/alternative",
        "mp": [
            {"ct": "text/plain", "content": body},
            {"ct": "text/html", "content": body_html},
        ],
    }


class ZimbraClient:
    """Client for the Zimbra SOAP API."""

    def __init__(self, config: ZimbraConfig):
        """Initialize the Zimbra client.

        Args:
            config: Zimbra connection configuration
        """
        self.config = config
        self._comm: Communication | None = None
        self._token: str | None = None

    def connect(self) -> None:
        """Establish a connection and authenticate without a 2FA code.

        For accounts without two-factor auth this completes login. For 2FA
        accounts the server returns a 2FA-pending token, so this raises
        ``ZimbraTwoFactorRequiredError`` — complete login by calling
        :meth:`authenticate` with a current code instead.
        """
        self.authenticate()

    def authenticate(self, totp_code: str | None = None) -> None:
        """Authenticate to Zimbra, optionally completing two-factor auth.

        Sends a single ``AuthRequest`` (``urn:zimbraAccount``) with the account
        password and, when supplied, a ``twoFactorCode``. On a 2FA-enabled
        account a password-only request succeeds but returns a short-lived
        *partial* token flagged ``twoFactorAuthRequired``; we reject that and
        raise ``ZimbraTwoFactorRequiredError`` so the caller knows to supply a
        current code. A correct password + code yields a full session token.

        Args:
            totp_code: Current 6-digit code from the user's authenticator app.
        """
        try:
            if self._comm is None:
                self._comm = Communication(self.config.url, timeout=self.config.timeout)

            request = self._comm.gen_request()
            params: dict[str, Any] = {
                "account": {"by": "name", "_content": self.config.user},
                "password": {"_content": self.config.password},
            }
            if totp_code:
                params["twoFactorCode"] = {"_content": totp_code}
            request.add_request("AuthRequest", params, "urn:zimbraAccount")

            response = self._comm.send_request(request)

            if response.is_fault():
                fault_response = response.get_response()
                fault = fault_response.get("Fault", fault_response)
                reason = fault.get("Reason", {})
                msg = reason.get("Text", str(fault)) if isinstance(reason, dict) else str(fault)
                raise ZimbraAuthError(f"Zimbra authentication failed for {self.config.user}: {msg}")

            resp = response.get_response().get("AuthResponse", {})

            two_fa = resp.get("twoFactorAuthRequired")
            if isinstance(two_fa, dict):
                two_fa = two_fa.get("_content")
            if str(two_fa).lower() == "true":
                raise ZimbraTwoFactorRequiredError(
                    "Two-factor authentication required: re-authenticate with a current "
                    "code from your authenticator app."
                )

            token = resp.get("authToken")
            if isinstance(token, list):
                token = token[0] if token else None
            if isinstance(token, dict):
                token = token.get("_content")
            if not token:
                raise ZimbraAuthError("Zimbra authentication failed: no auth token returned")

            self._token = token

        except (ZimbraAuthError, ZimbraTwoFactorRequiredError):
            raise
        except Exception as e:
            raise ZimbraConnectionError(f"Unable to connect to Zimbra ({self.config.url}): {e}")

    def disconnect(self) -> None:
        """Close the connection."""
        self._comm = None
        self._token = None

    @property
    def is_connected(self) -> bool:
        """Check if the client is connected."""
        return self._token is not None

    def _ensure_connected(self) -> None:
        """Ensure the client is connected."""
        if not self.is_connected:
            self.connect()

    def request(self, request_name: str, namespace: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send a SOAP request to Zimbra.

        Args:
            request_name: Request name (e.g., SearchRequest)
            namespace: Request namespace (e.g., urn:zimbraMail)
            params: Request parameters

        Returns:
            Zimbra response as a dictionary
        """
        self._ensure_connected()

        try:
            return self._send(request_name, namespace, params)
        except ZimbraAuthError:
            self.connect()
            return self._send(request_name, namespace, params)

    def _send(self, request_name: str, namespace: str, params: dict[str, Any] | None) -> dict[str, Any]:
        if self._comm is None:
            raise ZimbraConnectionError("Client not initialized")

        try:
            request = self._comm.gen_request(token=self._token)

            request_params = params or {}
            request.add_request(request_name, request_params, namespace)

            response = self._comm.send_request(request)

            if response.is_fault():
                # Get error details from the response
                fault_response = response.get_response()
                fault = fault_response.get("Fault", fault_response)
                reason = fault.get("Reason", {})
                error_msg = reason.get("Text", str(fault)) if isinstance(reason, dict) else str(fault)
                detail = fault.get("Detail", {})
                code = detail.get("Error", {}).get("Code", "") if isinstance(detail, dict) else ""
                if code in ("service.AUTH_EXPIRED", "service.AUTH_REQUIRED"):
                    self._token = None
                    raise ZimbraAuthError(f"Zimbra session expired; re-authenticate: {error_msg}")
                if "no such" in error_msg.lower() or "not found" in error_msg.lower():
                    raise ZimbraNotFoundError(error_msg)
                raise ZimbraOperationError(error_msg)

            response_name = request_name.replace("Request", "Response")
            return response.get_response().get(response_name, {})

        except (ZimbraNotFoundError, ZimbraOperationError, ZimbraAuthError):
            raise
        except Exception as e:
            raise ZimbraOperationError(f"Error during request {request_name}: {e}")

    def search_messages(
        self,
        query: str,
        limit: int = 50,
        offset: int = 0,
        types: str = "message",
    ) -> dict[str, Any]:
        """Search for messages.

        Args:
            query: Zimbra search query (e.g., "in:inbox from:john")
            limit: Maximum number of results
            offset: Offset for pagination
            types: Types of items to search

        Returns:
            Search results
        """
        params = {
            "query": query,
            "limit": limit,
            "offset": offset,
            "types": types,
            "recip": 2,
            "locale": {"_content": "en_US"},
        }
        return self.request("SearchRequest", "urn:zimbraMail", params)

    def get_message(self, msg_id: str, raw: bool = False, external_images: bool = False) -> dict[str, Any]:
        """Retrieve a message by its ID.

        Args:
            msg_id: Message ID
            raw: If True, retrieve the raw message (MIME)
            external_images: Keep the src of external images, renamed to dfsrc by default

        Returns:
            Message details
        """
        params = {
            "m": {"id": msg_id, "html": 1, "raw": 1 if raw else 0},
        }
        if external_images:
            params["m"]["neuter"] = 0
        return self.request("GetMsgRequest", "urn:zimbraMail", params)

    def get_folder(self, folder_path: str = "/", traverse_mountpoints: bool = False) -> dict[str, Any]:
        """Retrieve a folder and its subfolders.

        Args:
            folder_path: Folder path
            traverse_mountpoints: Also return the subfolders of shared folders (mountpoints)

        Returns:
            Folder information
        """
        params: dict[str, Any] = {"folder": {"path": folder_path}}
        if traverse_mountpoints:
            params["tr"] = 1
        return self.request("GetFolderRequest", "urn:zimbraMail", params)

    def create_folder(self, name: str, parent_id: str, color: int | None = None) -> dict[str, Any]:
        """Create a mail folder.

        Args:
            name: Folder name
            parent_id: Parent folder ID ("<owner zimbraId>:<id>" for a folder of another mailbox)
            color: Folder color (0-127)

        Returns:
            The created folder
        """
        folder: dict[str, Any] = {"name": name, "l": parent_id, "view": "message"}
        if color is not None:
            folder["color"] = color
        return self.request("CreateFolderRequest", "urn:zimbraMail", {"folder": folder})

    def move_folder(self, folder_id: str, parent_id: str) -> dict[str, Any]:
        """Move a folder, with its emails and subfolders, under another folder.

        Args:
            folder_id: ID of the folder to move
            parent_id: Destination parent folder ID

        Returns:
            Operation result
        """
        params = {"action": {"id": folder_id, "op": "move", "l": parent_id}}
        return self.request("FolderActionRequest", "urn:zimbraMail", params)

    def move_messages(self, msg_ids: list[str], folder_id: str) -> dict[str, Any]:
        """Move messages to a folder.

        Args:
            msg_ids: List of message IDs
            folder_id: Destination folder ID

        Returns:
            Operation result
        """
        params = {
            "action": {
                "id": ",".join(msg_ids),
                "op": "move",
                "l": folder_id,
            }
        }
        return self.request("MsgActionRequest", "urn:zimbraMail", params)

    def mark_as_read(self, msg_ids: list[str], read: bool = True) -> dict[str, Any]:
        """Mark messages as read or unread.

        Args:
            msg_ids: List of message IDs
            read: True to mark as read, False for unread

        Returns:
            Operation result
        """
        op = "read" if read else "!read"
        params = {
            "action": {
                "id": ",".join(msg_ids),
                "op": op,
            }
        }
        return self.request("MsgActionRequest", "urn:zimbraMail", params)

    def flag_messages(self, msg_ids: list[str], flagged: bool = True) -> dict[str, Any]:
        """Set or clear the flag on messages.

        Args:
            msg_ids: List of message IDs
            flagged: True to flag, False to clear the flag

        Returns:
            Operation result
        """
        params = {
            "action": {
                "id": ",".join(msg_ids),
                "op": "flag" if flagged else "!flag",
            }
        }
        return self.request("MsgActionRequest", "urn:zimbraMail", params)

    def delete_messages(self, msg_ids: list[str], hard_delete: bool = False) -> dict[str, Any]:
        """Delete messages.

        Args:
            msg_ids: List of message IDs
            hard_delete: If True, permanently delete; otherwise move to Trash

        Returns:
            Operation result
        """
        op = "delete" if hard_delete else "trash"
        params = {
            "action": {
                "id": ",".join(msg_ids),
                "op": op,
            }
        }
        return self.request("MsgActionRequest", "urn:zimbraMail", params)

    def create_draft(
        self,
        to: list[str],
        subject: str,
        body: str,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        orig_msg_id: str | None = None,
        reply_type: str | None = None,
        attach_msg_id: str | None = None,
        body_html: str | None = None,
        draft_id: str | None = None,
        in_reply_to: str | None = None,
    ) -> dict[str, Any]:
        """Create an email draft, or replace an existing one.

        Args:
            to: Recipients
            subject: Subject
            body: Message body (plain text)
            cc: CC recipients
            bcc: BCC recipients
            orig_msg_id: Original message ID (for reply/forward)
            reply_type: "r" for reply, "w" for forward
            attach_msg_id: Message ID to attach as .eml (RFC 822)
            body_html: HTML version of the body, sent alongside the plain text
            draft_id: Existing draft ID to update in place
            in_reply_to: Message-ID of the message replied to (In-Reply-To header)

        Returns:
            Information about the created draft
        """
        addresses = [{"t": "f", "a": self.config.user}]
        addresses.extend([{"t": "t", "a": addr} for addr in to])
        if cc:
            addresses.extend([{"t": "c", "a": addr} for addr in cc])
        if bcc:
            addresses.extend([{"t": "b", "a": addr} for addr in bcc])

        params = {
            "m": {
                "e": addresses,
                "su": subject,
                "mp": _body_part(body, body_html),
            }
        }
        if draft_id:
            params["m"]["id"] = draft_id
        if orig_msg_id:
            params["m"]["origid"] = orig_msg_id
        if reply_type:
            params["m"]["rt"] = reply_type
        if attach_msg_id:
            params["m"]["attach"] = {"m": {"id": attach_msg_id}}
        if in_reply_to:
            params["m"]["irt"] = in_reply_to
        return self.request("SaveDraftRequest", "urn:zimbraMail", params)

    def send_message(
        self,
        to: list[str],
        subject: str,
        body: str,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        orig_msg_id: str | None = None,
        reply_type: str | None = None,
        attach_msg_id: str | None = None,
        draft_id: str | None = None,
        body_html: str | None = None,
    ) -> dict[str, Any]:
        """Send an email message.

        Args:
            to: Recipients
            subject: Subject
            body: Message body (plain text)
            body_html: HTML version of the body, sent alongside the plain text
            cc: CC recipients
            bcc: BCC recipients
            orig_msg_id: Original message ID (for reply/forward)
            reply_type: "r" for reply, "w" for forward
            attach_msg_id: Message ID to attach as .eml (RFC 822)
            draft_id: Draft ID to send (marks draft as sent)

        Returns:
            Information about the sent message
        """
        addresses = [{"t": "f", "a": self.config.user}]
        addresses.extend([{"t": "t", "a": addr} for addr in to])
        if cc:
            addresses.extend([{"t": "c", "a": addr} for addr in cc])
        if bcc:
            addresses.extend([{"t": "b", "a": addr} for addr in bcc])

        params = {
            "m": {
                "e": addresses,
                "su": subject,
                "mp": _body_part(body, body_html),
            }
        }
        if orig_msg_id:
            params["m"]["origid"] = orig_msg_id
        if reply_type:
            params["m"]["rt"] = reply_type
        if attach_msg_id:
            params["m"]["attach"] = {"m": {"id": attach_msg_id}}
        if draft_id:
            params["m"]["did"] = draft_id
        return self.request("SendMsgRequest", "urn:zimbraMail", params)

    def get_signatures(self) -> list[dict[str, str | None]]:
        """Retrieve the account signatures.

        Returns:
            One dict per signature with id, name, html and text (None when the
            signature has no part of that type)
        """
        result = self.request("GetSignaturesRequest", "urn:zimbraAccount")
        signatures = result.get("signature", [])
        if not isinstance(signatures, list):
            signatures = [signatures]

        parsed = []
        for signature in signatures:
            contents = signature.get("content", [])
            if not isinstance(contents, list):
                contents = [contents]
            parts = {
                c.get("type", "text/plain"): c.get("_content", "")
                for c in contents if isinstance(c, dict)
            }
            if not parts.get("text/html") and not parts.get("text/plain"):
                continue
            parsed.append({
                "id": signature.get("id", ""),
                "name": signature.get("name", ""),
                "html": parts.get("text/html") or None,
                "text": parts.get("text/plain") or None,
            })
        return parsed

    def create_signature(self, name: str, html: str | None = None, text: str | None = None) -> dict[str, Any]:
        """Create a signature with an HTML or a plain-text content."""
        content = [part for part in _signature_content(html, text) if part["_content"]]
        params = {"signature": {"name": name, "content": content}}
        return self.request("CreateSignatureRequest", "urn:zimbraAccount", params)

    def modify_signature(
        self,
        signature_id: str,
        name: str | None = None,
        html: str | None = None,
        text: str | None = None,
    ) -> dict[str, Any]:
        """Rename a signature or replace its content.

        Args:
            signature_id: Signature ID
            name: New name (unchanged if omitted)
            html: New HTML content; the plain-text one is removed unless text is given
            text: New plain-text content; the HTML one is removed unless html is given

        Returns:
            Zimbra response
        """
        signature: dict[str, Any] = {"id": signature_id}
        if name is not None:
            signature["name"] = name
        if html is not None or text is not None:
            signature["content"] = _signature_content(html, text)
        return self.request("ModifySignatureRequest", "urn:zimbraAccount", {"signature": signature})

    def delete_signature(self, signature_id: str) -> dict[str, Any]:
        """Permanently delete a signature."""
        return self.request("DeleteSignatureRequest", "urn:zimbraAccount", {"signature": {"id": signature_id}})

    def get_default_identity(self) -> dict[str, Any]:
        """Retrieve the attributes of the account's default identity."""
        result = self.request("GetIdentitiesRequest", "urn:zimbraAccount")
        identities = result.get("identity", [])
        if not isinstance(identities, list):
            identities = [identities]
        if not identities:
            return {}
        identity = next((i for i in identities if i.get("name") == "DEFAULT"), identities[0])
        return identity.get("_attrs") or {}

    def get_all_tags(self) -> dict[str, Any]:
        """Retrieve all tags."""
        return self.request("GetTagRequest", "urn:zimbraMail")

    def create_tag(self, name: str, color: int | None = None) -> dict[str, Any]:
        """Create a new tag.

        Args:
            name: Tag name
            color: Tag color (0-127)

        Returns:
            Information about the created tag
        """
        tag_params: dict[str, Any] = {"name": name}
        if color is not None:
            tag_params["color"] = color

        params = {"tag": tag_params}
        return self.request("CreateTagRequest", "urn:zimbraMail", params)

    def delete_tag(self, tag_id: str) -> dict[str, Any]:
        """Delete a tag.

        Args:
            tag_id: Tag ID

        Returns:
            Operation result
        """
        params = {"action": {"op": "delete", "id": tag_id}}
        return self.request("TagActionRequest", "urn:zimbraMail", params)

    def tag_messages(self, msg_ids: list[str], tag_name: str, untag: bool = False) -> dict[str, Any]:
        """Add or remove a tag on messages.

        Args:
            msg_ids: List of message IDs
            tag_name: Tag name
            untag: If True, remove the tag instead of adding it

        Returns:
            Operation result
        """
        op = "!tag" if untag else "tag"
        params = {
            "action": {
                "id": ",".join(msg_ids),
                "op": op,
                "tn": tag_name,
            }
        }
        return self.request("MsgActionRequest", "urn:zimbraMail", params)

    def get_message_headers(self, msg_id: str, names: list[str]) -> dict[str, list[str]]:
        """Retrieve the given headers of a message.

        Args:
            msg_id: Message ID
            names: Header names

        Returns:
            Values by lowercase header name; a missing header is absent
        """
        params = {"m": {"id": msg_id, "header": [{"n": name} for name in names]}}
        result = self.request("GetMsgRequest", "urn:zimbraMail", params)
        message = result.get("m", {})
        if isinstance(message, list):
            message = message[0] if message else {}
        headers: dict[str, list[str]] = {}
        for name, value in (message.get("_attrs") or {}).items():
            values = value if isinstance(value, list) else [value]
            headers.setdefault(name.lower(), []).extend(str(v) for v in values)
        return headers

    def get_filter_rules(self) -> list[dict[str, Any]]:
        """Retrieve the incoming filter rules, in execution order, as returned by Zimbra."""
        result = self.request("GetFilterRulesRequest", "urn:zimbraMail")
        rules = (result.get("filterRules") or {}).get("filterRule", [])
        if not isinstance(rules, list):
            rules = [rules]
        return rules

    def modify_filter_rules(self, rules: list[dict[str, Any]]) -> dict[str, Any]:
        """Replace the whole list of incoming filter rules.

        Args:
            rules: Complete list of rules, in execution order

        Returns:
            Zimbra response
        """
        params = {"filterRules": {"filterRule": rules}}
        return self.request("ModifyFilterRulesRequest", "urn:zimbraMail", params)

    def search_calendar(
        self,
        start_time: int,
        end_time: int,
        folder_id: str = "10",
        page_size: int = 100,
    ) -> dict[str, Any]:
        """Search for calendar events, following every result page.

        Args:
            start_time: Start timestamp (ms)
            end_time: End timestamp (ms)
            folder_id: Calendar folder ID (10 by default)
            page_size: Number of appointments requested per page

        Returns:
            All appointments of the period under "appt"
        """
        appointments: list[dict[str, Any]] = []
        while True:
            params = {
                "query": f'inid:"{folder_id}"',
                "types": "appointment",
                "calExpandInstStart": start_time,
                "calExpandInstEnd": end_time,
                "limit": page_size,
                "offset": len(appointments),
            }
            page = self.request("SearchRequest", "urn:zimbraMail", params)
            items = page.get("appt", [])
            if not isinstance(items, list):
                items = [items]
            appointments.extend(items)
            if not items or not page.get("more"):
                return {"appt": appointments}

    def get_appointment(self, appt_id: str) -> dict[str, Any]:
        """Retrieve event details.

        Args:
            appt_id: Event ID

        Returns:
            Event details
        """
        params = {"id": appt_id}
        return self.request("GetAppointmentRequest", "urn:zimbraMail", params)

    def create_appointment(
        self,
        subject: str,
        start_time: int,
        end_time: int,
        location: str | None = None,
        description: str | None = None,
        attendees: list[str] | None = None,
        all_day: bool = False,
        private: bool = False,
        send_invitations: bool = False,
        recur: dict[str, Any] | None = None,
        folder_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a calendar event.

        Args:
            subject: Event title
            start_time: Start timestamp (ms)
            end_time: End timestamp (ms)
            location: Location
            description: Description
            attendees: List of attendees, the authenticated user being the organizer
            all_day: All-day event
            private: Private event (class PRI)
            send_invitations: Email the invitation to the attendees
            recur: Zimbra "recur" element making the event a series
            folder_id: Calendar folder ID (default calendar if omitted)

        Returns:
            Information about the created event
        """
        from datetime import datetime

        # Convert timestamps to Zimbra format (YYYYMMDD'T'HHMMSS or YYYYMMDD)
        start_dt = datetime.fromtimestamp(start_time / 1000)
        end_dt = datetime.fromtimestamp(end_time / 1000)

        if all_day:
            start_str = start_dt.strftime("%Y%m%d")
            end_str = end_dt.strftime("%Y%m%d")
        else:
            start_str = start_dt.strftime("%Y%m%dT%H%M%S")
            end_str = end_dt.strftime("%Y%m%dT%H%M%S")

        inv = {
            "comp": {
                "name": subject,
                "s": {"d": start_str},
                "e": {"d": end_str},
            }
        }

        if location:
            inv["comp"]["loc"] = location

        if attendees:
            inv["comp"]["or"] = {"a": self.config.user}
            inv["comp"]["at"] = [{"a": addr, "role": "REQ", "ptst": "NE", "rsvp": "1"} for addr in attendees]

        if all_day:
            inv["comp"]["allDay"] = "1"

        if private:
            inv["comp"]["class"] = "PRI"

        if recur:
            inv["comp"]["recur"] = recur

        params = {"m": {"inv": inv, "su": subject}}
        if folder_id:
            params["m"]["l"] = folder_id
        if description:
            params["m"]["mp"] = _body_part(description, None)
        if attendees and send_invitations:
            params["m"]["e"] = [{"a": addr, "t": "t"} for addr in attendees]
        return self.request("CreateAppointmentRequest", "urn:zimbraMail", params)

    def modify_appointment(
        self,
        invite_id: str,
        inv: dict[str, Any],
        description: str,
        description_html: str | None = None,
    ) -> dict[str, Any]:
        """Replace the default invite of an event.

        Args:
            invite_id: Invite ID ("<event id>-<invite id>")
            inv: Full invite, with its single component and optional time zones
            description: Plain text description
            description_html: HTML description

        Returns:
            Information about the modified event
        """
        comp = inv["comp"]
        m: dict[str, Any] = {"su": comp.get("name", ""), "inv": inv}
        if description or description_html:
            m["mp"] = _body_part(description, description_html)
        params = {"id": invite_id, "comp": "0", "m": m}
        return self.request("ModifyAppointmentRequest", "urn:zimbraMail", params)

    def trash_appointment(self, appt_id: str) -> dict[str, Any]:
        """Move an event, with all its occurrences, to the Trash.

        Args:
            appt_id: Event ID

        Returns:
            Zimbra response
        """
        params = {"action": {"op": "trash", "id": appt_id}}
        return self.request("ItemActionRequest", "urn:zimbraMail", params)

    def get_timezone(self) -> str | None:
        """Return the time zone ID set in the account preferences (zimbraPrefTimeZoneId)."""
        params = {"pref": {"name": "zimbraPrefTimeZoneId"}}
        response = self.request("GetPrefsRequest", "urn:zimbraAccount", params)
        return (response.get("_attrs") or {}).get("zimbraPrefTimeZoneId")

    def get_free_busy(
        self,
        email: str,
        start_time: int,
        end_time: int,
    ) -> dict[str, Any]:
        """Retrieve user availability.

        Args:
            email: User email
            start_time: Start timestamp (ms)
            end_time: End timestamp (ms)

        Returns:
            Availability information
        """
        params = {
            "s": start_time,
            "e": end_time,
            "uid": email,
        }
        return self.request("GetFreeBusyRequest", "urn:zimbraMail", params)

    def search_contacts(
        self,
        query: str,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Search for contacts.

        Args:
            query: Zimbra search query
            limit: Maximum number of results
            offset: Offset for pagination

        Returns:
            Search results
        """
        params = {
            "query": query,
            "limit": limit,
            "offset": offset,
            "types": "contact",
            "fetch": "all",
        }
        return self.request("SearchRequest", "urn:zimbraMail", params)

    def get_contact(self, contact_id: str) -> dict[str, Any]:
        """Retrieve a contact by its ID.

        Args:
            contact_id: Contact ID

        Returns:
            Contact details
        """
        params = {
            "cn": {"id": contact_id},
        }
        return self.request("GetContactsRequest", "urn:zimbraMail", params)

    def create_contact(self, folder_id: str | None, attributes: list[dict[str, str]]) -> dict[str, Any]:
        """Create a contact.

        Args:
            folder_id: Folder ID (None for default Contacts folder)
            attributes: List of {"n": name, "_content": value} dicts

        Returns:
            Information about the created contact
        """
        cn: dict[str, Any] = {"a": attributes}
        if folder_id:
            cn["l"] = folder_id

        params = {"cn": cn}
        return self.request("CreateContactRequest", "urn:zimbraMail", params)

    def modify_contact(self, contact_id: str, attributes: list[dict[str, str]]) -> dict[str, Any]:
        """Modify a contact.

        Args:
            contact_id: Contact ID
            attributes: List of {"n": name, "_content": value} dicts

        Returns:
            Updated contact information
        """
        params = {
            "cn": {
                "id": contact_id,
                "a": attributes,
            },
        }
        return self.request("ModifyContactRequest", "urn:zimbraMail", params)

    def move_contact(self, contact_id: str, folder_id: str) -> dict[str, Any]:
        """Move a contact to another address book.

        Args:
            contact_id: Contact ID
            folder_id: Target address book folder ID

        Returns:
            Operation result
        """
        params = {
            "action": {
                "id": contact_id,
                "op": "move",
                "l": folder_id,
            }
        }
        return self.request("ContactActionRequest", "urn:zimbraMail", params)

    def delete_contacts(self, contact_ids: list[str], hard_delete: bool = False) -> dict[str, Any]:
        """Delete contacts.

        Args:
            contact_ids: List of contact IDs
            hard_delete: If True, permanently delete; otherwise move to Trash

        Returns:
            Operation result
        """
        params = {
            "action": {
                "id": ",".join(contact_ids),
                "op": "delete" if hard_delete else "trash",
            }
        }
        return self.request("ContactActionRequest", "urn:zimbraMail", params)

    def get_attachment_content(self, msg_id: str, part_id: str) -> tuple[bytes, str, str]:
        """Retrieve attachment content via REST API.

        Args:
            msg_id: Message ID
            part_id: Part ID of the attachment

        Returns:
            Tuple of (content_bytes, filename, content_type)
        """
        from urllib.parse import urlencode

        self._ensure_connected()

        params = urlencode({
            "id": msg_id,
            "part": part_id,
            "auth": "co",
        })
        url = f"{self.config.base_url}/service/home/~/?{params}"
        max_bytes = self.config.max_attachment_bytes

        try:
            req = urllib.request.Request(url, headers={"Cookie": f"ZM_AUTH_TOKEN={self._token}"})
            with _attachment_opener.open(req, timeout=self.config.timeout) as response:
                declared = response.headers.get("Content-Length")
                if declared is not None and declared.isdigit() and int(declared) > max_bytes:
                    raise ZimbraOperationError(
                        f"Attachment too large: {int(declared)} bytes exceeds limit of {max_bytes}"
                    )
                content = response.read(max_bytes + 1)
                if len(content) > max_bytes:
                    raise ZimbraOperationError(
                        f"Attachment too large: exceeds limit of {max_bytes} bytes"
                    )
                content_type = response.headers.get("Content-Type", "application/octet-stream")

                # Extract filename from Content-Disposition header
                content_disp = response.headers.get("Content-Disposition", "")
                filename = "attachment"
                if "filename=" in content_disp:
                    import re
                    match = re.search(r'filename[*]?=["\']?([^"\';\n]+)', content_disp)
                    if match:
                        filename = match.group(1).strip()

                return content, filename, content_type

        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise ZimbraNotFoundError(f"Attachment not found: msg_id={msg_id}, part_id={part_id}")
            raise ZimbraOperationError(f"Failed to download attachment: {e}")
        except (ZimbraNotFoundError, ZimbraOperationError):
            raise
        except Exception as e:
            raise ZimbraOperationError(f"Failed to download attachment: {e}")
