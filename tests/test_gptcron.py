import base64
import json
import os
import tempfile
import unittest
from email import message_from_bytes
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

import gmail_sender
import gptcron


class GptCronTestCase(unittest.TestCase):
    def setUp(self):
        self.original_directory = os.getcwd()
        self.temporary_directory = tempfile.TemporaryDirectory()
        os.chdir(self.temporary_directory.name)
        gmail_sender.reset_token_cache()

    def tearDown(self):
        gmail_sender.reset_token_cache()
        os.chdir(self.original_directory)
        self.temporary_directory.cleanup()

    def write_config(self, **overrides):
        config = {
            "from_email": "sender@example.com",
            "to_email": "recipient@example.com",
            "gmail_client_id": "client-id.apps.googleusercontent.com",
            "gmail_client_secret": "client-secret",
            "gmail_refresh_token": "refresh-token",
            "default_model": "claude-test",
            "fallback_model": "gpt-test",
            "anthropic_api_key": "anthropic-key",
            "openai_api_key": "openai-key"
        }
        config.update(overrides)
        with open("config.json", "w", encoding="utf-8") as config_file:
            json.dump(config, config_file)
        return config

    def write_job(self, name="site", frequency="daily", url="https://example.com"):
        with open(".gptcron", "w", encoding="utf-8") as cron_file:
            cron_file.write(f"{frequency} {name} {url} 20260101000000\n")

    def write_snapshot(self, name, timestamp, content):
        directory = os.path.join("data", name)
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, f"{name}-{timestamp}.html")
        with open(path, "w", encoding="utf-8") as snapshot:
            snapshot.write(content)
        return path


