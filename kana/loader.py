"""
Cargador KanaCRM (/analytics) -> Google BigQuery.

Estrategia (según Sección 5 y 8 de la documentación de KanaCRM):
- Dataset aislado por defecto: kana_pruebas_raw (configurable).
- Tablas de reemplazo completo (WRITE_TRUNCATE):
    * kana_projects
    * kana_project_modules
    * kana_entities
- Tablas incrementales (full refresh inicial + MERGE por llave + DELETE de deleted_ids):
    * kana_enrollments               (PK: enrollment_id)
    * kana_records_<slug>_<id8>      (PK: record_id, una por project_module_id)
- Ante 409 SYNC_TOKEN_EXPIRED (>90 días): cae automáticamente a recarga completa.
- El sync_token se persiste en kana_pipeline_metadata SOLO después de que
  todas las páginas, el MERGE y los borrados terminaron sin error.
"""
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
import unicodedata

from google.cloud import bigquery

from config import PROJECT_ID
from kana.client import SyncTokenExpiredError

logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DATASET = "kana_pruebas_raw"
METADATA_TABLE_NAME = "kana_pipeline_metadata"

BASE_PROJECTS_COLS = [
    "project_id", "name", "description", "status", "location", "lines",
    "created_at", "updated_at",
]
BASE_PROJECT_MODULES_COLS = [
    "project_module_id", "project_id", "module_id", "module_name",
    "entity_type", "order", "created_at",
]
BASE_ENTITIES_COLS = [
    "entity_id", "entity_type", "identifier_hash", "properties", "created_at",
]
BASE_ENROLLMENTS_COLS = [
    "enrollment_id", "entity_id", "project_id", "status",
    "current_project_module_id", "created_at", "updated_at",
]
BASE_RECORDS_SYSTEM_COLS = [
    "record_id", "project_module_id", "enrollment_id", "entity_id",
    "identifier_hash", "status", "created_at", "updated_at",
]


def get_bq_client():
    cred_path = ROOT_DIR / "gcp-credentials.json"
    return bigquery.Client.from_service_account_json(str(cred_path), project=PROJECT_ID)


def ensure_dataset(bq_client, dataset_id):
    ds_ref = bigquery.Dataset(f"{PROJECT_ID}.{dataset_id}")
    ds_ref.location = "US"
    bq_client.create_dataset(ds_ref, exists_ok=True)


def slugify_module_table(module_name, project_module_id):
    """
    Construye un nombre de tabla legible y único en BigQuery:
    'I+O · Inscripción' + '79b84b46-...' -> 'kana_records_i_o_inscripcion_79b84b46'
    """
    norm = unicodedata.normalize("NFKD", module_name or "modulo")
    ascii_text = "".join(ch for ch in norm if not unicodedata.combining(ch)).lower()
    slug = re.sub(r"[^a-z0-9]+", "_", ascii_text).strip("_") or "modulo"
    slug = slug[:40].rstrip("_")
    short_id = re.sub(r"[^a-z0-9]", "", (project_module_id or "").lower())[:8]
    return f"kana_records_{slug}_{short_id}"


def sanitize_col_name(name):
    """Garantiza un identificador de columna válido en BigQuery."""
    clean = re.sub(r"[^a-zA-Z0-9_]", "_", str(name))
    if not clean or clean[0].isdigit():
        clean = f"col_{clean}"
    return clean


def _to_cell(value):
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, str):
        return value
    return str(value)


def build_string_schema(col_names, include_loaded_at=True):
    seen = set()
    fields = []
    for c in col_names:
        sc = sanitize_col_name(c)
        if sc.lower() in seen or sc.lower() == "_loaded_at":
            continue
        seen.add(sc.lower())
        fields.append(bigquery.SchemaField(sc, "STRING"))
    if include_loaded_at:
        fields.append(bigquery.SchemaField("_loaded_at", "TIMESTAMP"))
    return fields


