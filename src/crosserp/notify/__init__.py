"""站内通知与消息域。"""

from __future__ import annotations

from crosserp.notify.messages import (
    NotificationActionInput,
    list_notify_messages,
    mark_all_notify_messages_read,
    mark_notify_message_read,
    notification_message_dict,
)

__all__ = [
    "NotificationActionInput",
    "list_notify_messages",
    "mark_all_notify_messages_read",
    "mark_notify_message_read",
    "notification_message_dict",
]