class ConfigAndProviderTests(GptCronTestCase):
    def test_anthropic_only_config_does_not_require_legacy_apikey_file(self):
        self.write_config(openai_api_key="")

        config = gptcron.get_model_config()

        self.assertEqual(config["anthropic_api_key"], "anthropic-key")
        self.assertIsNone(config["openai_api_key"])

    def test_openai_provider_path(self):
        completion = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))]
        )
        client = Mock()
        client.chat.completions.create.return_value = completion
        config = {
            "default_model": "gpt-test",
            "fallback_model": None,
            "openai_api_key": "openai-key",
            "anthropic_api_key": None
        }

        with patch.object(gptcron, "get_model_config", return_value=config), \
                patch.object(gptcron, "OpenAI", return_value=client) as openai_client:
            result = gptcron.call_llm("prompt", response_format={"type": "json_object"})

        self.assertEqual(result, '{"ok": true}')
        openai_client.assert_called_once_with(api_key="openai-key")
        client.chat.completions.create.assert_called_once()

    def test_anthropic_provider_path(self):
        client = Mock()
        client.messages.create.return_value = SimpleNamespace(
            content=[SimpleNamespace(text='{"ok": true}')]
        )
        anthropic_module = SimpleNamespace(Anthropic=Mock(return_value=client))
        config = {
            "default_model": "claude-test",
            "fallback_model": None,
            "openai_api_key": None,
            "anthropic_api_key": "anthropic-key"
        }

        with patch.object(gptcron, "get_model_config", return_value=config), \
                patch.object(gptcron, "ANTHROPIC_AVAILABLE", True), \
                patch.object(gptcron, "anthropic", anthropic_module):
            result = gptcron.call_llm("prompt", response_format={"type": "json_object"})

        self.assertEqual(result, '{"ok": true}')
        sent_prompt = client.messages.create.call_args.kwargs["messages"][0]["content"]
        self.assertIn("Respond ONLY with valid JSON", sent_prompt)

    def test_anthropic_provider_skips_thinking_blocks(self):
        client = Mock()
        client.messages.create.return_value = SimpleNamespace(
            content=[
                SimpleNamespace(type="thinking", thinking="reasoning"),
                SimpleNamespace(type="text", text='{"ok": true}')
            ]
        )
        anthropic_module = SimpleNamespace(Anthropic=Mock(return_value=client))
        config = {
            "default_model": "claude-test",
            "fallback_model": None,
            "openai_api_key": None,
            "anthropic_api_key": "anthropic-key"
        }

        with patch.object(gptcron, "get_model_config", return_value=config), \
                patch.object(gptcron, "ANTHROPIC_AVAILABLE", True), \
                patch.object(gptcron, "anthropic", anthropic_module):
            result = gptcron.call_llm("prompt", response_format={"type": "json_object"})

        self.assertEqual(result, '{"ok": true}')

    def test_anthropic_provider_fails_when_only_thinking_block_returned(self):
        client = Mock()
        client.messages.create.return_value = SimpleNamespace(
            content=[SimpleNamespace(type="thinking", thinking="reasoning")]
        )
        anthropic_module = SimpleNamespace(Anthropic=Mock(return_value=client))
        config = {
            "default_model": "claude-test",
            "fallback_model": None,
            "openai_api_key": None,
            "anthropic_api_key": "anthropic-key"
        }

        with patch.object(gptcron, "get_model_config", return_value=config), \
                patch.object(gptcron, "ANTHROPIC_AVAILABLE", True), \
                patch.object(gptcron, "anthropic", anthropic_module):
            with self.assertRaisesRegex(RuntimeError, "no text content"):
                gptcron.call_llm("prompt")

    def test_provider_failure_propagates_without_fallback(self):
        anthropic_client = Mock()
        anthropic_client.messages.create.side_effect = RuntimeError("provider unavailable")
        anthropic_module = SimpleNamespace(Anthropic=Mock(return_value=anthropic_client))
        config = {
            "default_model": "claude-test",
            "fallback_model": "gpt-test",
            "openai_api_key": "openai-key",
            "anthropic_api_key": "anthropic-key"
        }

        with patch.object(gptcron, "get_model_config", return_value=config), \
                patch.object(gptcron, "ANTHROPIC_AVAILABLE", True), \
                patch.object(gptcron, "anthropic", anthropic_module), \
                patch.object(gptcron, "OpenAI") as openai_factory:
            with self.assertRaisesRegex(RuntimeError, "provider unavailable"):
                gptcron.call_llm("prompt")

        openai_factory.assert_not_called()

    def test_unknown_model_fails_clearly(self):
        with self.assertRaisesRegex(ValueError, "Unsupported model"):
            gptcron.get_model_provider("gemini-test")

    def test_openai_reasoning_model_uses_completion_token_parameter(self):
        completion = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="result"))]
        )
        client = Mock()
        client.chat.completions.create.return_value = completion
        config = {
            "default_model": "o3-test",
            "fallback_model": None,
            "openai_api_key": "openai-key",
            "anthropic_api_key": None
        }

        for model in ("o3-test", "gpt-5.6-sol"):
            with self.subTest(model=model), \
                    patch.object(gptcron, "get_model_config", return_value={**config, "default_model": model}), \
                    patch.object(gptcron, "OpenAI", return_value=client):
                gptcron.call_llm("prompt", max_tokens=123)

            request = client.chat.completions.create.call_args.kwargs
            self.assertEqual(request["max_completion_tokens"], 123)
            self.assertEqual(request["reasoning_effort"], "medium")
            self.assertNotIn("max_tokens", request)
            self.assertEqual([message["role"] for message in request["messages"]], ["user"])
            self.assertIn("You are a helpful assistant.", request["messages"][0]["content"])


