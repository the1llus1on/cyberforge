"""Benign constructor fixtures through saved Email, Web and scoped refinement."""

import json
import socket

import pytest

from cyberforge.application.email_materials import EmailMaterialService, MaterialState
from cyberforge.application.web_materials import WebMaterialService
from cyberforge.llm.config import GatewayConfig
from cyberforge.llm.contracts import (
    ErrorCategory,
    GenerationError,
    Provider,
    ProviderResponse,
    ValidationIssue,
)
from cyberforge.llm.gateway import LLMGateway
from cyberforge.web.presets import wire_component
from cyberforge.web.renderer import render_page

DATE = "15 грудня"
ROLE = "координаторка гуртка"
DISCLOSURE = "Навчальна симуляція."
DETAILS = f"{DISCLOSURE} {DATE} зустріч проводить {ROLE}."


class ScriptedConstructor:
    def __init__(self, rejection):
        self.rejection = rejection
        self.calls = []

    def generate(self, request, schema):
        self.calls.append(request)
        assert schema["additionalProperties"] is False
        data = json.loads(
            request.prompt.split("BEGIN_UNTRUSTED_JSON\n")[1].split(
                "\nEND_UNTRUSTED_JSON"
            )[0]
        )
        assert DATE in data["parameters"]["description"]
        assert ROLE in data["parameters"]["description"]
        common = dict(
            schema_version=request.schema_version,
            context_token=data["context_token"],
            internal_resource_id=data["context"]["internal_resource_id"],
        )
        if request.schema_version == "email-slots-v1":
            payload = self.email(data, common)
        else:
            assert request.prompt_version == "web-prompt-v3"
            assert "Tab title: 1-150 characters" in request.prompt
            assert data["email"]["slots"]["main"]["body_text"] == DETAILS
            payload = self.web(data, common)
        return ProviderResponse(text=json.dumps(payload, ensure_ascii=False))

    def email(self, data, common):
        previous = data.get("previous")
        if previous is not None:
            assert "context_token" not in previous
            payload = previous | common
            payload["main"]["body_text"] = f"{DISCLOSURE} {DATE}, {ROLE}."
            payload["main"]["subject"] = "Зміна поза межами уточнення"
            if self.rejection == "email":
                payload["context_token"] = "private-fixture"
            return payload
        main = dict(
            sender_name=data["context"]["sender_name"],
            sender_address="teacher@club.invalid",
            subject="Зустріч читацького гуртка",
            body_text=DETAILS,
        )
        return common | dict(
            main=main,
            background=[dict(main, subject="Розклад бібліотеки")],
            indicators=["Звірити дату в оголошенні"],
            claimed_cues=[],
            expected_actions=["open_internal"],
        )

    def web(self, data, common):
        previous = data["previous"]
        components = [
            dict(id="header", type="header", title="Гурток", text=DISCLOSURE),
            dict(id="notice", type="notice", title="Розклад", text=DETAILS),
            dict(id="footer", type="footer", text="Вигадана бібліотека"),
        ]
        tab_title = "Оголошення гуртка"
        if self.rejection == "web":
            tab_title = "private-fixture" * 15
        if previous is not None:
            components[1]["title"] = "Дата зустрічі"
        return common | dict(
            tab_title=tab_title,
            display_url="https://club.invalid/notice",
            theme=data["theme"],
            color_mode="light",
            layout="standard",
            components=[
                wire_component(dict(component, variant="standard"))
                for component in components
            ],
        )


