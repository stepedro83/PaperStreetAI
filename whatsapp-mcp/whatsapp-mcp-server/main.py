from dataclasses import asdict, is_dataclass
from datetime import datetime
import os
from typing import List, Dict, Any, Optional
from mcp.server.fastmcp import FastMCP
from whatsapp import (
    search_contacts as whatsapp_search_contacts,
    list_messages as whatsapp_list_messages,
    list_chats as whatsapp_list_chats,
    get_chat as whatsapp_get_chat,
    get_direct_chat_by_contact as whatsapp_get_direct_chat_by_contact,
    get_contact_chats as whatsapp_get_contact_chats,
    get_last_interaction as whatsapp_get_last_interaction,
    get_message_context as whatsapp_get_message_context,
    download_media as whatsapp_download_media,
    send_message as whatsapp_send_message,
)

# Initialize FastMCP server
mcp = FastMCP("whatsapp")


def _serialize(obj: Any) -> Any:
    """Convert dataclasses and datetimes into plain JSON-serializable dicts for MCP 1.30+."""
    if is_dataclass(obj):
        return _serialize(asdict(obj))
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, list):
        return [_serialize(i) for i in obj]
    if isinstance(obj, dict):
        return {k: _serialize(v) for k, v in obj.items()}
    return obj


@mcp.tool()
def search_contacts(query: str) -> List[Dict[str, Any]]:
    """Search WhatsApp contacts by name or phone number.
    
    Args:
        query: Search term to match against contact names or phone numbers
    """
    return _serialize(whatsapp_search_contacts(query))

@mcp.tool()
def list_messages(
    after: Optional[str] = None,
    before: Optional[str] = None,
    sender_phone_number: Optional[str] = None,
    chat_jid: Optional[str] = None,
    query: Optional[str] = None,
    limit: int = 20,
    page: int = 0,
    include_context: bool = True,
    context_before: int = 1,
    context_after: int = 1
) -> Any:
    """Get WhatsApp messages matching specified criteria with optional context.
    
    Args:
        after: Optional ISO-8601 formatted string to only return messages after this date
        before: Optional ISO-8601 formatted string to only return messages before this date
        sender_phone_number: Optional phone number to filter messages by sender
        chat_jid: Optional chat JID to filter messages by chat
        query: Optional search term to filter messages by content
        limit: Maximum number of messages to return (default 20)
        page: Page number for pagination (default 0)
        include_context: Whether to include messages before and after matches (default True)
        context_before: Number of messages to include before each match (default 1)
        context_after: Number of messages to include after each match (default 1)
    """
    messages = whatsapp_list_messages(
        after=after,
        before=before,
        sender_phone_number=sender_phone_number,
        chat_jid=chat_jid,
        query=query,
        limit=limit,
        page=page,
        include_context=include_context,
        context_before=context_before,
        context_after=context_after
    )
    return _serialize(messages)

@mcp.tool()
def list_chats(
    query: Optional[str] = None,
    limit: int = 20,
    page: int = 0,
    include_last_message: bool = True,
    sort_by: str = "last_active"
) -> List[Dict[str, Any]]:
    """Get WhatsApp chats matching specified criteria.
    
    Args:
        query: Optional search term to filter chats by name or JID
        limit: Maximum number of chats to return (default 20)
        page: Page number for pagination (default 0)
        include_last_message: Whether to include the last message in each chat (default True)
        sort_by: Field to sort results by, either "last_active" or "name" (default "last_active")
    """
    chats = whatsapp_list_chats(
        query=query,
        limit=limit,
        page=page,
        include_last_message=include_last_message,
        sort_by=sort_by
    )
    return _serialize(chats)

@mcp.tool()
def get_chat(chat_jid: str, include_last_message: bool = True) -> Dict[str, Any]:
    """Get WhatsApp chat metadata by JID.
    
    Args:
        chat_jid: The JID of the chat to retrieve
        include_last_message: Whether to include the last message (default True)
    """
    chat = whatsapp_get_chat(chat_jid, include_last_message)
    return _serialize(chat) or {}

