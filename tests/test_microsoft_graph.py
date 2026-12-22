"""Microsoft Graph invitation client. httpx and token acquisition are mocked:
no network call is made and no invitation email can be sent."""
import httpx
import pytest

import app.services.microsoft_graph as graph
from app.services.microsoft_graph import GraphOutcomeUnknown, MicrosoftGraphError

EMAIL = "asha.personal@gmail.com"
GUEST_OID = "33333333-3333-3333-3333-333333333333"
SECRET_TOKEN = "super-secret-access-token"


def graph_body(**overrides):
    body = {
        "id": "inv-123",
        "invitedUserEmailAddress": EMAIL,
        "status": "PendingAcceptance",
        "invitedUser": {"id": GUEST_OID},
    }
    body.update(overrides)
    return body


class Recorder:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error:
            raise self.error
        return self.response


def respond(status=201, body=None, text=None):
    request = httpx.Request("POST", graph.GRAPH_INVITATIONS_URL)
    if text is not None:
        return httpx.Response(status, text=text, request=request)
    return httpx.Response(status, json=graph_body() if body is None else body, request=request)


@pytest.fixture()
def post(monkeypatch):
    recorder = Recorder(response=respond())
    monkeypatch.setattr(graph, "_get_graph_access_token", lambda: SECRET_TOKEN)
    monkeypatch.setattr(graph.httpx, "post", recorder)
    return recorder


def invite():
    return graph.create_guest_invitation(EMAIL, "Asha K")


def test_success_returns_validated_ids(post):
    result = invite()

    assert result == {
        "invitation_id": "inv-123",
        "guest_object_id": GUEST_OID,
        "status": "PendingAcceptance",
        "email": EMAIL,
    }


def test_request_uses_the_invitation_endpoint_and_never_resets_redemption(post):
    invite()

    [(url, kwargs)] = post.calls
    assert url == "https://graph.microsoft.com/v1.0/invitations"
    assert kwargs["headers"] == {"Authorization": f"Bearer {SECRET_TOKEN}"}
    payload = kwargs["json"]
    assert payload["sendInvitationMessage"] is True
    assert "resetRedemption" not in payload and "invitedUser" not in payload


def test_token_failure_is_a_definite_failure(monkeypatch, post):
    def no_token():
        raise MicrosoftGraphError("no token")

    monkeypatch.setattr(graph, "_get_graph_access_token", no_token)

    with pytest.raises(MicrosoftGraphError) as caught:
        invite()
    assert not isinstance(caught.value, GraphOutcomeUnknown)
    assert post.calls == []


@pytest.mark.parametrize("error", [
    httpx.ConnectError("x"), httpx.ConnectTimeout("x"), httpx.PoolTimeout("x"),
])
def test_request_that_never_reached_microsoft_is_a_definite_failure(post, error):
    post.error = error

    with pytest.raises(MicrosoftGraphError) as caught:
        invite()
    assert not isinstance(caught.value, GraphOutcomeUnknown)


@pytest.mark.parametrize("error", [
    httpx.ReadTimeout("x"), httpx.WriteTimeout("x"), httpx.ReadError("x"),
    httpx.RemoteProtocolError("x"),
])
def test_timeout_after_sending_is_an_unknown_outcome(post, error):
    post.error = error

    with pytest.raises(GraphOutcomeUnknown):
        invite()


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 429])
def test_client_errors_are_definite_failures(post, status):
    post.response = respond(status, body={"error": {"code": "Authorization_RequestDenied", "message": EMAIL}})

    with pytest.raises(MicrosoftGraphError) as caught:
        invite()
    assert not isinstance(caught.value, GraphOutcomeUnknown)


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_server_errors_are_unknown_outcomes(post, status):
    post.response = respond(status, body={"error": {"code": "serviceNotAvailable"}})

    with pytest.raises(GraphOutcomeUnknown):
        invite()


@pytest.mark.parametrize("response", [
    respond(201, text="<html>not json</html>"),
    respond(201, body=["not", "a", "dict"]),
    respond(201, body=graph_body(id=None)),
    respond(201, body=graph_body(id="")),
    respond(201, body=graph_body(invitedUser=None)),
    respond(201, body=graph_body(invitedUser={})),
    respond(201, body=graph_body(invitedUser={"id": "not-a-guid"})),
    respond(201, body=graph_body(invitedUser={"id": 12345})),
    respond(201, body=graph_body(invitedUserEmailAddress="someone.else@gmail.com")),
    respond(201, body=graph_body(invitedUserEmailAddress=None)),
    respond(201, body=graph_body(status="Surprise")),
    respond(201, body=graph_body(status=None)),
])
def test_untrustworthy_success_responses_are_unknown_outcomes(post, response):
    post.response = response

    with pytest.raises(GraphOutcomeUnknown):
        invite()


def test_response_email_comparison_ignores_case(post):
    post.response = respond(201, body=graph_body(invitedUserEmailAddress="Asha.Personal@GMAIL.com"))

    assert invite()["guest_object_id"] == GUEST_OID


def test_guest_object_id_is_normalised_to_a_lowercase_guid(post):
    post.response = respond(201, body=graph_body(invitedUser={"id": GUEST_OID.upper()}))

    assert invite()["guest_object_id"] == GUEST_OID


def test_logs_never_contain_tokens_emails_or_response_bodies(post, caplog):
    caplog.set_level("DEBUG")
    post.response = respond(403, body={"error": {"code": "Authorization_RequestDenied", "message": f"{EMAIL} {SECRET_TOKEN}"}})

    with pytest.raises(MicrosoftGraphError):
        invite()
    post.error = httpx.ReadTimeout(f"timed out for {EMAIL}")
    with pytest.raises(GraphOutcomeUnknown):
        invite()

    assert "Authorization_RequestDenied" in caplog.text
    assert EMAIL not in caplog.text and SECRET_TOKEN not in caplog.text


def test_untrusted_error_code_text_is_not_logged(post, caplog):
    post.response = respond(400, body={"error": {"code": f"bad code with {EMAIL}"}})

    with pytest.raises(MicrosoftGraphError):
        invite()

    assert EMAIL not in caplog.text and "unknown" in caplog.text