@pytest.mark.parametrize(
    "route,model,rejection",
    [
        (Provider.GROQ, "openai/gpt-oss-120b", None),
        (Provider.GEMINI, "gemini-4-hydrogen", None),
        (Provider.GROQ, "openai/gpt-oss-120b", "email"),
        (Provider.GROQ, "openai/gpt-oss-120b", "web"),
    ],
)
def test_source_constructor(scenario_env, monkeypatch, route, model, rejection):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected network call")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    env = scenario_env
    token = env.tokens["teacher"]
    provider = ScriptedConstructor(rejection)
    gateway = LLMGateway(
        GatewayConfig(provider=route, model=model, max_retries=0),
        {route: provider},
    )
    emails = EmailMaterialService(env.service, gateway)
    web = WebMaterialService(emails)
    scenario = env.service.create(
        token,
        dict(
            topic="Оголошення читацького гуртка",
            difficulty="beginner",
            description=f"Вкажіть дату {DATE} і роль {ROLE}. Сторінка без форми.",
        ),
    )
    email_workspace = emails.load(token, scenario)
    email = emails.generate(token, email_workspace)
    assert email.slots.main.body_text == DETAILS
    assert emails.load(token, scenario).state == MaterialState.EMPTY
    saved_email = emails.save(token, email_workspace, email)
    assert emails.load(token, scenario) == saved_email

    web_workspace = web.load(token, scenario)
    if rejection == "web":
        with pytest.raises(GenerationError, match="validation") as caught:
            web.generate(token, web_workspace, preset="notice")
        assert caught.value.validation_issue == ValidationIssue.TEXT_BOUNDS
        assert caught.value.diagnostics is None
        assert "private-fixture" not in str(caught.value)
        assert web.load(token, scenario).state == MaterialState.EMPTY
        assert len(provider.calls) == 2
        return

    page = web.generate(token, web_workspace, preset="notice")
    assert web.load(token, scenario).state == MaterialState.EMPTY
    assert page.page.internal_resource_id == email.slots.internal_resource_id
    assert DETAILS in render_page(page.page).html
    assert page.page.display_url not in render_page(page.page).html
    saved_page = web.save(token, web_workspace, page)
    assert web.load(token, scenario) == saved_page

    refined_page = web.generate(
        token,
        saved_page,
        previous=page,
        refinement="Уточніть заголовок оголошення.",
        refinement_scope="component",
        selected_component="notice",
        preset="notice",
    )
    assert "Дата зустрічі" in render_page(refined_page.page).html
    assert refined_page.page.components[::2] == page.page.components[::2]
    assert web.load(token, scenario) == saved_page

    def refine_email():
        return emails.generate(
            token,
            saved_email,
            previous=email,
            refinement="Скоротіть лише основний текст. Збережіть дату й роль.",
            refinement_scope="main_body",
        )

    if rejection == "email":
        with pytest.raises(GenerationError) as caught:
            refine_email()
        assert caught.value.category == ErrorCategory.VALIDATION
        assert caught.value.validation_issue == ValidationIssue.CONTEXT_TOKEN
        assert "private-fixture" not in str(caught.value)
    else:
        refined_email = refine_email()
        assert refined_email.slots.main.body_text == f"{DISCLOSURE} {DATE}, {ROLE}."
        assert refined_email.slots.main.subject == email.slots.main.subject
        assert refined_email.slots.background == email.slots.background
    assert emails.load(token, scenario) == saved_email
    assert len(provider.calls) == 4


def test_interactive_mock_and_vault_switch(scenario_env, tmp_path, monkeypatch):
    from pydantic import SecretStr

    from cyberforge.application.provider_settings import ProviderSettings
    from cyberforge.domain.accounts import ApplicationError
    from cyberforge.llm.factory import create_gateway
    from cyberforge.persistence.profile import PrivateProfile
    from tests.test_advisory_integration import InMemoryStore

    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected network call")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    env = scenario_env
    profile = PrivateProfile(tmp_path / "interactive")
    vault = InMemoryStore()
    settings = ProviderSettings(env.accounts, profile, lambda _: vault)
    admin, teacher = env.tokens["admin"], env.tokens["teacher"]
    model = "openai/gpt-oss-120b"
    emails = EmailMaterialService(
        env.service, create_gateway(), interactive=True, provider_settings=settings
    )
    scenario = env.service.create(teacher, dict(topic="Гурток", difficulty="beginner"))
    workspace = emails.load(teacher, scenario)
    assert not emails.available
    settings.activate(admin, None, None)
    emails.save(teacher, workspace, emails.generate(teacher, workspace))
    web = WebMaterialService(emails)
    assert web.generate(teacher, web.load(teacher, scenario), preset="notice")
    settings.replace_key(admin, "groq", SecretStr("fixture-key"))
    settings.activate(admin, "groq", model)
    assert ProviderSettings(env.accounts, profile, lambda _: vault).active_route() == (
        Provider.GROQ,
        model,
    )
    settings.limiter.defer("groq", 60)
    with pytest.raises(ApplicationError, match="Ліміт"):
        settings.probe(admin, "groq", model)
    with pytest.raises(GenerationError, match="rate_limit"):
        web.generate(teacher, web.load(teacher, scenario), preset="notice")
    vault.delete("groq")
    with pytest.raises(ApplicationError, match="ключ"):
        web.generate(teacher, web.load(teacher, scenario), preset="notice")
    settings.activate(admin, None, None)
    assert web.generate(teacher, web.load(teacher, scenario), preset="notice")