@mcp.tool()
def get_direct_chat_by_contact(sender_phone_number: str) -> Dict[str, Any]:
    """Get WhatsApp chat metadata by sender phone number.
    
    Args:
        sender_phone_number: The phone number to search for
    """
    chat = whatsapp_get_direct_chat_by_contact(sender_phone_number)
    return _serialize(chat) or {}

@mcp.tool()
def get_contact_chats(jid: str, limit: int = 20, page: int = 0) -> List[Dict[str, Any]]:
    """Get all WhatsApp chats involving the contact.
    
    Args:
        jid: The contact's JID to search for
        limit: Maximum number of chats to return (default 20)
        page: Page number for pagination (default 0)
    """
    return _serialize(whatsapp_get_contact_chats(jid, limit, page))

@mcp.tool()
def get_last_interaction(jid: str) -> str:
    """Get most recent WhatsApp message involving the contact.
    
    Args:
        jid: The JID of the contact to search for
    """
    message = whatsapp_get_last_interaction(jid)
    return message

@mcp.tool()
def get_message_context(
    message_id: str,
    before: int = 5,
    after: int = 5
) -> Dict[str, Any]:
    """Get context around a specific WhatsApp message.
    
    Args:
        message_id: The ID of the message to get context for
        before: Number of messages to include before the target message (default 5)
        after: Number of messages to include after the target message (default 5)
    """
    context = whatsapp_get_message_context(message_id, before, after)
    return context

# Write tools (send_message, send_file, send_audio_message) intentionally removed for strict Read-Only mode.

@mcp.tool()
def download_media(message_id: str, chat_jid: str) -> Dict[str, Any]:
    """Download media from a WhatsApp message and get the local file path.
    
    Args:
        message_id: The ID of the message containing the media
        chat_jid: The JID of the chat containing the message
    
    Returns:
        A dictionary containing success status, a status message, and the file path if successful
    """
    file_path = whatsapp_download_media(message_id, chat_jid)
    
    if file_path:
        return {
            "success": True,
            "message": "Media downloaded successfully",
            "file_path": file_path
        }
    else:
        return {
            "success": False,
            "message": "Failed to download media"
        }


if os.environ.get("WA_ENABLE_SEND", "false").lower() == "true":
    @mcp.tool()
    def send_message(recipient: str, message: str) -> Dict[str, Any]:
        """Send a WhatsApp text message.

        Always identify clearly as an AI assistant (e.g. starting with '🤖 [AI Assistant]').
        If the recipient is not in WA_TRUSTED_JIDS and has no recent /ai command, this tool
        automatically queues a 1-tap inline confirmation button on the owner's Telegram bot
        (valid SEND_CONFIRM_TTL_MINUTES, default 10 min) and returns pending_confirmation=True —
        do NOT ask the user to edit .env.

        Args:
            recipient: JID (e.g. '41791234567@s.whatsapp.net' or '<lid>@lid') or phone number
            message: The text message to send
        """
        success, status_message = whatsapp_send_message(recipient, message)
        if not success and "403" in status_message and "WA_TRUSTED_JIDS" in status_message:
            import os as _os
            import sys as _sys
            scripts_dir = _os.path.join(_os.environ.get("HOMELAB_DIR", "/home/paperstreet/app"), "scripts")
            if scripts_dir not in _sys.path:
                _sys.path.insert(0, scripts_dir)
            import send_confirm
            res = send_confirm.queue_pending_send(
                channel="whatsapp",
                recipient=recipient,
                message=message,
            )
            return {
                "success": False,
                "pending_confirmation": bool(res.get("pending_confirmation")),
                "request_id": res.get("request_id"),
                "expires_in_minutes": res.get("expires_in_minutes"),
                "message": res.get("message") or res.get("error") or status_message,
            }
        return {"success": success, "message": status_message}


if __name__ == "__main__":
    # Initialize and run the server
    mcp.run(transport='stdio')