
"""Background task for expiring overdue approval requests."""

from __future__ import annotations

from typing import Any

from app.db.supabase_client import get_supabase_client
from app.services.notification_email import send_notification_email
from app.workers.celery_app import celery_app

TASK_NAME = "app.workers.approval_expiry.check_overdue_approvals"
BATCH_SIZE = 100


@celery_app.task(
    name=TASK_NAME,
    ignore_result=True,
)
def check_overdue_approvals() -> dict[str, int]:
    """Expire overdue approvals and send or retry their notification emails.

    The database RPC performs expiry atomically. This task never publishes
    a draft or changes a draft's publishing status.
    """
    client = get_supabase_client()

    # 1. Expire newly overdue approvals.
    expiry_response = client.rpc(
        "expire_overdue_approvals",
        {"p_limit": BATCH_SIZE},
    ).execute()

    newly_expired: list[dict[str, Any]] = expiry_response.data or []

    # 2. Fetch existing expiry notifications as well.
    # This recovers notifications left behind if a previous worker crashed
    # after the RPC committed but before the email was sent.
    existing_response = (
        client.table("notifications")
        .select("id,user_id,title,body")
        .eq("type", "approval_expired")
        .order("created_at", desc=True)
        .limit(BATCH_SIZE)
        .execute()
    )

    notifications_by_id: dict[str, dict[str, Any]] = {}

    for notification in existing_response.data or []:
        notification_id = notification.get("id")
        if notification_id:
            notifications_by_id[str(notification_id)] = notification

    # The RPC returns notification_id, whereas the notifications table
    # and email service use id. Include RPC results in case the query batch
    # did not include a newly created notification.
    for notification in newly_expired:
        notification_id = notification.get("notification_id")
        if not notification_id:
            continue

        notifications_by_id[str(notification_id)] = {
            "id": str(notification_id),
            "user_id": notification.get("user_id"),
            "title": notification.get("title"),
            "body": notification.get("body"),
        }

    # 3. Send or retry emails.
    emails_sent = 0
    emails_failed = 0
    emails_skipped = 0

    for notification in notifications_by_id.values():
        user_id = notification.get("user_id")

        if not user_id:
            emails_skipped += 1
            continue

        user_response = (
            client.table("users")
            .select("email")
            .eq("id", user_id)
            .maybe_single()
            .execute()
        )

        user = user_response.data or {}
        recipient_email = user.get("email")

        if not isinstance(recipient_email, str) or not recipient_email.strip():
            emails_skipped += 1
            continue

        result = send_notification_email(
            client=client,
            notification=notification,
            recipient_email=recipient_email.strip(),
        )

        if result.status == "sent":
            emails_sent += 1
        elif result.status == "failed":
            emails_failed += 1
        else:
            # Includes already_sent and skipped.
            emails_skipped += 1

    return {
        "expired_notifications": len(newly_expired),
        "emails_sent": emails_sent,
        "emails_failed": emails_failed,
        "emails_skipped": emails_skipped,
    }
