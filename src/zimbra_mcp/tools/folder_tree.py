"""Helpers to walk the Zimbra folder tree."""


def _subfolders(folder: dict) -> list[dict]:
    """Return the child folders and mountpoints (shared folders) of a folder."""
    children = []
    for key in ("folder", "link"):
        items = folder.get(key, [])
        if not isinstance(items, list):
            items = [items]
        children.extend(items)
    return children


def _root_folders(result: dict) -> list[dict]:
    """Return the top-level folders of a GetFolderResponse."""
    folder_data = result.get("folder", {})
    return folder_data if isinstance(folder_data, list) else [folder_data]


def _folder_target_id(folder: dict) -> str:
    """Return the ID to act on a folder, in the owner's mailbox for a mountpoint."""
    if folder.get("zid") and folder.get("rid"):
        return f"{folder['zid']}:{folder['rid']}"
    return str(folder.get("id"))
