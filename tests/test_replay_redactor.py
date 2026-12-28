from datetime import datetime

from backend.collectors.models import SessionInfo
from backend.services.replay_normalizer import normalize_session
from backend.services.replay_redactor import apply_manual_redactions, scan_replay


def _detail():
    session = SessionInfo(
        id="session-secret",
        source="cli",
        title="Secret run",
        started_at=datetime.fromtimestamp(100),
        ended_at=datetime.fromtimestamp(120),
        message_count=1,
        tool_call_count=0,
        input_tokens=1,
        output_tokens=1,
    )
    return normalize_session(
        session,
        [
            {
                "id": 1,
                "role": "user",
                "content": "Email me at person@example.com from /home/joey/project with sk-abcdefghijklmnopqrstuvwxyz",
                "timestamp": 101,
            }
        ],
    )


def test_scan_replay_detects_common_secret_patterns() -> None:
    redacted = scan_replay(_detail())

    finding_types = {finding.type for finding in redacted.redactions}

    assert {"api_key", "email", "local_path", "raw_field"}.issubset(finding_types)
    assert redacted.run.redaction_status == "needs_review"
    assert redacted.receipt is not None
    assert redacted.receipt.redaction["findings_count"] == len(redacted.redactions)


def test_scan_replay_redacts_raw_event_content_by_default() -> None:
    redacted = scan_replay(_detail())

    assert redacted.events[0].raw_content == "[REDACTED_RAW_FIELD]"
    assert "person@example.com" not in redacted.events[0].summary
    assert "sk-abcdefghijklmnopqrstuvwxyz" not in redacted.events[0].summary


def test_apply_manual_redactions_replaces_exact_values_in_preview_fields() -> None:
    redacted = apply_manual_redactions(
        _detail(),
        [{"value": "Email me", "replacement": "[REDACTED_CUSTOM_INTENT]"}],
    )

    assert redacted.run.redaction_status == "manual_override"
    assert redacted.events[0].summary.startswith("[REDACTED_CUSTOM_INTENT]")
    assert any(finding.type == "custom" and not finding.auto_redacted for finding in redacted.redactions)


def test_scan_text_redacts_urls_before_emails_and_numbers_repeated_matches_per_span() -> None:
    from backend.services.replay_redactor import _scan_text

    text = (
        "Contact alice@example.com or alice@example.com and "
        "https://user:secretpass@api.example.com/v1?token=secret123"
    )
    redacted, findings = _scan_text(text, "events[0].summary")

    assert "user" not in redacted
    assert "secretpass" not in redacted
    assert "alice@example.com" not in redacted
    assert (
        redacted
        == "Contact [REDACTED_EMAIL_1] or [REDACTED_EMAIL_2] and [REDACTED_URL_1]"
    )
    assert all(f.replacement in redacted for f in findings)


def test_scan_text_hides_copies_glued_to_other_text() -> None:
    from backend.services.replay_redactor import _scan_text

    key = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2"
    redacted, _ = _scan_text(f"use {key} then x{key}", "f")
    assert redacted == "use [REDACTED_GITHUB_TOKEN_1] then x[REDACTED_GITHUB_TOKEN_1]"

    redacted, _ = _scan_text("mail alice@example.com and alice@example.com_old", "f")
    assert redacted == "mail [REDACTED_EMAIL_1] and [REDACTED_EMAIL_1]_old"


def test_scan_text_hides_glued_copy_of_an_email_seen_only_inside_a_url() -> None:
    from backend.services.replay_redactor import _scan_text

    redacted, findings = _scan_text(
        "https://h.example.com/a?to=alice@example.com&token=secret123 alice@example.com_old", "f"
    )
    assert redacted == "[REDACTED_URL_1] [REDACTED_EMAIL_1]_old"
    assert [finding.type for finding in findings] == ["tokenized_url", "email"]


def test_scan_text_reports_a_url_assigned_to_a_variable_once() -> None:
    from backend.services.replay_redactor import _scan_text

    redacted, findings = _scan_text("API_URL=https://api.example.com/v1?token=secret123", "f")
    assert redacted == "[REDACTED_ENV_VALUE_1]"
    assert [finding.replacement for finding in findings] == ["[REDACTED_ENV_VALUE_1]"]


def test_scan_text_hides_a_url_whose_password_looks_like_a_variable() -> None:
    from backend.services.replay_redactor import _scan_text

    redacted, _ = _scan_text("see https://alice:private-PASS=abcdefgh@api.example.com/v1 ok", "f")
    assert redacted == "see [REDACTED_URL_1] ok"


def test_scan_text_keeps_the_highest_severity_when_a_variable_covers_a_key() -> None:
    from backend.services.replay_redactor import _scan_text

    redacted, findings = _scan_text("OPENAI_API_KEY=sk-abcdefghijklmnopqrstuvwxyz", "f")
    assert redacted == "[REDACTED_ENV_VALUE_1]"
    assert [(finding.type, finding.severity) for finding in findings] == [("env_var", "critical")]
