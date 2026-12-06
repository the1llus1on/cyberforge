"""Recreate the versioned demo without touching the normal profile or network."""

import json
import os
import socket
import sqlite3
import subprocess
import sys
from contextlib import closing
from decimal import Decimal
from pathlib import Path

import pytest

from cyberforge.analytics.contracts import AnalyticsQueryV1
from cyberforge.application.accounts import AccountService
from cyberforge.application.analytics import ScenarioAnalyticsService
from cyberforge.application.email_materials import EmailMaterialService
from cyberforge.application.evaluations import EvaluationService
from cyberforge.application.learner_attempts import LearnerAttemptService
from cyberforge.application.mentor_feedback import MentorFeedbackService
from cyberforge.application.release_demo import CREDENTIALS_NAME, prepare_demo_profile
from cyberforge.application.scenario_integration import ScenarioIntegrationService
from cyberforge.application.scenario_publication import (
    PublicationAccessService,
    ScenarioPublicationService,
)
from cyberforge.application.scenario_readiness import ScenarioReadinessService
from cyberforge.application.scenarios import ScenarioService
from cyberforge.application.web_materials import WebMaterialService
from cyberforge.domain.accounts import ApplicationError
from cyberforge.llm.factory import create_gateway
from cyberforge.persistence.profile import PrivateProfile
from cyberforge.persistence.recovery import ProfileRecovery
from tests.test_analytics import complete


def exercise(container: PrivateProfile):
    with container.acquire():
        with pytest.raises(ApplicationError, match="ще не підготовлено"):
            prepare_demo_profile(container, initialize=False)
        active = prepare_demo_profile(container, initialize=True)
        path = active.root / CREDENTIALS_NAME
        original = path.read_bytes()
        assert prepare_demo_profile(container, initialize=True).root == active.root
        assert original == path.read_bytes()
        credentials = json.loads(original)
        with active.acquire():
            db = ProfileRecovery(active).startup()
            try:
                accounts = AccountService(db)
                gateway = create_gateway()
                emails = EmailMaterialService(
                    ScenarioService(accounts), gateway, demo=True
                )
                integration = ScenarioIntegrationService(
                    WebMaterialService(emails, demo=True)
                )
                access = PublicationAccessService(
                    ScenarioPublicationService(ScenarioReadinessService(integration))
                )
                attempts = LearnerAttemptService(access)
                evaluation = EvaluationService(attempts)
                mentor = MentorFeedbackService(evaluation, gateway)
                results = []
                content = None
                for login, web in (("learner_demo_1", False), ("learner_demo_2", True)):
                    token = accounts.login(login, credentials[login])
                    (lesson,) = attempts.catalog(token)
                    assert not attempts.history(token)
                    _, state = access.content(token, lesson.publication_id)
                    content = (
                        state.web.page.model_dump(exclude={"internal_resource_id"}),
                        tuple(c.criterion_id for c in state.rubric.criteria),
                    )
                    attempt = complete(
                        evaluation, token, lesson.scenario_id, inspect=True, web=web
                    )
                    result = evaluation.evaluate(token, attempt.attempt_id)
                    feedback = mentor.generate(token, attempt.attempt_id)
                    assert feedback.mode == "DETERMINISTIC"
                    results.append((result.path.kind, result.score_percent))
                teacher = accounts.login(
                    "teacher_demo_1", credentials["teacher_demo_1"]
                )
                snapshot = ScenarioAnalyticsService(evaluation).summary(
                    teacher, AnalyticsQueryV1(scenario_id=lesson.scenario_id)
                )
                assert snapshot.metrics.lifecycle.completed == 2
                assert snapshot.quality.selected.verified == 2
                return content, tuple(results), credentials
            finally:
                db.close()