class JsonAndDiffTests(GptCronTestCase):
    def test_json_parser_handles_fenced_json(self):
        response, got = gptcron.attempt_to_deserialize_openai_json(
            '```json\n{"summary": "ok", "score": 7}\n```'
        )

        self.assertTrue(got)
        self.assertEqual(response["score"], 7)

    def test_json_parser_repairs_literal_newline_in_string(self):
        response, got = gptcron.attempt_to_deserialize_openai_json(
            '{"summary": "first line\nsecond line", "score": 7}'
        )

        self.assertTrue(got)
        self.assertEqual(response["summary"], "first line\nsecond line")

    def test_conformity_accepts_common_brief_summary_variant(self):
        response = {"summary": "details", "brief_summary": "brief", "score": "8"}

        self.assertTrue(gptcron.check_conformity(response))
        self.assertEqual(response["brief summary"], "brief")
        self.assertEqual(response["score"], 8)

    def test_conformity_rejects_out_of_range_score(self):
        response = {"summary": "details", "brief summary": "brief", "score": 11}

        self.assertFalse(gptcron.check_conformity(response))

    def test_diff_uses_visible_lines_and_labels_changes(self):
        old_file = self.write_snapshot(
            "site",
            "20260101-00-00-00",
            "<html><script>old()</script><body><h1>Title</h1><p>Old text</p></body></html>"
        )
        new_file = self.write_snapshot(
            "site",
            "20260102-00-00-00",
            "<html><script>new()</script><body><h1>Title</h1><p>New text</p></body></html>"
        )

        diff_text, all_text = gptcron.compare_files(old_file, new_file)

        self.assertIn("REMOVED: Old text", diff_text)
        self.assertIn("ADDED: New text", diff_text)
        self.assertNotIn("old()", all_text)
        self.assertNotIn("new()", all_text)

    def test_diff_detects_change_from_empty_page(self):
        old_file = self.write_snapshot("site", "20260101-00-00-00", "<html></html>")
        new_file = self.write_snapshot(
            "site", "20260102-00-00-00", "<html><body>Now available</body></html>"
        )

        diff_text, _ = gptcron.compare_files(old_file, new_file)

        self.assertEqual(diff_text, "ADDED: Now available")

    def test_large_diff_is_analyzed_but_omitted_from_alert(self):
        self.write_config()
        old_file = self.write_snapshot("site", "20260101-00-00-00", "<p>Old</p>")
        new_file = self.write_snapshot("site", "20260102-00-00-00", "<p>New</p>")
        job = {"name": "site", "url": "https://example.com?a=1&b=2"}
        diff = "REMOVED: Old\nADDED: New\n" * 10000
        with patch.object(gptcron, "compare_files", return_value=(diff, "")), \
             patch.object(gptcron, "summarize_diff", return_value=("<p>Summary</p>", 8, "Changed")) as analyze, \
             patch.object(gptcron, "send_email") as send:
            self.assertTrue(gptcron.process_downloaded_job(job, new_file))

        self.assertEqual(analyze.call_args.args[0], diff)
        send.assert_called_once()
        _, subject, body, _ = send.call_args.args
        self.assertIn("Score: 8 | Changed", subject)
        self.assertIn("<p>Summary</p>", body)
        self.assertNotIn("REMOVED:", body)
        self.assertNotIn("ADDED:", body)
        self.assertNotIn("Diff:", body)
        self.assertLess(len(body), 5000)
        self.assertIn("with previous version", body)
        self.assertIn("a=1&amp;b=2", body)