def prepare_rows(records, col_names, loaded_at_iso=None):
    col_map = [(c, sanitize_col_name(c)) for c in col_names]
    out = []
    for r in records:
        row = {sanitized: _to_cell(r.get(orig)) for orig, sanitized in col_map}
        if loaded_at_iso is not None:
            row["_loaded_at"] = loaded_at_iso
        out.append(row)
    return out


def ensure_table(bq_client, table_fqn, schema):
    """Crea la tabla si no existe o agrega columnas nuevas de forma aditiva."""
    try:
        table = bq_client.get_table(table_fqn)
        existing = {f.name.lower() for f in table.schema}
        added = [f for f in schema if f.name.lower() not in existing]
        if added:
            table.schema = list(table.schema) + added
            bq_client.update_table(table, ["schema"])
            logger.info(f"{table_fqn}: agregadas {len(added)} columnas nuevas al schema")
    except Exception:
        table = bigquery.Table(table_fqn, schema=schema)
        bq_client.create_table(table, exists_ok=True)


def ensure_metadata_table(bq_client, dataset_id):
    table_fqn = f"{PROJECT_ID}.{dataset_id}.{METADATA_TABLE_NAME}"
    schema = [
        bigquery.SchemaField("source_key", "STRING"),
        bigquery.SchemaField("table_name", "STRING"),
        bigquery.SchemaField("mode", "STRING"),
        bigquery.SchemaField("run_at", "TIMESTAMP"),
        bigquery.SchemaField("rows_upserted", "INTEGER"),
        bigquery.SchemaField("rows_deleted", "INTEGER"),
        bigquery.SchemaField("sync_token", "STRING"),
        bigquery.SchemaField("data_version", "INTEGER"),
    ]
    table = bigquery.Table(table_fqn, schema=schema)
    bq_client.create_table(table, exists_ok=True)


def write_metadata(
    bq_client,
    dataset_id,
    source_key,
    table_name,
    mode,
    rows_upserted,
    rows_deleted,
    sync_token=None,
    data_version=None,
):
    table_fqn = f"{PROJECT_ID}.{dataset_id}.{METADATA_TABLE_NAME}"
    row = {
        "source_key": source_key,
        "table_name": table_name,
        "mode": mode,
        "run_at": datetime.now(timezone.utc).isoformat(),
        "rows_upserted": rows_upserted,
        "rows_deleted": rows_deleted,
        "sync_token": sync_token,
        "data_version": data_version,
    }
    errors = bq_client.insert_rows_json(table_fqn, [row])
    if errors:
        raise RuntimeError(f"kana_pipeline_metadata: error insertando {source_key}: {errors}")


def load_last_state(bq_client, dataset_id):
    """
    Lee en una sola consulta el último sync_token, table_name y data_version
    exitosos por source_key.
    """
    table_fqn = f"{PROJECT_ID}.{dataset_id}.{METADATA_TABLE_NAME}"
    q = f"""
    SELECT source_key, table_name, sync_token, data_version
    FROM `{table_fqn}`
    WHERE mode IN ('full_refresh', 'incremental')
    QUALIFY ROW_NUMBER() OVER (PARTITION BY source_key ORDER BY run_at DESC) = 1
    """
    state = {}
    for row in bq_client.query(q).result():
        state[row["source_key"]] = {
            "table_name": row["table_name"],
            "sync_token": row["sync_token"],
            "data_version": row["data_version"],
        }
    return state


def truncate_and_load(bq_client, table_fqn, rows, col_names):
    """Reemplaza por completo una tabla raw (WRITE_TRUNCATE). Maneja 0 filas creando tabla vacía."""
    now_iso = datetime.now(timezone.utc).isoformat()
    schema = build_string_schema(col_names, include_loaded_at=True)
    if not rows:
        # Si viene vacía, recrear/truncar dejando la tabla con su schema
        bq_client.delete_table(table_fqn, not_found_ok=True)
        bq_client.create_table(bigquery.Table(table_fqn, schema=schema))
        return 0

    prepared = prepare_rows(rows, col_names, loaded_at_iso=now_iso)
    job_config = bigquery.LoadJobConfig(
        schema=schema,
        write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        source_format=bigquery.SourceFormat.NEWLINE_DELIMITED_JSON,
    )
    job = bq_client.load_table_from_json(prepared, table_fqn, job_config=job_config)
    job.result()
    return len(prepared)


