
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.workers.approval_expiry import check_overdue_approvals


def make_notification():
    return {
        "notification_id": "notification-123",
        "user_id": "user-123",
        "title": "Approval request expired",
        "body": "The approval deadline passed.",
        "workspace_id": "workspace-123",
        "draft_id": "draft-123",
    }


def make_client(notifications, user=None):
    client = MagicMock()

    client.rpc.return_value.execute.return_value = SimpleNamespace(
        data=notifications
    )

    client.table.return_value.select.return_value.eq.return_value.maybe_single.return_value.execute.return_value = (
        SimpleNamespace(data=user)
    )

    return client


@patch("app.workers.approval_expiry.send_notification_email")
@patch("app.workers.approval_expiry.get_supabase_client")
def test_overdue_approval_sends_email(mock_get_client, mock_send_email):
    notification = make_notification()
    client = make_client(
        [notification],
        {"email": "user@example.com"},
    )
    mock_get_client.return_value = client
    mock_send_email.return_value = SimpleNamespace(status="sent")

    result = check_overdue_approvals.run()

    assert result == {
        "expired_notifications": 1,
        "emails_sent": 1,
        "emails_failed": 0,
        "emails_skipped": 0,
    }

    sent_notification = mock_send_email.call_args.kwargs["notification"]
    assert sent_notification["id"] == "notification-123"
    assert sent_notification["user_id"] == "user-123"
    assert mock_send_email.call_args.kwargs["recipient_email"] == (
        "user@example.com"
    )

    client.rpc.assert_called_once_with(
        "expire_overdue_approvals",
        {"p_limit": 100},
    )

    # The worker must not modify or publish drafts.
    assert client.table.call_args_list[0].args == ("notifications",)
    assert client.table.call_args_list[1].args == ("users",)
    assert client.table.call_count == 2


@patch("app.workers.approval_expiry.send_notification_email")
@patch("app.workers.approval_expiry.get_supabase_client")
def test_missing_user_email_is_skipped(mock_get_client, mock_send_email):
    client = make_client([make_notification()], None)
    mock_get_client.return_value = client

    result = check_overdue_approvals.run()

    assert result["expired_notifications"] == 1
    assert result["emails_sent"] == 0
    assert result["emails_skipped"] == 1
    mock_send_email.assert_not_called()


@patch("app.workers.approval_expiry.send_notification_email")
@patch("app.workers.approval_expiry.get_supabase_client")
def test_failed_email_is_counted(mock_get_client, mock_send_email):
    client = make_client(
        [make_notification()],
        {"email": "user@example.com"},
    )
    mock_get_client.return_value = client
    mock_send_email.return_value = SimpleNamespace(status="failed")

    result = check_overdue_approvals.run()

    assert result["emails_failed"] == 1
    assert result["emails_sent"] == 0


@patch("app.workers.approval_expiry.send_notification_email")
@patch("app.workers.approval_expiry.get_supabase_client")
def test_notification_without_user_id_is_skipped(
    mock_get_client,
    mock_send_email,
):
    notification = make_notification()
    notification["user_id"] = None

    client = make_client([notification])
    mock_get_client.return_value = client

    result = check_overdue_approvals.run()

    assert result["emails_skipped"] == 1
    mock_send_email.assert_not_called()


@patch("app.workers.approval_expiry.send_notification_email")
@patch("app.workers.approval_expiry.get_supabase_client")
def test_no_overdue_approvals(mock_get_client, mock_send_email):
    client = make_client([])
    mock_get_client.return_value = client

    result = check_overdue_approvals.run()

    assert result == {
        "expired_notifications": 0,
        "emails_sent": 0,
        "emails_failed": 0,
        "emails_skipped": 0,
    }

    mock_send_email.assert_not_called()


@patch("app.workers.approval_expiry.send_notification_email")
@patch("app.workers.approval_expiry.get_supabase_client")
def test_previous_expiry_notification_is_retried(
    mock_get_client,
    mock_send_email,
):
    # The RPC returns no new notifications because this approval
    # was already expired during an earlier worker run.
    client = make_client([])
    mock_get_client.return_value = client

    # But the notification still exists in the notifications table.
    previous_notification = {
        "id": "notification-123",
        "user_id": "user-123",
        "title": "Approval request expired",
        "body": "The approval deadline passed.",
    }

    (
        client.table.return_value
        .select.return_value
        .eq.return_value
        .order.return_value
        .limit.return_value
        .execute.return_value
    ) = SimpleNamespace(data=[previous_notification])

    # The user still has an email address.
    (
        client.table.return_value
        .select.return_value
        .eq.return_value
        .maybe_single.return_value
        .execute.return_value
    ) = SimpleNamespace(data={"email": "user@example.com"})

    mock_send_email.return_value = SimpleNamespace(status="sent")

    result = check_overdue_approvals.run()

    # No new approvals were expired in this run.
    assert result["expired_notifications"] == 0

    # The previous notification was nevertheless emailed.
    assert result["emails_sent"] == 1
    assert result["emails_failed"] == 0
    assert result["emails_skipped"] == 0

    sent_notification = mock_send_email.call_args.kwargs["notification"]
    assert sent_notification["id"] == "notification-123"
    assert sent_notification["user_id"] == "user-123"