class StateAndEmailTests(GptCronTestCase):
    def _mock_response(self, status_code, payload):
        response = Mock()
        response.status_code = status_code
        response.json.return_value = payload
        response.text = json.dumps(payload)
        return response

    def test_gmail_api_sends_html_and_caches_access_token(self):
        self.write_config()
        token_resp = self._mock_response(200, {"access_token": "tok-123", "expires_in": 3600})
        send_resp = self._mock_response(200, {"id": "msg-1"})

        with patch.object(
            gmail_sender.requests, "post", side_effect=[token_resp, send_resp, send_resp]
        ) as post_mock:
            gptcron.inner_send_email("Alert 1", "<p>Body 1</p>", "recipient@example.com")
            gptcron.inner_send_email("Alert 2", "<p>Body 2</p>", "recipient@example.com")

        # 1 token exchange + 2 message sends (access token reused in-process).
        self.assertEqual(post_mock.call_count, 3)
        self.assertEqual(post_mock.call_args_list[0].args[0], gmail_sender.TOKEN_URL)
        self.assertEqual(post_mock.call_args_list[1].args[0], gmail_sender.SEND_URL)
        self.assertEqual(post_mock.call_args_list[2].args[0], gmail_sender.SEND_URL)

        sent_headers = post_mock.call_args_list[1].kwargs["headers"]
        self.assertEqual(sent_headers["Authorization"], "Bearer tok-123")
        raw_b64 = post_mock.call_args_list[1].kwargs["json"]["raw"]
        parsed = message_from_bytes(base64.urlsafe_b64decode(raw_b64.encode("ascii")))
        self.assertEqual(parsed["Subject"], "Alert 1")
        self.assertEqual(parsed["From"], "sender@example.com")
        self.assertEqual(parsed["To"], "recipient@example.com")
        self.assertIn("<p>Body 1</p>", parsed.get_payload(decode=True).decode("utf-8"))

        with open(gmail_sender.SEND_LOG_FILE, "r", encoding="utf-8") as handle:
            log = json.load(handle)
        self.assertEqual(len(log["sent_timestamps"]), 2)

    def test_missing_gmail_credentials_fails_loudly(self):
        self.write_config(gmail_refresh_token="")

        with self.assertRaises(gptcron.EmailDeliveryError) as ctx:
            gptcron.inner_send_email("subject", "body", "recipient@example.com")
        self.assertIn("gmail_refresh_token", str(ctx.exception))

    def test_gmail_api_http_error_is_propagated(self):
        self.write_config()
        token_resp = self._mock_response(200, {"access_token": "tok-123", "expires_in": 3600})
        send_err = self._mock_response(
            403, {"error": {"status": "PERMISSION_DENIED", "message": "Insufficient Permission"}}
        )

        with patch.object(gmail_sender.requests, "post", side_effect=[token_resp, send_err]):
            with self.assertRaises(gptcron.EmailDeliveryError) as ctx:
                gptcron.inner_send_email("subject", "body", "recipient@example.com")
        self.assertIn("403", str(ctx.exception))
        self.assertIn("PERMISSION_DENIED", str(ctx.exception))

    def test_invalid_grant_trips_circuit_breaker_until_config_updated(self):
        self.write_config()
        err_resp = self._mock_response(
            400, {"error": "invalid_grant", "error_description": "Token has been expired or revoked."}
        )

        with patch.object(gmail_sender.requests, "post", return_value=err_resp) as post_mock:
            with self.assertRaises(gptcron.EmailDeliveryError):
                gptcron.inner_send_email("subject", "body", "recipient@example.com")
            with self.assertRaises(gptcron.EmailDeliveryError) as second_ctx:
                gptcron.inner_send_email("subject", "body", "recipient@example.com")

        # Second attempt must not hammer Google OAuth while config.json is unchanged.
        self.assertEqual(post_mock.call_count, 1)
        self.assertIn("re-authorize", str(second_ctx.exception))

        # Touching config.json with a newer mtime clears the circuit breaker.
        future = os.path.getmtime("config.json") + 10.0
        os.utime("config.json", (future, future))
        token_resp = self._mock_response(200, {"access_token": "tok-new", "expires_in": 3600})
        send_resp = self._mock_response(200, {"id": "msg-ok"})
        with patch.object(gmail_sender.requests, "post", side_effect=[token_resp, send_resp]):
            gptcron.inner_send_email("subject", "body", "recipient@example.com")

    def test_daily_email_budget_refuses_send_past_limit(self):
        self.write_config()
        now = 2_000_000.0
        with open(gmail_sender.SEND_LOG_FILE, "w", encoding="utf-8") as handle:
            json.dump(
                {"sent_timestamps": [now - 60.0] * gmail_sender.MAX_EMAILS_PER_24H},
                handle,
            )

        with patch.object(gmail_sender.requests, "post") as post_mock:
            with self.assertRaises(gmail_sender.GmailDeliveryError) as ctx:
                gmail_sender.send_html_email(
                    gptcron.load_config(),
                    "subject",
                    "<p>body</p>",
                    "recipient@example.com",
                    now=now,
                )

        post_mock.assert_not_called()
        self.assertIn("Daily email budget reached", str(ctx.exception))

    def test_failed_email_is_not_archived_as_sent(self):
        with patch.object(
            gptcron, "inner_send_email", side_effect=gptcron.EmailDeliveryError("failed")
        ):
            with self.assertRaises(gptcron.EmailDeliveryError):
                gptcron.send_email("site", "subject", "body", "recipient@example.com")

        self.assertFalse(os.path.exists("emails"))

    def test_archive_failure_after_delivery_is_nonfatal(self):
        with patch.object(gptcron, "inner_send_email"), \
                patch.object(gptcron, "save_email_to_disk", side_effect=OSError("disk full")):
            gptcron.send_email("site", "subject", "body", "recipient@example.com")

    def test_first_successful_run_records_emailed_snapshot(self):
        self.write_config()
        snapshot = self.write_snapshot(
            "site", "20260101-00-00-00", "<html><body>Initial page</body></html>"
        )

        with patch.object(gptcron, "summarize_page", return_value=("Summary", "Brief")), \
                patch.object(gptcron, "send_email") as send_email:
            result = gptcron.process_downloaded_job(
                {"name": "site", "url": "https://example.com"}, snapshot
            )

        self.assertTrue(result)
        send_email.assert_called_once()
        self.assertEqual(
            gptcron.load_metadata()["site"]["last_emailed_version"], snapshot
        )

    def test_low_score_keeps_last_emailed_baseline(self):
        self.write_config()
        baseline = self.write_snapshot(
            "site", "20260101-00-00-00", "<html><body>Old</body></html>"
        )
        latest = self.write_snapshot(
            "site", "20260102-00-00-00", "<html><body>New</body></html>"
        )
        gptcron.save_metadata({"site": {"last_emailed_version": baseline}})

        with patch.object(
            gptcron, "summarize_diff", return_value=("Summary", 4, "Brief")
        ), patch.object(gptcron, "send_email") as send_email:
            result = gptcron.process_downloaded_job(
                {"name": "site", "url": "https://example.com"}, latest
            )

        self.assertFalse(result)
        send_email.assert_not_called()
        self.assertEqual(
            gptcron.load_metadata()["site"]["last_emailed_version"], baseline
        )

    def test_missing_metadata_uses_oldest_snapshot_for_aggregation(self):
        self.write_config()
        baseline = self.write_snapshot(
            "site", "20260101-00-00-00", "<html><body>Old</body></html>"
        )
        latest = self.write_snapshot(
            "site", "20260102-00-00-00", "<html><body>New</body></html>"
        )

        with patch.object(
            gptcron, "summarize_diff", return_value=("Summary", 4, "Brief")
        ) as summarize_diff, patch.object(gptcron, "summarize_page") as summarize_page:
            result = gptcron.process_downloaded_job(
                {"name": "site", "url": "https://example.com"}, latest
            )

        self.assertFalse(result)
        summarize_page.assert_not_called()
        self.assertIn("REMOVED: Old", summarize_diff.call_args.args[0])
        self.assertFalse(os.path.exists("job_metadata.json"))

    def test_failed_email_does_not_advance_baseline(self):
        self.write_config()
        baseline = self.write_snapshot(
            "site", "20260101-00-00-00", "<html><body>Old</body></html>"
        )
        latest = self.write_snapshot(
            "site", "20260102-00-00-00", "<html><body>Important change</body></html>"
        )
        gptcron.save_metadata({"site": {"last_emailed_version": baseline}})

        with patch.object(
            gptcron, "summarize_diff", return_value=("Summary", 9, "Brief")
        ), patch.object(
            gptcron, "send_email", side_effect=gptcron.EmailDeliveryError("failed")
        ):
            with self.assertRaises(gptcron.EmailDeliveryError):
                gptcron.process_downloaded_job(
                    {"name": "site", "url": "https://example.com"}, latest
                )

        self.assertEqual(
            gptcron.load_metadata()["site"]["last_emailed_version"], baseline
        )

    def test_run_job_removes_failed_snapshot_for_immediate_retry(self):
        self.write_job()
        downloaded_path = os.path.join(
            "data", "site", "site-20260102-00-00-00-000001.html"
        )

        def fake_download(url, name):
            os.makedirs(os.path.dirname(downloaded_path), exist_ok=True)
            with open(downloaded_path, "w", encoding="utf-8") as downloaded:
                downloaded.write("<p>content</p>")
            return downloaded_path

        with patch.object(gptcron, "download_url", side_effect=fake_download), \
                patch.object(gptcron, "process_downloaded_job", side_effect=ValueError("bad AI")):
            with self.assertRaisesRegex(ValueError, "bad AI"):
                gptcron.run_job("site")

        self.assertFalse(os.path.exists(downloaded_path))

    def test_snapshot_listing_ignores_unrelated_files(self):
        valid = self.write_snapshot(
            "site", "20260101-00-00-00", "<html><body>Valid</body></html>"
        )
        with open(os.path.join("data", "site", "notes.txt"), "w", encoding="utf-8") as junk:
            junk.write("ignore me")

        latest, _ = gptcron.get_last_file("site")

        self.assertEqual(latest, valid)