def merge_and_delete(bq_client, dataset_id, table_name, pk_col, rows, deleted_ids, col_names):
    """
    Aplica carga incremental idempotente:
    1) Si hay filas modificadas/nuevas -> staging temporal + MERGE por pk_col.
    2) Si hay deleted_ids -> DELETE en raw.
    """
    raw_fqn = f"{PROJECT_ID}.{dataset_id}.{table_name}"
    stg_fqn = f"{PROJECT_ID}.{dataset_id}._stg_{table_name}"
    raw_schema = build_string_schema(col_names, include_loaded_at=True)
    ensure_table(bq_client, raw_fqn, raw_schema)

    upserted = 0
    if rows:
        stg_schema = build_string_schema(col_names, include_loaded_at=False)
        prepared = prepare_rows(rows, col_names, loaded_at_iso=None)
        job_config = bigquery.LoadJobConfig(
            schema=stg_schema,
            write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
            source_format=bigquery.SourceFormat.NEWLINE_DELIMITED_JSON,
        )
        bq_client.load_table_from_json(prepared, stg_fqn, job_config=job_config).result()

        data_cols = [f.name for f in stg_schema]
        update_clause = ",\n    ".join(
            [f"T.`{c}` = S.`{c}`" for c in data_cols if c != pk_col]
            + ["T.`_loaded_at` = CURRENT_TIMESTAMP()"]
        )
        insert_cols = ", ".join([f"`{c}`" for c in data_cols] + ["`_loaded_at`"])
        insert_vals = ", ".join([f"S.`{c}`" for c in data_cols] + ["CURRENT_TIMESTAMP()"])

        order_col = "updated_at" if "updated_at" in data_cols else pk_col
        merge_sql = f"""
        MERGE `{raw_fqn}` T
        USING (
          SELECT * EXCEPT(_rn) FROM (
            SELECT s.*, ROW_NUMBER() OVER (PARTITION BY `{pk_col}` ORDER BY `{order_col}` DESC) AS _rn
            FROM `{stg_fqn}` s
          )
          WHERE _rn = 1
        ) S
        ON T.`{pk_col}` = S.`{pk_col}`
        WHEN MATCHED THEN UPDATE SET
            {update_clause}
        WHEN NOT MATCHED THEN INSERT ({insert_cols})
        VALUES ({insert_vals})
        """
        bq_client.query(merge_sql).result()
        upserted = len(prepared)

    deleted_count = 0
    if deleted_ids:
        del_job = bq_client.query(
            f"DELETE FROM `{raw_fqn}` WHERE `{pk_col}` IN UNNEST(@ids)",
            job_config=bigquery.QueryJobConfig(query_parameters=[
                bigquery.ArrayQueryParameter("ids", "STRING", [str(x) for x in deleted_ids]),
            ]),
        )
        del_job.result()
        deleted_count = del_job.num_dml_affected_rows or 0

    return upserted, deleted_count


def _collect_columns(base_cols, catalog_cols, rows):
    cols = list(base_cols)
    for c in catalog_cols or []:
        key = c.get("key") if isinstance(c, dict) else str(c)
        if key and key not in cols:
            cols.append(key)
    for r in rows:
        for k in r.keys():
            if k not in cols:
                cols.append(k)
    return cols