def test_versioned_demo_reproducible_with_private_random_credentials(
    tmp_path, monkeypatch
):
    def blocked(*args, **kwargs):
        pytest.fail("the demo attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    normal = Path(tmp_path / "normal")
    normal.mkdir()
    sentinel = normal / "unchanged.txt"
    sentinel.write_text("normal profile state")
    first_content, first_outcomes, first_keys = exercise(
        PrivateProfile(tmp_path / "first")
    )
    second_content, second_outcomes, second_keys = exercise(
        PrivateProfile(tmp_path / "second")
    )
    assert first_content == second_content
    assert (
        first_outcomes
        == second_outcomes
        == (
            ("SAFE_DECLINE", Decimal("100")),
            ("WEB_VISITED", Decimal("33.33")),
        )
    )
    assert first_keys.keys() == second_keys.keys()
    assert all(first_keys[key] != second_keys[key] for key in first_keys)
    assert sentinel.read_text() == "normal profile state"


def run_windows_startup(tmp_path, hooks, *args, packaged=False):
    # Each process creates real Qt objects and uses a disposable AppLocalDataLocation.
    launcher = """
import sys
from contextlib import nullcontext
from PySide6.QtCore import QStandardPaths, QTimer
from cyberforge.main import main
from cyberforge.persistence import windows_profile
from cyberforge.ui.data_recovery import BootstrapDialog
from cyberforge.ui.shell import MainWindow

QStandardPaths.writableLocation = lambda _: sys.argv[1]
if sys.argv[2] == "packaged":
    sys.frozen = True
    windows_profile.release_instance = nullcontext
"""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("CYBERFORGE_")
        and key.upper() not in {"GROQ_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY"}
    }
    subprocess.run(
        [
            sys.executable,
            "-c",
            launcher + hooks + "\nraise SystemExit(main(sys.argv[3:]))",
            str(tmp_path),
            "packaged" if packaged else "source",
            *args,
        ],
        cwd=tmp_path,
        env=env,
        check=True,
        timeout=90,
    )


def read_profile_rows(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return list(db.iterdump())


def assert_pristine_scenario_tables(path, users):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [
            ("0008_evaluations",)
        ]
        assert db.execute("SELECT count(*) FROM users").fetchone() == (users,)
        for table in (
            "learning_groups",
            "group_instructors",
            "group_learners",
            "scenarios",
            "scenario_versions",
            "email_materials",
            "web_materials",
            "scenario_links",
            "rubric_definitions",
            "publication_reviews",
            "scenario_publications",
            "publication_groups",
            "publication_grant_audit",
            "scenario_attempts",
            "attempt_events",
            "evaluation_results",
            "evaluation_criteria",
            "mentor_feedback",
        ):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)


CANCEL_BOOTSTRAP = """
def cancel(dialog):
    dialog.reject()
    return dialog.result()
BootstrapDialog.exec = cancel
def unexpected_window(window):
    raise AssertionError("bootstrap cancellation opened the application")
MainWindow.show = unexpected_window
"""