class CronAndCliTests(GptCronTestCase):
    def test_cron_continues_after_one_job_fails(self):
        jobs = [
            {"frequency": "daily", "name": "bad", "url": "https://bad", "date_added": "0"},
            {"frequency": "daily", "name": "good", "url": "https://good", "date_added": "0"}
        ]

        with patch.object(gptcron, "parse_cron_file", return_value=jobs), \
                patch.object(gptcron, "get_last_file", return_value=(None, None)), \
                patch.object(gptcron, "run_job", side_effect=[ValueError("bad JSON"), True]) as run_job, \
                patch.object(gptcron, "send_batch_error_email") as send_batch_error_email:
            gptcron.run_cron_checks(force=True)

        self.assertEqual(run_job.call_count, 2)
        send_batch_error_email.assert_called_once()
        errors = send_batch_error_email.call_args.args[0]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["job_name"], "bad")
        self.assertEqual(errors[0]["status_code"], "ERR")
        self.assertIn("ValueError: bad JSON", errors[0]["error_type"])

    def test_permanent_http_error_backs_off_and_throttles_alert_emails(self):
        jobs = [{"frequency": "daily", "name": "blocked", "url": "https://blocked.example", "date_added": "0"}]
        response = Mock(status_code=403)
        http_err = requests.exceptions.HTTPError("403 Forbidden", response=response)

        t0 = 2_000_000.0
        with patch.object(gptcron, "parse_cron_file", return_value=jobs), \
                patch.object(gptcron, "get_last_file", return_value=(None, None)), \
                patch.object(gptcron, "run_job", side_effect=http_err) as run_job, \
                patch.object(gptcron, "send_batch_error_email") as send_batch_error_email, \
                patch.object(gptcron.time, "time", return_value=t0):
            gptcron.run_cron_checks()

        self.assertEqual(run_job.call_count, 1)
        send_batch_error_email.assert_called_once()
        meta = gptcron.load_metadata()["blocked"]
        self.assertEqual(meta["last_error_at"], t0)
        self.assertEqual(meta["last_error_notified_at"], t0)
        self.assertEqual(meta["last_error_kind"], "permanent_http")

        # 15 minutes later: skipped due to 24h backoff, no duplicate email.
        t1 = t0 + 900.0
        with patch.object(gptcron, "parse_cron_file", return_value=jobs), \
                patch.object(gptcron, "get_last_file", return_value=(None, None)), \
                patch.object(gptcron, "run_job", side_effect=http_err) as run_job, \
                patch.object(gptcron, "send_batch_error_email") as send_batch_error_email, \
                patch.object(gptcron.time, "time", return_value=t1):
            gptcron.run_cron_checks()

        run_job.assert_not_called()
        send_batch_error_email.assert_not_called()

        # Forced run within 24h executes the check, but still throttles duplicate alert emails.
        with patch.object(gptcron, "parse_cron_file", return_value=jobs), \
                patch.object(gptcron, "get_last_file", return_value=(None, None)), \
                patch.object(gptcron, "run_job", side_effect=http_err) as run_job, \
                patch.object(gptcron, "send_batch_error_email") as send_batch_error_email, \
                patch.object(gptcron.time, "time", return_value=t1):
            gptcron.run_cron_checks(force=True)

        self.assertEqual(run_job.call_count, 1)
        send_batch_error_email.assert_not_called()
        self.assertEqual(gptcron.load_metadata()["blocked"]["last_error_notified_at"], t0)

        # After 24h from last_error_notified_at, forced or due retry alerts again.
        t2 = t0 + gptcron.ERROR_EMAIL_COOLDOWN_SECONDS
        with patch.object(gptcron, "parse_cron_file", return_value=jobs), \
                patch.object(gptcron, "get_last_file", return_value=(None, None)), \
                patch.object(gptcron, "run_job", side_effect=http_err) as run_job, \
                patch.object(gptcron, "send_batch_error_email") as send_batch_error_email, \
                patch.object(gptcron.time, "time", return_value=t2):
            gptcron.run_cron_checks(force=True)

        self.assertEqual(run_job.call_count, 1)
        send_batch_error_email.assert_called_once()
        self.assertEqual(gptcron.load_metadata()["blocked"]["last_error_notified_at"], t2)

    def test_unexpected_error_backs_off_preserves_baseline_and_clears_on_recovery(self):
        jobs = [{"frequency": "daily", "name": "site", "url": "https://example.com", "date_added": "0"}]
        baseline = "data/site/site-20260101-00-00-00.html"
        gptcron.save_metadata({"site": {"last_emailed_version": baseline}})

        t0 = 2_000_000.0
        with patch.object(gptcron, "parse_cron_file", return_value=jobs), \
                patch.object(gptcron, "get_last_file", return_value=(baseline, t0 - 90000.0)), \
                patch.object(gptcron, "run_job", side_effect=RuntimeError("model retired")) as run_job, \
                patch.object(gptcron, "send_batch_error_email") as send_batch_error_email, \
                patch.object(gptcron.time, "time", return_value=t0):
            gptcron.run_cron_checks()

        self.assertEqual(run_job.call_count, 1)
        send_batch_error_email.assert_called_once()
        meta = gptcron.load_metadata()["site"]
        self.assertEqual(meta["last_emailed_version"], baseline)
        self.assertEqual(meta["last_error_kind"], "unexpected")
        self.assertEqual(meta["last_error_at"], t0)

        # Within 1h backoff, job is skipped.
        with patch.object(gptcron, "parse_cron_file", return_value=jobs), \
                patch.object(gptcron, "get_last_file", return_value=(baseline, t0 - 90000.0)), \
                patch.object(gptcron, "run_job") as run_job, \
                patch.object(gptcron, "send_batch_error_email") as send_batch_error_email, \
                patch.object(gptcron.time, "time", return_value=t0 + 1800.0):
            gptcron.run_cron_checks()

        run_job.assert_not_called()
        send_batch_error_email.assert_not_called()

        # Recovery clears error fields while preserving last_emailed_version.
        with patch.object(gptcron, "parse_cron_file", return_value=jobs), \
                patch.object(gptcron, "get_last_file", return_value=(baseline, t0 - 90000.0)), \
                patch.object(gptcron, "run_job", return_value=False) as run_job, \
                patch.object(gptcron, "send_batch_error_email") as send_batch_error_email, \
                patch.object(gptcron.time, "time", return_value=t0 + 3600.0):
            gptcron.run_cron_checks(force=True)

        self.assertEqual(run_job.call_count, 1)
        send_batch_error_email.assert_not_called()
        self.assertEqual(gptcron.load_metadata()["site"], {"last_emailed_version": baseline})

    def test_is_permanent_http_error_excludes_5xx_and_429(self):
        for code in (403, 404, 410):
            with self.subTest(code=code):
                self.assertTrue(gptcron.is_permanent_http_error(code))
        for code in (408, 429, 500, 502, 503):
            with self.subTest(code=code):
                self.assertFalse(gptcron.is_permanent_http_error(code))

    def test_cron_continues_after_email_failure(self):
        jobs = [
            {"frequency": "daily", "name": "bad", "url": "https://bad", "date_added": "0"},
            {"frequency": "daily", "name": "good", "url": "https://good", "date_added": "0"}
        ]

        with patch.object(gptcron, "parse_cron_file", return_value=jobs), \
                patch.object(gptcron, "get_last_file", return_value=(None, None)), \
                patch.object(
                    gptcron,
                    "run_job",
                    side_effect=[gptcron.EmailDeliveryError("SMTP down"), False]
                ) as run_job:
            gptcron.run_cron_checks(force=True)

        self.assertEqual(run_job.call_count, 2)

    def test_parse_cron_skips_invalid_frequency_and_unsafe_name(self):
        with open(".gptcron", "w", encoding="utf-8") as cron_file:
            cron_file.write("sometimes site https://example.com 20260101000000\n")
            cron_file.write("daily ../../escape https://example.com 20260101000000\n")
            cron_file.write("hourly valid-site https://example.com 20260101000000\n")

        jobs = gptcron.parse_cron_file()

        self.assertEqual([job["name"] for job in jobs], ["valid-site"])

    def test_parse_cron_keeps_safe_legacy_names(self):
        with open(".gptcron", "w", encoding="utf-8") as cron_file:
            cron_file.write(
                "daily legacy.site https://example.com 20260101000000\n"
                "daily site+alerts https://example.org 20260101000000\n"
                "daily site@home https://example.net 20260101000000\n"
            )

        jobs = gptcron.parse_cron_file()

        self.assertEqual(
            [job["name"] for job in jobs],
            ["legacy.site", "site+alerts", "site@home"]
        )

    def test_cron_rewrites_preserve_invalid_and_comment_lines(self):
        with open(".gptcron", "w", encoding="utf-8") as cron_file:
            cron_file.write(
                "# keep this comment\n"
                "sometimes broken https://example.com 20260101000000\n"
                "daily valid https://example.org 20260101000000\n"
            )

        gptcron.write_cron_jobs([
            {
                "frequency": "hourly",
                "name": "valid",
                "url": "https://example.org",
                "date_added": "20260101000000"
            }
        ])

        with open(".gptcron", "r", encoding="utf-8") as cron_file:
            content = cron_file.read()
        self.assertIn("# keep this comment", content)
        self.assertIn("sometimes broken https://example.com", content)
        self.assertIn("hourly valid https://example.org", content)

    def test_add_rejects_path_traversal_name(self):
        gptcron.add_job("../../escape", "https://example.com", "daily")

        self.assertFalse(os.path.exists(".gptcron"))

    def test_add_normalizes_url_before_duplicate_check(self):
        self.write_job(url="http://example.com")

        gptcron.add_job("other", "example.com", "daily")

        self.assertEqual(len(gptcron.parse_cron_file()), 1)

    def test_force_argument_only_accepts_force_keyword(self):
        parser = gptcron.setup_argparse()

        args = parser.parse_args(["check_cron", "force"])

        self.assertEqual(args.force, "force")

    def test_wiki_email_mode_uses_live_url_and_email_function(self):
        self.write_config()
        llm_response = json.dumps({
            "summary": "<p>Summary</p>",
            "wikipedia_unique_points": "Wikipedia",
            "grokipedia_unique_points": "Grokipedia",
            "major_differences": "Differences",
            "bias_assessment": "Bias"
        })

        with patch.object(
            gptcron, "fetch_page_content", return_value="<html><body>Article</body></html>"
        ) as fetch_page, patch.object(
            gptcron, "call_llm", return_value=llm_response
        ), patch.object(gptcron, "send_email") as send_email:
            gptcron.compare_wikis("Artificial Intelligence", send_results_email=True)

        requested_urls = [call.args[0] for call in fetch_page.call_args_list]
        self.assertIn(
            "https://grokipedia.com/page/Artificial_Intelligence", requested_urls
        )
        send_email.assert_called_once()

    def test_prune_old_artifacts_keeps_emailed_baseline_and_newest_snapshot(self):
        now = 2_000_000_000.0
        old_mtime = now - 45 * 86400
        recent_mtime = now - 5 * 86400

        os.makedirs("openai_responses", exist_ok=True)
        old_resp = os.path.join("openai_responses", "site_old_summary_okay.json")
        recent_resp = os.path.join("openai_responses", "site_recent_summary_okay.json")
        for path, mtime in ((old_resp, old_mtime), (recent_resp, recent_mtime)):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{}")
            os.utime(path, (mtime, mtime))

        baseline = self.write_snapshot("site", "20260701-00-00-00", "<p>baseline</p>")
        old_middle = self.write_snapshot("site", "20260705-00-00-00", "<p>old middle</p>")
        newest = self.write_snapshot("site", "20260710-00-00-00", "<p>newest</p>")
        for path in (baseline, old_middle, newest):
            os.utime(path, (old_mtime, old_mtime))
        gptcron.save_metadata({"site": {"last_emailed_version": baseline}})

        removed_resp, removed_snap = gptcron.prune_old_artifacts(keep_days=30, now=now)

        self.assertEqual((removed_resp, removed_snap), (1, 1))
        self.assertFalse(os.path.exists(old_resp))
        self.assertTrue(os.path.exists(recent_resp))
        self.assertTrue(os.path.exists(baseline))
        self.assertFalse(os.path.exists(old_middle))
        self.assertTrue(os.path.exists(newest))


if __name__ == "__main__":
    unittest.main()
