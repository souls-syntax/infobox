from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend import main
from backend.db import Base
from backend.models import Email, OAuthCredential


@pytest.fixture
def database(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'test.sqlite'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(main, "engine", engine)
    monkeypatch.setattr(main, "SessionLocal", sessions)
    with sessions.begin() as db:
        db.add(Email(gmail_id="synthetic-1", sender="Alex", sender_email="alex@example.test", recipient="me@example.test", subject="Lunch tomorrow?", body="Can we meet for lunch tomorrow?", body_html="<p>Can we meet for lunch tomorrow?</p>", body_html_checked=True, received_at=datetime.now(timezone.utc)))
    yield
    engine.dispose()


def test_reclassify_uses_classifier_component(database, monkeypatch):
    monkeypatch.setattr(main.classifier, "classify", lambda _subject, _body: ("personal", "important", "local:test-classifier"))
    assert main.reclassify(1) == {"classification": "personal", "alertness": "important", "source": "local:test-classifier", "status": "classified"}
    email = main.get_email(1)
    assert email["classification"] == "personal"
    assert email["alertness"] == "important"
    assert email["classification_source"] == "local:test-classifier"


def test_reclassify_all_updates_cached_emails(database, monkeypatch):
    monkeypatch.setattr(main.classifier, "classify", lambda _subject, _body: ("work", "critical", "local:test-classifier"))
    assert main.reclassify_all() == {"total": 1, "reclassified": 1, "failed": 0, "errors": []}
    email = main.get_email(1)
    assert email["classification"] == "work"
    assert email["alertness"] == "critical"
    assert email["classification_status"] == "classified"


def test_generated_draft_persists_and_reload_does_not_send(database, monkeypatch):
    monkeypatch.setattr(main.reply_model, "generate", lambda *_args: ("Thanks, lunch tomorrow works for me.", "local-qwen:synthetic"))
    monkeypatch.setattr(main, "_gmail_service", lambda _db: pytest.fail("Draft generation must not access Gmail send."))
    generated = main.generate_draft(1)
    assert generated["content"]
    reloaded = main.get_email(1)["draft"]
    assert reloaded["content"] == generated["content"]
    assert reloaded["source"] == "local-qwen:synthetic"
    assert reloaded["status"] == "generated"


def test_sending_requires_approval_and_separate_send_action(database, monkeypatch):
    main.save_draft(1, main.DraftInput(content="See you tomorrow."))
    with pytest.raises(HTTPException) as exc:
        main.send_email(1)
    assert exc.value.status_code == 400

    class SendCall:
        def execute(self):
            return {"id": "synthetic-sent-id"}

    class Messages:
        def send(self, **_kwargs):
            return SendCall()

    class Users:
        def messages(self):
            return Messages()

    class Gmail:
        def users(self):
            return Users()

    called = []
    monkeypatch.setattr(main, "_gmail_service", lambda _db: (called.append(True) or Gmail()))
    assert main.approve_draft(1)["status"] == "approved"
    assert called == []
    assert main.send_email(1) == {"sent": True}
    assert called == [True]


def test_oauth_error_detail_is_actionable_without_echoing_response_body():
    class Response:
        def json(self):
            return {"error": "invalid_grant", "error_description": "private response detail"}

    class ExchangeError(Exception):
        response = Response()

    detail = main._oauth_failure_detail(ExchangeError())
    assert "invalid_grant" in detail
    assert "Start a fresh Gmail connection" in detail
    assert "private response detail" not in detail


def test_oauth_callback_restores_pkce_verifier(database, monkeypatch):
    state = "test-oauth-state"
    verifier = "test-pkce-verifier"
    captured = []

    class Credentials:
        def to_json(self):
            return '{"token":"synthetic-test-token"}'

    class Flow:
        credentials = Credentials()

        def fetch_token(self, *, code):
            assert code == "synthetic-test-code"

    def create_flow(actual_state, actual_verifier):
        captured.append((actual_state, actual_verifier))
        return Flow()

    class ProfileCall:
        def execute(self):
            return {"emailAddress": "alex@example.test"}

    class Users:
        def getProfile(self, **_kwargs):
            return ProfileCall()

    class Gmail:
        def users(self):
            return Users()

    monkeypatch.setattr(main, "_oauth_flow", create_flow)
    monkeypatch.setattr(main, "build", lambda *_args, **_kwargs: Gmail())
    with main.oauth_lock:
        main.oauth_states[state] = verifier

    response = main.auth_callback(state=state, code="synthetic-test-code")
    assert response.status_code == 307
    assert captured == [(state, verifier)]
    assert state not in main.oauth_states
    with main.SessionLocal() as db:
        assert db.get(OAuthCredential, 1).email_address == "alex@example.test"


def test_gmail_logout_removes_connection_but_keeps_local_mail(database):
    with main.SessionLocal.begin() as db:
        db.add(OAuthCredential(id=1, token_json='{"token":"synthetic"}', email_address="alex@example.test"))
    assert main.disconnect_gmail() == {"disconnected": True, "local_email_data_preserved": True}
    with main.SessionLocal() as db:
        assert db.get(OAuthCredential, 1) is None
        assert db.get(Email, 1) is not None


def test_email_detail_includes_rich_body_without_sending_html_in_inbox_list(database):
    assert "body_html" not in main.list_emails()[0]
    assert main.get_email(1)["body_html"] == "<p>Can we meet for lunch tomorrow?</p>"


def test_html_email_extracts_text_and_inlines_local_cid_images():
    def encoded(value):
        import base64
        return base64.urlsafe_b64encode(value).decode().rstrip("=")

    payload = {"mimeType": "multipart/related", "parts": [
        {"mimeType": "text/html", "body": {"data": encoded(b"<h1>Hello</h1><img src='cid:logo'>")}},
        {"mimeType": "image/png", "headers": [{"name": "Content-ID", "value": "<logo>"}], "body": {"data": encoded(b"synthetic-image")}},
    ]}
    plain, html = main._decode_body(payload)
    assert plain == "Hello"
    assert "src='data:image/png;base64," in html


def test_sync_requests_only_the_50_newest_inbox_messages(database, monkeypatch):
    class Call:
        def execute(self):
            return {"messages": []}

    class Messages:
        def list(self, **kwargs):
            assert kwargs == {"userId": "me", "labelIds": ["INBOX"], "maxResults": 50}
            return Call()

    class Users:
        def messages(self):
            return Messages()

    class Gmail:
        def users(self):
            return Users()

    monkeypatch.setattr(main, "_gmail_service", lambda _db: Gmail())
    events = list(main._sync_events())
    assert len(events) == 2
    assert '"total": 0' in events[0]
    assert '"type": "complete"' in events[1]


def test_sync_events_yields_sse_error_on_http_exception(database, monkeypatch):
    def fail_auth(_db):
        raise HTTPException(502, "Gmail authorization could not be refreshed. Reconnect Gmail in Settings.")

    monkeypatch.setattr(main, "_gmail_service", fail_auth)
    events = list(main._sync_events())
    assert len(events) == 1
    assert '"type": "error"' in events[0]
    assert "Reconnect Gmail in Settings." in events[0]


def test_reclassify_all_only_missing_skips_rated_emails(database, monkeypatch):
    with main.SessionLocal.begin() as db:
        row = db.get(Email, 1)
        row.classification = "personal"
        row.alertness = "normal"
        row.classification_status = "classified"
        db.add(Email(gmail_id="synthetic-2", sender="Bank", sender_email="alerts@bank.test", recipient="me@example.test", subject="Security alert", body="New sign-in detected.", received_at=datetime.now(timezone.utc)))

    called = []

    def fake_classify(subject, _body):
        called.append(subject)
        return ("finance", "critical", "local:test-classifier")

    monkeypatch.setattr(main.classifier, "classify", fake_classify)
    result = main.reclassify_all(only_missing=True)
    assert result == {"total": 1, "reclassified": 1, "failed": 0, "errors": []}
    assert called == ["Security alert"]
    assert main.get_email(2)["alertness"] == "critical"


def test_generate_draft_passes_tone_and_instruction(database, monkeypatch):
    captured = []

    def fake_generate(subject, sender, body, tone="concise", instruction=""):
        captured.append((subject, sender, body, tone, instruction))
        return ("Polite decline.", "local-qwen:synthetic")

    monkeypatch.setattr(main.reply_model, "generate", fake_generate)
    draft = main.generate_draft(1, main.DraftGenerateInput(tone="decline", instruction="Mention I am traveling"))
    assert draft["content"] == "Polite decline."
    assert captured[0][3] == "decline"
    assert captured[0][4] == "Mention I am traveling"


def test_decode_body_respects_charset_and_sanitizes_scripts():
    import base64

    latin1_html = "<p>Caf\xe9</p><script>alert(1)</script><img src='x' onerror='alert(2)'>".encode("latin-1")
    encoded = base64.urlsafe_b64encode(latin1_html).decode().rstrip("=")
    payload = {
        "mimeType": "text/html",
        "headers": [{"name": "Content-Type", "value": 'text/html; charset="iso-8859-1"'}],
        "body": {"data": encoded},
    }
    plain, html = main._decode_body(payload)
    assert "Café" in plain
    assert "Café" in html
    assert "<script" not in html.lower()
    assert "onerror" not in html.lower()


def test_extract_and_download_attachments(database, monkeypatch):
    import base64

    payload = {
        "mimeType": "multipart/mixed",
        "parts": [
            {"mimeType": "text/plain", "body": {"data": base64.urlsafe_b64encode(b"See attached.").decode().rstrip("=")}},
            {"mimeType": "image/png", "filename": "logo.png", "headers": [{"name": "Content-ID", "value": "<logo>"}], "body": {"attachmentId": "att-inline", "size": 12}},
            {"mimeType": "application/pdf", "filename": "invoice.pdf", "body": {"attachmentId": "att-pdf-1", "size": 15}},
        ],
    }
    attachments = main._extract_attachments(payload)
    assert attachments == [{"attachment_id": "att-pdf-1", "filename": "invoice.pdf", "mime_type": "application/pdf", "size": 15}]

    with main.SessionLocal.begin() as db:
        row = db.get(Email, 1)
        row.attachments_json = main.json_module.dumps(attachments)

    class AttCall:
        def execute(self):
            return {"data": base64.urlsafe_b64encode(b"%PDF-1.4-mock").decode().rstrip("=")}

    class Attachments:
        def get(self, **_kwargs):
            return AttCall()

    class Messages:
        def attachments(self):
            return Attachments()

    class Users:
        def messages(self):
            return Messages()

    class Gmail:
        def users(self):
            return Users()

    monkeypatch.setattr(main, "_gmail_service", lambda _db: Gmail())
    resp = main.download_attachment(1, "att-pdf-1")
    assert resp.body == b"%PDF-1.4-mock"
    assert resp.media_type == "application/pdf"
    assert 'filename="invoice.pdf"' in resp.headers["content-disposition"]