def sync_incremental_resource(
    kana_client,
    bq_client,
    dataset_id,
    source_key,
    table_name,
    path,
    pk_col,
    base_cols,
    params=None,
    catalog_cols=None,
    prev_sync_token=None,
    force_full_refresh=False,
    data_version=None,
):
    """
    Sincroniza un recurso con soporte incremental (enrollments o records).
    - Si no hay prev_sync_token o force_full_refresh=True: pide probe_sync_token,
      descarga completo, hace WRITE_TRUNCATE y guarda sync_token al final.
    - Si hay prev_sync_token: descarga con updated_since. Si Kana responde 409
      SYNC_TOKEN_EXPIRED, cae automáticamente a full refresh.
    - Si ocurre cualquier error, registra mode='error' con sync_token=None (no avanza).
    """
    table_fqn = f"{PROJECT_ID}.{dataset_id}.{table_name}"
    try:
        use_full = force_full_refresh or not prev_sync_token
        if not use_full:
            try:
                res = kana_client.fetch_table(path, params=params, updated_since=prev_sync_token)
                cols = _collect_columns(base_cols, res.columns or catalog_cols, res.rows)
                upserted, deleted = merge_and_delete(
                    bq_client, dataset_id, table_name, pk_col, res.rows, res.deleted_ids, cols
                )
                new_token = res.sync_token or prev_sync_token
                write_metadata(
                    bq_client, dataset_id, source_key, table_name, "incremental",
                    upserted, deleted, sync_token=new_token, data_version=data_version,
                )
                logger.info(
                    f"{table_name} [incremental]: +{upserted} upserts | -{deleted} borrados | token={new_token}"
                )
                return "incremental"
            except SyncTokenExpiredError:
                logger.warning(f"{table_name}: sync_token vencido (409) -> ejecutando recarga completa")
                use_full = True

        # Full refresh: pedir sync_token al reloj del servidor ANTES de descargar
        server_token = kana_client.probe_sync_token(path, params=params)
        res = kana_client.fetch_table(path, params=params, updated_since=None)
        cols = _collect_columns(base_cols, res.columns or catalog_cols, res.rows)
        loaded = truncate_and_load(bq_client, table_fqn, res.rows, cols)
        write_metadata(
            bq_client, dataset_id, source_key, table_name, "full_refresh",
            loaded, 0, sync_token=server_token, data_version=data_version,
        )
        logger.info(f"{table_name} [full_refresh]: {loaded} filas cargadas | token={server_token}")
        return "full_refresh"
    except Exception:
        try:
            write_metadata(
                bq_client, dataset_id, source_key, table_name, "error",
                0, 0, sync_token=None, data_version=None,
            )
        except Exception:
            logger.exception(f"{table_name}: no se pudo registrar fallo en metadata")
        raise


def sync_full_resource(kana_client, bq_client, dataset_id, source_key, table_name, path, base_cols):
    """Sincroniza tablas que siempre van completas (projects, project-modules, entities)."""
    table_fqn = f"{PROJECT_ID}.{dataset_id}.{table_name}"
    try:
        res = kana_client.fetch_table(path)
        cols = _collect_columns(base_cols, res.columns, res.rows)
        loaded = truncate_and_load(bq_client, table_fqn, res.rows, cols)
        write_metadata(
            bq_client, dataset_id, source_key, table_name, "full_refresh",
            loaded, 0, sync_token=None, data_version=None,
        )
        logger.info(f"{table_name} [full_refresh]: {loaded} filas cargadas")
        return loaded
    except Exception:
        try:
            write_metadata(bq_client, dataset_id, source_key, table_name, "error", 0, 0)
        except Exception:
            logger.exception(f"{table_name}: no se pudo registrar fallo en metadata")
        raise


