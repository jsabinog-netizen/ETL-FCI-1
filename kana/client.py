from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import time
import requests
from dotenv import load_dotenv

# Como este archivo vive en kana/client.py, la raíz del repo (donde está .env) es parent.parent
ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")

logger = logging.getLogger(__name__)

# Códigos HTTP que NO se deben reintentar según la documentación de KanaCRM (Sección 6)
NO_RETRY_STATUSES = {400, 401, 403, 404, 503}


class KanaAPIError(Exception):
    """Error devuelto por KanaCRM; expone status HTTP y error.code oficial."""

    def __init__(self, status_code, error_code, message):
        self.status_code = status_code
        self.error_code = error_code
        super().__init__(f"KanaCRM HTTP {status_code} [{error_code}]: {message}")


class SyncTokenExpiredError(KanaAPIError):
    """409 SYNC_TOKEN_EXPIRED (>90 días): el loader debe ejecutar recarga completa."""

    def __init__(self, message="sync_token vencido (>90 días); se requiere recarga completa"):
        super().__init__(409, "SYNC_TOKEN_EXPIRED", message)


@dataclass
class FetchResult:
    """Resultado completo de descargar una tabla de /analytics."""

    rows: list = field(default_factory=list)
    deleted_ids: list = field(default_factory=list)
    sync_token: str | None = None
    columns: list = field(default_factory=list)


class KanaClient:
    def __init__(self, base_url=None, api_key=None):
        self.base_url = (base_url or os.getenv("KANA_BASE_URL") or "").strip().rstrip("/")
        self.api_key = (api_key or os.getenv("KANA_API_KEY") or "").strip()
        if not self.base_url or not self.api_key:
            raise ValueError("Faltan KANA_BASE_URL o KANA_API_KEY en .env")

        self.headers = {
            "X-API-Key": self.api_key,
            "Accept": "application/json",
        }

    def request(self, path, params=None, max_retries=5):
        """
        Ejecuta un GET autenticado contra KanaCRM respetando su contrato de errores:
        - 429: espera los segundos indicados en Retry-After y reintenta.
        - 409 (SYNC_TOKEN_EXPIRED): lanza SyncTokenExpiredError sin reintentar.
        - 400 / 401 / 403 / 404 / 503: falla de inmediato sin reintentar.
        - Errores de red o 5xx transitorios: reintenta con backoff exponencial.
        """
        url = f"{self.base_url}/{path.lstrip('/')}"

        for intento in range(max_retries):
            try:
                response = requests.get(url, params=params, headers=self.headers, timeout=60)
            except requests.RequestException as exc:
                if intento == max_retries - 1:
                    raise
                wait_s = 2 ** intento
                logger.warning(f"KanaCRM red falló ({ intento + 1 }/{max_retries}): {exc}. Reintentando en {wait_s}s...")
                time.sleep(wait_s)
                continue

            if response.status_code == 200:
                return response.json()

            # Extraer error.code del cuerpo JSON si viene disponible
            err_code, err_msg = "UNKNOWN_ERROR", f"HTTP {response.status_code}"
            try:
                err_obj = (response.json() or {}).get("error") or {}
                err_code = err_obj.get("code") or err_code
                err_msg = err_obj.get("message") or err_msg
            except ValueError:
                err_msg = (response.text or "")[:200] or err_msg

            # 409 SYNC_TOKEN_EXPIRED: nunca reintentar, el loader debe hacer full refresh
            if response.status_code == 409 or err_code == "SYNC_TOKEN_EXPIRED":
                raise SyncTokenExpiredError(err_msg)

            # 429 Rate limit (60 req/min): respetar Retry-After
            if response.status_code == 429:
                if intento == max_retries - 1:
                    raise KanaAPIError(429, err_code, err_msg)
                retry_header = response.headers.get("Retry-After", "")
                try:
                    wait_s = max(float(retry_header), 1.0)
                except ValueError:
                    wait_s = float(2 ** intento + 1)
                logger.warning(f"KanaCRM 429 Rate Limit. Esperando Retry-After={wait_s}s (intento {intento + 1}/{max_retries})...")
                time.sleep(wait_s)
                continue

            # Errores definitivos de cliente / configuración: no reintentar
            if response.status_code in NO_RETRY_STATUSES:
                raise KanaAPIError(response.status_code, err_code, err_msg)

            # Otros 5xx transitorios (500, 502, 504)
            if intento == max_retries - 1:
                raise KanaAPIError(response.status_code, err_code, err_msg)
            wait_s = 2 ** intento
            logger.warning(f"KanaCRM HTTP {response.status_code} [{err_code}]. Reintentando en {wait_s}s...")
            time.sleep(wait_s)

    def get_catalog(self):
        """GET /analytics -> catálogo de tablas base, proyectos, módulos y vistas."""
        return self.request("analytics")["data"]

    def get_freshness(self):
        """GET /analytics/freshness -> data_version y last_change_at por proyecto."""
        return self.request("analytics/freshness")["data"]

    def probe_sync_token(self, path, params=None):
        """
        Obtiene un sync_token emitido por el reloj del servidor de Kana ANTES de correr
        una carga completa (ya que las llamadas sin updated_since no devuelven sync_token).
        """
        now_iso = (datetime.now(timezone.utc) - timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        probe_params = dict(params or {}, limit="1", updated_since=now_iso)
        body = self.request(path, params=probe_params)
        return (body.get("meta") or {}).get("sync_token")

    def fetch_table(self, path, params=None, updated_since=None, limit=1000):
        """
        Descarga todas las páginas de una tabla de /analytics siguiendo meta.next_cursor.
        Mantiene fijo updated_since en todas las páginas (mezclar cursores da HTTP 400).
        Captura deleted_ids, sync_token y columns de la primera página.
        """
        base_params = dict(params or {})
        base_params["limit"] = str(limit)
        if updated_since is not None:
            base_params["updated_since"] = updated_since

        rows = []
        deleted_ids = []
        sync_token = None
        columns = []
        cursor = None
        first_page = True

        while True:
            page_params = dict(base_params, cursor=cursor) if cursor else dict(base_params)
            body = self.request(path, params=page_params)
            meta = body.get("meta") or {}

            if first_page:
                deleted_ids = list(meta.get("deleted_ids") or [])
                sync_token = meta.get("sync_token")
                columns = list(meta.get("columns") or [])
                first_page = False

            rows.extend(body.get("data") or [])
            cursor = meta.get("next_cursor")
            if cursor is None:
                break

        return FetchResult(
            rows=rows,
            deleted_ids=deleted_ids,
            sync_token=sync_token,
            columns=columns,
        )


if __name__ == "__main__":
    client = KanaClient()
    freshness = client.get_freshness()
    print("Freshness:", freshness)
    projects = client.fetch_table("analytics/projects")
    print(f"Proyectos ({len(projects.rows)}):", [p.get("name") for p in projects.rows])
