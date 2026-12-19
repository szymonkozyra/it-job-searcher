import logging
import unittest

from job_searcher.logging_setup import SecretRedactingFormatter


class SecretRedactingFormatterTests(unittest.TestCase):
    def _format(self, message: str, secrets: tuple[str, ...] = ()) -> str:
        formatter = SecretRedactingFormatter(secrets=secrets)
        record = logging.LogRecord(
            name="job_searcher.test",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg=message,
            args=(),
            exc_info=None,
        )
        return formatter.format(record)

    def test_redacts_json_dict_and_escaped_json(self) -> None:
        raw = (
            '{"api_key": "super_secret_1", "gemini_api_key": "a\\"b c", "ok": "val"} '
            "{'smtp_password': 'abcd efgh ijkl mnop'} "
            '{\\"x-goog-api-key\\": \\"hidden_token_99\\"}'
        )
        out = self._format(raw)
        for leaked in ("super_secret_1", 'a\\"b c', "abcd efgh ijkl mnop", "hidden_token_99"):
            self.assertNotIn(leaked, out)
        self.assertIn('"ok": "val"', out)
        self.assertIn('"api_key": "***REDACTED***"', out)

    def test_redacts_query_auth_and_aiza_key(self) -> None:
        fake_key = "AIza" + "0123456789abcdefghijkl"
        raw = (
            f"GET https://example.com?key=url_secret&foo=bar "
            f"Authorization: Bearer jwt.part.sig {fake_key}"
        )
        out = self._format(raw)
        self.assertNotIn("url_secret", out)
        self.assertNotIn("jwt.part.sig", out)
        self.assertNotIn(fake_key, out)
        self.assertIn("foo=bar", out)
        self.assertIn("***REDACTED_API_KEY***", out)

    def test_does_not_redact_next_line_or_empty_quotes_or_whitespace_secrets(self) -> None:
        raw = 'Invalid api_key:\nTracebackValue {"api_key": ""} monkey=banana'
        out = self._format(raw, secrets=("      ", "mysecret123"))
        self.assertIn("TracebackValue", out)
        self.assertIn('"api_key": ""', out)
        self.assertIn("monkey=banana", out)


if __name__ == "__main__":
    unittest.main()