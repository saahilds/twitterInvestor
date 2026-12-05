import logging
import threading
import time
from datetime import datetime, timezone
from unittest.mock import patch

from app.config.settings import Settings
from app.execution.robinhood_session import RobinhoodSessionManager, classify_login_error
from app.execution.robinhood_token_refresh import RobinhoodRefreshError


def test_classify_429_error() -> None:
    assert classify_login_error(Exception("429 Client Error: Too Many Requests")) == "robinhood_rate_limited"


def test_classify_verification_error() -> None:
    # Upstream crashes with NoneType after a 429 on get_prompts_status.
    assert (
        classify_login_error(Exception("'NoneType' object is not subscriptable"))
        == "robinhood_rate_limited"
    )
    assert (
        classify_login_error(Exception("Device approval not confirmed within 180s"))
        == "robinhood_verification_required"
    )


_USABLE_PICKLE = {
    "token_type": "Bearer",
    "access_token": "access",
    "refresh_token": "refresh",
    "device_token": "device",
}


def test_login_cooldown_blocks_rapid_retries() -> None:
    settings = Settings(
        robinhood_username="user",
        robinhood_password="pass",
        robinhood_login_retry_seconds=300,
    )
    with patch("app.execution.robinhood_session.seed_auth_meta_from_pickle_mtime"):
        manager = RobinhoodSessionManager(settings=settings, logger=logging.getLogger("test"))

    with (
        patch("app.execution.robinhood_session.rh"),
        patch("app.execution.robinhood_session.record_successful_auth"),
        patch("app.execution.robinhood_session.pickle_path") as pickle_mock,
        patch("app.execution.robinhood_session.read_login_block", return_value=(None, None)),
        patch(
            "app.execution.robinhood_session.load_pickle_session",
            return_value=_USABLE_PICKLE,
        ),
        patch(
            "app.execution.robinhood_session.restore_session_from_pickle",
            return_value=None,
        ),
        patch(
            "app.execution.robinhood_session.refresh_session_from_pickle",
            side_effect=Exception("refresh boom"),
        ) as refresh_mock,
    ):
        pickle_mock.return_value.is_file.return_value = True
        first = manager.ensure_session()
        second = manager.ensure_session()

    assert first == "robinhood_login_failed"
    assert second == "robinhood_login_failed"
    assert refresh_mock.call_count == 1


def test_successful_refresh_reuses_session_without_password_login() -> None:
    settings = Settings(
        robinhood_username="user",
        robinhood_password="pass",
        robinhood_session_validate_seconds=600,
    )
    with patch("app.execution.robinhood_session.seed_auth_meta_from_pickle_mtime"):
        manager = RobinhoodSessionManager(settings=settings, logger=logging.getLogger("test"))

    with (
        patch("app.execution.robinhood_session.rh") as rh_mock,
        patch("app.execution.robinhood_session.record_successful_auth") as record,
        patch("app.execution.robinhood_session.clear_session_alert"),
        patch("app.execution.robinhood_session.pickle_path") as pickle_mock,
        patch("app.execution.robinhood_session.read_login_block", return_value=(None, None)),
        patch(
            "app.execution.robinhood_session.load_pickle_session",
            return_value=_USABLE_PICKLE,
        ),
        patch(
            "app.execution.robinhood_session.restore_session_from_pickle",
            return_value={"access_token": "abc"},
        ),
        patch.object(manager, "_validate_existing_session", return_value=True),
    ):
        pickle_mock.return_value.is_file.return_value = True
        assert manager.ensure_session() is None
        assert manager.ensure_session() is None

    assert rh_mock.login.call_count == 0
    record.assert_called_once()


def test_non_force_never_calls_password_login() -> None:
    settings = Settings(robinhood_username="user", robinhood_password="pass")
    with patch("app.execution.robinhood_session.seed_auth_meta_from_pickle_mtime"):
        manager = RobinhoodSessionManager(settings=settings, logger=logging.getLogger("test"))

    with (
        patch("app.execution.robinhood_session.rh") as rh_mock,
        patch("app.execution.robinhood_session.pickle_path") as pickle_mock,
        patch("app.execution.robinhood_session.read_login_block", return_value=(None, None)),
        patch(
            "app.execution.robinhood_session.load_pickle_session",
            return_value=_USABLE_PICKLE,
        ),
        patch(
            "app.execution.robinhood_session.restore_session_from_pickle",
            return_value=None,
        ),
        patch(
            "app.execution.robinhood_session.refresh_session_from_pickle",
            side_effect=RobinhoodRefreshError("robinhood_login_required"),
        ),
    ):
        pickle_mock.return_value.is_file.return_value = True
        error = manager.ensure_session()

    assert error == "robinhood_login_required"
    rh_mock.login.assert_not_called()