def test_provider_switch_in_window_with_sdk_transports(
    qtbot, scenario_env, tmp_path, monkeypatch
):
    import httpx
    from pydantic import SecretStr

    from cyberforge.application.provider_settings import ProviderSettings
    from cyberforge.llm.factory import create_gateway
    from cyberforge.persistence.profile import PrivateProfile
    from cyberforge.ui.shell import MainWindow
    from tests.test_advisory_integration import InMemoryStore
    from tests.test_llm_groq import payload

    env = scenario_env
    profile = PrivateProfile(tmp_path / "interactive")
    vault = InMemoryStore()
    settings = ProviderSettings(env.accounts, profile, lambda _: vault)
    emails = EmailMaterialService(
        env.service, create_gateway(), interactive=True, provider_settings=settings
    )
    web = WebMaterialService(emails)
    window = MainWindow(env.accounts, emails, web, provider_settings=settings)
    qtbot.addWidget(window)
    window.show()
    panel = window.provider_page
    ep, wp = window.scenario_page.email_page, window.scenario_page.web_page
    calls = []
    fixture = ScriptedConstructor(None)

    def transport(_, request):
        body = json.loads(request.content)
        groq = request.url.host == "api.groq.com"
        assert groq or request.url.host == "generativelanguage.googleapis.com"
        prompt = body["messages"][0]["content"] if groq else body["input"]
        data = json.loads(
            prompt.split("BEGIN_UNTRUSTED_JSON\n")[1].split("\nEND_UNTRUSTED_JSON")[0]
        )
        email = "email_binding" not in data and "preset" not in data
        common = dict(
            schema_version="email-slots-v1" if email else "web-slots-v2",
            context_token=data["context_token"],
            internal_resource_id=data["context"]["internal_resource_id"],
        )
        content = json.dumps((fixture.email if email else fixture.web)(data, common))
        calls.append((groq, email))
        response = (
            payload(content)
            if groq
            else dict(
                status="completed",
                model="gemini-4-hydrogen",
                steps=[
                    dict(type="model_output", content=[dict(type="text", text=content)])
                ],
            )
        )
        return httpx.Response(200, json=response)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", transport)
    for provider, model in [
        (Provider.MOCK, "mock-v1"),
        (Provider.GROQ, "openai/gpt-oss-120b"),
        (Provider.GEMINI, "gemini-4-hydrogen"),
        (Provider.MOCK, "mock-v1"),
    ]:
        admin = env.accounts.login("admin", env.password)
        window._authenticated(admin)
        panel.provider.setCurrentIndex(panel.provider.findData(provider))
        panel.model.setCurrentText(model)
        if provider != Provider.MOCK:
            settings.replace_key(admin, provider.value, SecretStr("fixture"))
        panel._activate()
        assert all(model in p.provider.text() for p in (ep, wp))
        window._signed_out()
        teacher = env.accounts.login("teacher", env.password)
        window._authenticated(teacher)
        scenario = env.service.create(
            teacher, dict(topic="Гурток", difficulty="beginner")
        )
        ep.open(scenario, editable=True)
        draft = emails.generate(teacher, ep.workspace)
        assert draft.generator.provider == provider
        emails.save(teacher, ep.workspace, draft)
        ep.open(scenario, editable=True)
        assert model in ep.provider.text().split("Остання генерація: ")[1]
        wp.open(scenario, editable=True)
        page = web.generate(teacher, wp.workspace, preset="notice")
        assert page.generator.provider == provider
        if provider != Provider.MOCK:
            assert (
                web.generate(
                    teacher,
                    wp.workspace,
                    previous=page,
                    refinement="Уточніть заголовок.",
                    refinement_scope="component",
                    selected_component="notice",
                    preset="notice",
                ).generator
                == page.generator
            )
            assert (
                emails.generate(
                    teacher,
                    ep.workspace,
                    previous=draft,
                    refinement="Скоротіть текст.",
                    refinement_scope="main_body",
                ).generator
                == draft.generator
            )
        assert ProviderSettings(
            env.accounts, profile, lambda _: vault
        ).active_route() == (provider, model)
        window._signed_out()
    assert calls == [
        (groq, email) for groq in (True, False) for email in (True, False, False, True)
    ]
