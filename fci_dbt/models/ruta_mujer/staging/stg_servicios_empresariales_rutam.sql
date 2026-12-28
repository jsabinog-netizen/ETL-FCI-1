-- Grano: un servicio empresarial registrado en Zoho (id).
-- Histórico desde sep-2026: no trae campo Corte en Zoho, pertenece a Corte 2.
-- Typo de Zoho usado tal cual: Nombre_de_Nombre_de_la_empresala_empresa_1.
select
    id,
    nullif(trim(`Name`), '') as nombre_registro,
    'corte 2' as corte,

    -- Lookup a Pre_registro_Empresarial (en loader.py Empresa aterriza como JSON nativo)
    json_value(`Empresa`, '$.id') as empresa_id,
    nullif(trim(json_value(`Empresa`, '$.name')), '') as empresa_nit_lookup,

    nullif(trim(`Nombre_de_Nombre_de_la_empresala_empresa_1`), '') as nombre_empresa_raw,
    lower(trim(`Tipo_de_servicio`)) as tipo_servicio,
    date(safe_cast(`Fecha_del_servicio` as timestamp)) as fecha_servicio,
    nullif(trim(`Observaciones`), '') as observaciones,
    lower(trim(`Ciudad`)) as ciudad,
    lower(trim(`Departamento`)) as departamento,
    lower(trim(`Sector_econ_mico`)) as sector_economico,

    json_value(`Owner`, '$.name') as owner_nombre,
    lower(trim(`Record_Status__s`)) as record_status,

    safe_cast(`Created_Time` as timestamp) as created_time,
    safe_cast(_loaded_at as timestamp) as _loaded_at,
    safe_cast(Modified_Time as timestamp) as modified_time
from {{ source('zoho_raw_ruta_mujer', 'servicios_empresariales_rutam') }}
