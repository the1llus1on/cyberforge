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
NEW_DATE = "9 грудня 2026 року"
DATE_REFINEMENT = f"Зміни дати на {NEW_DATE}"
ROLE = "координаторка гуртка"
DISCLOSURE = "Навчальна симуляція."
DETAILS = f"{DISCLOSURE} {DATE} зустріч проводить {ROLE}."
SEMINAR = (
    f"Створи інформаційну сторінку вигаданого навчального закладу з програмою "
    f"семінару, датою проведення {NEW_DATE}, місцем проведення та описом "
    "навчального заходу. Узгодь інформацію зі збереженим електронним листом."
)


class ScriptedConstructor:
    def __init__(self, rejection, *, email_details=DETAILS):
        self.rejection = rejection
        self.email_details = email_details
        self.calls = []

    def generate(self, request, schema):
        self.calls.append(request)
        if request.response_format == "json_object":
            assert schema is None
        else:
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
            assert request.prompt_version == "email-prompt-v5"
            payload = self.email(data, common)
        else:
            assert request.prompt_version == (
                "web-prompt-v8"
                if request.provider == Provider.GROQ
                else "web-prompt-v6"
            )
            assert "tab title 150; component/card title 200" in request.prompt
            assert data["email"]["slots"]["main"]["body_text"] == DETAILS
            assert "context_token" not in data["email"]["slots"]
            payload = self.web(data, common)
        return ProviderResponse(text=json.dumps(payload, ensure_ascii=False))

    def email(self, data, common):
        previous = data.get("previous")
        if previous is not None:
            assert "context_token" not in previous
            payload = previous | common
            if data["refinement"] == DATE_REFINEMENT:
                assert DATE in previous["main"]["body_text"]
                payload["main"]["body_text"] = DETAILS.replace(DATE, NEW_DATE)
            payload["main"]["subject"] = "Зміна поза межами уточнення"
            if self.rejection == "email":
                payload["context_token"] = "private-fixture"
            return payload
        main = dict(
            sender_name=data["context"]["sender_name"],
            sender_address="teacher@club.invalid",
            subject="Зустріч читацького гуртка",
            body_text=self.email_details,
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
        if data["operation"] == "initial" and data["instructor_instruction"] == SEMINAR:
            assert previous is None and "refinement_scope" not in data
            components[1]["text"] = (
                f"{DISCLOSURE} {NEW_DATE}. Місце: бібліотека. "
                f"Програма: обговорення книжок. Захід проводить {ROLE}."
            )
        if self.rejection == "web" and previous is not None:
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
                dict(component, variant="standard")
                if common["schema_version"] == "web-slots-v3"
                else wire_component(dict(component, variant="standard"))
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
    page = web.generate(token, web_workspace, preset="notice")
    assert web.load(token, scenario).state == MaterialState.EMPTY
    assert page.page.internal_resource_id == email.slots.internal_resource_id
    assert DETAILS in render_page(page.page).html
    assert page.page.display_url not in render_page(page.page).html
    saved_page = web.save(token, web_workspace, page)
    assert web.load(token, scenario) == saved_page

    def refine_web():
        return web.generate(
            token,
            saved_page,
            previous=saved_page.draft,
            refinement="Уточніть заголовок оголошення.",
            refinement_scope="component",
            selected_component="notice",
            preset="notice",
        )

    if rejection == "web":
        with pytest.raises(GenerationError, match="validation") as caught:
            refine_web()
        assert caught.value.validation_issue == ValidationIssue.TEXT_BOUNDS
        assert caught.value.diagnostics is None
        assert "private-fixture" not in str(caught.value)
    else:
        refined_page = refine_web()
        assert "Дата зустрічі" in render_page(refined_page.page).html
        assert refined_page.page.components[::2] == page.page.components[::2]
    assert web.load(token, scenario) == saved_page

    def refine_email():
        return emails.generate(
            token,
            saved_email,
            previous=emails.load(token, scenario).draft,
            refinement=DATE_REFINEMENT,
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
        corrected_body = DETAILS.replace(DATE, NEW_DATE)
        assert refined_email.slots.main.body_text == corrected_body
        assert refined_email.artifact.body_text == corrected_body
        assert refined_email.slots.context_token != email.slots.context_token
        expected = email.model_dump(mode="json")
        expected["slots"]["main"]["body_text"] = corrected_body
        expected["artifact"]["body_text"] = corrected_body
        expected["slots"]["context_token"] = refined_email.slots.context_token
        assert refined_email.model_dump(mode="json") == expected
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


@pytest.mark.parametrize(
    "initial_web,failure,expected_message,expected_code",
    [
        (
            True,
            "incompatible",
            "містить несумісне поле",
            "validation.incompatible_component_property",
        ),
        (True, "unsafe_text", "порушує правила перевірки", "validation.local_rule"),
        (True, "overflow", "Перевищено допустиму довжину", "validation.text_bounds"),
        (True, "empty", "поле не заповнено", "validation.text_bounds"),
        (True, "whitespace_only", "лише пробільні символи", "validation.text_bounds"),
        (True, "log_unavailable", "поле не заповнено", "validation.text_bounds"),
    ]
    + [
        (initial, *case)
        for initial in (False, True)
        for case in (
            (None, None, None),
            ("json", "некоректний JSON", "validation.invalid_json"),
            ("schema", "очікуваній схемі", "validation.wire_schema"),
            ("context", "поточним запитом", "validation.context_token"),
            (
                "provider",
                "Провайдер відхилив структуровану генерацію",
                "provider.invalid_request.json_validate_failed",
            ),
            ("truncated", "обмеження обсягу", "provider.validation.output_limit"),
            ("refusal", "перевіркою безпеки", "provider.safety_refusal"),
        )
    ],
)
def test_generation_messages_and_saved_state(
    qtbot,
    scenario_env,
    caplog,
    constructor_log,
    initial_web,
    failure,
    expected_message,
    expected_code,
):
    import httpx

    from cyberforge.ui.shell import MainWindow
    from tests.test_llm_groq import adapter, payload

    synthetic_private = "private-fixture"
    provider_request_id = "req_00000000000000000000000001"
    calls = []
    invalid_title = {
        "overflow": synthetic_private * 15,
        "empty": "",
        "whitespace_only": " 	",
        "log_unavailable": "",
    }
    if failure == "log_unavailable":
        from cyberforge.ui import constructor_diagnostics

        # A directory at the destination forces an actual file-open failure.
        constructor_log.mkdir()
        assert constructor_diagnostics.diagnostic_path() == constructor_log

    def transport(request):
        calls.append(request)
        body = json.loads(request.content)
        web_request = "WebSlotsV3" in body["messages"][0]["content"]
        assert body["response_format"]["type"] == (
            "json_object" if web_request else "json_schema"
        )
        if web_request:
            assert body["response_format"] == {"type": "json_object"}
        if failure == "provider":
            return httpx.Response(
                400,
                headers={"x-request-id": provider_request_id},
                json={
                    "error": {
                        "type": "invalid_request_error",
                        "code": "json_validate_failed",
                        "message": synthetic_private,
                        "failed_generation": synthetic_private,
                    }
                },
            )
        prompt = json.loads(request.content)["messages"][0]["content"]
        source = json.loads(
            prompt.split("BEGIN_UNTRUSTED_JSON\n")[1].split("\nEND_UNTRUSTED_JSON")[0]
        )
        is_email = "email" not in source
        if initial_web:
            assert not is_email
            assert NEW_DATE in source["email"]["slots"]["main"]["body_text"]
            assert "email_binding" not in source
        common = dict(
            schema_version="email-slots-v1" if is_email else "web-slots-v3",
            context_token=(
                synthetic_private if failure == "context" else source["context_token"]
            ),
            internal_resource_id=source["context"]["internal_resource_id"],
        )
        fixture = ScriptedConstructor(None)
        candidate = (fixture.email if is_email else fixture.web)(source, common)
        if failure in invalid_title:
            assert source["operation"] == "initial" and source["previous"] is None
            assert source["preset"] == "auto" and source["theme"] == "academic"
            candidate["tab_title"] = invalid_title[failure]
        if failure == "incompatible":
            candidate["components"][0]["items"] = [
                {"title": synthetic_private, "text": synthetic_private}
            ]
        if failure == "unsafe_text":
            candidate["components"][-1]["text"] = f"<{synthetic_private}>"
        if failure == "schema":
            del candidate["context_token"]
        content = synthetic_private if failure == "json" else json.dumps(candidate)
        finish = "length" if failure == "truncated" else "stop"
        refusal = synthetic_private if failure == "refusal" else None
        return httpx.Response(
            200,
            headers={"x-request-id": provider_request_id},
            json=payload(content, finish=finish, refusal=refusal),
        )

    env = scenario_env
    token = env.tokens["teacher"]
    route = Provider.GROQ
    gateway = LLMGateway(
        GatewayConfig(provider=route, model="openai/gpt-oss-120b", max_retries=0),
        {route: adapter(transport)},
    )
    saved_details = DETAILS.replace(DATE, NEW_DATE) if initial_web else DETAILS
    offline_email = EmailMaterialService(
        env.service,
        LLMGateway(
            gateway.config,
            {route: ScriptedConstructor(None, email_details=saved_details)},
        ),
    )
    offline_web = WebMaterialService(offline_email)
    scenario = env.service.create(
        token,
        dict(
            topic="Оголошення семінару",
            difficulty="beginner",
            description=f"Оголосіть зустріч {DATE}. Вкажіть роль {ROLE}.",
        ),
    )
    for service in (offline_email,) if initial_web else (offline_email, offline_web):
        loaded = service.load(token, scenario)
        service.save(token, loaded, service.generate(token, loaded))

    saved_email = offline_email.load(token, scenario)
    emails = EmailMaterialService(env.service, gateway)
    web = WebMaterialService(emails)
    window = MainWindow(env.accounts, emails, web)
    qtbot.addWidget(
        window, before_close_func=lambda widget: widget.scenario_page.clear()
    )
    window.show()
    window._authenticated(token)
    web_case = (window.scenario_page.web_page, "scope", "text")
    email_case = (window.scenario_page.email_page, "refinement_scope", "main_body")
    for page, scope, scope_value in (
        (web_case,) if initial_web else (email_case, web_case)
    ):
        page.open(scenario, editable=True)
        saved = page.workspace
        assert saved.state == (
            MaterialState.EMPTY if initial_web else MaterialState.SAVED
        )
        options = getattr(page, scope)
        options.setCurrentIndex(options.findData(scope_value))
        if initial_web:
            assert not options.isEnabled()
        page.refinement.setPlainText(SEMINAR if initial_web else DATE_REFINEMENT)
        page.generate_button.click()
        qtbot.waitUntil(lambda page=page: not page.running, timeout=10000)
        if failure is None:
            assert page.unsaved and page.draft != saved.draft
            if scope_value == "text":
                generator = page.draft.generator
                assert generator.provider == Provider.GROQ
                assert generator.response_format == "json_object"
                request_id = generator.request_id
                assert request_id in page.message.text()
                text = constructor_log.with_name(
                    "constructor-successes.jsonl"
                ).read_text(encoding="utf-8")
                assert all(
                    private not in text for private in (SEMINAR, DETAILS, "Bearer")
                )
                proof = json.loads(text)
                assert proof["request_id"] == request_id
                assert proof["provider_request_id"] == provider_request_id
                assert proof["actual_model"] == "openai/gpt-oss-120b"
                assert proof["prompt_version"] == "web-prompt-v8"
                assert proof["schema_version"] == "web-slots-v3"
                assert proof["response_format"] == "json_object"
                assert proof["attempt"] == 1 and proof["retry_count"] == 0
                assert proof["finish_reason"] == "stop" and not proof["fallback"]
                assert proof["outcome"] == "pending_review"
                for field in (
                    "wire_validation",
                    "canonical_validation",
                    "application_validation",
                    "source_binding",
                ):
                    assert proof[field] == "passed"
            if initial_web:
                html = render_page(page.draft.page).html
                assert (
                    NEW_DATE in html and ROLE in html and "обговорення книжок" in html
                )
                assert page.draft.email_binding == saved.email_binding
            if scope_value == "main_body":
                assert page.draft.slots.main.body_text == DETAILS.replace(
                    DATE, NEW_DATE
                )
        else:
            assert expected_message in page.message.text()
            assert expected_code in page.message.text()
            assert synthetic_private not in page.message.text()
            assert page.draft == saved.draft and not page.unsaved
            assert synthetic_private not in caplog.text
            request_id = page.message.text().split("Ідентифікатор запиту: ")[1]
            if failure != "log_unavailable":
                records = constructor_log.read_text(encoding="utf-8")
                assert synthetic_private not in records and SEMINAR not in records
                assert DETAILS not in records and "Authorization" not in records
                record = next(
                    row
                    for line in records.splitlines()
                    if (row := json.loads(line))["request_id"] == request_id
                )
                assert record["diagnostic_code"] == expected_code
                if scope_value == "text":
                    assert record["response_format"] == "json_object"
                    assert record["provider_request_id"] == provider_request_id
                if failure in {"incompatible", "unsafe_text"}:
                    detail = record["semantic_detail"]
                    assert record["validation_phase"] == "provider_output"
                    assert (
                        record["attempt"] == 1 and record["response_received"] is True
                    )
                    if failure == "incompatible":
                        assert "«header»" in page.message.text()
                        assert "«items»" in page.message.text()
                        assert detail == {
                            "rule": "incompatible_component_property",
                            "validation_stage": "structured_output",
                            "contract": "WebSlotsV3",
                            "component_index": 0,
                            "component_type": "header",
                            "property": "items",
                        }
                    else:
                        assert (
                            detail["rule"] == "unsafe_text"
                            and detail["component_type"] == "footer"
                        )
                if failure == "context" and scope_value == "text":
                    assert record["validation_phase"] == "agent"
                    assert record["semantic_detail"]["rule"] == "context_token"
                if failure in invalid_title:
                    assert record["material_type"] == "web"
                    assert record["operation"] == "initial" and record["attempt"] == 1
                    assert (
                        record["provider"] == "groq"
                        and record["model"] == "openai/gpt-oss-120b"
                    )
                    assert (
                        record["prompt_version"] == "web-prompt-v8"
                        and record["schema_version"] == "web-slots-v3"
                    )
                    assert (
                        record["response_received"] is True
                        and record["finish_reason"] == "stop"
                    )
                    assert record["outcome"] == "validation_failed"
                    assert (
                        record["contract"] == "WebPageV2"
                        and record["validation_stage"] == "canonical_page"
                    )
                    assert (
                        record["field_path"] == "tab_title"
                        and record["reason"] == failure
                    )
                    assert (
                        record["actual_length"] == len(invalid_title[failure])
                        and record["max_length"] == 150
                    )
        assert emails.load(token, scenario) == saved_email
        assert page.service.load(token, scenario) == saved
        if initial_web and failure is None:
            draft = page.draft
            assert page.save()
            page.open(scenario, editable=True)
            assert page.draft == draft and page.workspace.state == MaterialState.SAVED
            assert draft.generator.request_id in page.provider.toolTip()
    if failure:
        assert f"stage={'web_initial' if initial_web else 'web_refine'}" in caplog.text
        assert "prompt_version=web-prompt-v8" in caplog.text
    assert len(calls) == (1 if initial_web else 2)


@pytest.mark.parametrize("interactive", [False, True], ids=["standard", "interactive"])
def test_provider_switch_in_window_with_sdk_transports(
    qtbot, scenario_env, tmp_path, monkeypatch, interactive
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
    profile = PrivateProfile(tmp_path / ("interactive" if interactive else "private"))
    vault = InMemoryStore()
    settings = ProviderSettings(env.accounts, profile, lambda _: vault)
    emails = EmailMaterialService(
        env.service,
        create_gateway(),
        interactive=interactive,
        provider_settings=settings,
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
            schema_version=(
                "email-slots-v1"
                if email
                else "web-slots-v3"
                if groq
                else "web-slots-v2"
            ),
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
        if provider == Provider.MOCK and not interactive:
            assert not emails.available
            assert all("Активуйте провайдера" in p.provider.text() for p in (ep, wp))
            window._signed_out()
            continue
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


def test_constructor_log_rotates_and_generic_text_bounds_falls_back(
    tmp_path, monkeypatch
):
    from cyberforge.llm.provider_errors import constructor_generation_message
    from cyberforge.ui import constructor_diagnostics

    path = tmp_path / "constructor-failures.jsonl"
    monkeypatch.setattr(constructor_diagnostics, "diagnostic_path", lambda: path)
    monkeypatch.setattr(constructor_diagnostics, "_MAX_BYTES", 400)
    legacy = GenerationError(
        ErrorCategory.VALIDATION, validation_issue=ValidationIssue.TEXT_BOUNDS
    )
    assert constructor_generation_message(legacy) == (
        "Текст виходить за дозволені межі довжини.\nКод: validation.text_bounds"
    )
    identifiers = [f"{index:032x}" for index in range(8)]
    for identifier in identifiers:
        assert constructor_diagnostics.record_failure(
            identifier, "web_initial", error=legacy
        )
    files = sorted(tmp_path.iterdir())
    assert [file.name for file in files] == [
        path.name,
        f"{path.name}.1",
        f"{path.name}.2",
    ]
    records = [json.loads(file.read_text(encoding="utf-8")) for file in files]
    assert [record["request_id"] for record in records] == list(
        reversed(identifiers[-3:])
    )
    assert all(
        record["diagnostic_code"] == "validation.text_bounds" for record in records
    )
    assert all(
        "field_path" not in record and "attempt" not in record for record in records
    )


def test_optional_diagnostic_formatter_failures_keep_validation_code(monkeypatch):
    from cyberforge.ui import constructor_diagnostics, email_worker

    def broken_formatter(_error):
        raise ValueError("private-fixture")

    monkeypatch.setattr(
        constructor_diagnostics, "constructor_generation_diagnostic", broken_formatter
    )
    monkeypatch.setattr(
        email_worker, "constructor_generation_diagnostic", broken_formatter
    )
    request_id = "0" * 32
    error = GenerationError(
        ErrorCategory.VALIDATION,
        validation_issue=ValidationIssue.INCOMPATIBLE_COMPONENT_PROPERTY,
    )
    worker = email_worker.EmailWorker(
        email_worker.RequestIdentity(request_id, "", 1, 1, 1, 1, 1),
        email_worker.WorkerSignals(),
        lambda: None,
        stage="web_initial",
    )
    message = worker._generation_error_message(error)
    assert "Код: validation.incompatible_component_property" in message
    assert request_id in message and "private-fixture" not in message
