"""Tests for the real email sending tool (send_email).

Tests run in offline mode (SMTP mocked) so they pass without real credentials.
"""

import os
import sys
import unittest
import pytest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))


class TestSendEmailOffline:
    """Tests that work without a real Gmail account (SMTP is mocked)."""

    @pytest.fixture(autouse=True)
    def default_mock_oauth(self, request):
        if "oauth" in request.node.name.lower() or "google" in request.node.name.lower():
            yield
            return
        with patch("db.models.db_get_user_oauth", return_value=None):
            yield

    def _get_tool(self):
        from agent.tools.email import send_email
        return send_email

    # ------------------------------------------------------------------ #
    # Missing / bad configuration
    # ------------------------------------------------------------------ #

    def test_missing_smtp_creds_returns_config_error(self):
        """When env vars are absent the tool should return a clear config error."""
        with patch.dict(os.environ, {"SENDER_EMAIL": "", "SENDER_APP_PASSWORD": ""}, clear=False):
            result = self._get_tool()(to="test@example.com", description="Hello world")
        assert result["success"] is False
        assert "configured" in result["spoken"].lower() or "smtp" in result["spoken"].lower()

    def test_missing_recipient_returns_error(self):
        result = self._get_tool()(to="", description="Hello world")
        assert result["success"] is False
        assert "email address" in result["spoken"].lower()

    def test_invalid_email_returns_error(self):
        result = self._get_tool()(to="not-an-email", description="Hello")
        assert result["success"] is False

    def test_missing_description_returns_error(self):
        with patch.dict(os.environ, {"SENDER_EMAIL": "me@gmail.com", "SENDER_APP_PASSWORD": "pass"}, clear=False):
            result = self._get_tool()(to="test@example.com", description=None)
        assert result["success"] is False

    # ------------------------------------------------------------------ #
    # AI composer (mocked OpenAI)
    # ------------------------------------------------------------------ #

    def test_ai_composer_called_with_description(self):
        """_compose_email should be called and its result used."""
        from agent.tools import email as email_mod
        fake_compose = {"subject": "Test Subject", "body": "Hello there, this is a test."}
        with patch.object(email_mod, "_compose_email", return_value=fake_compose) as mock_compose, \
             patch.object(email_mod, "_send_smtp", return_value={"success": True, "to": "a@b.com", "subject": "Test Subject"}):
            result = email_mod.send_email(to="a@b.com", description="say hello")
        mock_compose.assert_called_once_with("say hello", "")
        assert result["success"] is True

    def test_explicit_subject_body_skip_ai(self):
        """When subject AND body are both provided, AI composer should NOT be called."""
        from agent.tools import email as email_mod
        with patch.object(email_mod, "_compose_email") as mock_compose, \
             patch.object(email_mod, "_send_smtp", return_value={"success": True, "to": "x@y.com", "subject": "S"}):
            result = email_mod.send_email(to="x@y.com", description="ignored", subject="S", body="B")
        mock_compose.assert_not_called()
        assert result["success"] is True

    def test_recipient_name_passed_to_composer(self):
        from agent.tools import email as email_mod
        fake_compose = {"subject": "Hi Priya", "body": "Dear Priya, ..."}
        with patch.object(email_mod, "_compose_email", return_value=fake_compose) as mock_compose, \
             patch.object(email_mod, "_send_smtp", return_value={"success": True, "to": "p@g.com", "subject": "Hi Priya"}):
            email_mod.send_email(to="p@g.com", description="meeting moved", recipient_name="Priya")
        mock_compose.assert_called_once_with("meeting moved", "Priya")

    # ------------------------------------------------------------------ #
    # SMTP success path
    # ------------------------------------------------------------------ #

    def test_successful_send_returns_spoken_confirmation(self):
        from agent.tools import email as email_mod
        with patch.object(email_mod, "_compose_email", return_value={"subject": "Greetings", "body": "Hi!"}), \
             patch.object(email_mod, "_send_smtp", return_value={"success": True, "to": "bob@ex.com", "subject": "Greetings"}):
            result = email_mod.send_email(to="bob@ex.com", description="say hi")
        assert result["success"] is True
        assert "bob@ex.com" in result["spoken"] or "Greetings" in result["spoken"]
        assert result["subject"] == "Greetings"
        assert result["to"] == "bob@ex.com"

    def test_successful_send_includes_body(self):
        from agent.tools import email as email_mod
        with patch.object(email_mod, "_compose_email", return_value={"subject": "S", "body": "Body text"}), \
             patch.object(email_mod, "_send_smtp", return_value={"success": True, "to": "a@b.com", "subject": "S"}):
            result = email_mod.send_email(to="a@b.com", description="test")
        assert result.get("body") == "Body text"

    # ------------------------------------------------------------------ #
    # SMTP failure paths
    # ------------------------------------------------------------------ #

    def test_smtp_auth_failure_propagated(self):
        from agent.tools import email as email_mod
        fail = {"success": False, "error": "Authentication failed", "spoken": "Gmail authentication failed."}
        with patch.object(email_mod, "_compose_email", return_value={"subject": "S", "body": "B"}), \
             patch.object(email_mod, "_send_smtp", return_value=fail):
            result = email_mod.send_email(to="t@t.com", description="test")
        assert result["success"] is False
        assert "authentication" in result["spoken"].lower() or "failed" in result["spoken"].lower()

    # ------------------------------------------------------------------ #
    # Bulk & CSV Sending Tests
    # ------------------------------------------------------------------ #

    def test_bulk_comma_and_separated_recipients(self):
        """Should detect multiple email addresses separated by commas and 'and'."""
        from agent.tools import email as email_mod
        fake_compose = {"subject": "Sprint Review", "body": "Hello team, review is on Friday."}
        sent_calls = []

        def mock_send(to_email, subject, body):
            sent_calls.append(to_email)
            return {"success": True, "to": to_email, "subject": subject}

        with patch.dict(os.environ, {"SENDER_EMAIL": "test@gmail.com", "SENDER_APP_PASSWORD": "a" * 16}), \
             patch.object(email_mod, "_compose_email", return_value=fake_compose), \
             patch.object(email_mod, "_send_smtp", side_effect=mock_send):
            result = email_mod.send_email(
                to="rahul@gmail.com, priya@gmail.com and amit@yahoo.com",
                description="Sprint review is on Friday",
            )

        assert result["success"] is True
        assert result["total"] == 3
        assert result["sent_count"] == 3
        assert set(sent_calls) == {"rahul@gmail.com", "priya@gmail.com", "amit@yahoo.com"}
        assert "Successfully sent all 3 emails" in result["spoken"]

    def test_bulk_csv_file_sending(self, tmp_path):
        """Should load contacts from a CSV file and deliver emails."""
        from agent.tools import email as email_mod
        csv_file = tmp_path / "test_contacts.csv"
        csv_file.write_text("name,email\nAlice,alice@example.com\nBob,bob@example.com\n", encoding="utf-8")

        sent_recipients = []

        def mock_send(to_email, subject, body):
            sent_recipients.append(to_email)
            return {"success": True, "to": to_email, "subject": subject}

        with patch.dict(os.environ, {"SENDER_EMAIL": "test@gmail.com", "SENDER_APP_PASSWORD": "a" * 16}), \
             patch.object(email_mod, "_compose_email", return_value={"subject": "Announcement", "body": "Hello {name}"}), \
             patch.object(email_mod, "_send_smtp", side_effect=mock_send):
            result = email_mod.send_email(
                to="contacts.csv",
                csv_path=str(csv_file),
                description="Send the announcement",
            )

        assert result["success"] is True
        assert result["total"] == 2
        assert result["sent_count"] == 2
        assert set(sent_recipients) == {"alice@example.com", "bob@example.com"}

    def test_bulk_partial_failure_reporting(self):
        """If one recipient fails, report count and failed email."""
        from agent.tools import email as email_mod

        def mock_send(to_email, subject, body):
            if "fail" in to_email:
                return {"success": False, "error": "Mailbox unavailable"}
            return {"success": True, "to": to_email, "subject": subject}

        with patch.dict(os.environ, {"SENDER_EMAIL": "test@gmail.com", "SENDER_APP_PASSWORD": "a" * 16}), \
             patch.object(email_mod, "_compose_email", return_value={"subject": "S", "body": "B"}), \
             patch.object(email_mod, "_send_smtp", side_effect=mock_send):
            result = email_mod.send_email(
                to="ok@example.com, fail@example.com",
                description="Test partial failure",
            )

        assert result["success"] is True
        assert result["sent_count"] == 1
        assert result["failed_count"] == 1
        assert "Sent 1 of 2 emails successfully" in result["spoken"]
        assert "fail@example.com" in result["spoken"]

    def test_csv_file_not_found_returns_error(self):
        from agent.tools import email as email_mod
        with patch.dict(os.environ, {"SENDER_EMAIL": "test@gmail.com", "SENDER_APP_PASSWORD": "a" * 16}):
            result = email_mod.send_email(
                to="nonexistent_contacts.csv",
                csv_path="nonexistent_contacts_xyz.csv",
                description="Test missing csv",
            )
        assert result["success"] is False
        assert "could not find csv" in result["spoken"].lower()

    # ------------------------------------------------------------------ #
    # Google OAuth Priority vs SMTP Fallback
    # ------------------------------------------------------------------ #

    def test_google_oauth_prioritized_over_env_smtp(self):
        """When Google OAuth is linked, send_email must use connected Google email, NOT .env SENDER_EMAIL."""
        from agent.tools import email as email_mod
        fake_compose = {"subject": "Meeting", "body": "Hello"}
        with patch.object(email_mod, "_compose_email", return_value=fake_compose), \
             patch.object(email_mod, "_get_fresh_google_access_token", return_value=("fake_tok", "personal@gmail.com")), \
             patch.object(email_mod, "_send_gmail_api", return_value={"success": True, "to": "friend@ex.com", "subject": "Meeting", "from": "personal@gmail.com", "provider": "google_gmail_api"}) as mock_gmail, \
             patch.object(email_mod, "_send_smtp") as mock_smtp:

            res = email_mod.send_email(to="friend@ex.com", description="talk about meeting", user_id="1")
            assert res["success"] is True
            mock_gmail.assert_called_once()
            mock_smtp.assert_not_called()
            assert "personal@gmail.com" in res["spoken"]

    def test_livekit_guest_fallback_finds_connected_oauth(self):
        """When LiveKit calls send_email without user_id, it should find connected Google OAuth."""
        from agent.tools import email as email_mod
        fake_compose = {"subject": "Update", "body": "Here is the update"}
        with patch.object(email_mod, "_compose_email", return_value=fake_compose), \
             patch.object(email_mod, "_get_fresh_google_access_token", return_value=("fake_tok_2", "user_google@gmail.com")), \
             patch.object(email_mod, "_send_gmail_api", return_value={"success": True, "to": "team@ex.com", "subject": "Update", "from": "user_google@gmail.com", "provider": "google_gmail_api"}) as mock_gmail, \
             patch.object(email_mod, "_send_smtp") as mock_smtp:

            res = email_mod.send_email(to="team@ex.com", description="send project update")
            assert res["success"] is True
            mock_gmail.assert_called_once()
            mock_smtp.assert_not_called()
            assert "user_google@gmail.com" in res["spoken"]

    def test_spoken_email_normalization(self):
        """Spoken email addresses like 'keshav zero four five at the rate gmail dot com' must normalize and send successfully."""
        from agent.tools import email as email_mod
        fake_compose = {"subject": "Test Spoken", "body": "Hello spoken email"}
        with patch.object(email_mod, "_compose_email", return_value=fake_compose), \
             patch.object(email_mod, "_send_smtp", return_value={"success": True, "to": "keshav045@gmail.com", "subject": "Test Spoken"}), \
             patch.dict(os.environ, {"SENDER_EMAIL": "sender@gmail.com", "SENDER_APP_PASSWORD": "a" * 16}):
            
            res = email_mod.send_email(
                to="keshav zero four five at the rate gmail dot com",
                description="tell him the project is done",
            )
            assert res["success"] is True
            assert "keshav045@gmail.com" in res["spoken"]

    def test_krish_sender_profile_and_meeting_email(self):
        """When Krish sends an email about a meeting, sender_name='Krish' and custom sender_email are respected."""
        from agent.tools import email as email_mod
        from db.models import db_save_user_email_profile, db_get_user_email_profile

        # Save Krish's personal profile
        db_save_user_email_profile(
            user_id="krish",
            sender_name="Krish",
            sender_email="krish.developer@gmail.com",
            sender_password="b" * 16,
        )
        saved = db_get_user_email_profile("krish")
        assert saved["sender_name"] == "Krish"
        assert saved["sender_email"] == "krish.developer@gmail.com"

        sent_kwargs = {}
        def mock_send_smtp(**kwargs):
            sent_kwargs.update(kwargs)
            return {"success": True, "to": kwargs["to_email"], "subject": kwargs["subject"], "from": kwargs.get("sender_email", "")}

        with patch.object(email_mod, "_send_smtp", side_effect=mock_send_smtp):
            res = email_mod.send_email(
                to="alex@example.com",
                description="Our project review meeting is tomorrow at 3 PM",
                sender_name="Krish",
                sender_email="krish.developer@gmail.com",
                sender_password="b" * 16,
            )
            assert res["success"] is True
            assert res["sender_name"] == "Krish"
            assert "alex@example.com" in res["spoken"]
            assert "Krish" in res["spoken"]
            assert sent_kwargs["sender_name"] == "Krish"
            assert sent_kwargs["sender_email"] == "krish.developer@gmail.com"

    # ------------------------------------------------------------------ #
    # Legacy stubs still work
    # ------------------------------------------------------------------ #

    def test_search_email_returns_results(self):
        from agent.tools.email import search_email
        r = search_email("Launch")
        assert r["success"] is True
        assert r["count"] > 0

    def test_summarize_email_works(self):
        from agent.tools.email import summarize_email
        r = summarize_email("msg-1")
        assert r["success"] is True
        assert "sarah" in r["spoken"].lower()

    def test_logged_in_user_search_reads_own_gmail_and_no_guest_krish_fallback(self):
        from agent.tools import email as email_mod
        from db.models import db_save_user_email_profile, db_get_user_email_profile

        db_save_user_email_profile(user_id="krish", sender_name="Krish", sender_email="krish@gmail.com", sender_password="x" * 16)
        assert db_get_user_email_profile("guest") is None

        fake_inbox = {
            "success": True,
            "emails": [{"id": "g1", "sender": "boss@company.com", "subject": "Q4 Review", "snippet": "Starts at 2 PM", "date": "Today", "unread": True}],
        }
        with patch.object(email_mod, "_get_fresh_google_access_token", return_value=("tok_alice", "alice@gmail.com")), \
             patch.object(email_mod, "_fetch_gmail_messages", return_value=fake_inbox), \
             patch.object(email_mod, "_fetch_gmail_message_detail", return_value=fake_inbox["emails"][0]):
            res = email_mod.search_email(query="Review", max_results=3, user_id="alice_id")
            assert res["success"] is True
            assert res["source"] == "gmail"
            assert res["account"] == "alice@gmail.com"
            assert "alice@gmail.com" in res["spoken"]
            assert res["emails"][0]["subject"] == "Q4 Review"

            s_res = email_mod.summarize_email(id="g1", user_id="alice_id")
            assert s_res["success"] is True
            assert s_res["source"] == "gmail"
            assert "Q4 Review" in s_res["spoken"]

    def test_draft_reply_creates_draft(self):
        from agent.tools.email import draft_reply
        r = draft_reply(id="test@ex.com", points="Key points here")
        assert r["success"] is True
        assert r["draft_id"].startswith("draft-")

    def test_recipient_inference_and_greeting_keshav_signoff(self):
        from agent.tools.email import _infer_recipient_name, _compose_email
        assert _infer_recipient_name("rohitkumar700as@gmail.com") == "Rohit"
        assert _infer_recipient_name("alex.smith@example.com") == "Alex"
        assert _infer_recipient_name("priya_singh@gmail.com") == "Priya"
        assert _infer_recipient_name("keshavagarwal7793@gmail.com") == "Keshav"

        comp = _compose_email(
            description="Our project review meeting is tomorrow at 3 PM",
            recipient_name="Rohit",
            sender_name="Keshav"
        )
        assert "Hello Rohit," in comp["body"] or "Hi Rohit," in comp["body"]
        assert "Best regards,\nKeshav" in comp["body"]
        assert "Hello Krish" not in comp["body"]
        assert "Hello Keshav" not in comp["body"]

    def test_gmail_oauth_401_forces_token_refresh_and_retries(self):
        from datetime import datetime, timedelta, timezone
        from agent.tools import email as email_mod
        from db.models import db_save_user_oauth, db_delete_user_oauth

        uid = "usr_oauth_retry_test"
        future_exp = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
        db_save_user_oauth(
            user_id=uid,
            email="user1@gmail.com",
            access_token="stale_access_tok",
            refresh_token="ref_tok_123",
            token_expiry=future_exp,
        )
        try:
            with patch.dict(os.environ, {"GOOGLE_CLIENT_ID": "cid.apps.googleusercontent.com", "GOOGLE_CLIENT_SECRET": "csec"}, clear=False):
                # Without force_refresh, cached unexpired token is returned
                tok_cached, em = email_mod._get_fresh_google_access_token(user_id=uid, force_refresh=False)
                assert tok_cached == "stale_access_tok"
                assert em == "user1@gmail.com"

                # On 401 retry with force_refresh=True, OAuth refresh endpoint is called
                fake_token_resp = MagicMock(status_code=200)
                fake_token_resp.json.return_value = {"access_token": "fresh_access_tok", "expires_in": 3600}
                with patch("httpx.post", return_value=fake_token_resp) as mock_post:
                    tok_new, _ = email_mod._get_fresh_google_access_token(user_id=uid, force_refresh=True)
                mock_post.assert_called_once()
                assert tok_new == "fresh_access_tok"
        finally:
            db_delete_user_oauth(user_id=uid)



