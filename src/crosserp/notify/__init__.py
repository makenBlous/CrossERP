"""站内通知与消息域。"""

from __future__ import annotations

from crosserp.notify.messages import (
    NotificationActionInput,
    list_notify_messages,
    mark_all_notify_messages_read,
    mark_notify_message_read,
    notification_message_dict,
)
from crosserp.notify.settings import (
    CHANNEL_PLUGINS,
    NotifyChannelCreateInput,
    NotifyChannelTestInput,
    NotifyChannelUpdateInput,
    NotifyRuleUpdateInput,
    SubscriptionItemInput,
    SubscriptionUpdateInput,
    create_notify_channel,
    list_channel_plugins,
    list_notify_channels,
    list_notify_rules,
    list_subscriptions,
    notify_channel_dict,
    notify_rule_dict,
    subscription_dict,
    test_notify_channel,
    update_notify_channel,
    update_notify_rule,
    update_subscriptions,
)

__all__ = [
    "CHANNEL_PLUGINS",
    "NotificationActionInput",
    "NotifyChannelCreateInput",
    "NotifyChannelTestInput",
    "NotifyChannelUpdateInput",
    "NotifyRuleUpdateInput",
    "SubscriptionItemInput",
    "SubscriptionUpdateInput",
    "create_notify_channel",
    "list_channel_plugins",
    "list_notify_channels",
    "list_notify_messages",
    "list_notify_rules",
    "list_subscriptions",
    "mark_all_notify_messages_read",
    "mark_notify_message_read",
    "notification_message_dict",
    "notify_channel_dict",
    "notify_rule_dict",
    "subscription_dict",
    "test_notify_channel",
    "update_notify_channel",
    "update_notify_rule",
    "update_subscriptions",
]
