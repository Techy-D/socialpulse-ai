from app.db.batch_insert import get_conflict_columns


def test_feedback_intent_results_conflict_on_feedback_id():
    assert get_conflict_columns("feedback_intent_results") == "feedback_id"


def test_other_tables_keep_existing_conflict_behavior():
    assert get_conflict_columns("sentiment_results") == "id"
    assert get_conflict_columns("workspaces") == "id"