def test_rate_limited_refresh_uses_longer_backoff() -> None:
    settings = Settings(
        robinhood_username="user",
        robinhood_password="pass",
        robinhood_login_retry_seconds=60,
        robinhood_login_429_backoff_seconds=900,
    )
    with patch("app.execution.robinhood_session.seed_auth_meta_from_pickle_mtime"):
        manager = RobinhoodSessionManager(settings=settings, logger=logging.getLogger("test"))

    with (
        patch("app.execution.robinhood_session.rh"),
        patch("app.execution.robinhood_session.pickle_path") as pickle_mock,
        patch("app.execution.robinhood_session.read_login_block", return_value=(None, None)),
        patch("app.execution.robinhood_session.set_login_block") as set_block,
        patch(
            "app.execution.robinhood_session.load_pickle_session",
            return_value=_USABLE_PICKLE,
        ),
        patch(
            "app.execution.robinhood_session.restore_session_from_pickle",
            return_value=None,
        ),
        patch(
            "app.execution.robinhood_session.refresh_session_from_pickle",
            side_effect=RobinhoodRefreshError("robinhood_rate_limited"),
        ),
    ):
        pickle_mock.return_value.is_file.return_value = True
        error = manager.ensure_session()
        snap = manager.snapshot()

    assert error == "robinhood_rate_limited"
    assert snap.retry_in_seconds > 800
    set_block.assert_called_once()


def test_ensure_session_skips_login_without_pickle() -> None:
    settings = Settings(robinhood_username="user", robinhood_password="pass")
    with patch("app.execution.robinhood_session.seed_auth_meta_from_pickle_mtime"):
        manager = RobinhoodSessionManager(settings=settings, logger=logging.getLogger("test"))

    with (
        patch("app.execution.robinhood_session.rh") as rh_mock,
        patch("app.execution.robinhood_session.read_login_block", return_value=(None, None)),
        patch("app.execution.robinhood_session.load_pickle_session", return_value=None),
    ):
        error = manager.ensure_session()

    assert error == "robinhood_login_required"
    rh_mock.login.assert_not_called()


def test_confirm_reauth_before_prompt_ready_is_queued() -> None:
    from app.execution import robinhood_device_approval as dap

    settings = Settings(
        robinhood_username="user",
        robinhood_password="pass",
        robinhood_reauth_timeout_seconds=30,
    )
    with patch("app.execution.robinhood_session.seed_auth_meta_from_pickle_mtime"):
        manager = RobinhoodSessionManager(settings=settings, logger=logging.getLogger("test"))

    dap.clear_approval_signals()
    with manager._lock:
        manager._reauth.status = "awaiting_approval"
        manager._reauth.started_at = datetime.now(timezone.utc)

    snap = manager.confirm_reauth_approval()
    assert dap.is_approval_confirmed() is True
    assert dap.is_prompt_ready() is False
    assert snap.approval_confirmed is True
    assert "Approval recorded" in (snap.message or "")


def test_reauth_single_flight_while_awaiting() -> None:
    settings = Settings(
        robinhood_username="user",
        robinhood_password="pass",
        robinhood_reauth_timeout_seconds=30,
    )
    with patch("app.execution.robinhood_session.seed_auth_meta_from_pickle_mtime"):
        manager = RobinhoodSessionManager(settings=settings, logger=logging.getLogger("test"))

    gate = threading.Event()

    def slow_login(*_args, **_kwargs):
        gate.wait(timeout=5)
        return {"access_token": "abc"}

    with (
        patch("app.execution.robinhood_session.rh") as rh_mock,
        patch("app.execution.robinhood_session.record_successful_auth"),
        patch("app.execution.robinhood_session.clear_session_alert"),
        patch.object(manager, "_backup_and_clear_pickle", return_value=None),
    ):
        rh_mock.login.side_effect = slow_login
        first = manager.start_reauth()
        second = manager.start_reauth()
        assert first.status == "awaiting_approval"
        assert second.status == "awaiting_approval"
        assert first.started_at == second.started_at
        gate.set()
        deadline = time.time() + 5
        while time.time() < deadline:
            if manager.reauth_snapshot().status in {"succeeded", "failed"}:
                break
            time.sleep(0.05)
        assert manager.reauth_snapshot().status == "succeeded"


def test_ensure_session_skips_placeholder_without_cooldown() -> None:
    settings = Settings(robinhood_username="user", robinhood_password="pass")
    with patch("app.execution.robinhood_session.seed_auth_meta_from_pickle_mtime"):
        manager = RobinhoodSessionManager(settings=settings, logger=logging.getLogger("test"))

    placeholder = {
        "token_type": "Bearer",
        "access_token": "__placeholder__",
        "refresh_token": "__placeholder__",
        "device_token": "device-1",
        "placeholder": True,
    }
    with (
        patch("app.execution.robinhood_session.rh") as rh_mock,
        patch("app.execution.robinhood_session.read_login_block", return_value=(None, None)),
        patch(
            "app.execution.robinhood_session.load_pickle_session",
            return_value=placeholder,
        ),
        patch(
            "app.execution.robinhood_session.recover_pickle_from_last_good",
            return_value=False,
        ),
        patch(
            "app.execution.robinhood_session.refresh_session_from_pickle",
        ) as refresh_mock,
    ):
        error = manager.ensure_session()

    assert error == "robinhood_login_required"
    rh_mock.login.assert_not_called()
    refresh_mock.assert_not_called()
    snap = manager.snapshot()
    assert snap.logged_in is False
    assert snap.retry_in_seconds == 0


