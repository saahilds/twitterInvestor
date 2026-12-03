from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.execution import robinhood_token_refresh as refresh


def test_load_and_save_pickle_session(tmp_path: Path) -> None:
    path = tmp_path / "robinhood.pickle"
    refresh.save_pickle_session(
        {
            "token_type": "Bearer",
            "access_token": "access",
            "refresh_token": "refresh",
            "device_token": "device",
        },
        path,
    )
    loaded = refresh.load_pickle_session(path)
    assert loaded is not None
    assert loaded["access_token"] == "access"
    assert loaded["refresh_token"] == "refresh"
    assert loaded["device_token"] == "device"


def test_exchange_refresh_token_success() -> None:
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {
        "token_type": "Bearer",
        "access_token": "new-access",
        "refresh_token": "new-refresh",
        "expires_in": 86400,
    }
    with patch("app.execution.robinhood_token_refresh.requests.post", return_value=response) as post:
        tokens = refresh.exchange_refresh_token("old-refresh")

    assert tokens["access_token"] == "new-access"
    assert tokens["refresh_token"] == "new-refresh"
    assert post.call_args.kwargs["data"]["grant_type"] == "refresh_token"
    assert post.call_args.kwargs["data"]["refresh_token"] == "old-refresh"
    assert post.call_args.kwargs["data"]["client_id"] == refresh.ROBINHOOD_CLIENT_ID


def test_exchange_refresh_token_rate_limited() -> None:
    response = MagicMock()
    response.status_code = 429
    response.json.return_value = {"detail": "Too Many Requests"}
    with patch("app.execution.robinhood_token_refresh.requests.post", return_value=response):
        with pytest.raises(refresh.RobinhoodRefreshError) as exc:
            refresh.exchange_refresh_token("old-refresh")
    assert exc.value.code == "robinhood_rate_limited"


def test_placeholder_session_is_not_refreshable(tmp_path: Path) -> None:
    path = tmp_path / "robinhood.pickle"
    refresh.save_device_token_placeholder("device-keep", path)
    loaded = refresh.load_pickle_session(path)
    assert loaded is not None
    assert refresh.is_placeholder_session(loaded)
    with pytest.raises(refresh.RobinhoodRefreshError) as exc:
        refresh.refresh_session_from_pickle(path)
    assert exc.value.code == "robinhood_login_required"
    assert "placeholder" in (exc.value.detail or "")


def test_invalid_grant_demotes_to_device_placeholder(tmp_path: Path) -> None:
    path = tmp_path / "robinhood.pickle"
    refresh.save_pickle_session(
        {
            "token_type": "Bearer",
            "access_token": "old-access",
            "refresh_token": "dead-refresh",
            "device_token": "device-keep",
        },
        path,
    )

    def boom(_token: str, **_kwargs):
        raise refresh.RobinhoodRefreshError(
            "robinhood_refresh_failed",
            detail='{"error": "invalid_grant"}',
        )

    with patch("app.execution.robinhood_token_refresh.exchange_refresh_token", side_effect=boom):
        with pytest.raises(refresh.RobinhoodRefreshError) as exc:
            refresh.refresh_session_from_pickle(path)

    assert exc.value.code == "robinhood_login_required"
    loaded = refresh.load_pickle_session(path)
    assert loaded is not None
    assert refresh.is_placeholder_session(loaded)
    assert loaded["device_token"] == "device-keep"


def test_refresh_session_from_pickle_rotates_tokens(tmp_path: Path) -> None:
    path = tmp_path / "robinhood.pickle"
    refresh.save_pickle_session(
        {
            "token_type": "Bearer",
            "access_token": "old-access",
            "refresh_token": "old-refresh",
            "device_token": "device-1",
        },
        path,
    )
    with (
        patch(
            "app.execution.robinhood_token_refresh.exchange_refresh_token",
            return_value={
                "token_type": "Bearer",
                "access_token": "new-access",
                "refresh_token": "new-refresh",
            },
        ),
        patch("robin_stocks.robinhood.helper.set_login_state"),
        patch("robin_stocks.robinhood.helper.update_session"),
    ):
        tokens = refresh.refresh_session_from_pickle(path)

    assert tokens["access_token"] == "new-access"
    loaded = refresh.load_pickle_session(path)
    assert loaded is not None
    assert loaded["access_token"] == "new-access"
    assert loaded["refresh_token"] == "new-refresh"
    assert loaded["device_token"] == "device-1"


def test_promote_and_recover_last_good_pickle(tmp_path: Path, monkeypatch) -> None:
    live = tmp_path / "robinhood.pickle"
    last_good = tmp_path / "robinhood.pickle.last_good"
    monkeypatch.setattr("app.execution.robinhood_token_refresh.pickle_path", lambda: live)
    monkeypatch.setattr(
        "app.execution.robinhood_token_refresh.last_good_pickle_path",
        lambda: last_good,
    )

    refresh.save_pickle_session(
        {
            "token_type": "Bearer",
            "access_token": "good-access",
            "refresh_token": "good-refresh",
            "device_token": "device-1",
        },
        live,
    )
    assert refresh.promote_pickle_to_last_good(live) is True
    assert last_good.is_file()

    refresh.save_device_token_placeholder("device-1", live)
    assert refresh.is_placeholder_session(refresh.load_pickle_session(live))
    assert refresh.recover_pickle_from_last_good(live_path=live) is True
    recovered = refresh.load_pickle_session(live)
    assert recovered is not None
    assert refresh.is_placeholder_session(recovered) is False
    assert recovered["access_token"] == "good-access"
    assert recovered["refresh_token"] == "good-refresh"


def test_recover_last_good_noop_when_missing(tmp_path: Path, monkeypatch) -> None:
    live = tmp_path / "robinhood.pickle"
    last_good = tmp_path / "robinhood.pickle.last_good"
    monkeypatch.setattr("app.execution.robinhood_token_refresh.pickle_path", lambda: live)
    monkeypatch.setattr(
        "app.execution.robinhood_token_refresh.last_good_pickle_path",
        lambda: last_good,
    )
    refresh.save_device_token_placeholder("device-only", live)
    assert refresh.recover_pickle_from_last_good(live_path=live) is False
    assert refresh.is_placeholder_session(refresh.load_pickle_session(live))