@pytest.mark.skipif(sys.platform != "win32", reason="Windows profile entry point")
@pytest.mark.parametrize("packaged", [False, True], ids=["source", "frozen-entry"])
def test_windows_default_startup_bootstraps_private_profile(tmp_path, packaged):
    standard = tmp_path / "private"
    database = standard / "cyberforge.sqlite3"
    run_windows_startup(tmp_path, CANCEL_BOOTSTRAP, packaged=packaged)
    assert_pristine_scenario_tables(database, users=0)
    bootstrap = """
def create(dialog):
    dialog.username.setText("first_admin")
    dialog.name.setText("First Administrator")
    dialog.password.setText("test-password-123")
    dialog.confirmation.setText("test-password-123")
    dialog.create_account()
    return dialog.result()
BootstrapDialog.exec = create
"""
    reopen = """
def unexpected_bootstrap(dialog):
    raise AssertionError("existing account should skip administrator bootstrap")
BootstrapDialog.exec = unexpected_bootstrap
"""
    window_checks = """
from cyberforge.domain.accounts import Role

show = MainWindow.show
def opened(window):
    show(window)
    assert not window.emails.interactive
    assert not window.emails.available
    assert window.emails.selected_route() is None
    settings = window.emails.provider_settings
    assert settings is not None
    prefix = settings._store_factory("0" * 32).prefix
    assert prefix == "CyberForge/stable/" + "0" * 32 + "/"
    assert window.provider_page is not None
    token = window.accounts.login("first_admin", "test-password-123")
    assert window.accounts.current(token).role is Role.ADMINISTRATOR
    window.accounts.logout(token)
    QTimer.singleShot(10, window.close)
MainWindow.show = opened
"""
    run_windows_startup(tmp_path, bootstrap + window_checks, packaged=packaged)
    assert_pristine_scenario_tables(database, users=1)
    before = read_profile_rows(database)
    run_windows_startup(tmp_path, reopen + window_checks, packaged=packaged)
    run_windows_startup(
        tmp_path, reopen + window_checks, "--private-profile", packaged=packaged
    )
    assert read_profile_rows(database) == before
    assert not (standard / CREDENTIALS_NAME).exists()
    assert not (tmp_path / "CyberForge-interactive-v1").exists()
    assert not (tmp_path / "CyberForge-demo-v1").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows profile entry point")
def test_windows_explicit_profiles_are_isolated(tmp_path):
    script = """
show = MainWindow.show
def opened(window):
    show(window)
    assert window.emails.interactive
    settings = window.emails.provider_settings
    prefix = settings._store_factory("0" * 32).prefix
    assert prefix == "CyberForge/interactive/" + "0" * 32 + "/"
    if settings.path.exists():
        assert "openai/gpt-oss-120b" in window.scenario_page.email_page.provider.text()
        assert "openai/gpt-oss-120b" in window.scenario_page.web_page.provider.text()
    else:
        import json
        from pydantic import SecretStr
        from unittest.mock import Mock
        accounts = window.accounts
        credentials = settings.profile.root / "demo-credentials.json"
        password = json.loads(credentials.read_bytes())["Administrator_demo"]
        token = accounts.login("Administrator_demo", password)
        settings._store_factory = lambda _: Mock(read=lambda _: SecretStr("fixture"))
        settings.replace_key(token, "groq", SecretStr("fixture"))
        settings.activate(token, "groq", "openai/gpt-oss-120b")
        accounts.logout(token)
    QTimer.singleShot(10, window.close)
MainWindow.show = opened
"""
    run_windows_startup(tmp_path, script, "--interactive-profile")
    profile = tmp_path / "CyberForge-interactive-v1" / "lesson-v1"
    credentials = (profile / CREDENTIALS_NAME).read_bytes()
    database = profile / "cyberforge.sqlite3"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("select count(*) from users").fetchone() == (7,)
        assert db.execute("select count(*) from learning_groups").fetchone() == (2,)
        assert db.execute("select count(*) from scenario_publications").fetchone() == (
            1,
        )
    before = read_profile_rows(database)
    assert not (tmp_path / "private").exists()
    run_windows_startup(tmp_path, CANCEL_BOOTSTRAP)
    standard = tmp_path / "private" / "cyberforge.sqlite3"
    assert_pristine_scenario_tables(standard, users=0)
    run_windows_startup(tmp_path, script, "--interactive-profile")
    run_windows_startup(tmp_path, "", "--demo-profile", "--init-demo")
    demo = tmp_path / "CyberForge-demo-v1" / "lesson-v1"
    assert (demo / CREDENTIALS_NAME).read_bytes() != credentials
    demo_database = demo / "cyberforge.sqlite3"
    with closing(sqlite3.connect(demo_database.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("select count(*) from scenario_publications").fetchone() == (
            1,
        )
    assert read_profile_rows(database) == before
    assert (profile / CREDENTIALS_NAME).read_bytes() == credentials
    assert_pristine_scenario_tables(standard, users=0)