def test_ensure_session_recovers_last_good_then_refreshes() -> None:
    settings = Settings(robinhood_username="user", robinhood_password="pass")
    with patch("app.execution.robinhood_session.seed_auth_meta_from_pickle_mtime"):
        manager = RobinhoodSessionManager(settings=settings, logger=logging.getLogger("test"))

    placeholder = {
        "token_type": "Bearer",
        "access_token": "__placeholder__",
        "refresh_token": "__placeholder__",
        "device_token": "device-1",
        "placeholder": True,
    }
    good = {
        "token_type": "Bearer",
        "access_token": "access",
        "refresh_token": "refresh",
        "device_token": "device-1",
    }
    loads = {"n": 0}

    def load_side_effect(*_args, **_kwargs):
        loads["n"] += 1
        return placeholder if loads["n"] == 1 else good

    with (
        patch("app.execution.robinhood_session.rh") as rh_mock,
        patch("app.execution.robinhood_session.read_login_block", return_value=(None, None)),
        patch(
            "app.execution.robinhood_session.load_pickle_session",
            side_effect=load_side_effect,
        ),
        patch(
            "app.execution.robinhood_session.recover_pickle_from_last_good",
            return_value=True,
        ) as recover_mock,
        patch(
            "app.execution.robinhood_session.restore_session_from_pickle",
            return_value=good,
        ),
        patch.object(manager, "_validate_existing_session", return_value=True),
        patch("app.execution.robinhood_session.promote_pickle_to_last_good", return_value=True),
        patch("app.execution.robinhood_session.record_successful_auth"),
        patch("app.execution.robinhood_session.clear_session_alert"),
    ):
        error = manager.ensure_session()

    assert error is None
    recover_mock.assert_called_once()
    rh_mock.login.assert_not_called()
    assert manager.snapshot().logged_in is True


def test_seed_device_token_pickle_from_stale(tmp_path, monkeypatch) -> None:
    from app.execution.robinhood_token_refresh import save_pickle_session

    settings = Settings(robinhood_username="user", robinhood_password="pass")
    with patch("app.execution.robinhood_session.seed_auth_meta_from_pickle_mtime"):
        manager = RobinhoodSessionManager(settings=settings, logger=logging.getLogger("test"))

    live = tmp_path / "robinhood.pickle"
    stale = tmp_path / "robinhood.pickle.stale.1795109059"
    save_pickle_session(
        {
            "token_type": "Bearer",
            "access_token": "old-access",
            "refresh_token": "old-refresh",
            "device_token": "device-keep-me",
        },
        stale,
    )
    monkeypatch.setattr("app.execution.robinhood_session.pickle_path", lambda: live)
    monkeypatch.setattr(
        RobinhoodSessionManager,
        "_stale_pickle_path",
        staticmethod(lambda: stale),
    )

    assert manager._seed_device_token_pickle(sources=[None, stale]) is True
    from app.execution.robinhood_token_refresh import load_pickle_session

    seeded = load_pickle_session(live)
    assert seeded is not None
    assert seeded["device_token"] == "device-keep-me"
    assert seeded["access_token"] == "__placeholder__"
    assert seeded.get("placeholder") is True


def test_reauth_timeout_marks_failed() -> None:
    settings = Settings(
        robinhood_username="user",
        robinhood_password="pass",
        robinhood_reauth_timeout_seconds=1,
    )
    with patch("app.execution.robinhood_session.seed_auth_meta_from_pickle_mtime"):
        manager = RobinhoodSessionManager(settings=settings, logger=logging.getLogger("test"))

    hang = threading.Event()

    def hang_login(*_args, **_kwargs):
        hang.wait(timeout=30)
        return {"access_token": "abc"}

    with (
        patch("app.execution.robinhood_session.rh") as rh_mock,
        patch.object(manager, "_backup_and_clear_pickle", return_value=None),
        patch.object(manager, "_restore_pickle_backup") as restore,
    ):
        rh_mock.login.side_effect = hang_login
        manager.start_reauth()
        deadline = time.time() + 12
        while time.time() < deadline:
            snap = manager.reauth_snapshot()
            if snap.status == "failed":
                break
            time.sleep(0.05)
        snap = manager.reauth_snapshot()
        assert snap.status == "failed"
        assert snap.error == "approval_timeout"
        restore.assert_called()
        hang.set()
