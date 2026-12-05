"""Dashboard reauth UI contracts (served live from disk via FileResponse)."""

from __future__ import annotations

from pathlib import Path

from app.models.schemas import RobinhoodReauthStatusResponse

DASHBOARD = Path(__file__).resolve().parents[1] / "app" / "api" / "dashboard.html"


def test_reauth_status_response_serializes_prompt_flags() -> None:
    body = RobinhoodReauthStatusResponse(
        status="awaiting_approval",
        prompt_ready=True,
        approval_confirmed=True,
        code_needed=False,
        challenge_type=None,
        message="Approve in the Robinhood app",
    )
    dumped = body.model_dump()
    assert dumped["prompt_ready"] is True
    assert dumped["approval_confirmed"] is True
    assert dumped["code_needed"] is False
    assert "challenge_type" in dumped


def test_dashboard_shows_confirm_without_prompt_ready_gate() -> None:
    html = DASHBOARD.read_text(encoding="utf-8")
    assert "!!job.prompt_ready" not in html
    assert "applyAwaitingApprovalUi" in html
    assert "maybeResumeRhReauth" in html
    assert "approvalWasRecorded" in html
    assert "I approved on phone" in html
