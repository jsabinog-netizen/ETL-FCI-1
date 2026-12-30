"""Tests unitarios de kana.loader: full refresh, incremental + borrados, 409 fallback y fallo sin avanzar token."""
import unittest
from unittest.mock import MagicMock, patch

from kana.client import FetchResult, SyncTokenExpiredError
from kana import loader


class KanaLoaderTest(unittest.TestCase):
    def test_slugify_module_table_removes_accents_and_appends_short_id(self):
        name = loader.slugify_module_table("I+O · Inscripción", "79b84b46-4efe-405d-83b2-6b1bbc244eef")
        self.assertEqual(name, "kana_records_i_o_inscripcion_79b84b46")

    @patch("kana.loader.write_metadata")
    @patch("kana.loader.truncate_and_load", return_value=15)
    def test_initial_sync_probes_token_before_full_load_and_persists_token(self, mock_trunc, mock_meta):
        kana = MagicMock()
        bq = MagicMock()
        kana.probe_sync_token.return_value = "2026-12-29T19:00:00.000Z"
        kana.fetch_table.return_value = FetchResult(rows=[{"record_id": "1"}])

        mode = loader.sync_incremental_resource(
            kana,
            bq,
            dataset_id="kana_pruebas_raw",
            source_key="records:mod1",
            table_name="kana_records_test_mod1",
            path="analytics/records",
            pk_col="record_id",
            base_cols=loader.BASE_RECORDS_SYSTEM_COLS,
            params={"project_module_id": "mod1"},
            prev_sync_token=None,
            data_version=42,
        )

        self.assertEqual(mode, "full_refresh")
        kana.probe_sync_token.assert_called_once_with("analytics/records", params={"project_module_id": "mod1"})
        mock_trunc.assert_called_once()
        mock_meta.assert_called_once_with(
            bq,
            "kana_pruebas_raw",
            "records:mod1",
            "kana_records_test_mod1",
            "full_refresh",
            15,
            0,
            sync_token="2026-12-29T19:00:00.000Z",
            data_version=42,
        )

    @patch("kana.loader.write_metadata")
    @patch("kana.loader.merge_and_delete", return_value=(3, 2))
    def test_incremental_sync_merges_deletes_and_advances_token(self, mock_merge, mock_meta):
        kana = MagicMock()
        bq = MagicMock()
        kana.fetch_table.return_value = FetchResult(
            rows=[{"record_id": "1"}],
            deleted_ids=["del_1", "del_2"],
            sync_token="2026-12-29T20:00:00.000Z",
        )

        mode = loader.sync_incremental_resource(
            kana,
            bq,
            dataset_id="kana_pruebas_raw",
            source_key="records:mod1",
            table_name="kana_records_test_mod1",
            path="analytics/records",
            pk_col="record_id",
            base_cols=loader.BASE_RECORDS_SYSTEM_COLS,
            params={"project_module_id": "mod1"},
            prev_sync_token="2026-12-29T18:00:00.000Z",
            data_version=50,
        )

        self.assertEqual(mode, "incremental")
        kana.fetch_table.assert_called_once_with(
            "analytics/records",
            params={"project_module_id": "mod1"},
            updated_since="2026-12-29T18:00:00.000Z",
        )
        mock_merge.assert_called_once()
        mock_meta.assert_called_once_with(
            bq,
            "kana_pruebas_raw",
            "records:mod1",
            "kana_records_test_mod1",
            "incremental",
            3,
            2,
            sync_token="2026-12-29T20:00:00.000Z",
            data_version=50,
        )

    @patch("kana.loader.write_metadata")
    @patch("kana.loader.truncate_and_load", return_value=100)
    def test_409_expired_token_falls_back_to_full_refresh(self, mock_trunc, mock_meta):
        kana = MagicMock()
        bq = MagicMock()
        kana.fetch_table.side_effect = [
            SyncTokenExpiredError(),
            FetchResult(rows=[{"enrollment_id": "e1"}]),
        ]
        kana.probe_sync_token.return_value = "2026-12-29T21:00:00.000Z"

        mode = loader.sync_incremental_resource(
            kana,
            bq,
            dataset_id="kana_pruebas_raw",
            source_key="enrollments",
            table_name="kana_enrollments",
            path="analytics/enrollments",
            pk_col="enrollment_id",
            base_cols=loader.BASE_ENROLLMENTS_COLS,
            prev_sync_token="2025-01-01T00:00:00.000Z",
        )

        self.assertEqual(mode, "full_refresh")
        mock_trunc.assert_called_once()
        mock_meta.assert_called_once_with(
            bq,
            "kana_pruebas_raw",
            "enrollments",
            "kana_enrollments",
            "full_refresh",
            100,
            0,
            sync_token="2026-12-29T21:00:00.000Z",
            data_version=None,
        )

    @patch("kana.loader.write_metadata")
    @patch("kana.loader.merge_and_delete", side_effect=RuntimeError("fallo BQ en DELETE"))
    def test_failure_mid_load_does_not_advance_sync_token(self, _mock_merge, mock_meta):
        kana = MagicMock()
        bq = MagicMock()
        kana.fetch_table.return_value = FetchResult(
            rows=[{"record_id": "1"}],
            deleted_ids=["del_1"],
            sync_token="2026-12-29T22:00:00.000Z",
        )

        with self.assertRaises(RuntimeError):
            loader.sync_incremental_resource(
                kana,
                bq,
                dataset_id="kana_pruebas_raw",
                source_key="records:mod1",
                table_name="kana_records_test_mod1",
                path="analytics/records",
                pk_col="record_id",
                base_cols=loader.BASE_RECORDS_SYSTEM_COLS,
                prev_sync_token="2026-12-29T18:00:00.000Z",
            )

        # Solo se registra el error con sync_token=None, nunca el token nuevo
        mock_meta.assert_called_once_with(
            bq,
            "kana_pruebas_raw",
            "records:mod1",
            "kana_records_test_mod1",
            "error",
            0,
            0,
            sync_token=None,
            data_version=None,
        )


if __name__ == "__main__":
    unittest.main()