def run_kana_sync(kana_client, bq_client, dataset_id=DEFAULT_DATASET, force_full_refresh=False, project_filter=None):
    """
    Orquesta la sincronización completa KanaCRM -> BigQuery:
    1) Crea dataset y kana_pipeline_metadata si no existen.
    2) Consulta freshness y catálogo (/analytics). Si ningún proyecto cambió y no es
       force_full_refresh, omite descargas innecesarias.
    3) Recarga completas kana_projects, kana_project_modules y kana_entities.
    4) Sincroniza kana_enrollments de forma incremental.
    5) Por cada módulo en el catálogo (filtrado por project_filter si aplica):
       si la data_version de su proyecto no cambió, lo salta; si cambió, sincroniza incremental.
    """
    ensure_dataset(bq_client, dataset_id)
    ensure_metadata_table(bq_client, dataset_id)
    prev_state = load_last_state(bq_client, dataset_id)

    freshness_list = kana_client.get_freshness()
    freshness_by_project = {f["project_id"]: f.get("data_version") for f in freshness_list}
    catalog = kana_client.get_catalog()

    # Verificar si hubo algún cambio global respecto al último estado guardado
    projects_cat = catalog.get("projects") or []
    if project_filter:
        projects_cat = [p for p in projects_cat if p.get("project_id") in project_filter]

    any_project_changed = force_full_refresh or not prev_state
    for p in projects_cat:
        pid = p["project_id"]
        curr_ver = freshness_by_project.get(pid)
        for m in p.get("modules") or []:
            skey = f"records:{m['project_module_id']}"
            if skey not in prev_state or prev_state[skey].get("data_version") != curr_ver:
                any_project_changed = True
                break

    if not any_project_changed:
        logger.info("KanaCRM freshness sin cambios en ningún proyecto/módulo — nada que descargar.")
        return {"fallidos": []}

    fallidos = []

    # 1. Tablas de recarga completa (Sección 5 y 8.6)
    for skey, tname, path, bcols in [
        ("projects", "kana_projects", "analytics/projects", BASE_PROJECTS_COLS),
        ("project-modules", "kana_project_modules", "analytics/project-modules", BASE_PROJECT_MODULES_COLS),
        ("entities", "kana_entities", "analytics/entities", BASE_ENTITIES_COLS),
    ]:
        try:
            sync_full_resource(kana_client, bq_client, dataset_id, skey, tname, path, bcols)
        except Exception as exc:
            logger.error(f"{tname} FALLÓ: {exc}")
            fallidos.append(tname)

    # 2. Enrollments (incremental)
    try:
        enr_prev = (prev_state.get("enrollments") or {}).get("sync_token")
        sync_incremental_resource(
            kana_client,
            bq_client,
            dataset_id,
            source_key="enrollments",
            table_name="kana_enrollments",
            path="analytics/enrollments",
            pk_col="enrollment_id",
            base_cols=BASE_ENROLLMENTS_COLS,
            prev_sync_token=enr_prev,
            force_full_refresh=force_full_refresh,
        )
    except Exception as exc:
        logger.error(f"kana_enrollments FALLÓ: {exc}")
        fallidos.append("kana_enrollments")

    # 3. Records por cada project_module_id
    for p in projects_cat:
        pid = p["project_id"]
        curr_ver = freshness_by_project.get(pid)
        for m in p.get("modules") or []:
            pmid = m["project_module_id"]
            mname = m.get("module_name") or pmid
            skey = f"records:{pmid}"
            prev_info = prev_state.get(skey) or {}
            # Reutilizar nombre de tabla previo si ya existía (inmutable ante renombres en UI)
            tname = prev_info.get("table_name") or slugify_module_table(mname, pmid)

            if (
                not force_full_refresh
                and prev_info.get("sync_token")
                and curr_ver is not None
                and prev_info.get("data_version") == curr_ver
            ):
                logger.info(f"{tname}: sin cambios (data_version={curr_ver}) — omitido")
                continue

            try:
                sync_incremental_resource(
                    kana_client,
                    bq_client,
                    dataset_id,
                    source_key=skey,
                    table_name=tname,
                    path="analytics/records",
                    pk_col="record_id",
                    base_cols=BASE_RECORDS_SYSTEM_COLS,
                    params={"project_module_id": pmid},
                    catalog_cols=m.get("columns"),
                    prev_sync_token=prev_info.get("sync_token"),
                    force_full_refresh=force_full_refresh,
                    data_version=curr_ver,
                )
            except Exception as exc:
                logger.error(f"{tname} ({mname}) FALLÓ: {exc}")
                fallidos.append(tname)

    if fallidos:
        raise RuntimeError(f"Sincronización KanaCRM incompleta; tablas fallidas: {fallidos}")

    return {"fallidos": fallidos}
