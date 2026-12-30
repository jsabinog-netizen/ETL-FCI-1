"""Tests unitarios del cliente KanaCRM (/analytics): paginación, cursores, 429, 409 y 4xx."""
import unittest
from unittest.mock import MagicMock, patch

from kana.client import KanaAPIError, KanaClient, SyncTokenExpiredError


def _mock_response(status_code=200, json_body=None, headers=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.json.return_value = json_body if json_body is not None else {}
    resp.text = ""
    return resp


class KanaClientTest(unittest.TestCase):
    def setUp(self):
        self.client = KanaClient(
            base_url="https://kana.example.org/api/public/v1/",
            api_key="kn_fake_test_key",
        )

    def test_missing_credentials_raises_value_error(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(ValueError):
                KanaClient(base_url="", api_key="")

    @patch("kana.client.requests.get")
    def test_fetch_table_paginates_and_preserves_updated_since_across_pages(self, mock_get):
        mock_get.side_effect = [
            _mock_response(200, {
                "data": [{"record_id": "1"}, {"record_id": "2"}],
                "meta": {
                    "next_cursor": "cur_page_2",
                    "deleted_ids": ["del_9"],
                    "sync_token": "2026-12-29T19:00:00.000Z",
                    "columns": [{"key": "documento_numero", "type": "text"}],
                },
            }),
            _mock_response(200, {
                "data": [{"record_id": "3"}],
                "meta": {"next_cursor": None},
            }),
        ]

        result = self.client.fetch_table(
            "analytics/records",
            params={"project_module_id": "mod_1"},
            updated_since="2026-12-28T00:00:00Z",
            limit=500,
        )

        self.assertEqual([r["record_id"] for r in result.rows], ["1", "2", "3"])
        self.assertEqual(result.deleted_ids, ["del_9"])
        self.assertEqual(result.sync_token, "2026-12-29T19:00:00.000Z")
        self.assertEqual(len(result.columns), 1)
        self.assertEqual(mock_get.call_count, 2)

        # Regla crítica: ambas páginas deben llevar el MISMO updated_since
        first_params = mock_get.call_args_list[0].kwargs["params"]
        second_params = mock_get.call_args_list[1].kwargs["params"]
        self.assertEqual(first_params["updated_since"], "2026-12-28T00:00:00Z")
        self.assertNotIn("cursor", first_params)
        self.assertEqual(second_params["updated_since"], "2026-12-28T00:00:00Z")
        self.assertEqual(second_params["cursor"], "cur_page_2")

    @patch("kana.client.time.sleep")
    @patch("kana.client.requests.get")
    def test_429_waits_retry_after_and_succeeds(self, mock_get, mock_sleep):
        mock_get.side_effect = [
            _mock_response(
                429,
                {"error": {"code": "RATE_LIMITED", "message": "Too many requests"}},
                headers={"Retry-After": "7"},
            ),
            _mock_response(200, {"data": [{"project_id": "p1", "data_version": 10}]}),
        ]

        freshness = self.client.get_freshness()
        self.assertEqual(freshness, [{"project_id": "p1", "data_version": 10}])
        mock_sleep.assert_called_once_with(7.0)
        self.assertEqual(mock_get.call_count, 2)

    @patch("kana.client.time.sleep")
    @patch("kana.client.requests.get")
    def test_409_sync_token_expired_raises_immediately_without_retry(self, mock_get, mock_sleep):
        mock_get.return_value = _mock_response(
            409,
            {"error": {"code": "SYNC_TOKEN_EXPIRED", "message": "Token > 90 días"}},
        )

        with self.assertRaises(SyncTokenExpiredError):
            self.client.fetch_table("analytics/enrollments", updated_since="2025-01-01T00:00:00Z")

        self.assertEqual(mock_get.call_count, 1)
        mock_sleep.assert_not_called()

    @patch("kana.client.time.sleep")
    @patch("kana.client.requests.get")
    def test_4xx_errors_do_not_retry(self, mock_get, mock_sleep):
        for status in (400, 401, 403, 404, 503):
            with self.subTest(status=status):
                mock_get.reset_mock()
                mock_get.return_value = _mock_response(
                    status,
                    {"error": {"code": f"ERR_{status}", "message": "Fallo definitivo"}},
                )
                with self.assertRaises(KanaAPIError) as ctx:
                    self.client.request("analytics/projects")
                self.assertEqual(ctx.exception.status_code, status)
                self.assertEqual(mock_get.call_count, 1)
                mock_sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
