"""
Punto de entrada CLI para sincronizar KanaCRM -> BigQuery.

Uso:
  python -m kana.main                          # incremental hacia kana_pruebas_raw
  python -m kana.main --full-refresh           # recarga completa de todas las tablas
  python -m kana.main --dataset kana_raw       # especificar dataset destino
  python -m kana.main --project <project_id>   # limitar records a un proyecto de Kana
"""
import argparse
import logging

from kana.client import KanaClient
from kana.loader import DEFAULT_DATASET, get_bq_client, run_kana_sync

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
logger = logging.getLogger(__name__)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Sincronización KanaCRM (/analytics) -> BigQuery")
    parser.add_argument(
        "--dataset",
        default=DEFAULT_DATASET,
        help=f"Dataset destino en BigQuery (default: {DEFAULT_DATASET})",
    )
    parser.add_argument(
        "--full-refresh",
        action="store_true",
        help="Fuerza recarga completa ignorando sync_token y freshness previos",
    )
    parser.add_argument(
        "--project",
        action="append",
        dest="projects",
        help="Filtrar records a uno o más project_id de Kana (repetible)",
    )
    args = parser.parse_args(argv)

    logger.info(
        f"=== INICIO KANA SYNC | dataset={args.dataset} | full_refresh={args.full_refresh} ==="
    )
    kana_client = KanaClient()
    bq_client = get_bq_client()
    run_kana_sync(
        kana_client,
        bq_client,
        dataset_id=args.dataset,
        force_full_refresh=args.full_refresh,
        project_filter=set(args.projects) if args.projects else None,
    )
    logger.info("=== KANA SYNC COMPLETO ===")


if __name__ == "__main__":
    main()
